import pytest
from datetime import datetime, timedelta, timezone
from app.db import ApprovalLease, Session, SessionLease
from test_hardening import c


def test_anonymous_provider_access_is_disabled(c, monkeypatch):
    token = c.post("/sessions").json()["token"]
    monkeypatch.setenv("AGENT_MODE", "provider")
    assert c.post("/sessions").status_code == 503
    assert (
        c.post(
            "/chat",
            headers={"Authorization": "Bearer " + token},
            json={"text": "hello"},
        ).status_code
        == 503
    )


def test_deployed_demo_is_disabled(c, monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    assert c.post("/sessions").status_code == 503
    assert c.get("/").status_code == 200


@pytest.mark.parametrize("state", ["missing", "expired", "revoked"])
def test_invalid_lease_rejected(c, state):
    account = c.post("/sessions").json()
    with Session() as s:
        lease = s.get(SessionLease, account["user_id"])
        if state == "missing":
            s.delete(lease)
        elif state == "expired":
            lease.expires_at = (
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat()
        else:
            lease.revoked = True
        s.commit()
    assert (
        c.get(
            "/memory", headers={"Authorization": "Bearer " + account["token"]}
        ).status_code
        == 401
    )


def test_approval_cannot_replace_parameters(c):
    h = {"Authorization": "Bearer " + c.post("/sessions").json()["token"]}
    aid = c.post(
        "/memory", headers=h, json={"key": "location", "value": "Remote"}
    ).json()["approval_id"]
    for body in [
        {"approved": True, "payload": {"value": "altered"}},
        {"approved": "true"},
    ]:
        assert c.post("/approvals/" + aid, headers=h, json=body).status_code == 422
    assert c.get("/memory", headers=h).json() == []
    assert (
        c.post("/approvals/" + aid, headers=h, json={"approved": True}).status_code
        == 200
    )
    assert c.get("/memory", headers=h).json()[0]["value"] == "Remote"


@pytest.mark.parametrize("legacy", [False, True])
def test_expired_approval_cannot_change_memory(c, legacy):
    headers = {"Authorization": "Bearer " + c.post("/sessions").json()["token"]}
    approval_id = c.post(
        "/chat", headers=headers, json={"text": "/remember location=Remote"}
    ).json()["approval_id"]
    pending = c.get("/approvals", headers=headers).json()
    assert pending[0]["id"] == approval_id
    assert datetime.fromisoformat(pending[0]["expires_at"]) > datetime.now(timezone.utc)

    with Session.begin() as db:
        lease = db.get(ApprovalLease, approval_id)
        if legacy:
            db.delete(lease)
        else:
            lease.expires_at = int(datetime.now(timezone.utc).timestamp()) - 1

    assert c.get("/approvals", headers=headers).json() == []
    decision = c.post(
        "/approvals/" + approval_id, headers=headers, json={"approved": True}
    )
    assert decision.status_code == 410
    assert c.get("/memory", headers=headers).json() == []


def test_size_limit_and_security_headers(c):
    response = c.post("/chat", content=b"x" * 65537)
    assert response.status_code == 413
    for path in ["/memory", "/", "/does-not-exist"]:
        response = c.get(path)
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert response.headers["x-request-id"]


def test_chunked_oversized_body_rejected():
    import asyncio
    from app.security import SecurityBoundary

    called = []
    sent = []
    messages = iter(
        [
            {"type": "http.request", "body": b"a" * 40000, "more_body": True},
            {"type": "http.request", "body": b"b" * 40000, "more_body": False},
        ]
    )

    async def downstream(*args):
        called.append(True)

    async def receive():
        return next(messages)

    async def send(message):
        sent.append(message)

    asyncio.run(SecurityBoundary(downstream)({"type": "http"}, receive, send))
    assert not called
    assert sent[0]["status"] == 413


def test_slow_upload_times_out_without_calling_application():
    import asyncio
    from app.security import SecurityBoundary

    called, sent = [], []

    async def downstream(*args):
        called.append(True)

    async def receive():
        await asyncio.sleep(1)
        return {"type": "http.request", "body": b""}

    async def send(message):
        sent.append(message)

    asyncio.run(
        SecurityBoundary(downstream, body_timeout=0.01)({"type": "http"}, receive, send)
    )
    assert not called
    assert sent[0]["status"] == 408
    assert dict(sent[0]["headers"])[b"cache-control"] == b"no-store"


def test_response_request_id_matches_log(c, caplog):
    import logging

    with caplog.at_level(logging.INFO, logger="prefloom"):
        response = c.get("/health")
    assert "request_id=" + response.headers["x-request-id"] in caplog.text
