"""Populations and clients of an uploaded experiment are recreated from its files."""

import json
from types import SimpleNamespace

import pytest
from flask import Flask

from y_web import db
from y_web.routes.admin.sub.experiments._restore import restore_uploaded_clients
from y_web.src.models import (
    ActivityProfile,
    Agent,
    Agent_Population,
    Client,
    Client_Execution,
    Page,
    Population,
    Population_Experiment,
)

pytestmark = pytest.mark.unit


@pytest.fixture()
def admin_db(tmp_path):
    app = Flask(__name__)
    uri = f"sqlite:///{tmp_path / 'admin.db'}"
    app.config.update(SQLALCHEMY_DATABASE_URI=uri, SQLALCHEMY_BINDS={"db_admin": uri})
    db.init_app(app)
    with app.app_context():
        db.metadatas["db_admin"].create_all(db.engines["db_admin"])
        yield


def _write(folder, name, payload):
    (folder / name).write_text(json.dumps(payload), encoding="utf-8")


def _experiment(folder, agents=None, config=None):
    folder.mkdir()
    agents = agents or [
        {"username": "ada", "age": 30, "activity_profile": "Night"},
        {"username": "news", "is_page": 1, "feed_url": "https://example.org/rss"},
    ]
    _write(folder, "people.json", {"agents": agents})
    config = {
        "client_name": "c1",
        "population_file": "people.json",
        "simulation": {"num_days": 3, "activity_profiles": {"Night": "1,2"}},
        "llm": {"model": "m"},
        **(config or {}),
    }
    _write(folder, "client_c1-people.json", config)
    return str(folder)


def _exp(idexp):
    return SimpleNamespace(idexp=idexp, prompt_language="en")


def _all(model):
    return db.session.query(model).all()


def test_population_pages_and_client_are_recreated(admin_db, tmp_path):
    assert restore_uploaded_clients(_exp(1), _experiment(tmp_path / "a")) == 1

    client = _all(Client)[0]
    assert (client.name, client.days, client.llm) == ("c1", 3, "m")
    assert _all(Client_Execution)[0].expected_duration_rounds == 72
    assert [p.name for p in _all(Population)] == ["people"]
    assert [a.name for a in _all(Agent)] == ["ada"]
    assert [p.name for p in _all(Page)] == ["news"]
    assert _all(ActivityProfile)[0].hours == "1,2"


def test_the_same_population_is_reused(admin_db, tmp_path):
    restore_uploaded_clients(_exp(1), _experiment(tmp_path / "a"))
    restore_uploaded_clients(_exp(2), _experiment(tmp_path / "b"))

    assert len(_all(Population)) == 1
    assert len(_all(Population_Experiment)) == 2


def test_files_follow_a_population_that_needs_another_name(admin_db, tmp_path):
    restore_uploaded_clients(_exp(1), _experiment(tmp_path / "a"))
    folder = tmp_path / "b"
    restore_uploaded_clients(_exp(2), _experiment(folder, agents=[{"username": "bob"}]))

    name = _all(Population)[-1].name
    assert name != "people"
    config = json.loads((folder / f"client_c1-{name}.json").read_text("utf-8"))
    assert config["population_file"] == f"{name}.json"
    assert (folder / f"{name}.json").is_file()


def test_a_failure_leaves_neither_rows_nor_renamed_files(admin_db, tmp_path):
    restore_uploaded_clients(_exp(1), _experiment(tmp_path / "a"))
    folder = tmp_path / "b"
    broken = _experiment(folder, agents=[{"username": "bob"}], config={"num_days": "x"})

    with pytest.raises(ValueError):
        restore_uploaded_clients(_exp(2), broken)

    assert [p.name for p in _all(Population)] == ["people"]
    assert [a.name for a in _all(Agent)] == ["ada"]
    assert len(_all(Agent_Population)) == 1
    assert len(_all(Client)) == 1
    assert sorted(p.name for p in folder.iterdir()) == [
        "client_c1-people.json",
        "people.json",
    ]
