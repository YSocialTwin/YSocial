"""Regression tests of the Ray network-exposure policy (ray_security.py, identical in every YSocial runtime).

The unit tests need nothing; the integration test starts a real local Ray cluster in a subprocess (skipped without
Ray) and checks what an attacker on the network would see: no Ray port outside loopback, the dashboard agent's job
API refusing requests without the token, and a token file readable by its owner only.
"""

import json
import os
import socket
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

from y_web.src.simulation import ray_security as rs

INTEGRATION_MARKS = [pytest.mark.integration]

POLICY_VARS = (
    rs.MODE_ENV,
    rs.LOOPBACK_ENV,
    rs.AUTH_MODE_ENV,
    rs.AUTH_TOKEN_ENV,
    rs.AUTH_TOKEN_PATH_ENV,
    "RAY_ADDRESS",
    "YSOCIAL_HOME",
)


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    for key in POLICY_VARS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("YSOCIAL_HOME", str(tmp_path / "home"))
    return tmp_path


# ------------------------------------------------------------------------------------------------- addresses


@pytest.mark.parametrize(
    "address, host",
    [
        ("ray://10.0.0.5:10001", "10.0.0.5"),
        ("127.0.0.1:6379", "127.0.0.1"),
        ("[::1]:6379", "::1"),
        ("localhost", "localhost"),
        ("auto", None),
        ("", None),
        (None, None),
    ],
)
def test_host_of(address, host):
    assert rs.host_of(address) == host


def test_loopback_detection():
    assert (
        rs.is_loopback_host("127.0.0.1")
        and rs.is_loopback_host("::1")
        and rs.is_loopback_host("localhost")
    )
    assert not rs.is_loopback_host("0.0.0.0")
    assert not rs.is_loopback_host("192.0.2.10")
    assert not rs.is_loopback_host("example.org")


def test_mode_defaults_to_local_and_rejects_unknown_values(clean_env, monkeypatch):
    assert rs.resolve_mode() == rs.LOCAL
    monkeypatch.setenv(rs.MODE_ENV, "cluster")
    assert rs.resolve_mode() == rs.CLUSTER
    monkeypatch.setenv(rs.MODE_ENV, "public")
    with pytest.raises(rs.RayExposureError):
        rs.resolve_mode()


def test_remote_address_needs_cluster_mode():
    rs.check_address("auto", rs.LOCAL)
    rs.check_address("127.0.0.1:6379", rs.LOCAL)
    rs.check_address("ray://localhost:10001", rs.LOCAL)
    with pytest.raises(rs.RayExposureError):
        rs.check_address("ray://192.0.2.10:10001", rs.LOCAL)
    rs.check_address("ray://192.0.2.10:10001", rs.CLUSTER)


# ---------------------------------------------------------------------------------------------- configuration


def test_local_defaults_loopback_and_token(clean_env):
    env = {"YSOCIAL_HOME": str(clean_env / "home")}
    assert rs.configure_ray_security(env) == rs.LOCAL
    assert env[rs.LOOPBACK_ENV] == "0"
    assert env[rs.AUTH_MODE_ENV] == "token"
    token = Path(env[rs.AUTH_TOKEN_PATH_ENV])
    assert token == clean_env / "home" / "ray" / "auth_token"
    assert len(token.read_text()) == 64
    if os.name == "posix":
        assert stat.S_IMODE(token.stat().st_mode) == 0o600


def test_ray_dir_overrides_token_folder(clean_env):
    env = {}
    rs.configure_ray_security(env, ray_dir=clean_env / "data" / "ray")
    assert Path(env[rs.AUTH_TOKEN_PATH_ENV]).parent == clean_env / "data" / "ray"


def test_token_is_stable_and_permissions_are_repaired(clean_env):
    path = clean_env / "t" / "auth_token"
    rs.ensure_token_file(path)
    first = path.read_text()
    if os.name == "posix":
        os.chmod(path, 0o644)
    rs.ensure_token_file(path)
    assert path.read_text() == first
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_explicit_values_are_kept(clean_env):
    env = {rs.AUTH_MODE_ENV: "token", rs.AUTH_TOKEN_ENV: "x" * 64}
    rs.configure_ray_security(env)
    assert env[rs.AUTH_TOKEN_ENV] == "x" * 64
    assert rs.AUTH_TOKEN_PATH_ENV not in env


