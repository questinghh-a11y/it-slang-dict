import pytest
from pydantic import ValidationError

from backend.main import RegisterIn, csv_safe, hash_session_token, render_welcome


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
