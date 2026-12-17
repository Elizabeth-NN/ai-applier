from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import app.core.auth as auth


def make_request():
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/jobs",
        "headers": [],
        "query_string": b"",
        "server": ("testserver", 80),
        "client": ("testclient", 12345),
        "scheme": "http",
        "http_version": "1.1",
    }
    return Request(scope)


def mock_verified_claims(monkeypatch, payload, signed_in=True):
    state = SimpleNamespace(
        is_signed_in=signed_in,
        payload=payload,
    )
    monkeypatch.setattr(
        auth,
        "authenticate_request",
        lambda request, options: state,
    )


def test_admin_role_is_accepted(monkeypatch):
    mock_verified_claims(
        monkeypatch,
        {
            "sub": "user_admin",
            "metadata": {"role": "admin"},
        },
    )

    assert auth.require_admin(make_request()) == "user_admin"


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        {},
        {"role": "user"},
        {"role": ["admin"]},
    ],
)
def test_non_admin_claims_are_rejected(monkeypatch, metadata):
    mock_verified_claims(
        monkeypatch,
        {
            "sub": "user_regular",
            "metadata": metadata,
        },
    )

    with pytest.raises(HTTPException) as exc:
        auth.require_admin(make_request())

    assert exc.value.status_code == 403


def test_unsigned_session_is_rejected(monkeypatch):
    mock_verified_claims(
        monkeypatch,
        {"sub": "user_admin", "metadata": {"role": "admin"}},
        signed_in=False,
    )

    with pytest.raises(HTTPException) as exc:
        auth.require_admin(make_request())

    assert exc.value.status_code == 401


def test_missing_user_id_is_rejected(monkeypatch):
    mock_verified_claims(
        monkeypatch,
        {"metadata": {"role": "admin"}},
    )

    with pytest.raises(HTTPException) as exc:
        auth.require_admin(make_request())

    assert exc.value.status_code == 401


def test_authenticated_user_is_accepted(monkeypatch):
    mock_verified_claims(monkeypatch, {"sub": "user_regular"})

    assert auth.require_user(make_request()) == "user_regular"


@pytest.mark.parametrize(
    ("payload", "signed_in"),
    [
        ({"sub": "user_regular"}, False),
        ({}, True),
        ({"sub": ""}, True),
        (None, True),
    ],
)
def test_invalid_user_claims_are_rejected(monkeypatch, payload, signed_in):
    mock_verified_claims(monkeypatch, payload, signed_in=signed_in)

    with pytest.raises(HTTPException) as exc:
        auth.require_user(make_request())

    assert exc.value.status_code == 401


def test_clerk_authentication_uses_restricted_session_configuration(monkeypatch):
    captured = {}

    def fake_authenticate_request(request, options):
        captured["options"] = options
        return SimpleNamespace(is_signed_in=True, payload={"sub": "user_regular"})

    monkeypatch.setattr(auth, "authenticate_request", fake_authenticate_request)
    monkeypatch.setattr(auth.settings, "clerk_secret_key", "test-clerk-secret")
    monkeypatch.setattr(
        auth.settings,
        "frontend_origins",
        " https://app.example.com/, http://localhost:3000 ",
    )

    assert auth.require_user(make_request()) == "user_regular"

    options = captured["options"]
    assert options.secret_key == "test-clerk-secret"
    assert options.authorized_parties == [
        "https://app.example.com",
        "http://localhost:3000",
    ]
    assert options.accepts_token == ["session_token"]



def test_expired_clerk_session_token_is_rejected(monkeypatch):
    import time

    import jwt
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    real_options_type = auth.AuthenticateRequestOptions

    private_key = rsa.generate_private_key(
        public_exponent=65537,
        key_size=2048,
    )
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")

    expired_token = jwt.encode(
        {
            "sub": "user_expired",
            "iat": int(time.time()) - 120,
            "exp": int(time.time()) - 60,
        },
        private_pem,
        algorithm="RS256",
    )

    def test_options(**kwargs):
        kwargs["jwt_key"] = public_pem
        kwargs["authorized_parties"] = None
        kwargs["clock_skew_in_ms"] = 0
        return real_options_type(**kwargs)

    monkeypatch.setattr(auth, "AuthenticateRequestOptions", test_options)

    request = make_request()
    request.scope["headers"] = [
        (b"authorization", f"Bearer {expired_token}".encode("ascii")),
    ]

    with pytest.raises(HTTPException) as exc:
        auth.require_user(request)

    assert exc.value.status_code == 401
    assert exc.value.detail == "Not authenticated"
