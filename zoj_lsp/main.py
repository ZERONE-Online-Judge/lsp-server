"""One-process admission, ticket leases and a bounded LSP WebSocket gateway."""
import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
import fcntl
import os
from secrets import compare_digest, token_hex
from pathlib import Path
import time
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from zoj_judge_formats.catalog import CATALOG_DIGEST
from zoj_lsp_auth import TicketError, verify_ticket

from .profiles import REGISTRY, load_manifest
from .protocol import FEATURES, MAX_DOCUMENT_BYTES, MAX_MESSAGE_BYTES, PeerPolicy, ProtocolError, parse_message, serialize
from .replay import ReplayError, ReplayLedger
from .runtime import DockerRuntime, RuntimeUnavailable
from .settings import Settings
from .warmup import WarmPool


class AdmissionError(RuntimeError):
    def __init__(self, reason):
        self.reason = reason


@dataclass
class Lease:
    claims: object
    memory_mb: int
    authorized_until: int
    display_id: str = field(default_factory=lambda: token_hex(6))
    state: str = "starting"
    started: float | None = None
    last_activity: float | None = None
    warm: bool = False


class Admission:
    """No unexpired replay entry is evicted, even when the cache is full."""
    def __init__(self, settings):
        self.settings = settings
        self.lock = asyncio.Lock()
        self.sessions = {}
        self.ledger = None
        self.retained_after_cleanup_failure = set()

    async def take(self, claims, now):
        async with self.lock:
            if claims.session_id in self.sessions:
                raise AdmissionError("session_in_use")
            memory = REGISTRY[claims.profile_id].memory_mb
            if (len(self.sessions) >= self.settings.max_sessions
                    or sum(lease.claims.sub == claims.sub for lease in self.sessions.values()) >= self.settings.max_account_sessions
                    or sum(lease.memory_mb for lease in self.sessions.values()) + memory > self.settings.max_reserved_memory_mb):
                raise AdmissionError("capacity")
            lease = Lease(claims, memory, min(claims.iat + 60, now + 60))
            if lease.authorized_until <= now:
                raise AdmissionError("authorization_expired")
            # Verification permits a five-second clock skew. Keep the durable
            # nonce through that window and commit it before admission/spawning.
            self._consume(claims, now)
            self.sessions[claims.session_id] = lease
            return lease

    def _consume(self, claims, now):
        if self.ledger is None:
            raise AdmissionError("persistence_unavailable")
        try:
            self.ledger.consume(claims.iss, claims.jti, claims.exp + 5, now)
        except ReplayError as error:
            raise AdmissionError(error.reason) from error

    async def renew(self, lease, claims, now):
        async with self.lock:
            old = lease.claims
            if (old.iss, old.sub, old.context, old.profile_id, old.session_id, old.origin) != (
                    claims.iss, claims.sub, claims.context, claims.profile_id, claims.session_id, claims.origin):
                raise AdmissionError("authorization_mismatch")
            expiry = min(claims.iat + 60, now + 60)
            if lease.authorized_until <= now or expiry <= lease.authorized_until:
                raise AdmissionError("authorization_expired")
            self._consume(claims, now)
            lease.claims, lease.authorized_until = claims, expiry

    async def release(self, lease, clean=True):
        async with self.lock:
            if clean:
                self.sessions.pop(lease.claims.session_id, None)
            else:
                # An unconfirmed Docker cleanup still owns its reservation.
                lease.state = "cleanup_pending"
                self.retained_after_cleanup_failure.add(lease.claims.session_id)


class RateLimit:
    def __init__(self, settings):
        self.settings = settings
        self.messages = float(settings.messages_per_second * 2)
        self.bytes = float(settings.bytes_per_second * 2)
        self.previous = time.monotonic()

    def accept(self, text):
        now = time.monotonic()
        elapsed, self.previous = now - self.previous, now
        self.messages = min(self.settings.messages_per_second * 2,
                            self.messages + elapsed * self.settings.messages_per_second)
        self.bytes = min(self.settings.bytes_per_second * 2,
                         self.bytes + elapsed * self.settings.bytes_per_second)
        size = len(text.encode("utf-8"))
        if self.messages < 1 or self.bytes < size:
            raise AdmissionError("rate_limited")
        self.messages -= 1
        self.bytes -= size


