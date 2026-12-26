"""Keep idle connections from stalling the single-threaded web server."""

import select

from werkzeug.serving import WSGIRequestHandler

# A browser or a dropped VPN link can leave a connection open without ever sending
# a request. With one request at a time, waiting on it blocks everybody else.
FIRST_BYTE_TIMEOUT = 5.0


class IdleConnectionRequestHandler(WSGIRequestHandler):
    """Drop a connection that sends nothing within ``FIRST_BYTE_TIMEOUT`` seconds.

    Only the wait for the request to start is limited: once it arrives, uploads,
    downloads and slow pages run exactly as before. Use it on a single-threaded
    server only (no keep-alive, so nothing can be waiting in the read buffer).
    """

    def handle(self):
        ready, _, _ = select.select([self.connection], [], [], FIRST_BYTE_TIMEOUT)
        if ready:
            super().handle()