def test_disabled_auth_only_on_loopback(clean_env):
    env = {rs.AUTH_MODE_ENV: "disabled"}
    assert rs.configure_ray_security(env) == rs.LOCAL
    assert env[rs.AUTH_MODE_ENV] == "disabled" and env[rs.LOOPBACK_ENV] == "0"
    with pytest.raises(rs.RayExposureError):
        rs.configure_ray_security(
            {rs.AUTH_MODE_ENV: "disabled", rs.MODE_ENV: "cluster"}
        )


def test_cluster_mode_does_not_force_loopback(clean_env):
    env = {rs.MODE_ENV: "cluster"}
    assert rs.configure_ray_security(env) == rs.CLUSTER
    assert rs.LOOPBACK_ENV not in env
    assert env[rs.AUTH_MODE_ENV] == "token"


def test_ray_address_auto_is_dropped_in_local_mode(clean_env):
    env = {"RAY_ADDRESS": "auto"}
    rs.configure_ray_security(env)
    assert "RAY_ADDRESS" not in env
    env = {"RAY_ADDRESS": "192.0.2.10:6379"}
    rs.configure_ray_security(env)
    assert "RAY_ADDRESS" not in env
    env = {"RAY_ADDRESS": "127.0.0.1:6379"}
    rs.configure_ray_security(env)
    assert env["RAY_ADDRESS"] == "127.0.0.1:6379"


# ------------------------------------------------------------------------------------------------------- checks


def test_assert_refuses_public_node_in_local_mode(clean_env, monkeypatch):
    monkeypatch.setenv(rs.AUTH_MODE_ENV, "token")
    with pytest.raises(rs.RayExposureError):
        rs.assert_ray_exposure(
            mode=rs.LOCAL, address_info={"node_ip_address": "192.0.2.10"}
        )
    with pytest.raises(rs.RayExposureError):
        rs.assert_ray_exposure(
            mode=rs.LOCAL,
            address_info={
                "node_ip_address": "127.0.0.1",
                "gcs_address": "192.0.2.10:6379",
            },
        )


def test_assert_cluster_mode_needs_token(clean_env, monkeypatch):
    monkeypatch.setenv(rs.AUTH_MODE_ENV, "disabled")
    with pytest.raises(rs.RayExposureError):
        rs.assert_ray_exposure(mode=rs.CLUSTER, address_info={})


