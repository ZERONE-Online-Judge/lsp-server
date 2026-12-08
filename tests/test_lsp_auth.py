import base64
import hashlib
import hmac
import json
import subprocess
import sys
from pathlib import Path

import pytest

from zoj_lsp_auth import (ANALYSIS_PROFILE_IDS, SessionRequestError, TicketError, issue_ticket, read_session_request,
                          session_response, supports_analysis_profile, validate_configuration, verify_ticket)

KEY = "contest-ticket-secret-" + "x" * 32
ORIGIN = "https://contest.zoj.kr"
DIGEST = "d" * 64
NOW = 1000
VALUES = dict(issuer="contest", secret=KEY, subject="account-1", context="contest:c1:problem:p1",
              profile_id="cpp17", session_id="a" * 32, origin=ORIGIN, catalog_digest=DIGEST, now=NOW)


def test_analysis_scope_is_shared_and_does_not_enable_other_submission_profiles():
    from zoj_lsp.profiles import IMPLEMENTED_ENGINES, REGISTRY
    assert len(ANALYSIS_PROFILE_IDS) == 22 and len(REGISTRY) == 22
    assert set(ANALYSIS_PROFILE_IDS) == {name for name, profile in REGISTRY.items() if profile.engine in IMPLEMENTED_ENGINES}
    for name in REGISTRY:
        assert supports_analysis_profile(name) is (name in ANALYSIS_PROFILE_IDS)
    for value in ("legacy.cpp17", "unknown", None, [], True):
        assert supports_analysis_profile(value) is False


def verify(token, **kwargs):
    return verify_ticket(token, {"contest": KEY}, origin=ORIGIN, now=NOW,
                         expected_catalog_digest=DIGEST, **kwargs)


def resigned(value):
    encode = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")
    raw = encode(json.dumps(value, separators=(",", ":")).encode())
    signature = hmac.new(KEY.encode(), b"zoj-lsp-ticket/v1\n" + raw.encode(), hashlib.sha256).digest()
    return raw + "." + encode(signature)


def test_ticket_roundtrip_and_context_namespace():
    first, second = issue_ticket(**VALUES), issue_ticket(**VALUES)
    claims = verify(first)
    assert claims.profile_id == "cpp17" and claims.session_id == "a" * 32
    assert claims.document_uri("Main.cc") == "file:///workspace/" + "a" * 32 + "/Main.cc"
    assert claims.principal == ("contest", "account-1", "contest:c1:problem:p1", "cpp17", "a" * 32)
    assert claims.jti != verify(second).jti
    assert set(claims.to_dict()) == {"v", "iss", "aud", "sub", "context", "profileId", "sessionId", "iat", "exp", "jti", "origin", "catalogDigest"}


@pytest.mark.parametrize("field,value", [("v", True), ("aud", "judge"), ("iss", "editor"),
    ("iat", True), ("exp", NOW), ("exp", NOW + 31), ("iat", NOW + 6),
    ("sub", ""), ("sessionId", "../secret"), ("jti", "a"), ("profileId", "legacy.cpp17"),
    ("catalogDigest", "bad"), ("origin", "https://contest.zoj.kr/")])
def test_reject_invalid_signed_claims(field, value):
    payload = verify(issue_ticket(**VALUES)).to_dict()
    payload[field] = value
    with pytest.raises(TicketError):
        verify(resigned(payload))


def test_reject_expired_tampered_wrong_origin_catalog_and_issuer_key():
    token = issue_ticket(**VALUES)
    with pytest.raises(TicketError):
        verify_ticket(token, {"contest": KEY}, origin=ORIGIN, now=NOW + 30)
    with pytest.raises(TicketError):
        verify_ticket(token, {"contest": KEY}, origin="https://problems.zoj.kr", now=NOW)
    with pytest.raises(TicketError):
        verify_ticket(token, {"contest": KEY}, origin=ORIGIN, now=NOW, expected_catalog_digest="e" * 64)
    with pytest.raises(TicketError):
        verify_ticket(token, {"contest": "z" * 32}, origin=ORIGIN, now=NOW)
    with pytest.raises(TicketError):
        verify(token[:-3] + "___")
    with pytest.raises(TicketError):
        verify(token + "=" )


