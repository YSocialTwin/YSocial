"""Notifications in the admin panel: the header bell and ``/admin/notifications`` (``EXTENSION_API`` 1.1).

All of them need an application context; from a background thread, open one with ``app.app_context()``.
"""

from y_web.sdk.extensions._forward import forward

_CORE = "y_web.src.system.plugin_notifications"

notify = forward(
    _CORE,
    "create",
    name="notify",
    doc="notify(username, title, message='', status='ready', link='') -> id, or None for an unknown user.",
)
start = forward(
    _CORE,
    "start",
    name="start",
    doc="start(username, title, message='') -> id of a notification of work in progress.",
)
update = forward(
    _CORE,
    "update",
    name="update",
    doc="update(id, message, done=None, total=None) -> False when the work can stop (cancelled or deleted).",
)
finish = forward(
    _CORE,
    "finish",
    name="finish",
    doc="finish(id, message, ok=True, link='') -> False when the notification was cancelled or deleted.",
)
close_abandoned = forward(
    _CORE,
    "close_abandoned",
    name="close_abandoned",
    doc="close_abandoned(title_prefix, older_than_seconds=300) -> how many left running by a restart were closed.",
)

__all__ = ["close_abandoned", "finish", "notify", "start", "update"]
