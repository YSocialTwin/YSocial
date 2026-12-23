"""Notifications that extensions add to the admin panel (``y_web.sdk.extensions.notifications``)."""

from datetime import datetime

import pytest
from flask import Flask
from flask_babel import Babel

from y_web import db
from y_web.sdk.extensions import notifications
from y_web.src.models import Admin_users, DownloadNotification


@pytest.fixture
def admin(tmp_path):
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{tmp_path / 'main.db'}"
    app.config["SQLALCHEMY_BINDS"] = {"db_admin": f"sqlite:///{tmp_path / 'admin.db'}"}
    db.init_app(app)
    Babel(app)
    with app.app_context():
        db.create_all(bind_key="db_admin")
        db.session.add(
            Admin_users(
                username="ada",
                email="a@t.com",
                password="x",
                role="admin",
                last_seen="2026-01-01",
            )
        )
        db.session.commit()
        yield app
        db.session.remove()


def row(identity):
    db.session.expire_all()
    return db.session.get(DownloadNotification, identity)


def test_a_work_is_followed_until_it_ends(admin):
    nid = notifications.start("ada", "Plugin: analysis", "Starting")
    assert (row(nid).status, row(nid).is_read) == ("processing", False)
    assert notifications.update(nid, "Computing", done=3, total=20)
    assert row(nid).message == "Computing [progress:3/20]"
    row(nid).is_read = True
    db.session.commit()
    assert notifications.finish(nid, "Ready", link="/admin/plugin?ids=a,b#tab")
    assert (row(nid).status, row(nid).is_read) == ("ready", False)
    assert row(nid).message == "Ready [link:/admin/plugin?ids=a,b#tab]"
    assert not notifications.update(nid, "late") and not notifications.finish(
        nid, "late"
    )


def test_cancelled_or_deleted_work_is_told_to_stop(admin):
    first = notifications.start("ada", "Plugin: one")
    row(first).status = "cancelled"
    db.session.commit()
    assert not notifications.update(first, "x") and not notifications.finish(first, "x")
    assert not notifications.update(999, "x")


def test_a_complete_notification_and_an_unknown_user(admin):
    nid = notifications.notify("ada", "Plugin: failure", "No data", status="failed")
    assert row(nid).error_message == "No data"
    assert notifications.notify("nobody", "Plugin", "x") is None
    with pytest.raises(ValueError):
        notifications.notify("ada", "Plugin", status="done")


@pytest.mark.parametrize(
    "link", ["https://x.org", "//x.org/a", "javascript:alert(1)", "/a b", "/a]", "/\\x"]
)
def test_only_paths_of_the_application_are_links(admin, link):
    with pytest.raises(ValueError):
        notifications.notify("ada", "Plugin", "x", link=link)


def test_markers_in_the_text_are_ignored_and_long_texts_keep_the_link(admin):
    nid = notifications.notify(
        "ada", "t" * 300, "a [link:/evil] b [exp_ids:1] " + "c" * 600, link="/ok"
    )
    stored = row(nid)
    assert len(stored.title) == 200 and len(stored.message) == 500
    assert (
        stored.message.endswith("… [link:/ok]")
        and "evil" not in stored.message
        and "exp_ids" not in stored.message
    )


def test_only_the_abandoned_work_of_one_plugin_is_closed(admin):
    old = notifications.start("ada", "Plugin: old")
    new = notifications.start("ada", "Plugin: new")
    other = notifications.start("ada", "Another: old")
    for identity in (old, other):
        row(identity).updated_at = datetime(2000, 1, 1)
        db.session.commit()
    assert notifications.close_abandoned("Plugin") == 1
    assert [row(i).status for i in (old, new, other)] == [
        "cancelled",
        "processing",
        "processing",
    ]
    with pytest.raises(ValueError):
        notifications.close_abandoned("")


def test_the_header_bell_receives_the_link_apart_from_the_text(admin):
    from y_web.routes.admin.sub.experiments._helpers import (
        _serialize_download_notification,
    )

    nid = notifications.start("ada", "Plugin: analysis")
    notifications.update(nid, "Computing", done=1, total=4)
    with admin.test_request_context():
        shown = _serialize_download_notification(row(nid))
        assert (shown["message"], shown["link_url"], shown["progress"]["percent"]) == (
            "Computing",
            None,
            25,
        )
        notifications.finish(nid, "Ready", link="/admin/plugin")
        shown = _serialize_download_notification(row(nid))
        assert (shown["message"], shown["link_url"], shown["action_url"]) == (
            "Ready",
            "/admin/plugin",
            None,
        )
