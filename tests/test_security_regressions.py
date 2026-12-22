import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.main import (
    Base,
    RegisterIn,
    SessionToken,
    User,
    app,
    csv_safe,
    get_db,
    hash_session_token,
    render_welcome,
)


@pytest.fixture
def api_client():
    test_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(test_engine)
    TestingSessionLocal = sessionmaker(bind=test_engine, autoflush=False, autocommit=False)

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app, base_url="https://testserver")
    try:
        yield client, TestingSessionLocal
    finally:
        client.close()
        app.dependency_overrides.clear()
        test_engine.dispose()


def test_session_tokens_are_stored_as_one_way_digests():
    raw = "test-session-secret"
    digest = hash_session_token(raw)
    assert digest != raw
    assert len(digest) == 64
    assert hash_session_token(raw) == digest


@pytest.mark.parametrize("value", [
    "=1+1",
    "+cmd|' /C calc'!A0",
    "-1+2",
    "@SUM(A1:A2)",
    '  =HYPERLINK("https://example.invalid")',
])
def test_csv_formula_prefix_is_neutralized(value):
    assert csv_safe(value).lstrip().startswith("'")
    assert csv_safe("ordinary text") == "ordinary text"


def test_registration_requires_long_password_and_consent():
    with pytest.raises(ValidationError):
        RegisterIn(username="user", password="short", privacy_consent=True)
    with pytest.raises(ValidationError):
        RegisterIn(username="user", password="a-long-password-123")


def test_registration_accepts_valid_payload():
    item = RegisterIn(username="test-user", password="a-long-password-123", privacy_consent=True)
    assert item.privacy_consent is True


def test_welcome_email_escapes_username_in_html():
    _, _, rendered = render_welcome('<img src=x onerror="alert(1)">')
    assert "<img" not in rendered
    assert "&lt;img" in rendered


def test_registration_login_cookie_and_logout_flow(api_client):
    client, session_factory = api_client
    payload = {
        "username": "integration-user",
        "password": "a-long-password-123",
        "email": None,
        "privacy_consent": True,
    }

    blocked = client.post("/api/auth/register", json=payload)
    assert blocked.status_code == 403
    assert blocked.headers.get("content-security-policy")
    assert blocked.json()["detail"] == "CSRF validation failed"

    registered = client.post(
        "/api/auth/register",
        json=payload,
        headers={"X-CSRF-Guard": "1"},
    )
    assert registered.status_code == 201, registered.text
    user_id = registered.json()["id"]

    with session_factory() as db:
        user = db.get(User, user_id)
        assert user is not None
        assert user.consent_at is not None
        assert user.consent_version
        assert user.password_hash != payload["password"]

    login = client.post(
        "/api/auth/login",
        json={"username": payload["username"], "password": payload["password"]},
        headers={"X-CSRF-Guard": "1"},
    )
    assert login.status_code == 200, login.text
    set_cookie = login.headers.get("set-cookie", "")
    assert "HttpOnly" in set_cookie
    assert "SameSite=lax" in set_cookie
    assert "Secure" in set_cookie

    raw_cookie = client.cookies.get("it_slang_session")
    assert raw_cookie
    with session_factory() as db:
        sessions = db.query(SessionToken).all()
        assert len(sessions) == 1
        assert sessions[0].token == hash_session_token(raw_cookie)
        assert sessions[0].token != raw_cookie
        assert sessions[0].expires_at is not None

    current = client.get("/api/auth/me")
    assert current.status_code == 200
    assert current.json()["username"] == payload["username"]

    logout = client.post("/api/auth/logout", headers={"X-CSRF-Guard": "1"})
    assert logout.status_code == 204
    assert client.get("/api/auth/me").status_code == 401

    with session_factory() as db:
        assert db.query(SessionToken).count() == 0