@pytest.mark.parametrize("value", ["", "x" * 4097, "a.b.c", "..", "not-json.signature"])
def test_malformed_ticket_is_a_bounded_contract_error(value):
    with pytest.raises(TicketError):
        verify(value)


def test_no_path_or_unbounded_client_document_identity():
    claims = verify(issue_ticket(**VALUES))
    for source in ["../Main.cc", "/etc/passwd", "Main.cc?x", "dir/Main.java"]:
        with pytest.raises(TicketError):
            claims.document_uri(source)
    response = session_response(ticket=issue_ticket(**VALUES), session_id=claims.session_id,
        web_socket_url="wss://lsp.zoj.kr/lsp/ws", profile_id=claims.profile_id, source_name="Main.cc")
    assert response["authorizationLeaseSeconds"] == 60 and response["renewAfterSeconds"] == 30
    assert response["limits"] == {"maxDocumentBytes": 1048576, "maxMessageBytes": 2097152}


def test_fixed_secure_config_and_dedicated_keys():
    good = dict(secret=KEY, origin=ORIGIN, web_socket_url="wss://lsp.zoj.kr/lsp/ws", production=True)
    assert validate_configuration(**good) == ORIGIN
    for change in [dict(secret="short"), dict(web_socket_url="ws://lsp.zoj.kr/lsp/ws"),
                   dict(web_socket_url="wss://lsp.zoj.kr/lsp/ws?token=x"),
                   dict(web_socket_url="wss://user:pass@lsp.zoj.kr/lsp/ws"),
                   dict(origin="https://contest.zoj.kr/evil"), dict(other_secrets=[KEY])]:
        with pytest.raises(TicketError):
            validate_configuration(**(good | change))
    assert validate_configuration(**good, other_secrets=["short-development-identity-key"]) == ORIGIN


def test_deterministic_wheel_contains_the_canonical_implementation(tmp_path):
    import zipfile
    from zoj_lsp_auth import __version__
    root = Path(__file__).resolve().parents[1]
    builder = root / "packages/lsp-auth/build_wheel.py"
    def build(folder):
        path = subprocess.check_output([sys.executable, str(builder), "--out", str(folder)], text=True).strip()
        return Path(path)
    first, second = build(tmp_path / "one"), build(tmp_path / "two")
    assert first.read_bytes() == second.read_bytes()
    expected = hashlib.sha256(first.read_bytes()).hexdigest() + "  " + first.name + "\n"
    assert (first.parent / "zoj_lsp_auth.sha256").read_text() == expected
    assert (second.parent / "zoj_lsp_auth.sha256").read_text() == expected
    with zipfile.ZipFile(first) as archive:
        assert archive.read("zoj_lsp_auth/__init__.py") == (root / "zoj_lsp_auth/__init__.py").read_bytes()
        metadata = archive.read(f"zoj_lsp_auth-{__version__}.dist-info/METADATA").decode()
        assert f"Version: {__version__}\n" in metadata


def test_streamed_request_rejects_sources_and_stops_at_the_size_boundary():
    import asyncio
    consumed = []
    async def parts():
        for index in range(10):
            consumed.append(index)
            yield b"x" * 1024
    with pytest.raises(SessionRequestError) as error:
        asyncio.run(read_session_request(parts(), "application/json"))
    assert error.value.status_code == 413 and len(consumed) == 3
    async def body(value):
        yield json.dumps(value).encode()
    assert asyncio.run(read_session_request(body({"profileId": "cpp17"}), "application/json; charset=utf-8")) == {"profileId": "cpp17"}
    for invalid in ({"profileId": "cpp17", "source": "secret"}, {"profileId": "cpp17", "sessionId": "../escape"}, []):
        with pytest.raises(SessionRequestError):
            asyncio.run(read_session_request(body(invalid), "application/json"))
