import asyncio
from contextlib import ExitStack
import json
import threading
import time
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from zoj_judge_formats.catalog import CATALOG_DIGEST
from zoj_lsp.main import Admission, AdmissionError, create_app
from zoj_lsp.profiles import configuration_digest
from zoj_lsp.replay import ReplayError, ReplayLedger
from zoj_lsp.settings import Settings
from zoj_lsp_auth import issue_ticket, verify_ticket

ORIGIN = "https://contest.example.test"
SECRET = "contest-lsp-only-secret-" + "x" * 32
NOW = 1800000000


class FakeEngine:
    def __init__(self):
        self.queue, self.sent, self.closed = asyncio.Queue(), [], False

    async def read(self):
        return await self.queue.get()

    async def send(self, message):
        self.sent.append(message)
        if message.get("method") == "initialize":
            await self.queue.put({"jsonrpc": "2.0", "id": message["id"], "result": {
                "capabilities": {"textDocumentSync": 2, "hoverProvider": True}}})
        elif message.get("method") == "textDocument/hover":
            await self.queue.put({"jsonrpc": "2.0", "id": message["id"], "result": {"contents": "int"}})
        elif message.get("method") == "textDocument/didOpen":
            doc = message["params"]["textDocument"]
            await self.queue.put({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics", "params": {
                "uri": doc["uri"], "version": doc["version"], "diagnostics": []}})

    async def close(self):
        self.closed = True
        return True


class FakeRuntime:
    def __init__(self, settings, instance):
        self.engines = []
        self.verified = self.reaped = False

    async def verify_profiles(self, manifest):
        self.verified = True

    async def reap_owned(self):
        self.reaped = True

    async def start(self, profile, sid, image):
        engine = FakeEngine()
        self.engines.append(engine)
        return engine


def token(*, sid=None, subject="account-a", issuer="contest", context="problem-1", profile="cpp17", now=NOW):
    return issue_ticket(issuer=issuer, secret=SECRET, subject=subject, context=context,
        profile_id=profile, session_id=sid or uuid4().hex, origin=ORIGIN,
        catalog_digest=CATALOG_DIGEST, now=now)


def settings(tmp_path, **overrides):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"schemaVersion": 1, "catalogDigest": CATALOG_DIGEST, "profiles": {
        "cpp17": {"qualified": True, "engine": "clangd", "image": "sha256:" + "a" * 64,
                  "configurationDigest": configuration_digest("cpp17"), "qualificationReportSha256": "b" * 64}}}))
    values = dict(enabled=True, issuer_keys={"contest": SECRET}, issuer_origins={"contest": ORIGIN},
                  manifest_path=manifest, state_dir=tmp_path / "state")
    values.update(overrides)
    return Settings(**values)


def auth(websocket, ticket):
    websocket.send_json({"type": "authenticate", "ticket": ticket})
    return websocket.receive_json()


def wait_for_confirmed_cleanup(client, engine):
    deadline = time.monotonic() + 2
    while True:
        response = client.get("/health")
        assert response.status_code == 200
        health = response.json()
        if engine.closed and health["activeSessions"] == health["cleanupPending"] == 0:
            return
        assert time.monotonic() < deadline, (engine.closed, health)
        time.sleep(0.005)


