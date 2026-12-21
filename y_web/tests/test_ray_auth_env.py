import os

import pytest

pytestmark = pytest.mark.unit

# local-only checks (Ray env / symlink alias): not run on GitHub Actions
if os.environ.get("GITHUB_ACTIONS") == "true":
    pytest.skip("local-only test, excluded from GitHub CI", allow_module_level=True)

from y_web.src.simulation.subprocess_env import (
    apply_ray_auth_defaults,
    build_subprocess_env,
)


def test_ray_children_get_loopback_and_token(monkeypatch):
    """Every HPC process YWeb starts keeps Ray on 127.0.0.1 with the shared token."""
    env = build_subprocess_env()
    assert env["RAY_AUTH_MODE"] == os.environ["RAY_AUTH_MODE"]
    assert env["RAY_ENABLE_WINDOWS_OR_OSX_CLUSTER"] == "0"
    assert env.get("RAY_AUTH_TOKEN_PATH") == os.environ.get("RAY_AUTH_TOKEN_PATH")


def test_ray_auth_token_by_default_for_a_fresh_environment(tmp_path, monkeypatch):
    import y_web.src.simulation.subprocess_env as se

    monkeypatch.setattr(se, "get_writable_path", lambda *a: str(tmp_path))
    env = apply_ray_auth_defaults({})
    assert env["RAY_AUTH_MODE"] == "token"
    assert env["RAY_AUTH_TOKEN_PATH"] == os.path.join(
        str(tmp_path), "ray", "auth_token"
    )
    assert env["RAY_ENABLE_WINDOWS_OR_OSX_CLUSTER"] == "0"


def test_ray_auth_respects_user_choice(monkeypatch):
    env = apply_ray_auth_defaults(
        {"RAY_AUTH_MODE": "token", "RAY_AUTH_TOKEN": "x" * 64}
    )
    assert env["RAY_AUTH_MODE"] == "token"
    assert env["RAY_AUTH_TOKEN"] == "x" * 64
    assert "RAY_AUTH_TOKEN_PATH" not in env
    env = apply_ray_auth_defaults({"RAY_AUTH_MODE": "disabled"})
    assert env["RAY_AUTH_MODE"] == "disabled"  # accepted, but only on loopback
    assert env["RAY_ENABLE_WINDOWS_OR_OSX_CLUSTER"] == "0"


def test_ray_safe_cmd_removes_spaces(tmp_path, monkeypatch):
    import os

    import y_web.src.simulation.subprocess_env as se

    home = tmp_path / "Application Support" / "YSocial"
    (home / "runtime" / "venv" / "bin").mkdir(parents=True)
    monkeypatch.setattr(se, "get_writable_path", lambda: str(home))
    py = str(home / "runtime" / "venv" / "bin" / "python")
    cmd = se.ray_safe_cmd([py, str(home / "external/x.py"), "--n", "3"])
    assert all(" " not in a for a in cmd)
    assert cmd[2:] == ["--n", "3"]
    assert os.path.realpath(cmd[0]) == os.path.realpath(py)


def test_ray_safe_cmd_noop_without_spaces(tmp_path, monkeypatch):
    import y_web.src.simulation.subprocess_env as se

    monkeypatch.setattr(se, "get_writable_path", lambda: str(tmp_path))
    assert se.ray_safe_cmd(["a", str(tmp_path / "b")]) == ["a", str(tmp_path / "b")]


def test_photo_sharing_commands_go_through_ray_safe_cmd():
    import inspect

    import y_web.src.hpc.client as hc
    import y_web.src.hpc.server as hs

    assert "ray_safe_cmd(cmd)" in inspect.getsource(hs.start_hpc_server)
    assert "ray_safe_cmd(cmd)" in inspect.getsource(hc.start_hpc_client)


def test_ray_safe_cmd_photo_paths(tmp_path, monkeypatch):
    import y_web.src.simulation.subprocess_env as se

    home = tmp_path / "Application Support" / "YSocial"
    (home / "external" / "YPhotoSharing").mkdir(parents=True)
    monkeypatch.setattr(se, "get_writable_path", lambda: str(home))
    cmd = se.ray_safe_cmd(
        [
            str(home / "runtime/venv/bin/python"),
            str(home / "external/YPhotoSharing/run_client.py"),
            "--config",
            str(home / "y_web/experiments/u"),
        ]
    )
    assert all(" " not in a for a in cmd)
