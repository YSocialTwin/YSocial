"""Network-exposure policy for the Ray runtimes of YSocial.

The same module ships in YSocial and in every Ray-based platform repository, so each one can also run on its own.
Keep the copies in step (only the black formatting of each repository differs): ``test_ray_security.py`` pins the
behaviour.

Why it exists: on Linux a plain ``ray.init()`` binds GCS, raylet, workers and the dashboard agent (whose job API
runs shell commands) to the machine's public interface, and with ``RAY_AUTH_MODE=disabled`` anyone who reaches the
host can run code on it (the ShadowRay and SANSAR campaigns). Two modes:

``local`` (default)
    Every Ray port listens on 127.0.0.1 and token authentication is on. Server, clients, gateways and YWeb run on
    one machine, which is how YSocial normally works.
``cluster``
    Ray is reachable from other machines. Token authentication is mandatory; the network around the cluster
    (private network or VPN, firewall, TLS) is the operator's job, see the README.

The mode comes from ``YSOCIAL_RAY_MODE`` (``local`` when unset); a server address on another machine in ``local``
mode is refused by :func:`check_address`. Every process that talks to the same cluster must use the same mode and
token: YWeb passes its environment to the processes it starts, and the entry points call
:func:`configure_ray_security` before their first ``import ray`` (Ray reads ``RAY_AUTH_MODE`` once, on import).
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterable, List, MutableMapping, Optional, Tuple

logger = logging.getLogger("ysocial.ray_security")

MODE_ENV = "YSOCIAL_RAY_MODE"
LOCAL = "local"
CLUSTER = "cluster"
# Ray keeps every port on loopback when this is false (its default on macOS and Windows). Ray reads it once, in
# ray._private.ray_constants, so configure_ray_security also patches the constant when Ray is already imported.
LOOPBACK_ENV = "RAY_ENABLE_WINDOWS_OR_OSX_CLUSTER"
AUTH_MODE_ENV = "RAY_AUTH_MODE"
AUTH_TOKEN_ENV = "RAY_AUTH_TOKEN"
AUTH_TOKEN_PATH_ENV = "RAY_AUTH_TOKEN_PATH"
TOKEN_FILE = "auth_token"
REGISTRY_FILE = "clusters.json"
LOCK_FILE = "cluster.lock"
MEMBERS_DIR = "members"
KEEPER_LOG = "cluster_keeper.log"
KEEPER_ENV = "YSOCIAL_RAY_KEEPER"  # "0": no keeper, the first server owns the cluster
KEEPER_IDLE_ENV = (
    "YSOCIAL_RAY_KEEPER_IDLE"  # seconds without servers before the keeper stops
)
KEEPER_IDLE_SECONDS = 300
KEEPER_START_SECONDS = 120
# ray.init() arguments that only make sense for whoever starts a cluster
CLUSTER_OPTIONS = (
    "num_cpus",
    "num_gpus",
    "resources",
    "object_store_memory",
    "_memory",
    "_temp_dir",
)


class RayExposureError(RuntimeError):
    """Ray would be reachable from the network in a way the policy forbids."""


# --------------------------------------------------------------------------------------------- addresses and mode


def ray_home(env: Optional[MutableMapping[str, str]] = None) -> Path:
    """Folder for the token and the cluster registry: ``$YSOCIAL_HOME/ray``, else ``~/.ysocial/ray``."""
    source = os.environ if env is None else env
    base = source.get("YSOCIAL_HOME") or os.path.join(
        os.path.expanduser("~"), ".ysocial"
    )
    return Path(base) / "ray"


def host_of(address: Optional[str]) -> Optional[str]:
    """Host part of ``ray://h:p``, ``h:p``, ``[v6]:p`` or ``h``; None for ``auto``/empty."""
    if not address:
        return None
    text = str(address).strip()
    if not text or text == "auto":
        return None
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.split("/", 1)[0]
    if text.startswith("["):
        return text[1 : text.index("]")] if "]" in text else text[1:]
    if text.count(":") == 1:
        return text.split(":", 1)[0]
    return text


def is_loopback_host(host: Optional[str]) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def resolve_mode(env: Optional[MutableMapping[str, str]] = None) -> str:
    source = os.environ if env is None else env
    value = (source.get(MODE_ENV) or "").strip().lower()
    if not value:
        return LOCAL
    if value in (LOCAL, CLUSTER):
        return value
    raise RayExposureError(
        f"{MODE_ENV} must be '{LOCAL}' or '{CLUSTER}', not {value!r}"
    )


