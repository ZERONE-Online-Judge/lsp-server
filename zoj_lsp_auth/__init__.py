"""Small, shared connection-ticket contract; no application credentials cross LSP."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import re
import secrets
import time
from typing import Mapping
from urllib.parse import urlsplit

__version__ = "1.1.0"
ANALYSIS_PROFILE_IDS = ("c99", "c11", "c17", "cpp14", "cpp17", "cpp20", "cpp23",
                        "python311", "python313", "python314", "pypy3",
                        "java8", "java17", "java21", "java25", "kotlin", "kotlin24",
                        "javascript", "typescript", "csharp", "go", "rust2024")
MAX_TICKET_BYTES = 4096
TICKET_TTL_SECONDS = 30
AUTHORIZATION_LEASE_SECONDS = 60
RENEW_AFTER_SECONDS = 30
MAX_DOCUMENT_BYTES = 1048576
MAX_MESSAGE_BYTES = 2097152
_DOMAIN = b"zoj-lsp-ticket/v1\n"
_ID = re.compile(r"[0-9a-f]{32}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_NAME = re.compile(r"[A-Za-z0-9:._@-]{1,256}\Z")
_PROFILE = re.compile(r"[a-z][a-z0-9]{0,31}\Z")
_B64 = re.compile(r"[A-Za-z0-9_-]+\Z")


class TicketError(ValueError):
    """Invalid configuration, ticket, or connection binding (never contains secrets)."""


class SessionRequestError(TicketError):
    def __init__(self, status_code=422):
        super().__init__("Invalid language-service session request")
        self.status_code = status_code


def supports_analysis_profile(profile_id: str) -> bool:
    """Current implementation scope, distinct from all submission languages."""
    return isinstance(profile_id, str) and profile_id in ANALYSIS_PROFILE_IDS


async def read_session_request(chunks, content_type: str) -> dict:
    """Only two short selector fields; never ingest source files on the API tier."""
    if content_type.split(";", 1)[0].strip().lower() != "application/json":
        raise SessionRequestError(415)
    data = bytearray()
    async for part in chunks:
        if len(data) + len(part) > 2048:
            raise SessionRequestError(413)
        data.extend(part)
    try:
        value = json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        raise SessionRequestError() from None
    if (not isinstance(value, dict) or set(value) - {"profileId", "sessionId"}
            or not isinstance(value.get("profileId"), str) or not _PROFILE.fullmatch(value["profileId"])
            or (value.get("sessionId") is not None and (not isinstance(value["sessionId"], str)
                or not _ID.fullmatch(value["sessionId"])) )):
        raise SessionRequestError()
    return value


def normalized_origin(value: str) -> str:
    if not isinstance(value, str) or any(c.isspace() or c == "\\" for c in value):
        raise TicketError("Invalid language-service origin")
    try:
        target = urlsplit(value)
        port = target.port
    except ValueError:
        raise TicketError("Invalid language-service origin") from None
    if (target.scheme not in {"http", "https"} or not target.hostname or target.username
            or target.password or target.path not in {"", "/"} or target.query or target.fragment):
        raise TicketError("Invalid language-service origin")
    host = target.hostname.lower()
    host = "[" + host + "]" if ":" in host else host
    suffix = ":" + str(port) if port and port != (443 if target.scheme == "https" else 80) else ""
    return target.scheme + "://" + host + suffix


def validate_configuration(*, secret: str | bytes, origin: str, web_socket_url: str,
                           production: bool, other_secrets=()) -> str:
    key = _key(secret)
    if any(key == (item.encode("utf-8") if isinstance(item, str) else item) for item in other_secrets if item):
        raise TicketError("Language-service signing key must be dedicated")
    canonical = normalized_origin(origin)
    try:
        target = urlsplit(web_socket_url)
        target.port
    except (ValueError, TypeError):
        raise TicketError("Invalid language-service WebSocket URL") from None
    if (target.scheme not in {"ws", "wss"} or not target.hostname or target.username or target.password
            or target.query or target.fragment or not target.path.startswith("/")
            or any(c.isspace() or c == "\\" for c in web_socket_url)
            or (production and (target.scheme != "wss" or not canonical.startswith("https://")))):
        raise TicketError("Use a fixed language-service WebSocket URL and HTTPS/WSS in production")
    return canonical


def _key(secret: str | bytes) -> bytes:
    try:
        key = secret.encode("utf-8") if isinstance(secret, str) else secret
    except UnicodeError:
        raise TicketError("Invalid language-service signing key") from None
    if not isinstance(key, bytes) or len(key) < 32:
        raise TicketError("Language-service signing key needs at least 32 bytes")
    return key


@dataclass(frozen=True)
class TicketClaims:
    iss: str
    sub: str
    context: str
    profile_id: str
    session_id: str
    iat: int
    exp: int
    jti: str
    origin: str
    catalog_digest: str
    v: int = 1
    aud: str = "zoj-lsp"

    def to_dict(self) -> dict:
        return {"v": self.v, "iss": self.iss, "aud": self.aud, "sub": self.sub,
                "context": self.context, "profileId": self.profile_id, "sessionId": self.session_id,
                "iat": self.iat, "exp": self.exp, "jti": self.jti, "origin": self.origin,
                "catalogDigest": self.catalog_digest}

    def document_uri(self, source_name: str) -> str:
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*\.[A-Za-z0-9]+", source_name):
            raise TicketError("Invalid language-service source filename")
        return f"file:///workspace/{self.session_id}/{source_name}"

    @property
    def principal(self) -> tuple[str, str, str, str, str]:
        return (self.iss, self.sub, self.context, self.profile_id, self.session_id)


def _claims(value: dict, now: int) -> TicketClaims:
    keys = {"v", "iss", "aud", "sub", "context", "profileId", "sessionId", "iat", "exp", "jti", "origin", "catalogDigest"}
    if not isinstance(value, dict) or set(value) != keys:
        raise TicketError("Invalid language-service ticket claims")
    if (type(value["v"]) is not int or value["v"] != 1 or value["aud"] != "zoj-lsp"
            or value["iss"] not in {"contest", "problems"}
            or any(not isinstance(value[k], str) or not _NAME.fullmatch(value[k]) for k in ("sub", "context"))
            or not isinstance(value["profileId"], str) or not _PROFILE.fullmatch(value["profileId"])
            or any(not isinstance(value[k], str) or not _ID.fullmatch(value[k]) for k in ("sessionId", "jti"))
            or not isinstance(value["catalogDigest"], str) or not _DIGEST.fullmatch(value["catalogDigest"])
            or type(value["iat"]) is not int or type(value["exp"]) is not int
            or not 0 < value["exp"] - value["iat"] <= TICKET_TTL_SECONDS
            or value["iat"] > now + 5 or value["exp"] <= now
            or value["origin"] != normalized_origin(value["origin"])):
        raise TicketError("Invalid or expired language-service ticket")
    return TicketClaims(iss=value["iss"], sub=value["sub"], context=value["context"],
                        profile_id=value["profileId"], session_id=value["sessionId"], iat=value["iat"],
                        exp=value["exp"], jti=value["jti"], origin=value["origin"], catalog_digest=value["catalogDigest"])


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode(raw: str) -> bytes:
    if not _B64.fullmatch(raw):
        raise TicketError("Invalid language-service ticket encoding")
    try:
        value = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    except (ValueError, base64.binascii.Error):
        raise TicketError("Invalid language-service ticket encoding") from None
    if _encode(value) != raw:
        raise TicketError("Noncanonical language-service ticket encoding")
    return value


def issue_ticket(*, issuer: str, secret: str | bytes, subject: str, context: str,
                 profile_id: str, session_id: str, origin: str, catalog_digest: str,
                 now: int | None = None, ttl_seconds: int = TICKET_TTL_SECONDS) -> str:
    if type(ttl_seconds) is not int:
        raise TicketError("Invalid language-service ticket lifetime")
    timestamp = int(time.time()) if now is None else now
    claims = TicketClaims(issuer, subject, context, profile_id, session_id, timestamp,
                          timestamp + ttl_seconds, secrets.token_hex(16), normalized_origin(origin), catalog_digest)
    _claims(claims.to_dict(), timestamp)
    payload = _encode(json.dumps(claims.to_dict(), sort_keys=True, separators=(",", ":")).encode())
    return payload + "." + _encode(hmac.new(_key(secret), _DOMAIN + payload.encode(), hashlib.sha256).digest())


def verify_ticket(token: str, issuer_keys: Mapping[str, str | bytes], *, origin: str,
                  now: int | None = None, expected_catalog_digest: str | None = None) -> TicketClaims:
    if not isinstance(token, str) or len(token) > MAX_TICKET_BYTES or token.count(".") != 1:
        raise TicketError("Invalid language-service ticket")
    payload, signature = token.split(".")
    try:
        value = json.loads(_decode(payload))
        issuer = value.get("iss") if isinstance(value, dict) else None
        key = issuer_keys.get(issuer) if isinstance(issuer, str) else None
        if key is None:
            raise TicketError("Unknown language-service ticket issuer")
        expected = hmac.new(_key(key), _DOMAIN + payload.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _decode(signature)):
            raise TicketError("Invalid language-service ticket signature")
        claims = _claims(value, int(time.time()) if now is None else now)
    except (ValueError, TypeError, UnicodeError, RecursionError) as error:
        if isinstance(error, TicketError):
            raise
        raise TicketError("Invalid language-service ticket") from None
    if claims.origin != origin or (expected_catalog_digest is not None and claims.catalog_digest != expected_catalog_digest):
        raise TicketError("Language-service ticket binding mismatch")
    return claims


def session_response(*, ticket: str, session_id: str, web_socket_url: str,
                     profile_id: str, source_name: str) -> dict:
    if not _ID.fullmatch(session_id) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*\.[A-Za-z0-9]+", source_name):
        raise TicketError("Invalid language-service document identity")
    return {"ticket": ticket, "sessionId": session_id, "webSocketUrl": web_socket_url,
            "documentUri": f"file:///workspace/{session_id}/{source_name}", "profileId": profile_id,
            "authorizationLeaseSeconds": AUTHORIZATION_LEASE_SECONDS, "renewAfterSeconds": RENEW_AFTER_SECONDS,
            "limits": {"maxDocumentBytes": MAX_DOCUMENT_BYTES, "maxMessageBytes": MAX_MESSAGE_BYTES}}