def claim_for(settings, message, origin, now):
    if set(message) != {"type", "ticket"} or not isinstance(message.get("ticket"), str):
        raise AdmissionError("authentication_required")
    claims = verify_ticket(message["ticket"],
        {key: value.get_secret_value() for key, value in settings.issuer_keys.items()},
        origin=origin, now=now, expected_catalog_digest=CATALOG_DIGEST)
    if settings.issuer_origins.get(claims.iss) != origin:
        raise AdmissionError("origin_mismatch")
    return claims


def lease_status(lease, now):
    remaining = max(0, lease.authorized_until - now)
    return {"authorizationExpiresAt": lease.authorized_until, "authorizationLeaseSeconds": remaining,
            "renewAfterSeconds": min(30, max(1, remaining // 2))}


async def receive_text(websocket):
    message = await websocket.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code", 1000))
    text = message.get("text")
    if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise ProtocolError("Only bounded text messages are accepted")
    return text


def instance_identity(directory):
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = directory / "instance-id"
    if path.is_symlink():
        raise RuntimeError("Invalid LSP instance identity")
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as file:
            file.write(uuid4().hex)
            file.flush()
            os.fsync(file.fileno())
    value = path.read_text().strip()
    if len(value) != 32 or any(character not in "0123456789abcdef" for character in value):
        raise RuntimeError("Invalid LSP instance identity")
    return value


def create_app(settings=None, *, runtime_factory=None, wall_clock=time.time, monotonic_clock=time.monotonic):
    settings = settings or Settings()
    admission = Admission(settings)
    manifest = load_manifest(settings.manifest_path) if settings.enabled else {}

    def active_memory():
        return sum(lease.memory_mb for lease in admission.sessions.values())

    warm = WarmPool(settings, manifest, active_memory)
    connections, pending_auth, engines = set(), set(), set()

    @asynccontextmanager
    async def lifespan(app):
        directory = settings.state_dir.resolve()
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        descriptor = os.open(directory / "gateway.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        ledger = None
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError("Only one LSP gateway process can own this state volume") from error
            ledger = ReplayLedger(directory / "ticket-replays.sqlite3", settings.max_replay_entries)
            admission.ledger = ledger
            runtime = (runtime_factory or DockerRuntime)(settings, instance_identity(directory))
            app.state.runtime = runtime
            if settings.enabled:
                await runtime.verify_profiles(manifest)
                await runtime.reap_owned()
                warm.start(runtime)
            app.state.available = True
            try:
                yield
            finally:
                app.state.available = False
                await warm.stop()
                for connection in list(connections):
                    with suppress(Exception):
                        await connection.close(code=1012)
                if engines:
                    await asyncio.gather(*(engine.close() for engine in list(engines)), return_exceptions=True)
        finally:
            admission.ledger = None
            if ledger is not None:
                ledger.close()
            os.close(descriptor)

    app = FastAPI(title="ZOJ Language Assistance", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(CORSMiddleware, allow_origins=list(settings.issuer_origins.values()),
                       allow_methods=["GET"], allow_headers=[], allow_credentials=False)
    app.state.available = False
    app.state.admission = admission

    @app.get("/health")
    async def health():
        return {"service": "zoj-lsp", "status": "ok" if app.state.available else "starting",
                "enabled": settings.enabled, "qualifiedProfiles": len(manifest),
                "activeSessions": len(admission.sessions),
                "cleanupPending": len(admission.retained_after_cleanup_failure) + sum(s.blocked for s in warm.slots),
                **({"warm": warm.status()} if warm.slots else {})}

    @app.get("/api/internal/admin/lsp", include_in_schema=False)
    async def monitor(request: Request):
        key = settings.monitor_secret
        if not key or not compare_digest(request.headers.get("authorization", "").encode(),
                                         ("Bearer " + key.get_secret_value()).encode()):
            raise HTTPException(403)
        # Read the entire snapshot on the event loop without yielding. Never
        # serialize a lease, ticket, document URI, account or real session ID.
        current = monotonic_clock()
        pool = warm.status()
        sessions = [{
            "id": lease.display_id, "service": lease.claims.iss, "profile": lease.claims.profile_id,
            "engine": REGISTRY[lease.claims.profile_id].engine, "state": lease.state,
            "memory_mib": lease.memory_mb, "warm": lease.warm,
            "age_seconds": int(current - lease.started) if lease.started is not None else None,
            "idle_seconds": int(current - lease.last_activity) if lease.last_activity is not None else None,
        } for lease in admission.sessions.values()]
        engines = []
        for engine in sorted({REGISTRY[key].engine for key in manifest}):
            slots = [slot for slot in warm.slots if REGISTRY[slot.profile_id].engine == engine]
            engines.append({
                "engine": engine, "target": len(slots), "ready": pool["engineReady"].get(engine, 0),
                "reserved_mib": sum(slot.memory_mb for slot in slots),
                "cleanup_pending": sum(slot.blocked for slot in slots),
                "hits": pool["engineHits"].get(engine, 0), "misses": pool["engineMisses"].get(engine, 0),
            })
        return JSONResponse({"data": {
            "enabled": settings.enabled and app.state.available,
            "session_limit": settings.max_sessions, "account_limit": settings.max_account_sessions,
            "active_limit_mib": settings.max_reserved_memory_mb,
            "combined_limit_mib": settings.combined_memory_mb,
            "idle_limit_seconds": settings.idle_seconds, "session_limit_seconds": settings.max_session_seconds,
            "warm_failures": warm.failures, "retirements": warm.retirements,
            "sessions": sessions, "engines": engines,
        }}, headers={"Cache-Control": "private, no-store"})

    @app.get("/lsp/capabilities")
    async def capabilities():
        return {"schemaVersion": 1, "enabled": settings.enabled and app.state.available,
                "catalogDigest": CATALOG_DIGEST, "profiles": sorted(manifest),
                "maxDocumentBytes": MAX_DOCUMENT_BYTES, "maxMessageBytes": MAX_MESSAGE_BYTES}

    @app.websocket("/lsp/ws")
    async def language_connection(websocket: WebSocket):
        origin = websocket.headers.get("origin", "")
        if (not settings.enabled or not app.state.available or websocket.url.query
                or origin not in settings.issuer_origins.values()):
            await websocket.close(code=1008)
            return
        # Reserve before the first await: an allowed Origin is public knowledge,
        # not authentication. Slow first frames cannot allocate unbounded sockets.
        if (len(pending_auth) >= settings.max_pending_auth
                or len(connections) >= settings.max_sessions + settings.max_pending_auth):
            await websocket.close(code=1013)
            return
        connections.add(websocket)
        pending_auth.add(websocket)
        lease, engine, tasks, clean = None, None, [], True
        write_lock = asyncio.Lock()

        async def send(value):
            async with write_lock:
                await asyncio.wait_for(websocket.send_text(serialize(value)), 5)

        async def unavailable(reason, code):
            with suppress(Exception):
                await send({"type": "unavailable", "reason": reason})
                await websocket.close(code=code)

        try:
            await websocket.accept()
            first = parse_message(await asyncio.wait_for(receive_text(websocket), settings.first_message_seconds))
            if first.get("type") != "authenticate":
                raise AdmissionError("authentication_required")
            claims = claim_for(settings, first, origin, int(wall_clock()))
            if claims.profile_id not in manifest:
                raise AdmissionError("profile_unavailable")
            lease = await admission.take(claims, int(wall_clock()))
            pending_auth.discard(websocket)
            profile = REGISTRY[claims.profile_id]
            prepared = warm.take(profile.id, claims.session_id)
            lease.warm = prepared is not None
            if prepared is None:
                # Admission has already charged this lease. Wait until any
                # idle containers displaced by it are confirmed removed.
                if settings.combined_memory_mb:
                    await asyncio.wait_for(warm.make_room(), 10)
                engine = await app.state.runtime.start(profile, claims.session_id, manifest[claims.profile_id]["image"])
                policy = PeerPolicy(profile, claims.session_id, max_pending=settings.max_pending_requests,
                                    request_timeout=settings.request_timeout_seconds)
            else:
                engine, policy = prepared
            engines.add(engine)
            now = monotonic_clock()
            lease.state = "active"
            lease.started = lease.last_activity = now
            limiter = RateLimit(settings)
            await send({"type": "ready", "sessionId": claims.session_id, "documentUri": policy.document.uri,
                        "profileId": claims.profile_id, "limits": {"maxDocumentBytes": MAX_DOCUMENT_BYTES,
                            "maxMessageBytes": MAX_MESSAGE_BYTES, "idleSeconds": settings.idle_seconds},
                        **lease_status(lease, int(wall_clock()))})

            async def browser_loop():
                while True:
                    text = await receive_text(websocket)
                    limiter.accept(text)
                    message = parse_message(text)
                    if message.get("type") == "renew":
                        fresh = claim_for(settings, message, origin, int(wall_clock()))
                        await admission.renew(lease, fresh, int(wall_clock()))
                        await send({"type": "renewed", "sessionId": fresh.session_id,
                                    **lease_status(lease, int(wall_clock()))})
                        continue
                    forwarded, reply = policy.from_client(message, monotonic_clock())
                    if message.get("method") in FEATURES | {"textDocument/didOpen", "textDocument/didChange", "textDocument/didClose"}:
                        lease.last_activity = monotonic_clock()
                    if reply is not None:
                        await send(reply)
                    if forwarded is not None:
                        await engine.send(forwarded)
                    if message.get("method") == "exit":
                        return

            async def server_loop():
                while True:
                    message = await engine.read()
                    reply, forwarded = policy.from_server(message)
                    if forwarded is not None:
                        await engine.send(forwarded)
                    if reply is not None:
                        await send(reply)

            async def deadline_loop():
                while True:
                    await asyncio.sleep(0.25)
                    if int(wall_clock()) >= lease.authorized_until:
                        raise AdmissionError("authorization_expired")
                    current = monotonic_clock()
                    if current - now >= settings.max_session_seconds:
                        raise AdmissionError("session_expired")
                    if current - lease.last_activity >= settings.idle_seconds:
                        raise AdmissionError("idle")
                    replies, forwards = policy.expire(current)
                    for item in forwards:
                        await engine.send(item)
                    for item in replies:
                        await send(item)

            tasks = [asyncio.create_task(function()) for function in (browser_loop, server_loop, deadline_loop)]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except TicketError:
            await unavailable("authentication_required", 1008)
        except AdmissionError as error:
            await unavailable(error.reason, 1013 if error.reason in {"capacity", "profile_unavailable"} else 1008)
        except (ProtocolError, UnicodeError, ValueError, TypeError, KeyError, AttributeError):
            await unavailable("protocol_error", 1008)
        except WebSocketDisconnect:
            pass
        except (RuntimeUnavailable, asyncio.TimeoutError, OSError, RuntimeError):
            await unavailable("analysis_unavailable", 1011)
        finally:
            if lease is not None:
                lease.state = "closing"
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if engine is not None:
                try:
                    clean = await engine.close()
                except Exception:
                    clean = False
                engines.discard(engine)
            if lease is not None:
                await admission.release(lease, clean)
                warm.capacity_changed.set()
            connections.discard(websocket)
            pending_auth.discard(websocket)
            with suppress(Exception):
                await websocket.close(code=1000)

    return app


app = create_app()