def test_real_websocket_flow_rewrites_initialize_routes_versioned_diagnostics_and_cleans_up(tmp_path):
    app = create_app(settings(tmp_path), runtime_factory=FakeRuntime, wall_clock=lambda: NOW)
    with TestClient(app) as client:
        assert client.get("/health").json()["enabled"] is True
        caps = client.get("/lsp/capabilities", headers={"Origin": ORIGIN})
        assert caps.json()["profiles"] == ["cpp17"] and caps.headers["access-control-allow-origin"] == ORIGIN
        sid = uuid4().hex
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as websocket:
            ready = auth(websocket, token(sid=sid))
            assert ready["type"] == "ready" and ready["sessionId"] == sid
            assert ready["authorizationExpiresAt"] == NOW + 60
            websocket.send_json({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"rootUri": "file:///secret"}})
            assert websocket.receive_json()["id"] == 1
            websocket.send_json({"jsonrpc": "2.0", "method": "initialized"})
            websocket.send_json({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": ready["documentUri"], "version": 1, "languageId": "cpp", "text": "int main() {}"}}})
            assert websocket.receive_json()["params"]["version"] == 1
            websocket.send_json({"jsonrpc": "2.0", "id": 7, "method": "textDocument/hover", "params": {
                "textDocument": {"uri": ready["documentUri"]}, "position": {"line": 0, "character": 1}}})
            assert websocket.receive_json() == {"jsonrpc": "2.0", "id": 7, "result": {"contents": "int"}}
        assert app.state.runtime.engines[0].closed
        assert not app.state.admission.sessions
        assert "file:///secret" not in json.dumps(app.state.runtime.engines[0].sent)


@pytest.mark.parametrize("cleanup_confirmed", [True, False])
def test_dead_analyzer_reports_service_failure_and_releases_only_confirmed_reservation(tmp_path, cleanup_confirmed):
    from types import SimpleNamespace
    from starlette.websockets import WebSocketDisconnect
    from zoj_lsp.runtime import ContainerSession
    class DeadEngine(FakeEngine):
        def __init__(self):
            super().__init__()
            reader = asyncio.StreamReader();reader.feed_eof()
            self.process = SimpleNamespace(stdout=reader)
        async def read(self):
            return await ContainerSession.read(self)
        async def close(self):
            self.closed = True
            return cleanup_confirmed
    class DeadRuntime(FakeRuntime):
        async def start(self, *_):
            engine = DeadEngine();self.engines.append(engine);return engine
    app = create_app(settings(tmp_path, max_sessions=1), runtime_factory=DeadRuntime, wall_clock=lambda: NOW)
    with TestClient(app) as client:
        sid = uuid4().hex
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as websocket:
            assert auth(websocket, token(sid=sid))["type"] == "ready"
            assert websocket.receive_json() == {"type": "unavailable", "reason": "analysis_unavailable"}
            with pytest.raises(WebSocketDisconnect) as failure:websocket.receive_json()
            assert failure.value.code == 1011
        assert app.state.runtime.engines[0].closed
        if cleanup_confirmed:
            assert not app.state.admission.sessions
            assert not app.state.admission.retained_after_cleanup_failure
        else:
            assert set(app.state.admission.sessions) == {sid}
            assert app.state.admission.retained_after_cleanup_failure == {sid}
            assert app.state.admission.sessions[sid].state == "cleanup_pending"
            with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as websocket:
                assert auth(websocket, token())["reason"] == "capacity"
            assert len(app.state.runtime.engines) == 1


def test_replay_is_rejected_after_disconnect_without_allocating_a_second_engine(tmp_path):
    app = create_app(settings(tmp_path), runtime_factory=FakeRuntime, wall_clock=lambda: NOW)
    signed = token()
    with TestClient(app) as client:
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as websocket:
            assert auth(websocket, signed)["type"] == "ready"
        wait_for_confirmed_cleanup(client, app.state.runtime.engines[0])
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as websocket:
            assert auth(websocket, signed) == {"type": "unavailable", "reason": "ticket_reused"}
        assert len(app.state.runtime.engines) == 1


def test_account_admission_is_reserved_before_spawn_and_released_on_disconnect(tmp_path):
    app = create_app(settings(tmp_path, max_account_sessions=1), runtime_factory=FakeRuntime, wall_clock=lambda: NOW)
    second = token()
    with TestClient(app) as client:
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as first:
            assert auth(first, token())["type"] == "ready"
            with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as websocket:
                assert auth(websocket, second) == {"type": "unavailable", "reason": "capacity"}
            assert len(app.state.runtime.engines) == 1
            # TestClient context exit cancels its ASGI scope. Observe the real
            # disconnect cleanup before exiting that scope or opening a new one.
            first.close(code=1000)
            wait_for_confirmed_cleanup(client, app.state.runtime.engines[0])
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as websocket:
            assert auth(websocket, second)["type"] == "ready"
            websocket.close(code=1000)
            wait_for_confirmed_cleanup(client, app.state.runtime.engines[1])


def test_disconnect_keeps_capacity_until_engine_close_is_confirmed(tmp_path):
    class ClosingEngine(FakeEngine):
        def __init__(self):
            super().__init__()
            self.close_started = threading.Event()
            self.allow_close = asyncio.Event()

        async def close(self):
            self.close_started.set()
            await self.allow_close.wait()
            return await super().close()

    class ClosingRuntime(FakeRuntime):
        async def start(self, *_):
            engine = ClosingEngine()
            self.engines.append(engine)
            return engine

    app = create_app(settings(tmp_path, max_account_sessions=1), runtime_factory=ClosingRuntime, wall_clock=lambda: NOW)
    second = token()
    with TestClient(app) as client:
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as first:
            assert auth(first, token())["type"] == "ready"
            engine = app.state.runtime.engines[0]
            first.close(code=1000)
            try:
                assert engine.close_started.wait(timeout=2)
                assert engine.closed is False
                health = client.get("/health").json()
                assert health["activeSessions"] == 1 and health["cleanupPending"] == 0
                with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as rejected:
                    assert auth(rejected, second) == {"type": "unavailable", "reason": "capacity"}
                assert len(app.state.runtime.engines) == 1
            finally:
                client.portal.call(engine.allow_close.set)
            wait_for_confirmed_cleanup(client, engine)
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as accepted:
            assert auth(accepted, second)["type"] == "ready"
            engine = app.state.runtime.engines[1]
            client.portal.call(engine.allow_close.set)
            accepted.close(code=1000)
            wait_for_confirmed_cleanup(client, engine)


def test_lease_expiry_uses_signed_issue_time_not_connection_time_and_is_enforced(tmp_path):
    clock = [NOW + 20]
    app = create_app(settings(tmp_path), runtime_factory=FakeRuntime, wall_clock=lambda: clock[0])
    with TestClient(app) as client:
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as websocket:
            ready = auth(websocket, token(now=NOW))
            assert ready["authorizationLeaseSeconds"] == 40 and ready["authorizationExpiresAt"] == NOW + 60
            clock[0] = NOW + 60
            assert websocket.receive_json() == {"type": "unavailable", "reason": "authorization_expired"}
        assert app.state.runtime.engines[0].closed and not app.state.admission.sessions


def test_allowed_future_clock_skew_cannot_extend_authorization_beyond_sixty_seconds(tmp_path):
    clock = [NOW]
    sid = uuid4().hex
    app = create_app(settings(tmp_path), runtime_factory=FakeRuntime, wall_clock=lambda: clock[0])
    with TestClient(app) as client:
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as websocket:
            ready = auth(websocket, token(sid=sid, now=NOW + 5))
            assert ready["authorizationExpiresAt"] == NOW + 60 and ready["authorizationLeaseSeconds"] == 60
            clock[0] += 30
            websocket.send_json({"type": "renew", "ticket": token(sid=sid, now=clock[0] + 5)})
            renewed = websocket.receive_json()
            assert renewed["authorizationExpiresAt"] == clock[0] + 60


def test_renewal_keeps_process_and_document_identity_but_cannot_change_principal(tmp_path):
    clock = [NOW]
    sid = uuid4().hex
    app = create_app(settings(tmp_path), runtime_factory=FakeRuntime, wall_clock=lambda: clock[0])
    with TestClient(app) as client:
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as websocket:
            auth(websocket, token(sid=sid))
            clock[0] = NOW + 30
            websocket.send_json({"type": "renew", "ticket": token(sid=sid, now=clock[0])})
            renewed = websocket.receive_json()
            assert renewed["type"] == "renewed" and renewed["authorizationExpiresAt"] == NOW + 90
            assert len(app.state.runtime.engines) == 1
            websocket.send_json({"type": "renew", "ticket": token(sid=sid, subject="account-b", now=clock[0])})
            assert websocket.receive_json()["reason"] == "authorization_mismatch"


def test_renewal_does_not_keep_an_idle_editor_allocated(tmp_path):
    mono = [1000.0]
    app = create_app(settings(tmp_path), runtime_factory=FakeRuntime, wall_clock=lambda: NOW,
                     monotonic_clock=lambda: mono[0])
    with TestClient(app) as client:
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as websocket:
            auth(websocket, token())
            mono[0] += 121
            assert websocket.receive_json()["reason"] == "idle"


def test_replay_cache_fails_closed_and_only_prunes_expired_entries(tmp_path):
    async def run():
        cfg = settings(tmp_path, max_replay_entries=8)
        admission = Admission(cfg)
        admission.ledger = ReplayLedger(tmp_path / "nonce-ledger.sqlite3", 8)
        for _ in range(8):
            claims = verify_ticket(token(), {"contest": SECRET}, origin=ORIGIN, now=NOW)
            lease = await admission.take(claims, NOW)
            await admission.release(lease)
        claims = verify_ticket(token(), {"contest": SECRET}, origin=ORIGIN, now=NOW)
        with pytest.raises(AdmissionError, match="capacity"):
            await admission.take(claims, NOW)
        fresh = verify_ticket(token(now=NOW + 36), {"contest": SECRET}, origin=ORIGIN, now=NOW + 36)
        await admission.take(fresh, NOW + 36)
        admission.ledger.close()
    asyncio.run(run())


def test_failed_cleanup_keeps_memory_and_account_reservation(tmp_path):
    async def run():
        admission = Admission(settings(tmp_path))
        admission.ledger = ReplayLedger(tmp_path / "nonce-ledger.sqlite3", 8)
        claims = verify_ticket(token(), {"contest": SECRET}, origin=ORIGIN, now=NOW)
        lease = await admission.take(claims, NOW)
        await admission.release(lease, clean=False)
        assert len(admission.sessions) == 1 and admission.retained_after_cleanup_failure == {claims.session_id}
        admission.ledger.close()
    asyncio.run(run())


def test_unqualified_profiles_never_start_an_engine_and_url_tickets_are_not_accepted(tmp_path):
    app = create_app(settings(tmp_path), runtime_factory=FakeRuntime, wall_clock=lambda: NOW)
    with TestClient(app) as client:
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as websocket:
            assert auth(websocket, token(profile="java21"))["reason"] == "profile_unavailable"
        for path, headers in [("/lsp/ws?ticket=secret", {"Origin": ORIGIN}), ("/lsp/ws", {"Origin": "https://evil.example"})]:
            with pytest.raises(Exception):
                with client.websocket_connect(path, headers=headers):
                    pytest.fail("Untrusted handshake was accepted")
        assert not app.state.runtime.engines


def test_state_volume_lock_refuses_multiple_gateway_processes(tmp_path):
    cfg = Settings(enabled=False, state_dir=tmp_path)
    with TestClient(create_app(cfg, runtime_factory=FakeRuntime)):
        with pytest.raises(RuntimeError, match="Only one LSP"):
            with TestClient(create_app(cfg, runtime_factory=FakeRuntime)):
                pass


def test_disabled_gateway_does_not_inspect_or_start_containers(tmp_path):
    with TestClient(create_app(Settings(state_dir=tmp_path), runtime_factory=FakeRuntime)) as client:
        assert client.get("/lsp/capabilities").json()["profiles"] == []
        assert client.get("/health").json()["enabled"] is False


def test_unauthenticated_connection_slots_are_bounded_before_first_frame(tmp_path):
    app = create_app(settings(tmp_path, max_pending_auth=2), runtime_factory=FakeRuntime, wall_clock=lambda: NOW)
    with TestClient(app) as client:
        with ExitStack() as held:
            held.enter_context(client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}))
            held.enter_context(client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}))
            with pytest.raises(Exception):
                with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}):
                    pytest.fail("Unbounded unauthenticated connection was accepted")
            assert not app.state.runtime.engines
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as websocket:
            assert auth(websocket, token())["type"] == "ready"


