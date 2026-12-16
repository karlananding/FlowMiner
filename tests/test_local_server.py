"""Integration tests for the 127.0.0.1 Chrome ingestion endpoint."""
import http.client
import json

import pytest

from local_server import IngestServer


@pytest.fixture
def server(db):
    state = {"paused": False}
    srv = IngestServer(db.insert_event, lambda: state["paused"], port=0)  # ephemeral port for tests
    srv.start()
    yield srv, db, state
    srv.stop()


def post(srv, body, headers=None, path="/event"):
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
    h = {"Content-Type": "application/json", "X-FlowMiner": "1"}
    h.update(headers or {})
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    conn.request("POST", path, body=data, headers=h)
    r = conn.getresponse()
    payload = json.loads(r.read() or b"{}")
    conn.close()
    return r.status, payload


def test_binds_loopback_only(server):
    srv, _, _ = server
    assert srv.httpd.server_address[0] == "127.0.0.1"
    with pytest.raises(ValueError):
        IngestServer(lambda e: None, lambda: False, host="0.0.0.0")


def test_health(server):
    srv, _, _ = server
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
    conn.request("GET", "/health")
    r = conn.getresponse()
    assert r.status == 200 and json.loads(r.read())["ok"] is True


def test_batch_ingest_from_extension(server):
    srv, db, _ = server
    status, body = post(srv, {"events": [
        {"event_type": "CHROME_NAVIGATE", "url": "https://www.linkedin.com/jobs/view/1/", "title": "Job"},
        {"event_type": "CHROME_CLICK", "url": "https://www.linkedin.com/jobs/view/1/",
         "element_name": "Easy Apply", "control_type": "button", "role": "button", "tag": "button"},
    ]}, headers={"Origin": "chrome-extension://abcdefghijklmnop"})
    assert status == 200 and body["accepted"] == 2
    rows = db.fetch_events()
    assert [r["event_type"] for r in rows] == ["CHROME_NAVIGATE", "CHROME_CLICK"]
    assert rows[0]["app_name"] == "chrome.exe" and rows[0]["window_title"] == "Job"
    assert rows[1]["element_name"] == "Easy Apply"


def test_password_field_redacted_through_endpoint(server):
    srv, db, _ = server
    post(srv, {"event_type": "CHROME_COPY", "url": "https://example.com/x", "input_type": "password",
               "is_password": True, "text": "s3cret!"})
    r = db.fetch_events()[0]
    assert r["redacted"] == 1 and "s3cret" not in (r["text"] or "")


def test_rejects_web_page_origin(server):
    srv, db, _ = server
    status, _ = post(srv, {"event_type": "CHROME_CLICK", "url": "https://evil.example"},
                     headers={"Origin": "https://evil.example"})
    assert status == 403 and db.count() == 0


def test_requires_custom_header(server):
    srv, db, _ = server
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
    conn.request("POST", "/event", body=b'{"event_type":"CHROME_CLICK"}',
                 headers={"Content-Type": "text/plain"})
    assert conn.getresponse().status == 403 and db.count() == 0


def test_rejects_dns_rebinding_host(server):
    srv, db, _ = server
    status, _ = post(srv, {"event_type": "CHROME_CLICK", "url": "https://a.com"},
                     headers={"Host": f"attacker.com:{srv.port}"})
    assert status == 403 and db.count() == 0


def test_rejects_unknown_type_and_bad_json(server):
    srv, db, _ = server
    assert post(srv, {"event_type": "KEYSTROKE", "text": "x"})[0] == 400
    assert post(srv, b"{not json")[0] == 400
    assert db.count() == 0


def test_paused_drops_events(server):
    srv, db, state = server
    state["paused"] = True
    status, body = post(srv, {"event_type": "CHROME_NAVIGATE", "url": "https://a.com"})
    assert status == 202 and body["paused"] is True and db.count() == 0


def test_oversized_body_rejected(server):
    srv, db, _ = server
    # The server answers 413 from the Content-Length header alone, without reading the body.
    status, _ = post(srv, b"{}", headers={"Content-Length": str(300 * 1024)})
    assert status == 413 and db.count() == 0
