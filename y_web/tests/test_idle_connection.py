"""An idle connection must not stall the single-threaded server."""

import socket
import threading
import urllib.request

import pytest
from flask import Flask, request
from werkzeug.serving import make_server

from y_web.src.system import request_handler


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setattr(request_handler, "FIRST_BYTE_TIMEOUT", 0.5)
    app = Flask(__name__)
    app.add_url_rule(
        "/", "index", lambda: str(len(request.get_data())), methods=["GET", "POST"]
    )
    srv = make_server(
        "127.0.0.1",
        0,
        app,
        threaded=False,
        request_handler=request_handler.IdleConnectionRequestHandler,
    )
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv.server_port
    srv.shutdown()
    srv.server_close()


def test_idle_connection_is_dropped_and_others_are_served(server):
    with socket.create_connection(("127.0.0.1", server)) as idle:
        url = f"http://127.0.0.1:{server}/"
        assert urllib.request.urlopen(url, timeout=5).read() == b"0"
        idle.settimeout(5)
        assert idle.recv(1) == b""


def test_slow_request_body_is_not_cut(server):
    with socket.create_connection(("127.0.0.1", server)) as client:
        client.sendall(b"POST / HTTP/1.0\r\nContent-Length: 4\r\n\r\nab")
        threading.Event().wait(1.0)
        client.sendall(b"cd")
        client.settimeout(5)
        reply = b""
        while chunk := client.recv(1024):
            reply += chunk
    assert reply.endswith(b"\r\n\r\n4")