def test_exposed_socket_of_this_process_is_found():
    pytest.importorskip("psutil")
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("0.0.0.0", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        found = rs.exposed_ray_sockets(None)
        if found is None:
            pytest.skip(
                "this platform does not let psutil list the sockets of the process"
            )
        assert any(p == port for _, _, p in found)
        with pytest.raises(rs.RayExposureError):
            rs.assert_ray_exposure(
                mode=rs.LOCAL, address_info={"node_ip_address": "127.0.0.1"}
            )
    finally:
        listener.close()


# ----------------------------------------------------------------------------------------------- the registry


def test_registry_reuses_only_live_clusters_of_the_same_mode(clean_env):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    live = f"127.0.0.1:{listener.getsockname()[1]}"
    dead_sock = socket.socket()
    dead_sock.bind(("127.0.0.1", 0))
    dead = f"127.0.0.1:{dead_sock.getsockname()[1]}"
    dead_sock.close()
    try:
        assert rs.find_reusable_cluster(rs.LOCAL) is None
        rs.register_cluster(dead, rs.LOCAL)
        assert rs.find_reusable_cluster(rs.LOCAL) is None
        rs.register_cluster(live, rs.LOCAL)
        assert rs.find_reusable_cluster(rs.LOCAL) == live
        assert rs.find_reusable_cluster(rs.CLUSTER) is None
        entries = json.loads((clean_env / "home" / "ray" / "clusters.json").read_text())
        assert [e["address"] for e in entries] == [live]  # the dead one was pruned
    finally:
        listener.close()


# --------------------------------------------------------------------------------------- ordering with Ray


def _run(code, env, timeout=60):
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _child_env(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in POLICY_VARS}
    env["YSOCIAL_HOME"] = str(tmp_path / "home")
    env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
    return env


def test_web_process_follows_a_ray_imported_too_early(tmp_path):
    """YWeb never fails at import: if Ray came first it keeps Ray's mode, logs it, and still forces loopback."""
    pytest.importorskip("ray")
    out = _run(
        """
        import os
        import ray
        import y_web.src.simulation.subprocess_env  # applies the policy leniently
        from y_web.src.simulation import ray_security as rs
        print("MODE", os.environ["RAY_AUTH_MODE"], rs.loaded_ray_auth_mode(), os.environ["RAY_ENABLE_WINDOWS_OR_OSX_CLUSTER"])
        """,
        _child_env(tmp_path),
    )
    line = [l for l in out.stdout.splitlines() if l.startswith("MODE")]
    assert line, out.stdout + out.stderr
    _, env_mode, loaded, loopback = line[0].split()
    assert env_mode == loaded and loopback == "0"
    if loaded != "token":
        # Ray fixed its mode at import: the web process follows it and says so.
        # Newer Ray releases read the mode lazily and simply pick up the policy: nothing to report then.
        assert "imported before the Ray policy" in out.stderr


def test_web_process_applies_token_before_ray(tmp_path):
    out = _run(
        """
        import os
        import y_web  # the policy is applied before anything imports Ray
        import ray
        from y_web.src.simulation import ray_security as rs
        print("MODE", os.environ["RAY_AUTH_MODE"], rs.loaded_ray_auth_mode())
        """,
        _child_env(tmp_path),
        timeout=120,
    )
    line = [l for l in out.stdout.splitlines() if l.startswith("MODE")]
    assert line, out.stdout + out.stderr
    assert line[0].split()[1:] == ["token", "token"]


@pytest.mark.skipif(
    not sys.platform.startswith(("linux", "darwin")), reason="Linux and macOS only"
)
def test_local_cluster_is_not_reachable_from_the_network(tmp_path):
    pytest.importorskip("ray")
    out = _run(
        """
        import json, urllib.request, urllib.error
        from y_web.src.simulation import ray_security as rs
        mode = rs.configure_ray_security()
        import ray
        context, joined = rs.init_server_cluster(ray, None, include_dashboard=False, num_cpus=1)
        info = context.address_info
        result = {"node": info["node_ip_address"], "gcs": info["address"], "joined": joined,
                  "exposed": rs.exposed_ray_sockets(info["session_dir"]), "job_api": None}
        port = info.get("dashboard_agent_listen_port")
        if port and port > 0:
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/job_agent/jobs/",
                data=json.dumps({"entrypoint": "true"}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            try:
                urllib.request.urlopen(request, timeout=10)
                result["job_api"] = 200
            except urllib.error.HTTPError as exc:
                result["job_api"] = exc.code
            except OSError:
                result["job_api"] = "closed"
        ray.shutdown()
        print("RESULT" + json.dumps(result))
        """,
        _child_env(tmp_path),
        timeout=240,
    )
    lines = [line for line in out.stdout.splitlines() if line.startswith("RESULT")]
    assert lines, out.stdout + out.stderr
    result = json.loads(lines[-1][len("RESULT") :])
    assert rs.is_loopback_host(result["node"])
    assert rs.is_loopback_host(rs.host_of(result["gcs"]))
    assert not result["exposed"], result["exposed"]
    assert result["job_api"] in (None, 401, "closed"), result
    token = tmp_path / "home" / "ray" / "auth_token"
    assert token.exists()
    if os.name == "posix":
        assert stat.S_IMODE(token.stat().st_mode) == 0o600


for _mark in INTEGRATION_MARKS:
    test_local_cluster_is_not_reachable_from_the_network = _mark(
        test_local_cluster_is_not_reachable_from_the_network
    )
