"""Reading a downloaded experiment folder back (upload/restore)."""

import inspect
import io
import json
import zipfile
from types import SimpleNamespace

import pytest
from flask import Flask, get_flashed_messages

from y_web.platforms import registry
from y_web.routes.admin.sub.experiments import _crud, _upload
from y_web.src.system import path_utils

pytestmark = pytest.mark.unit


def _write(folder, name, payload):
    (folder / name).write_text(json.dumps(payload), encoding="utf-8")


def test_only_populations_are_read_as_populations(tmp_path):
    _write(tmp_path, "standard.json", {"agents": [{"name": "ada", "is_page": 0}]})
    _write(tmp_path, "hpc.v2.json", {"agents": [{"username": "bob", "is_page": 0}]})
    _write(tmp_path, "empty.json", {"agents": []})
    _write(tmp_path, "prompt_language.json", {"experiment": "en", "clients": {}})
    _write(tmp_path, "rss_feeds.json", [{"url": "https://example.org/rss"}])
    _write(tmp_path, "image_feeds.json", [])
    _write(tmp_path, "prompts_forum.json", {"agent_roleplay": "..."})
    _write(tmp_path, "server_config.json", {"server_name": "x"})
    _write(tmp_path, "client_c-standard.json", {"agents": {"llm_agents": [None]}})
    _write(tmp_path, "adhoc_agents_mod.json", {"agents": [{"username": "mod"}]})
    (tmp_path / "broken.json").write_text("{", encoding="utf-8")

    assert _upload.population_files(str(tmp_path)) == [
        "empty.json",
        "hpc.v2.json",
        "standard.json",
    ]


def test_agent_name_of_both_runtimes():
    assert _upload.agent_name({"name": "ada", "username": "ada"}) == "ada"
    assert _upload.agent_name({"username": "bob"}) == "bob"


@pytest.mark.parametrize("key", ["name", "experiment_name", "server_name", "namespace"])
def test_experiment_name_of_both_runtimes(key):
    assert _upload.experiment_name({key: "study"}) == "study"


def test_experiment_without_a_name():
    assert _upload.experiment_name({"port": 5000}) is None


def test_client_files_of_a_population_are_matched_by_suffix(tmp_path):
    _write(tmp_path, "client_one-pop.json", {})
    _write(tmp_path, "client_two-pop_1.json", {})

    assert _upload.client_files(str(tmp_path), "pop") == ["client_one-pop.json"]
    assert _upload.client_files(str(tmp_path), "pop_1") == ["client_two-pop_1.json"]


def test_hpc_client_keeps_its_name():
    assert _upload.hpc_client_name({"client_name": "c1"}, "x.json", "p") == "c1"
    assert _upload.hpc_client_name({}, "client_c2-p.json", "p") == "c2"


class _Provider:
    def __init__(self, simulator_types=None):
        self.simulator_types = simulator_types

    def serves(self, simulator_type):
        return self.simulator_types is None or simulator_type in self.simulator_types

    def owns_uploaded_folder(self, exp_dir):
        return False


@pytest.fixture()
def only_hpc_forum(monkeypatch):
    """An installation whose only platform plugin runs HPC forums."""
    provider = _Provider(("HPC",))
    found = lambda key, *_: provider if key == "forum" else None
    monkeypatch.setattr(registry, "get", found)
    monkeypatch.setattr(registry, "for_simulator", found)
    monkeypatch.setattr(registry, "providers", lambda: [provider])


@pytest.mark.parametrize(
    "file_name,config,expected",
    [
        ("server_config.json", {"platform_type": "forum"}, None),
        ("server_config.json", {"platform_type": "dating"}, "Unknown platform"),
        ("config_server.json", {"platform_type": "forum"}, "Standard"),
        ("server_config.json", {}, "which platform"),
    ],
)
def test_only_installed_platforms_are_imported(
    only_hpc_forum, tmp_path, file_name, config, expected
):
    _write(tmp_path, file_name, config)

    problem = _upload.platform_problem(str(tmp_path))

    assert problem is None if expected is None else expected in problem


@pytest.mark.parametrize("file_name", ["server_config.json", "config_server.json"])
def test_an_archive_of_the_folder_itself_is_lifted(tmp_path, file_name):
    folder = tmp_path / "study"
    folder.mkdir()
    _write(folder, file_name, {})
    _write(folder, "population.json", {})

    _upload.lift_nested_folder(str(tmp_path))

    assert {p.name for p in tmp_path.iterdir()} == {file_name, "population.json"}


def _zipped(config):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("server_config.json", json.dumps(config))
    return stream.getvalue()


@pytest.mark.parametrize(
    "payload,expected",
    [
        (_zipped({"platform_type": "dating"}), "Unknown platform 'dating'"),
        (b"not a zip", "not a readable zip"),
    ],
)
def test_the_upload_is_refused_and_nothing_is_kept(
    only_hpc_forum, monkeypatch, tmp_path, payload, expected
):
    app = Flask(__name__)
    app.secret_key = "test"
    monkeypatch.setattr(_crud, "check_privileges", lambda *_: None)
    monkeypatch.setattr(_crud, "current_user", SimpleNamespace(username="admin"))
    monkeypatch.setattr(path_utils, "get_writable_path", lambda: str(tmp_path))

    with app.test_request_context(
        "/admin/upload_experiment",
        method="POST",
        data={"experiment": (io.BytesIO(payload), "exp.zip")},
        headers={"Referer": "/admin/experiments"},
    ):
        response = inspect.unwrap(_crud.upload_experiment)()
        messages = get_flashed_messages()

    assert response.location == "/admin/experiments"
    assert len(messages) == 1 and expected in messages[0]
    assert list((tmp_path / "y_web" / "experiments").iterdir()) == []
