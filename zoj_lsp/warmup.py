"""Bounded single-use analyzers. No browser input is ever returned to this pool."""
import asyncio
from collections import Counter
from dataclasses import dataclass, field
import logging
from uuid import uuid4

from .profiles import REGISTRY
from .protocol import PeerPolicy, ProtocolError
from .runtime import RuntimeUnavailable

log = logging.getLogger(__name__)

# Only fixed, trusted snippets. Force the SDK to load before reporting readiness.
PROBES = {
    "c": ("#include <stdio.h>\nint main(){ print", "printf"),
    "cpp": ("#include <vector>\nint main(){ std::vector<int> v; v.si", "size"),
    "python": ("import math\nmath.sq", "sqrt"),
    "java": ("public class Main { public static void main(String[] args) { "
             "java.util.ArrayList<Integer> a = new java.util.ArrayList<>(); a.addA", "addAll"),
    "kotlin": ("fun main() { val a = mutableListOf<Int>(); a.addA", "addAll"),
}


async def prime(engine, policy):
    """Exercise the same checked initialization, callbacks and synchronization as a client."""
    async def send(method, params, *, request=False):
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if request:
            message["id"] = 1
        forward, _ = policy.from_client(message)
        await engine.send(forward)
        if request:
            while True:
                reply, callback = policy.from_server(await engine.read())
                if callback is not None:
                    await engine.send(callback)
                if reply is not None and reply.get("id") == 1:
                    return reply.get("result")

    result = await send("initialize", {}, request=True)
    if not policy.initialized:
        raise RuntimeUnavailable("Analyzer initialization failed")
    await send("initialized", {})
    language = policy.profile.language_id
    text, target = PROBES[language]
    position = {"line": text.count("\n"), "character": len(text.split("\n")[-1])}
    if language in ("java", "cpp", "c", "kotlin"):
        text += " }}" if language == "java" else " }"
    doc = {"uri": policy.document.uri}
    await send("textDocument/didOpen", {"textDocument": dict(doc, languageId=language, text=text, version=0)})
    for _ in range(30):
        reply = await send("textDocument/completion", {"textDocument": doc, "position": position}, request=True)
        items = reply.get("items", []) if isinstance(reply, dict) else reply
        if any(target in item.get("label", "") for item in items or [] if isinstance(item, dict)):
            await send("textDocument/didClose", {"textDocument": doc})
            return result
        await asyncio.sleep(.5)
    raise RuntimeUnavailable("Analyzer did not return the expected SDK symbol")


@dataclass
class Slot:
    profile_id: str
    ready: tuple | None = None
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    blocked: bool = False


class WarmPool:
    def __init__(self, settings, manifest):
        self.settings, self.manifest = settings, manifest
        self.slots = []
        self.tasks = []
        self.preparing = set()
        self.stopping = False
        self.parallel = asyncio.Semaphore(settings.warm_parallelism)
        self.hits = self.misses = self.failures = 0
        if not settings.enabled:
            return
        for name, count in settings.warm_profiles.items():
            if name not in manifest or REGISTRY[name].language_id not in PROBES or not 1 <= count <= 16:
                raise ValueError("Warm profiles must be qualified and have a supported probe")
            self.slots.extend(Slot(name) for _ in range(count))
        if sum(REGISTRY[s.profile_id].memory_mb for s in self.slots) > settings.max_warm_memory_mb:
            raise ValueError("Warm reservations exceed the separate reserve")

    def start(self, runtime):
        self.tasks = [asyncio.create_task(self._maintain(slot, runtime)) for slot in self.slots]

    def take(self, profile_id, session_id):
        # There is no await between admission and transferring exclusive ownership.
        for slot in self.slots:
            if slot.profile_id != profile_id or not slot.ready or self.stopping:
                continue
            engine, policy, result = slot.ready
            if not engine.alive:
                slot.wake.set()
                continue
            policy.bind_prepared(session_id, result)
            slot.ready = None
            slot.wake.set()
            self.hits += 1
            return engine, policy
        self.misses += 1
        return None

    def status(self):
        return {"ready": dict(Counter(s.profile_id for s in self.slots if s.ready)),
                "hits": self.hits, "misses": self.misses, "failures": self.failures,
                "cleanupPending": sum(s.blocked for s in self.slots)}

    async def stop(self):
        self.stopping = True
        for slot in self.slots:
            slot.wake.set()
        for task in self.preparing:
            task.cancel()
        await asyncio.gather(*self.tasks)

    async def _maintain(self, slot, runtime):
        profile = REGISTRY[slot.profile_id]
        image = self.manifest[slot.profile_id]["image"]
        delay = 5
        while not self.stopping:
            engine = None
            slot.wake.clear()
            try:
                async with self.parallel:
                    if self.stopping:
                        return
                    sid = uuid4().hex
                    policy = PeerPolicy(profile, sid, max_pending=self.settings.max_pending_requests,
                                        request_timeout=self.settings.request_timeout_seconds)
                    engine = await runtime.start(profile, sid, image)
                    if self.stopping:
                        return
                    task = asyncio.create_task(prime(engine, policy))
                    self.preparing.add(task)
                    try:
                        result = await asyncio.wait_for(task, 75)
                    except asyncio.CancelledError:
                        if self.stopping:
                            return
                        raise
                    finally:
                        self.preparing.discard(task)
                slot.ready = (engine, policy, result)
                while not slot.wake.is_set() and engine.alive:
                    try:
                        await asyncio.wait_for(slot.wake.wait(), 1)
                    except asyncio.TimeoutError:
                        pass
                if slot.ready is None:  # taken by one authenticated connection
                    engine = None
                    delay = 5
                    continue
                if not self.stopping:
                    raise RuntimeUnavailable("Prepared analyzer exited")
            except (ProtocolError, OSError, asyncio.TimeoutError, RuntimeError) as error:
                self.failures += 1
                log.warning("Warmup failed for %s (%s)", profile.id, type(error).__name__)
            finally:
                slot.ready = None
                if engine is not None:
                    try:
                        slot.blocked = not await engine.close()
                    except (OSError, RuntimeError, asyncio.TimeoutError):
                        slot.blocked = True
            if self.stopping or slot.blocked:
                return  # Never replace a container whose removal could not be confirmed.
            slot.wake.clear()
            try:
                await asyncio.wait_for(slot.wake.wait(), delay)
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, 300)
