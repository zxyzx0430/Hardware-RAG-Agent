"""Real authorized Explorer SSE subscription and external filesystem write."""
from __future__ import annotations

import json
import socket
import threading
import time

import httpx
import pytest
import uvicorn

from tests.test_explorer_routes import auth_headers, workspace


def test_authorized_watch_receives_external_file_change(workspace):
    client, root, _ = workspace
    target = root / "watch-target.txt"
    target.write_text("before", encoding="utf-8")
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(client.app, log_level="error", lifespan="off"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        with httpx.Client(trust_env=False, timeout=30) as http:
            url = f"http://127.0.0.1:{port}/api/explorer"
            unauthenticated = http.get(url + "/watch", params={"path": str(root)})
            assert unauthenticated.status_code == 401
            unopened = http.get(url + "/watch", params={"path": str(root)}, headers=auth_headers())
            assert unopened.status_code == 403
            opened = http.post(url + "/open", json={"path": str(root)}, headers=auth_headers())
            assert opened.status_code == 200
            # A different bearer session must not inherit this root authorization.
            other = http.get(url + "/watch", params={"path": str(root)}, headers=auth_headers("other-session"))
            assert other.status_code == 403
            with http.stream("GET", url + "/watch", params={"path": str(root)}, headers=auth_headers()) as stream:
                if stream.status_code == 503:
                    pytest.skip("unavailable: production observer could not start")
                assert stream.status_code == 200
                assert stream.headers["content-type"].startswith("text/event-stream")
                # This write bypasses Explorer and occurs only after SSE subscription.
                target.write_text("external update", encoding="utf-8")
                deadline = time.monotonic() + 25
                for line in stream.iter_lines():
                    assert time.monotonic() < deadline, "external change event was not delivered"
                    if line.startswith("data:"):
                        payload = json.loads(line.partition(":")[2].strip())
                        if payload.get("type") == "change" and payload.get("path") == str(target.resolve()):
                            assert payload == {"type": "change", "path": str(target.resolve()), "is_directory": False}
                            break
                else:
                    pytest.fail("watch stream ended before the external change")
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()
        assert not thread.is_alive(), "watch server failed to stop"
