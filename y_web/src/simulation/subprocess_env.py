"""
Helpers for building subprocess environments for simulation runtimes.
"""

import os
from typing import Dict, Optional

from y_web.src.simulation.ray_security import (
    configure_ray_security,
    configure_ray_security_lenient,
)
from y_web.src.system.model_cache import get_model_cache_env
from y_web.src.system.path_utils import get_base_path, get_writable_path

_STRIP_ENV_KEYS = (
    "WERKZEUG_RUN_MAIN",
    "WERKZEUG_SERVER_FD",
    "WERKZEUG_DEBUG_PIN",
    "WERKZEUG_DEBUG_TRAP",
    "FLASK_RUN_FROM_CLI",
)


def ray_policy_dir():
    """Folder of the Ray token and cluster registry: ``<data folder>/ray``."""
    return os.path.join(get_writable_path(), "ray")


def apply_ray_auth_defaults(env=None):
    """Apply the Ray exposure policy to ``env`` (default: this process) and return it.

    On Linux a plain ``ray.init()`` exposes GCS, raylet and the dashboard agent's job API on the
    public interface; with authentication off, anyone reaching the host can run code on it. The
    policy (``y_web/src/simulation/ray_security.py``) keeps every Ray port on 127.0.0.1 and turns
    token authentication on, with one token (``<data folder>/ray/auth_token``, mode 0600) shared by
    the web process and every HPC server, client and gateway it starts, so they all agree and no
    ``InvalidAuthToken`` arises. ``YSOCIAL_RAY_MODE=cluster`` is the explicit multi-machine mode.
    Explicit ``RAY_AUTH_*`` values are kept.
    """
    if env is None:
        configure_ray_security_lenient(ray_dir=ray_policy_dir())
        return os.environ
    configure_ray_security(env, ray_dir=ray_policy_dir())
    return env


# the web process itself talks to Ray too (stop/interview endpoints); y_web/__init__.py already
# applied the policy before anything imported Ray, so this call only confirms it.
apply_ray_auth_defaults()


def _space_free_alias(home: str) -> Optional[str]:
    """Return a whitespace-free symlink to ``home`` (POSIX only), or None."""
    if os.name == "nt":
        return None
    import hashlib
    import tempfile

    digest = hashlib.sha1(home.encode("utf-8")).hexdigest()[:10]
    for root in ("/tmp", tempfile.gettempdir()):
        if not root or " " in root or not os.path.isdir(root):
            continue
        alias = os.path.join(root, f"ysocial-{os.getuid()}-{digest}")
        try:
            if os.path.islink(alias):
                if os.path.realpath(alias) == os.path.realpath(home):
                    return alias
                os.remove(alias)
            elif os.path.exists(alias):
                continue
            os.symlink(home, alias)
            return alias
        except OSError:
            continue
    return None


def ray_safe_cmd(cmd):
    """Rewrite paths under the data folder so they contain no whitespace.

    Ray starts its workers through ``bash -c exec <python> <default_worker.py>``
    without quoting, so an interpreter or package path with a space (the macOS
    default, ``~/Library/Application Support/YSocial``) kills every worker at
    start and simulations never progress. Running the HPC processes through a
    whitespace-free symlink to the data folder keeps ``sys.executable`` and
    ``site-packages`` free of spaces.
    """

    home = os.path.abspath(get_writable_path())
    if " " not in home and "\t" not in home:
        return list(cmd)
    alias = _space_free_alias(home)
    if not alias:
        return list(cmd)
    out = []
    for arg in cmd:
        arg = str(arg)
        if arg == home or arg.startswith(home + os.sep):
            arg = alias + arg[len(home) :]
        out.append(arg)
    return out


def agent_memory_source_dir() -> Optional[str]:
    """Return the ``src`` folder of the Agent Memory plugin when it is installed.

    The plugin lives in ``external/y_memory_subsystem``; putting its ``src`` on the
    child ``PYTHONPATH`` lets every runtime (clients, ad hoc agents, HPC) import
    ``yclient_memory`` from the plugin, with or without an editable install.
    """

    src = os.path.join(get_writable_path(), "external", "y_memory_subsystem", "src")
    if os.path.isdir(os.path.join(src, "yclient_memory")):
        return src
    return None


def federation_sdk_dir() -> Optional[str]:
    """Return the folder of the YFederation SDK (``ysocial_federation``) when it is available.

    The servers, clients and HPC processes of a World Simulation member import the SDK
    (``ysocial_federation``). It is not a pip dependency: it lives in ``external/YFederation``,
    so it must be put on the child ``PYTHONPATH`` like the coordinator does.
    """

    for root in (get_writable_path(), get_base_path()):
        candidate = os.path.join(root, "external", "YFederation")
        if os.path.isdir(os.path.join(candidate, "ysocial_federation")):
            return candidate
    return None


def build_subprocess_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """
    Return a sanitized child-process environment.

    Flask/Werkzeug dev-server state must not leak into spawned server or client
    processes. Inheriting reloader variables such as WERKZEUG_SERVER_FD can make
    a child process try to reuse the parent app's listening socket, which breaks
    unrelated subprocesses such as YServerReddit.
    """

    env = os.environ.copy()
    for key in _STRIP_ENV_KEYS:
        env.pop(key, None)

    apply_ray_auth_defaults(env)
    env.update(get_model_cache_env())
    # every child process resolves the same data folder as the parent
    env["YSOCIAL_HOME"] = get_writable_path()

    if extra:
        env.update(extra)

    for extra_src in (agent_memory_source_dir(), federation_sdk_dir()):
        if extra_src:
            parts = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
            if extra_src not in parts:
                env["PYTHONPATH"] = os.pathsep.join([*parts, extra_src])

    return env


def python_command() -> list:
    """The interpreter (as a command list) the runtimes are started and validated with."""
    import os

    from y_web.src.simulation.server import detect_env_handler

    python_cmd = detect_env_handler()
    if (
        isinstance(python_cmd, str)
        and " " in python_cmd
        and not os.path.isabs(python_cmd)
    ):
        return python_cmd.split()
    return [python_cmd]
