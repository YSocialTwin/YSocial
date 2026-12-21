"""A platform can keep its recommenders to its own experiments: they carry a tag of its own, not the runtime's."""

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from y_web.platforms import recsys_catalog as rc
from y_web.platforms import registry
from y_web.src.models import Content_Recsys, Follow_Recsys

ROWS = (
    {
        "kind": "content",
        "name": "own_feed",
        "label": "(Own) feed",
        "category": "Own",
        "enabled": "Own",
        "previous_enabled": "HPC",
    },
    {
        "kind": "content",
        "name": "own_edited",
        "label": "(Own) edited",
        "category": "Own",
        "enabled": "Own",
        "previous_enabled": "HPC",
    },
    {
        "kind": "follow",
        "name": "own_follow",
        "label": "(Own) follow",
        "category": "Own",
        "enabled": "Own",
        "previous_enabled": "HPC",
    },
)


class OwnProvider:
    recsys_catalog = ROWS
    recsys_extra_modes = ("Own",)


@pytest.fixture
def session(monkeypatch):
    engine = create_engine("sqlite://")
    Content_Recsys.__table__.create(engine)
    Follow_Recsys.__table__.create(engine)
    monkeypatch.setattr(registry, "all_providers", lambda: [OwnProvider()])
    with Session(engine) as s:
        yield s


def _enabled(session, model):
    return {r.name: r.enabled for r in session.query(model).all()}


def test_a_new_database_gets_the_tag_of_the_platform(session):
    assert rc.ensure_catalog(session) == 3
    assert set(_enabled(session, Content_Recsys).values()) == {"Own"}
    assert set(_enabled(session, Follow_Recsys).values()) == {"Own"}


def test_a_database_of_an_older_release_moves_its_rows_to_the_tag_and_keeps_the_edited_ones(
    session,
):
    session.add_all(
        [
            Content_Recsys(name="own_feed", value="x", category="Own", enabled="HPC"),
            Content_Recsys(
                name="own_edited", value="x", category="Own", enabled="Standard"
            ),
            Follow_Recsys(name="own_follow", value="x", category="Own", enabled="HPC"),
        ]
    )
    session.commit()
    assert rc.ensure_catalog(session) == 2
    assert _enabled(session, Content_Recsys) == {
        "own_feed": "Own",
        "own_edited": "Standard",  # what an administrator set stays
    }
    assert _enabled(session, Follow_Recsys) == {"own_follow": "Own"}
    assert rc.ensure_catalog(session) == 0  # nothing left to move


def test_the_tags_of_the_platform_of_an_experiment(monkeypatch):
    monkeypatch.setattr(registry, "resolve", lambda *a, **k: OwnProvider())
    assert rc.extra_modes(SimpleNamespace(platform_type="own")) == ("own",)
    assert rc.extra_modes(None) == ()

    def missing(*a, **k):
        raise KeyError("not installed")

    monkeypatch.setattr(registry, "resolve", missing)
    assert rc.extra_modes(SimpleNamespace(platform_type="gone")) == ()
    monkeypatch.setattr(
        registry, "resolve", lambda *a, **k: SimpleNamespace()
    )  # a provider without the hook
    assert rc.extra_modes(SimpleNamespace(platform_type="old")) == ()


def test_the_options_of_an_hpc_page_list_the_tag_only_for_its_platform(
    session, monkeypatch
):
    from y_web.routes.admin.sub.experiments import _frontend_settings as fs

    session.add_all(
        [
            Content_Recsys(name="own_feed", value="own", category="Own", enabled="Own"),
            Content_Recsys(name="shared", value="s", category="S", enabled="HPC"),
            Content_Recsys(name="std", value="t", category="S", enabled="Standard"),
        ]
    )
    session.commit()
    monkeypatch.setattr(fs, "db", SimpleNamespace(session=session))
    names = lambda opts: {o["name"] for o in opts["content"]}
    assert names(fs._load_recsys_options("HPC")) == {"shared"}
    assert names(fs._load_recsys_options_of("HPC", extra_modes=("own",))) == {
        "shared",
        "own_feed",
    }
    assert names(fs._load_recsys_options("Standard")) == {"std"}


def test_the_creator_platform_keeps_its_recommenders_to_its_experiments():
    creator = registry.get("creator")
    if creator is None:
        pytest.skip("needs the creator repository")
    rows = creator.recsys_catalog
    assert rows and {r["enabled"] for r in rows} == {"Creator"}
    assert {r["previous_enabled"] for r in rows} == {"HPC"}
    assert creator.recsys_extra_modes == ("Creator",)
    # an HPC experiment of another platform filters by "hpc": none of these rows matches it
    assert not any("hpc" in r["enabled"].lower() for r in rows)