def check_address(address: Optional[str], mode: Optional[str] = None) -> None:
    """Refuse a Ray address on another machine unless the process runs in ``cluster`` mode."""
    mode = mode or resolve_mode()
    host = host_of(address)
    if mode == LOCAL and host and not is_loopback_host(host):
        raise RayExposureError(
            f"Ray address {address} is on another machine but {MODE_ENV} is not 'cluster'. For a multi-machine "
            f"run set {MODE_ENV}=cluster and RAY_AUTH_MODE=token on every machine (README, 'Running across "
            "machines'); otherwise use 'auto' or a 127.0.0.1 address."
        )


# ------------------------------------------------------------------------------------------------------- token


def ensure_token_file(path: Path) -> Path:
    """Create the token file (64 hex characters) if missing and keep it readable by its owner only."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    if not path.exists():
        try:
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:  # another process created it first
            pass
        else:
            with os.fdopen(fd, "w") as handle:
                handle.write(secrets.token_hex(32))
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def token_auth_supported() -> bool:
    """True when the installed Ray understands ``RAY_AUTH_MODE=token``."""
    try:
        import ray._private.authentication.authentication_token_setup  # noqa: F401
    except Exception:
        return False
    return True


# --------------------------------------------------------------------------------------------------- configure


def configure_ray_security(
    env: Optional[MutableMapping[str, str]] = None, ray_dir: Optional[Path] = None
) -> str:
    """Prepare the Ray environment of this process (or of ``env``, a child's environment) and return the mode.

    Call it before ``ray.init`` in every process that starts or joins a cluster. Explicit values are kept:
    ``RAY_AUTH_MODE=disabled`` is accepted in ``local`` mode (with a warning), refused in ``cluster`` mode.
    ``ray_dir`` is where the token is created when none is given (default :func:`ray_home`).
    """
    target = os.environ if env is None else env
    mode = resolve_mode(target)
    if mode == LOCAL:
        target[LOOPBACK_ENV] = "0"
        # ray.init() without an address follows RAY_ADDRESS: "auto" would join any cluster found on the machine
        ray_address = (target.get("RAY_ADDRESS") or "").strip()
        if ray_address and (
            ray_address == "auto" or not is_loopback_host(host_of(ray_address))
        ):
            logger.warning(
                "Ignoring RAY_ADDRESS=%s in local mode: only clusters on 127.0.0.1 are joined.",
                ray_address,
            )
            target.pop("RAY_ADDRESS", None)
    auth = (target.get(AUTH_MODE_ENV) or "").strip().lower()
    if not auth:
        target[AUTH_MODE_ENV] = "token"
        auth = "token"
    if auth == "disabled":
        if mode == CLUSTER:
            raise RayExposureError(
                "RAY_AUTH_MODE=disabled with Ray reachable from other machines: anyone on the network could run "
                "code on this host. Use RAY_AUTH_MODE=token (see the README, 'Running across machines')."
            )
        logger.warning(
            "Ray token authentication is disabled: any local user can submit code to this cluster."
        )
    if (
        auth == "token"
        and not target.get(AUTH_TOKEN_ENV)
        and not target.get(AUTH_TOKEN_PATH_ENV)
    ):
        target[AUTH_TOKEN_PATH_ENV] = str(
            ensure_token_file(Path(ray_dir or ray_home(target)) / TOKEN_FILE)
        )
    elif auth == "token" and target.get(AUTH_TOKEN_PATH_ENV):
        token_path = Path(target[AUTH_TOKEN_PATH_ENV])
        if token_path.exists():
            try:
                os.chmod(token_path, 0o600)
            except OSError:
                pass
    if env is None:
        _apply_to_loaded_ray(mode, auth)
    return mode


def configure_ray_security_lenient(ray_dir: Optional[Path] = None) -> str:
    """:func:`configure_ray_security` for long-lived hosts (YWeb) that may find Ray already imported.

    When Ray was imported with another ``RAY_AUTH_MODE`` it follows that mode and logs an error, instead of
    failing: loopback is still enforced in ``local`` mode, and the processes it starts inherit the same mode.
    """
    try:
        return configure_ray_security(ray_dir=ray_dir)
    except RayExposureError:
        loaded = loaded_ray_auth_mode()
        if (
            loaded is None
            or (os.environ.get(AUTH_MODE_ENV) or "").strip().lower() == loaded
        ):
            raise
        logger.error(
            "Ray was imported before the Ray policy was applied: keeping RAY_AUTH_MODE=%s for this process.",
            loaded,
        )
        os.environ[AUTH_MODE_ENV] = loaded
        return configure_ray_security(ray_dir=ray_dir)


def loaded_ray_auth_mode() -> Optional[str]:
    """Authentication mode Ray fixed when it was imported in this process; None if Ray is not imported."""
    raylet = sys.modules.get("ray._raylet")
    if raylet is None or not hasattr(raylet, "get_authentication_mode"):
        return None
    try:
        current = raylet.get_authentication_mode()
        return "token" if current == raylet.AuthenticationMode.TOKEN else "disabled"
    except Exception:
        return None


def _apply_to_loaded_ray(mode: str, auth: str) -> None:
    constants = sys.modules.get("ray._private.ray_constants")
    if constants is not None and mode == LOCAL:
        constants.ENABLE_RAY_CLUSTER = False
    # Ray reads RAY_AUTH_MODE once, when it is imported: a later change would start a cluster whose GCS and
    # driver disagree ("Failed to start GCS ... InvalidAuthToken"). Say what went wrong instead.
    loaded = loaded_ray_auth_mode()
    if loaded is not None and loaded != auth:
        raise RayExposureError(
            f"Ray was imported with RAY_AUTH_MODE={loaded} before configure_ray_security() chose {auth}: "
            "call configure_ray_security() before the first 'import ray' of the process."
        )


# ------------------------------------------------------------------------------------------------------ checks


def _ray_processes(session_dir: Optional[str]):
    """psutil processes of this cluster: the ones naming its session, their children, and this driver."""
    import psutil

    session = os.path.basename(str(session_dir).rstrip("/\\")) if session_dir else None
    roots = {os.getpid(): psutil.Process(os.getpid())}
    if session:
        for proc in psutil.process_iter(["pid", "cmdline"]):
            try:
                if any(session in part for part in (proc.info.get("cmdline") or [])):
                    roots[proc.pid] = proc
            except (psutil.Error, OSError):
                continue
    found = dict(roots)
    for proc in list(roots.values()):
        try:
            for child in proc.children(recursive=True):
                found[child.pid] = child
        except (psutil.Error, OSError):
            continue
    return list(found.values())


def exposed_ray_sockets(
    session_dir: Optional[str] = None,
) -> Optional[List[Tuple[int, str, int]]]:
    """Listening TCP sockets of this cluster that are not on loopback; None when they cannot be inspected."""
    try:
        import psutil
    except ImportError:
        return None
    exposed: List[Tuple[int, str, int]] = []
    inspected = False
    for proc in _ray_processes(session_dir):
        try:
            getter = getattr(proc, "net_connections", None) or proc.connections
            conns = getter(kind="tcp")
        except (psutil.Error, OSError):
            continue
        inspected = True
        for conn in conns:
            if (
                conn.status == psutil.CONN_LISTEN
                and conn.laddr
                and not is_loopback_host(conn.laddr.ip)
            ):
                exposed.append((proc.pid, conn.laddr.ip, conn.laddr.port))
    return exposed if inspected else None


def assert_ray_exposure(
    context=None, mode: Optional[str] = None, address_info: Optional[dict] = None
) -> None:
    """Refuse to go on when the cluster just started or joined breaks the policy.

    ``context`` is what ``ray.init`` returned (or pass ``address_info``). Raises :class:`RayExposureError`.
    """
    mode = mode or resolve_mode()
    info = (
        address_info
        if address_info is not None
        else dict(getattr(context, "address_info", None) or {})
    )
    auth = (os.environ.get(AUTH_MODE_ENV) or "").strip().lower()
    if mode == CLUSTER:
        if auth != "token":
            raise RayExposureError("Ray in cluster mode requires RAY_AUTH_MODE=token.")
        if not token_auth_supported():
            raise RayExposureError(
                "This Ray release has no token authentication: upgrade to ray>=2.58.0."
            )
        return
    if auth == "token" and not token_auth_supported():
        logger.warning(
            "This Ray release has no token authentication: upgrade to ray>=2.58.0."
        )
    node_ip = info.get("node_ip_address")
    if node_ip and not is_loopback_host(node_ip):
        raise RayExposureError(
            f"Ray is bound to {node_ip} instead of 127.0.0.1 in local mode. Start every Ray process through "
            f"configure_ray_security(), or set {MODE_ENV}=cluster for a multi-machine run."
        )
    gcs_host = host_of(info.get("gcs_address") or info.get("address"))
    if gcs_host and not is_loopback_host(gcs_host):
        raise RayExposureError(
            f"Ray GCS at {gcs_host} is not on loopback in local mode."
        )
    exposed = exposed_ray_sockets(info.get("session_dir"))
    if exposed:
        listing = ", ".join(f"{ip}:{port} (pid {pid})" for pid, ip, port in exposed[:8])
        raise RayExposureError(
            f"Ray ports reachable from the network in local mode: {listing}"
        )


# ------------------------------------------------------------------------------------ clusters started by us


def _registry_path() -> Path:
    return ray_home() / REGISTRY_FILE


def _read_registry() -> List[dict]:
    try:
        data = json.loads(_registry_path().read_text(encoding="utf-8"))
        return [
            entry for entry in data if isinstance(entry, dict) and entry.get("address")
        ]
    except (OSError, ValueError, TypeError):
        return []


def _write_registry(entries: Iterable[dict]) -> None:
    path = _registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(list(entries), indent=1), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def _reachable(address: str, timeout: float = 0.5) -> bool:
    host = host_of(address)
    try:
        port = int(str(address).rsplit(":", 1)[1])
    except (IndexError, ValueError):
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def register_cluster(
    address: str, mode: Optional[str] = None, keeper: bool = False
) -> None:
    """Record a cluster this process started, so later experiments of this installation can share it."""
    mode = mode or resolve_mode()
    try:
        entries = [
            entry for entry in _read_registry() if entry.get("address") != address
        ]
        entries.append(
            {
                "address": address,
                "mode": mode,
                "pid": os.getpid(),
                "started": time.time(),
            }
        )
        if keeper:
            entries[-1]["keeper"] = True
        _write_registry(entries)
    except OSError as exc:
        logger.warning("Could not record the Ray cluster %s: %s", address, exc)


def find_reusable_cluster(
    mode: Optional[str] = None, keeper_only: bool = False
) -> Optional[str]:
    """Address of a live cluster started by this installation with the same mode, or None.

    Replaces ``ray.init(address="auto")``, which joins whatever cluster runs on the host, including one started
    by another user or with ``ray start`` and its own (possibly public) ports.
    """
    mode = mode or resolve_mode()
    entries = _read_registry()
    alive = [entry for entry in entries if _reachable(entry["address"])]
    if len(alive) != len(entries):
        try:
            _write_registry(alive)
        except OSError:
            pass
    for entry in reversed(alive):
        if keeper_only and not entry.get("keeper"):
            continue
        if entry.get("mode") != mode:
            continue
        if mode == LOCAL and not is_loopback_host(host_of(entry["address"])):
            continue
        return entry["address"]
    return None


# ------------------------------------------------------------------------------------------- the cluster keeper
#
# The experiments of one installation share a Ray cluster. A cluster belongs to the process whose ``ray.init()``
# started it and dies with that process, so it must not be an experiment server: stopping that one experiment
# killed the actors of all the others ("Owner's node has crashed"). A small process of its own, the keeper,
# starts the shared cluster and stays up as long as a server uses it.


def keeper_supported() -> bool:
    """POSIX installations running from source. Elsewhere the first server still owns the cluster."""
    if (os.environ.get(KEEPER_ENV) or "").strip() == "0":
        return False
    return os.name == "posix" and not getattr(sys, "frozen", False)


@contextlib.contextmanager
def _cluster_lock():
    """Serialise, across processes, joining the shared cluster and stopping it."""
    import fcntl

    path = ray_home() / LOCK_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _process_alive(pid: int) -> bool:
    try:
        import psutil

        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except ImportError:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True
    except Exception:  # no such process
        return False


def _add_member(address: str, namespace: Optional[str] = None) -> None:
    """Record that this process uses the shared cluster at ``address``, in the Ray namespace ``namespace``."""
    folder = ray_home() / MEMBERS_DIR
    folder.mkdir(parents=True, exist_ok=True)
    record = json.dumps({"address": address, "namespace": namespace})
    (folder / str(os.getpid())).write_text(record, encoding="utf-8")


def _members(address: str) -> Tuple[list, list]:
    """``(alive, dead)`` records of :func:`_add_member` for ``address``, each ``(path, namespace)``."""
    alive, dead = [], []
    for path in (ray_home() / MEMBERS_DIR).glob("*"):
        try:
            pid = int(path.name)
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get("address") == address:
                (alive if _process_alive(pid) else dead).append(
                    (path, record.get("namespace"))
                )
            elif not _process_alive(pid):
                path.unlink()
        except (OSError, ValueError, AttributeError):
            continue
    return alive, dead


def _discard_actors(ray_module, namespace: str) -> None:
    """Kill the named actors left in ``namespace`` by an experiment that stopped.

    A detached actor (an LLM service, for instance) outlives the process that created it for as long as the
    cluster runs, so a restarted experiment would find it again, with its old configuration and its memory.
    """
    try:
        for entry in ray_module.util.list_named_actors(all_namespaces=True):
            if entry.get("namespace") != namespace:
                continue
            try:
                actor = ray_module.get_actor(entry["name"], namespace=namespace)
                ray_module.kill(actor, no_restart=True)
            except ValueError:  # already gone
                pass
    except Exception as exc:  # cleaning up must not stop a server
        logger.warning(
            "Could not discard the actors left in namespace %s: %s", namespace, exc
        )


def _start_keeper(mode: str, options: dict) -> Optional[str]:
    """Start a keeper and return the address of its cluster, or None. Call with the cluster lock held."""
    # The launcher exits at once, so the keeper is nobody's child: terminating the process tree of an
    # experiment server, or of YWeb, does not reach it.
    launcher = (
        "import subprocess, sys; "
        "print(subprocess.Popen(sys.argv[1:], start_new_session=True, stdin=subprocess.DEVNULL, "
        "stdout=sys.stderr, stderr=sys.stderr).pid)"
    )
    bootstrap = "import runpy, sys; runpy.run_path(sys.argv[1], run_name='__main__')"
    payload = json.dumps({"mode": mode, "options": options})
    log_path = ray_home() / KEEPER_LOG
    log_path.parent.mkdir(parents=True, exist_ok=True)
    command = [sys.executable, "-c", bootstrap, os.path.abspath(__file__), payload]
    with open(log_path, "ab") as log:
        launched = subprocess.run(
            [sys.executable, "-c", launcher, *command],
            stdout=subprocess.PIPE,
            stderr=log,
            timeout=60,
            check=True,
        )
    pid = int(launched.stdout.split()[-1])
    deadline = time.monotonic() + KEEPER_START_SECONDS
    while time.monotonic() < deadline:
        address = find_reusable_cluster(mode, keeper_only=True)
        if address:
            return address
        if not _process_alive(pid):
            break
        time.sleep(0.5)
    logger.warning("The Ray cluster keeper did not start: see %s", log_path)
    return None


def _shared_cluster(
    mode: str, options: dict, namespace: Optional[str] = None
) -> Tuple[Optional[str], bool]:
    """``(address, started)`` of the keeper's cluster, starting the keeper when none is running."""
    try:
        with _cluster_lock():
            started = False
            address = find_reusable_cluster(mode, keeper_only=True)
            if address is None:
                address = _start_keeper(mode, options)
                started = True
            if address:
                _add_member(address, namespace)
            return address, started
    except (
        OSError,
        ValueError,
        IndexError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        logger.warning("Could not use a Ray cluster keeper: %s", exc)
        return None, False


def run_keeper(payload: str) -> None:
    """Own the shared cluster until no server has used it for a while."""
    request = json.loads(payload)
    configure_ray_security()
    import ray

    mode = request["mode"]
    # get_actor() on an actor of an experiment whose code the keeper cannot import still returns a handle to kill,
    # after logging a traceback for the class it could not load
    logging.getLogger("ray._private.function_manager").setLevel(logging.CRITICAL)
    context = ray.init(
        include_dashboard=False, namespace="ysocial-cluster", **request["options"]
    )
    _check_or_shutdown(ray, context, mode)
    address = context.address_info["address"]
    register_cluster(address, mode, keeper=True)
    print(f"Ray cluster keeper {os.getpid()}: cluster at {address}", flush=True)
    idle = float(os.environ.get(KEEPER_IDLE_ENV) or KEEPER_IDLE_SECONDS)
    used = time.monotonic()
    while True:
        time.sleep(min(5.0, max(0.2, idle / 5)))
        with (
            _cluster_lock()
        ):  # nobody can join while members are checked and their actors discarded
            alive, dead = _members(address)
            for namespace in {ns for _, ns in dead} - {ns for _, ns in alive}:
                if namespace:
                    _discard_actors(ray, namespace)
            for path, _ in dead:
                path.unlink(missing_ok=True)
            if alive:
                used = time.monotonic()
            elif time.monotonic() - used >= idle:
                _write_registry(
                    e for e in _read_registry() if e.get("address") != address
                )
                break
    print(f"Ray cluster keeper {os.getpid()}: idle, stopping", flush=True)
    ray.shutdown()


# ------------------------------------------------------------------------------------------------ entry points


def init_server_cluster(
    ray_module,
    explicit_address: Optional[str] = None,
    new_cluster_kwargs: Optional[dict] = None,
    **init_kwargs,
):
    """``ray.init`` for a server; returns ``(context, joined_existing)``.

    Joins ``explicit_address`` when given, else the cluster this installation shares. That cluster belongs to the
    keeper (see above), started here when none is running with ``new_cluster_kwargs`` (such as ``num_cpus``). Where
    no keeper is supported, a live cluster of the installation is joined or a new one started and recorded. The
    result is checked with :func:`assert_ray_exposure`; on failure Ray is shut down and :class:`RayExposureError`
    raised.
    """
    mode = resolve_mode()
    context = None
    joined = False
    keeper_joined = False
    if explicit_address:
        check_address(explicit_address, mode)
        context = ray_module.init(address=explicit_address, **init_kwargs)
        joined = True
    else:
        options = {
            key: init_kwargs.pop(key) for key in CLUSTER_OPTIONS if key in init_kwargs
        }
        options.update(new_cluster_kwargs or {})
        keeper = keeper_supported() and getattr(ray_module, "__name__", "") == "ray"
        if keeper:
            candidate, started = _shared_cluster(
                mode, options, init_kwargs.get("namespace")
            )
        else:
            candidate, started = find_reusable_cluster(mode), False
        if candidate:
            try:
                context = ray_module.init(address=candidate, **init_kwargs)
                joined = not started
                keeper_joined = keeper and joined
            except (
                Exception
            ) as exc:  # the cluster went away between the check and the join
                logger.warning(
                    "Could not join the Ray cluster at %s (%s): starting a new one.",
                    candidate,
                    exc,
                )
                try:
                    ray_module.shutdown()
                except Exception:
                    pass
                context = None
        if context is None:
            context = ray_module.init(**init_kwargs, **options)
            address = (getattr(context, "address_info", None) or {}).get("address")
            # a cluster of one server is not offered to others when a keeper should own the shared one
            if address and not keeper:
                register_cluster(address, mode)
    _check_or_shutdown(ray_module, context, mode)
    namespace = init_kwargs.get("namespace")
    if keeper_joined and namespace:
        with _cluster_lock():
            others = [
                ns
                for path, ns in _members(context.address_info["address"])[0]
                if path.name != str(os.getpid())
            ]
            if (
                namespace not in others
            ):  # restarted before the keeper noticed that it had stopped
                _discard_actors(ray_module, namespace)
    return context, joined


def join_cluster(ray_module, address: str, **init_kwargs):
    """``ray.init(address=...)`` for a client or gateway, with the same checks as the server."""
    mode = resolve_mode()
    check_address(address, mode)
    context = ray_module.init(address=address, **init_kwargs)
    _check_or_shutdown(ray_module, context, mode)
    return context


def _check_or_shutdown(ray_module, context, mode: str) -> None:
    try:
        assert_ray_exposure(context, mode)
    except RayExposureError:
        try:
            ray_module.shutdown()
        except Exception:
            pass
        raise


if __name__ == "__main__":  # the keeper
    run_keeper(sys.argv[-1])