@pytest.mark.parametrize("origin", ["https://CONTEST.example.test", "https://contest.example.test:443",
    "https://contest.example.test/", "https://contest.example.test:65536", "https://contest.example.test:0"])
def test_noncanonical_or_invalid_origins_fail_configuration(tmp_path, origin):
    with pytest.raises(ValueError):
        settings(tmp_path, issuer_origins={"contest": origin})


def test_consumed_ticket_stays_consumed_after_gateway_restart(tmp_path):
    cfg = settings(tmp_path)
    signed = token()
    for first in (True, False):
        app = create_app(cfg, runtime_factory=FakeRuntime, wall_clock=lambda: NOW)
        with TestClient(app) as client:
            with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as websocket:
                reply = auth(websocket, signed)
                assert reply["type"] == ("ready" if first else "unavailable")
                if not first:
                    assert reply["reason"] == "ticket_reused" and not app.state.runtime.engines


def test_nonce_persistence_failure_cannot_grant_or_start_a_language_process(tmp_path):
    class FailedLedger:
        def consume(self, *args):
            raise ReplayError("persistence_unavailable")
    app = create_app(settings(tmp_path), runtime_factory=FakeRuntime, wall_clock=lambda: NOW)
    with TestClient(app) as client:
        app.state.admission.ledger = FailedLedger()
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as websocket:
            assert auth(websocket, token()) == {"type": "unavailable", "reason": "persistence_unavailable"}
        assert not app.state.runtime.engines and not app.state.admission.sessions


