"""Notifications that extensions add to the admin panel (the header bell and ``/admin/notifications``).

They are ordinary ``DownloadNotification`` records without a file. An extension reaches these functions through
``y_web.sdk.extensions.notifications``. Every function needs an application context, and writes in a session of
its own on the admin database, so that whatever the caller has not committed is left alone.

The table has no column for progress or for a link, so both travel inside the message as markers, which are taken
out before the text is shown: ``[progress:done/total]`` and ``[link:/path]``.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from y_web import db

LINK_MARKER_RE = re.compile(r"\s*\[link:([^\]\s]*)\]")
_ANY_MARKER_RE = re.compile(r"\s*\[(?:link|progress|exp_ids):[^\]]*\]")
STATUSES = ("ready", "failed", "processing")
MESSAGE_LENGTH = 500
TITLE_LENGTH = 200


@contextmanager
def _session():
    with Session(db.engines["db_admin"]) as session, session.begin():
        yield session


def local_link(link: str) -> str:
    """``link`` when it is a path inside this application; anything else is refused."""
    if not link:
        return ""
    if (
        not link.startswith("/")
        or link.startswith("//")
        or "\\" in link
        or "]" in link
        or any(c.isspace() or not c.isprintable() for c in link)
    ):
        raise ValueError(
            f"a notification links to a path of this application: {link!r}"
        )
    return link


def _compose(message: str, link: str = "", done=None, total=None) -> str:
    """The stored message: the text, cut to what fits, followed by the markers."""
    markers = ""
    if total:
        markers += f" [progress:{max(0, int(done or 0))}/{int(total)}]"
    if local_link(link):
        markers += f" [link:{link}]"
    room = MESSAGE_LENGTH - len(markers)
    if room < 0:
        raise ValueError("the link of a notification is too long")
    text = _ANY_MARKER_RE.sub("", str(message or "")).strip()
    if len(text) > room:
        text = text[: max(0, room - 1)] + "…"
    return (text + markers).strip()


def create(
    username: str, title: str, message: str = "", status: str = "ready", link: str = ""
):
    """Add a notification for an admin user; returns its id, or ``None`` when there is no such user."""
    from y_web.src.models import Admin_users, DownloadNotification

    if status not in STATUSES:
        raise ValueError(f"unknown notification status: {status!r}")
    stored = _compose(message, link)
    with _session() as session:
        user_id = session.scalar(select(Admin_users.id).filter_by(username=username))
        if user_id is None:
            return None
        row = DownloadNotification(
            user_id=user_id,
            title=str(title)[:TITLE_LENGTH],
            message=stored,
            status=status,
            is_read=False,
            error_message=stored if status == "failed" else None,
        )
        session.add(row)
        session.flush()
        return row.id


def start(username: str, title: str, message: str = ""):
    """A notification of work in progress, to be followed with :func:`update` and :func:`finish`."""
    return create(username, title, message, status="processing")


def _running(session, notification_id):
    from y_web.src.models import DownloadNotification

    row = session.get(DownloadNotification, notification_id)
    return row if row is not None and row.status == "processing" else None


def update(
    notification_id: int, message: str, done: int = None, total: int = None
) -> bool:
    """New text and progress of work in progress.

    ``False`` when the notification is not running any more (cancelled or deleted by the user, or closed): the
    work it announces can stop. Calling it with an unchanged text tells that the work is still alive.
    """
    stored = _compose(message, done=done, total=total)
    with _session() as session:
        row = _running(session, notification_id)
        if row is None:
            return False
        row.message = stored
        row.updated_at = func.now()
    return True


def finish(notification_id: int, message: str, ok: bool = True, link: str = "") -> bool:
    """Close work in progress as ready or failed; it shows again as unread. ``False`` as for :func:`update`."""
    stored = _compose(message, link)
    with _session() as session:
        row = _running(session, notification_id)
        if row is None:
            return False
        row.status = "ready" if ok else "failed"
        row.message = stored
        row.error_message = None if ok else stored
        row.is_read = False
        row.updated_at = func.now()
    return True


def _moment(value) -> datetime:
    return datetime.fromisoformat(str(value)[:19])


def close_abandoned(title_prefix: str, older_than_seconds: int = 300) -> int:
    """Cancel the notifications, among those whose title starts with ``title_prefix``, that are still "processing"
    but were not updated for ``older_than_seconds``: a restart interrupted their work. Returns how many.
    """
    from y_web.src.models import DownloadNotification

    if not title_prefix:
        raise ValueError(
            "a title prefix is needed: the notifications of others are not to be closed"
        )
    closed = 0
    with _session() as session:
        limit = _moment(session.scalar(select(func.now()))) - timedelta(
            seconds=older_than_seconds
        )
        rows = session.scalars(
            select(DownloadNotification).where(
                DownloadNotification.status == "processing",
                DownloadNotification.title.startswith(title_prefix, autoescape=True),
            )
        )
        for row in rows:
            if row.updated_at is None or _moment(row.updated_at) < limit:
                row.status = "cancelled"
                closed += 1
    return closed