class WarmEngine(FakeEngine):
    alive = True

    async def send(self, message):
        await super().send(message)
        if message.get("method") == "textDocument/completion":
            await self.queue.put({"jsonrpc": "2.0", "id": message["id"], "result": [{"label": "size"}]})


class WarmRuntime(FakeRuntime):
    async def start(self, profile, sid, image):
        engine = WarmEngine()
        self.engines.append(engine)
        return engine


def wait_warm(client, expect):
    deadline = time.monotonic() + 3
    while True:
        health = client.get("/health").json()
        if expect(health["warm"]):
            return health
        assert time.monotonic() < deadline, health
        time.sleep(.01)


def test_warm_handoff_preserves_public_uri_and_destroys_used_engine(tmp_path):
    conf = settings(tmp_path, warm_profiles={"cpp17": 1}, max_warm_memory_mb=1024, max_sessions=1)
    app = create_app(conf, runtime_factory=WarmRuntime, wall_clock=lambda: NOW)
    with TestClient(app) as client:
        wait_warm(client, lambda x: x["ready"] == {"cpp17": 1})
        first = app.state.runtime.engines[0]
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as ws:
            sid = uuid4().hex
            ready = auth(ws, token(sid=sid))
            uri = ready["documentUri"]
            assert sid in uri
            ws.send_json({"jsonrpc": "2.0", "id": 123, "method": "initialize"})
            assert ws.receive_json()["id"] == 123
            ws.send_json({"jsonrpc": "2.0", "method": "initialized"})
            ws.send_json({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": uri, "version": 0, "languageId": "cpp", "text": "int private_symbol;"}}})
            assert ws.receive_json()["params"] == {"uri": uri, "version": 0, "diagnostics": []}
            assert first.sent[-1]["params"]["textDocument"]["uri"] != uri
            assert first.sent[-1]["params"]["textDocument"]["version"] == 1
            methods = [msg["method"] for msg in first.sent]
            assert methods.count("initialize") == methods.count("initialized") == 1
            assert methods.count("textDocument/didOpen") == 2
            wait_warm(client, lambda x: x["hits"] == 1 and x["ready"] == {"cpp17": 1})
            with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as extra:
                assert auth(extra, token())["reason"] == "capacity"
        wait_for_confirmed_cleanup(client, first)
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as ws:
            assert auth(ws, token())["type"] == "ready"
            assert "private_symbol" not in json.dumps(app.state.runtime.engines[1].sent)
        assert client.get("/health").json()["warm"]["hits"] == 2
    assert all(e.closed for e in app.state.runtime.engines)


def test_warmup_requires_qualified_profile_and_separate_budget(tmp_path):
    with pytest.raises(ValueError, match="qualified"):
        create_app(settings(tmp_path, warm_profiles={"cpp20": 1}, max_warm_memory_mb=1024))
    with pytest.raises(ValueError, match="reserve"):
        create_app(settings(tmp_path, warm_profiles={"cpp17": 2}, max_warm_memory_mb=1024))


def test_closed_prepared_engine_falls_back_and_is_cleaned(tmp_path):
    conf = settings(tmp_path, warm_profiles={"cpp17": 1}, max_warm_memory_mb=1024)
    app = create_app(conf, runtime_factory=WarmRuntime, wall_clock=lambda: NOW)
    with TestClient(app) as client:
        wait_warm(client, lambda x: bool(x["ready"]))
        first = app.state.runtime.engines[0]
        first.alive = False
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as ws:
            assert auth(ws, token())["type"] == "ready"
            assert client.get("/health").json()["warm"]["misses"] == 1
    assert first.closed


def test_warmup_failure_keeps_unclean_slot_blocked_and_allows_cold_start(tmp_path):
    class BrokenEngine(WarmEngine):
        async def read(self):
            raise OSError("unavailable")

        async def close(self):
            return False

    class Runtime(WarmRuntime):
        async def start(self, profile, sid, image):
            if self.engines:
                return await super().start(profile, sid, image)
            engine = BrokenEngine()
            self.engines.append(engine)
            return engine

    conf = settings(tmp_path, warm_profiles={"cpp17": 1}, max_warm_memory_mb=1024)
    app = create_app(conf, runtime_factory=Runtime, wall_clock=lambda: NOW)
    with TestClient(app) as client:
        h = wait_warm(client, lambda x: x["cleanupPending"] == 1)
        assert h["cleanupPending"] == h["warm"]["failures"] == 1
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as ws:
            assert auth(ws, token())["type"] == "ready"
            assert len(app.state.runtime.engines) == 2
            assert client.get("/health").json()["warm"]["misses"] == 1


def test_warmup_cancellation_closes_unready_analyzer(tmp_path):
    conf = settings(tmp_path, warm_profiles={"cpp17": 1}, max_warm_memory_mb=1024)
    app = create_app(conf, runtime_factory=FakeRuntime, wall_clock=lambda: NOW)
    with TestClient(app) as client:
        assert client.get("/health").json()["warm"]["ready"] == {}
        assert app.state.runtime.engines
    assert all(e.closed for e in app.state.runtime.engines)


def engine_settings(tmp_path, keys, **options):
    from zoj_lsp.profiles import REGISTRY
    conf = settings(tmp_path, **options)
    conf.manifest_path.write_text(json.dumps({
        "schemaVersion": 1, "catalogDigest": CATALOG_DIGEST, "profiles": {
            key: {"qualified": True, "engine": REGISTRY[key].engine, "image": "sha256:" + "a" * 64,
                  "configurationDigest": configuration_digest(key), "qualificationReportSha256": "b" * 64}
            for key in keys}}))
    return conf


class PoolRuntime(FakeRuntime):
    async def start(self, profile, sid, image, *, peers=()):
        from zoj_lsp.warmup import PROBES

        class Engine(FakeEngine):
            alive = True

            async def send(self, message):
                await super().send(message)
                if message.get("method") == "textDocument/completion":
                    await self.queue.put({"jsonrpc": "2.0", "id": message["id"],
                                          "result": [{"label": PROBES[profile.language_id][1]}]})

        engine = Engine()
        engine.seed, engine.peers = profile.id, peers
        self.engines.append(engine)
        return engine


@pytest.mark.parametrize("family,seed,target,language", [
    ("clangd", "cpp17", "c99", "c"),
    ("clangd", "cpp17", "cpp23", "cpp"),
    ("pyright", "python313", "pypy3", "python"),
])
def test_engine_handoff_uses_target_workspace_and_fresh_refill(tmp_path, family, seed, target, language):
    conf = engine_settings(tmp_path, (seed, target), warm_engines={family: 1}, max_warm_memory_mb=1024)
    app = create_app(conf, runtime_factory=PoolRuntime, wall_clock=lambda: NOW)
    with TestClient(app) as client:
        wait_warm(client, lambda w: w["ready"] == {seed: 1})
        first = app.state.runtime.engines[0]
        assert first.seed == seed and set(first.peers) == {seed, target}
        roots = {f["name"]: f["uri"] for f in first.sent[0]["params"]["workspaceFolders"]}
        assert roots[seed] != roots[target]
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as ws:
            sid = uuid4().hex
            response = auth(ws, token(sid=sid, profile=target))
            uri = response["documentUri"]
            assert sid in uri and response["profileId"] == target
            ws.send_json({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            assert ws.receive_json()["id"] == 1
            ws.send_json({"jsonrpc": "2.0", "method": "initialized"})
            ws.send_json({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": uri, "version": 1, "languageId": language, "text": "privateValue"}}})
            assert ws.receive_json()["params"] == {"uri": uri, "version": 1, "diagnostics": []}
            assert first.sent[-1]["params"]["textDocument"]["uri"].startswith(roots[target] + "/")
            h = wait_warm(client, lambda w: w["ready"] == {target: 1})
            assert h["warm"]["engineHits"] == {family: 1}
            assert "privateValue" not in json.dumps(app.state.runtime.engines[1].sent)
        wait_for_confirmed_cleanup(client, first)
    assert all(e.closed for e in app.state.runtime.engines)


def test_sdk_switch_replaces_idle_slot_without_lending_wrong_jdk(tmp_path):
    conf = engine_settings(tmp_path, ("java21", "java8"), warm_engines={"jdtls": 1}, max_warm_memory_mb=1536)
    app = create_app(conf, runtime_factory=PoolRuntime, wall_clock=lambda: NOW)
    with TestClient(app) as client:
        wait_warm(client, lambda w: w["ready"] == {"java21": 1})
        original = app.state.runtime.engines[0]
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as ws:
            assert auth(ws, token(profile="java8"))["type"] == "ready"
            h = wait_warm(client, lambda w: w["ready"] == {"java8": 1})
            assert original.closed and h["warm"]["misses"] == 1
            assert [e.seed for e in app.state.runtime.engines] == ["java21", "java8", "java8"]
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as ws:
            assert auth(ws, token(profile="java8"))["type"] == "ready"
            assert client.get("/health").json()["warm"]["hits"] == 1


def test_engine_pool_rejects_incompatible_limits_and_manifests(tmp_path):
    with pytest.raises(ValueError, match="either"):
        settings(tmp_path, warm_profiles={"cpp17": 1}, warm_engines={"clangd": 1})
    with pytest.raises(ValueError, match="qualified"):
        create_app(settings(tmp_path, warm_engines={"pyright": 1}, max_warm_memory_mb=512))
    with pytest.raises(ValueError, match="reserve"):
        create_app(settings(tmp_path, warm_engines={"clangd": 2}, max_warm_memory_mb=1024))
    conf = engine_settings(tmp_path, ("cpp17", "cpp23"), warm_engines={"clangd": 1}, max_warm_memory_mb=1024)
    data = json.loads(conf.manifest_path.read_text())
    data["profiles"]["cpp23"]["image"] = "sha256:" + "c" * 64
    conf.manifest_path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="identical"):
        create_app(conf)


def test_java_extra_slot_follows_demand_without_evicting_only_jdk():
    from types import SimpleNamespace
    from zoj_lsp.warmup import WarmPool
    keys = ("java8", "java17", "java21", "java25")
    pool = WarmPool(Settings.model_construct(enabled=True, warm_engines={"jdtls": 5}, max_warm_memory_mb=7680),
                    {key: {"image": "same"} for key in keys})
    for slot in pool.slots:
        if slot.profile_id != "java8":
            slot.ready = (SimpleNamespace(alive=True), None, None)
    assert pool.take("java8", uuid4().hex) is None
    assert [s.profile_id for s in pool.slots if s.replacement] == ["java21"]
    assert pool.take("java8", uuid4().hex) is None
    assert [s.replacement for s in pool.slots if s.replacement] == ["java8"]


def test_combined_budget_credits_warm_handoff_and_pauses_refill(tmp_path):
    conf = engine_settings(tmp_path, ("cpp17", "c99"), warm_engines={"clangd": 1},
                           max_warm_memory_mb=1024, max_reserved_memory_mb=1024, combined_memory_mb=1024)
    app = create_app(conf, runtime_factory=PoolRuntime, wall_clock=lambda: NOW)
    with TestClient(app) as client:
        wait_warm(client, lambda w: w["reservedMiB"] == 1024 and w["ready"])
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as ws:
            assert auth(ws, token(profile="c99"))["type"] == "ready"
            warm = client.get("/health").json()["warm"]
            assert warm["activeMiB"] == 1024 and warm["reservedMiB"] == warm["retirements"] == 0
            assert len(app.state.runtime.engines) == 1
        wait_warm(client, lambda w: w["activeMiB"] == 0 and w["ready"] == {"c99": 1})
        assert app.state.runtime.engines[0].closed


def test_combined_budget_retires_idle_before_cold_spawn_and_restores_it(tmp_path):
    class Runtime(PoolRuntime):
        async def start(self, profile, sid, image, **kwargs):
            if self.engines:
                assert self.engines[-1].closed
            return await super().start(profile, sid, image, **kwargs)

    conf = engine_settings(tmp_path, ("cpp17", "java21"), warm_engines={"jdtls": 1},
                           max_warm_memory_mb=1536, max_reserved_memory_mb=1536, combined_memory_mb=1536)
    app = create_app(conf, runtime_factory=Runtime, wall_clock=lambda: NOW)
    with TestClient(app) as client:
        wait_warm(client, lambda w: w["ready"] == {"java21": 1})
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as ws:
            assert auth(ws, token())["type"] == "ready"
            warm = client.get("/health").json()["warm"]
            assert warm["retirements"] == 1 and warm["reservedMiB"] == warm["failures"] == 0
        wait_warm(client, lambda w: w["ready"] == {"java21": 1})
        assert [e.seed for e in app.state.runtime.engines] == ["java21", "cpp17", "java21"]


def test_combined_budget_rejects_cold_spawn_when_retirement_unconfirmed(tmp_path):
    class Runtime(PoolRuntime):
        async def start(self, *args, **kwargs):
            engine = await super().start(*args, **kwargs)

            async def unconfirmed():
                return False

            engine.close = unconfirmed
            return engine

    conf = engine_settings(tmp_path, ("cpp17", "java21"), warm_engines={"jdtls": 1},
                           max_warm_memory_mb=1536, max_reserved_memory_mb=1536, combined_memory_mb=1536)
    app = create_app(conf, runtime_factory=Runtime, wall_clock=lambda: NOW)
    with TestClient(app) as client:
        wait_warm(client, lambda w: w["ready"] == {"java21": 1})
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as ws:
            assert auth(ws, token())["reason"] == "analysis_unavailable"
        wait_warm(client, lambda w: w["reservedMiB"] == 1536 and w["cleanupPending"] == 1)
        assert len(app.state.runtime.engines) == 1


def test_admin_snapshot_is_private_and_tracks_lifetime_without_credentials(tmp_path):
    secret = "independent-read-key-" + "y" * 32
    clock = [10.0]
    app = create_app(settings(tmp_path, monitor_secret=secret), runtime_factory=FakeRuntime,
                     wall_clock=lambda: NOW, monotonic_clock=lambda: clock[0])
    path = "/api/internal/admin/lsp"
    headers = {"Authorization": "Bearer " + secret}
    with TestClient(app) as client:
        assert client.get(path).status_code == 403
        assert client.get(path, headers={"Authorization": "Bearer " + SECRET}).status_code == 403
        sid = uuid4().hex
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as ws:
            ready = auth(ws, token(sid=sid))
            assert ready["type"] == "ready"
            clock[0] += 8
            response = client.get(path, headers=headers)
            assert response.headers["cache-control"] == "private, no-store"
            for value in (sid, "account-a", "problem-1", SECRET, secret, "file:///"):
                assert value not in response.text
            info = response.json()["data"]
            row, = info["sessions"]
            assert row == {"id": row["id"], "state": "active", "memory_mib": 1024, "warm": False,
                           "age_seconds": 8, "idle_seconds": 8, "engine": "clangd", "profile": "cpp17",
                           "service": "contest"}
            assert info["engines"][0]["target"] == 0
            ws.send_json({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            assert ws.receive_json()["id"] == 1
            ws.send_json({"jsonrpc": "2.0", "method": "initialized"})
            ws.send_json({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": ready["documentUri"], "version": 1, "languageId": "cpp", "text": "int foo;"}}})
            ws.receive_json()
            clock[0] += 1
            updated, = client.get(path, headers=headers).json()["data"]["sessions"]
            assert updated["age_seconds"] == 9 and updated["idle_seconds"] == 1 and updated["id"] == row["id"]
            assert "sessions" not in client.get("/health").json()
        wait_for_confirmed_cleanup(client, app.state.runtime.engines[0])
        assert client.get(path, headers=headers).json()["data"]["sessions"] == []
    with TestClient(create_app(settings(tmp_path), runtime_factory=FakeRuntime)) as client:
        assert client.get(path, headers=headers).status_code == 403
    with pytest.raises(ValueError):
        settings(tmp_path, monitor_secret=SECRET)


def test_fifo_waiting_reclaims_oldest_at_forty_idle_seconds(tmp_path):
    mono = [0.0]
    app = create_app(settings(tmp_path, max_sessions=2, max_waiting=2), runtime_factory=FakeRuntime,
                     wall_clock=lambda: NOW, monotonic_clock=lambda: mono[0])
    with TestClient(app) as client, ExitStack() as stack:
        def join(subject):
            ws = stack.enter_context(client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}))
            ws.send_json({"type": "authenticate", "ticket": token(subject=subject), "queue": True})
            return ws, ws.receive_json()
        oldest, ready = join("first")
        assert ready["type"] == "ready"
        mono[0] = 2
        second, ready = join("second")
        assert ready["type"] == "ready"
        mono[0] = 39.999
        head, queued = join("third")
        assert queued["type"] == "queued" and queued["position"] == 1
        assert queued["estimateSeconds"] == 5
        tail, queued = join("fourth")
        assert queued["position"] == 2 and len(app.state.runtime.engines) == 2
        assert join("fifth")[1]["reason"] == "capacity"
        assert not app.state.admission.reclaimed
        mono[0] = 40
        assert oldest.receive_json()["reason"] == "reclaimed"
        assert head.receive_json()["type"] == "ready"
        assert tail.receive_json()["position"] == 1
        assert app.state.runtime.engines[0].closed and not app.state.runtime.engines[1].closed
        second.close()
        assert tail.receive_json()["type"] == "ready"
        assert not app.state.admission.waiting and app.state.admission.reclaimed == 1


def test_waiting_renewal_disconnect_timeout_and_replay(tmp_path):
    mono, wall = [0], [NOW]
    app = create_app(settings(tmp_path, max_sessions=1, max_wait_seconds=90), runtime_factory=FakeRuntime,
                     wall_clock=lambda: wall[0], monotonic_clock=lambda: mono[0])
    with TestClient(app) as client, client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as first:
        assert auth(first, token())["type"] == "ready"
        sid = uuid4().hex
        ticket = token(sid=sid, subject="waiting")
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as ws:
            ws.send_json({"type": "authenticate", "ticket": ticket, "queue": True})
            assert ws.receive_json()["position"] == 1
            wall[0] += 25
            ws.send_json({"type": "renew", "ticket": token(sid=sid, subject="waiting", now=wall[0])})
            assert ws.receive_json()["type"] == "renewed"
        assert not app.state.admission.waiting
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as ws:
            ws.send_json({"type": "authenticate", "ticket": ticket, "queue": True})
            assert ws.receive_json()["type"] == "unavailable"
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as ws:
            ws.send_json({"type": "authenticate", "ticket": token(now=wall[0]), "queue": True})
            assert ws.receive_json()["position"] == 1
            mono[0] = 90
            assert ws.receive_json()["reason"] == "queue_timeout"
        assert not app.state.admission.waiting and app.state.admission.reclaimed == 0


def test_reclaim_requires_a_waiter_and_updates_eta(tmp_path):
    mono = [0.0]
    app = create_app(settings(tmp_path, max_sessions=1, monitor_secret="m" * 40),
                     runtime_factory=FakeRuntime, wall_clock=lambda: NOW, monotonic_clock=lambda: mono[0])
    with TestClient(app) as client, client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as first:
        assert auth(first, token())["type"] == "ready"
        with client.websocket_connect("/lsp/ws", headers={"Origin": ORIGIN}) as waiting:
            waiting.send_json({"type": "authenticate", "ticket": token(subject="other"), "queue": True})
            eta = waiting.receive_json()
            assert eta["position"] == 1 and eta["estimateSeconds"] == 45
        deadline = time.monotonic() + 2
        while app.state.admission.waiting:
            assert time.monotonic() < deadline
            time.sleep(.01)
        mono[0] = 41
        time.sleep(.3)
        data = client.get("/api/internal/admin/lsp", headers={"Authorization": "Bearer " + "m" * 40}).json()["data"]
        assert data["idle_limit_seconds"] == 120 and data["reclaim_idle_seconds"] == 40
        assert data["reclaimed"] == 0 and data["sessions"][0]["state"] == "active"
