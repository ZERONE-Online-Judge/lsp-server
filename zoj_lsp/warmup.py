"""Bounded single-use analyzers. No browser input is ever returned to this pool."""
import asyncio
from collections import Counter
from dataclasses import dataclass, field
import logging
from uuid import uuid4

from .profiles import REGISTRY
from .protocol import PeerPolicy, ProtocolError
from .runtime import RuntimeUnavailable
from .server_entrypoint import MULTI_ROOT

log = logging.getLogger(__name__)

# Only fixed, trusted snippets. Force the SDK to load before reporting readiness.
PROBES = {
    "c": ("#include <stdio.h>\nint main(){ print", "printf"),
    "cpp": ("#include <vector>\nint main(){ std::vector<int> v; v.si", "size"),
    "python": ("import math\nmath.sq", "sqrt"),
    "java": ("public class Main { public static void main(String[] args) { "
             "java.util.ArrayList<Integer> a = new java.util.ArrayList<>(); a.addA", "addAll"),
    "csharp": ("using System.Collections.Generic; class Program { static void Main() { "
               "var items = new List<int>(); items.AddR", "AddRange"),
    "go": ('package main\nimport "strings"\nfunc main() { strings.HasP', "HasPrefix"),
    "rust": ("fn main() { let mut items = std::collections::VecDeque::<i32>::new(); items.push_b", "push_back"),
    "typescript": ("Math.sq", "sqrt"),
    "javascript": ("Math.sq", "sqrt"),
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
    if language in ("java", "cpp", "c", "kotlin", "csharp", "go", "rust"):
        text += " }}" if language in ("java", "csharp") else " }"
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
    peers: tuple[str, ...] = ()
    replacement: str | None = None
    last_used: int = 0
    reserved: bool = False
    retiring: bool = False
    probe: asyncio.Task | None = None

    @property
    def memory_mb(self):
        return REGISTRY[self.profile_id].memory_mb if self.reserved else 0


# SDKs tied to process startup rotate their initial versions, then follow demand.
SEEDS = {
    "clangd": ("cpp17", "cpp20", "c11", "cpp23", "cpp14", "c99", "c17"),
    "pyright": ("python313", "python311", "pypy3", "python314"),
    "jdtls": ("java21", "java17", "java8", "java25"),
    "kotlin": ("kotlin24", "kotlin"),
    "typescript": ("typescript", "javascript"),
}


class WarmPool:
    def __init__(self, settings, manifest, active_memory=lambda: 0):
        self.active_memory = active_memory
        self.capacity_changed = asyncio.Event()
        self.retirements = 0
        self.settings, self.manifest = settings, manifest
        self.slots = []
        self.tasks = []
        self.preparing = set()
        self.stopping = False
        self.parallel = asyncio.Semaphore(settings.warm_parallelism)
        self.hits = self.misses = self.failures = 0
        self.by_engine = {}
        self.engine_hits = Counter()
        self.engine_misses = Counter()
        if not settings.enabled:
            return
        for name, count in settings.warm_profiles.items():
            if name not in manifest or REGISTRY[name].language_id not in PROBES or not 1 <= count <= 16:
                raise ValueError("Warm profiles must be qualified and have a supported probe")
            self.slots.extend(Slot(name) for _ in range(count))
        for engine, count in settings.warm_engines.items():
            names = [key for key in manifest if REGISTRY[key].engine == engine]
            if not names or not 1 <= count <= 16:
                raise ValueError("Warm engines require qualified profiles and a bounded target")
            if len({(manifest[k]["image"], REGISTRY[k].memory_mb, REGISTRY[k].cpu, REGISTRY[k].pids,
                     REGISTRY[k].workspace_mb, REGISTRY[k].temporary_mb, REGISTRY[k].open_files)
                    for k in names}) != 1:
                raise ValueError("Engine pool requires identical images and resource limits")
            seeds = [key for key in SEEDS.get(engine, ()) if key in names] or names
            peers = tuple(names) if engine in MULTI_ROOT else ()
            self.by_engine[engine] = [Slot(seeds[i % len(seeds)], peers=peers, last_used=-i)
                                      for i in range(count)]
        # Start the first worker of each engine before filling deeper reserves.
        for i in range(max(settings.warm_engines.values(), default=0)):
            self.slots.extend(group[i] for group in self.by_engine.values() if i < len(group))
        if sum(REGISTRY[s.profile_id].memory_mb for s in self.slots) > settings.max_warm_memory_mb:
            raise ValueError("Warm reservations exceed the separate reserve")

    def start(self, runtime):
        self.tasks = [asyncio.create_task(self._maintain(slot, runtime)) for slot in self.slots]

    def take(self, profile_id, session_id):
        # There is no await between admission and transferring exclusive ownership.
        if self.stopping or profile_id not in self.manifest:
            return None
        family = REGISTRY[profile_id].engine
        group = self.by_engine.get(family, [])
        candidates = sorted(group or self.slots, key=lambda s: s.profile_id != profile_id)
        for slot in candidates:
            if not slot.ready or slot.retiring or slot.replacement or (
                    slot.profile_id != profile_id and profile_id not in slot.peers):
                continue
            engine, policy, result = slot.ready
            if not engine.alive:
                slot.wake.set()
                continue
            policy.bind_prepared(session_id, result, profile_id)
            slot.ready = None
            slot.reserved = False  # admission now owns the same reservation
            self.capacity_changed.set()
            slot.profile_id = profile_id
            slot.last_used = self.hits + self.misses + 1
            slot.wake.set()
            self.hits += 1
            self.engine_hits[family] += 1
            return engine, policy
        self.misses += 1
        self.engine_misses[family] += 1
        # A running JVM cannot change JDK. Let this request start cold and
        # replace one unused worker for the next request. Never evict a lease.
        idle = [s for s in group if s.ready and not s.retiring and not s.replacement and not s.peers]
        planned = Counter(s.replacement or s.profile_id for s in group if not s.blocked)
        # Keep one worker per represented SDK if possible. Surplus workers
        # can follow repeated misses while the first replacement is starting.
        spare = [s for s in idle if s.profile_id != profile_id and planned[s.profile_id] > 1]
        if spare or (idle and not planned[profile_id]):
            slot = min(spare or idle, key=lambda s: s.last_used)
            slot.last_used = self.hits + self.misses
            slot.replacement = profile_id
            slot.wake.set()
        return None

    def _excess(self, extra=0):
        cap = self.settings.combined_memory_mb
        if not cap:
            return 0
        return max(0, self.active_memory() + sum(s.memory_mb for s in self.slots) + extra - cap)

    async def make_room(self):
        # Multiple simultaneous misses see the same admitted leases. Charge
        # retiring workers until cleanup succeeds, but never evict them twice.
        while excess := self._excess():
            if self.stopping:
                raise RuntimeUnavailable("Pool stopping")
            required = excess - sum(s.memory_mb for s in self.slots if s.retiring)
            eligible = [s for s in self.slots if s.reserved and not s.retiring and not s.blocked]
            for slot in sorted(eligible, key=lambda s: (s.ready is None, s.last_used, -s.memory_mb)):
                if required <= 0:
                    break
                required -= slot.memory_mb
                slot.retiring = True
                self.retirements += 1
                slot.wake.set()
                if slot.probe is not None:
                    slot.probe.cancel()
            if required > 0:
                raise RuntimeUnavailable("Insufficient confirmed analysis capacity")
            self.capacity_changed.clear()
            await self.capacity_changed.wait()

    def status(self):
        ready = [s for s in self.slots if s.ready and not s.retiring and not s.replacement and s.ready[0].alive]
        return {"ready": dict(Counter(s.profile_id for s in ready)),
                "engineReady": dict(Counter(REGISTRY[s.profile_id].engine for s in ready)),
                "reservedMiB": sum(s.memory_mb for s in self.slots),
                "activeMiB": self.active_memory(), "retirements": self.retirements,
                "engineHits": dict(self.engine_hits), "engineMisses": dict(self.engine_misses),
                "hits": self.hits, "misses": self.misses, "failures": self.failures,
                "cleanupPending": sum(s.blocked for s in self.slots)}

    async def stop(self):
        self.stopping = True
        self.capacity_changed.set()
        for slot in self.slots:
            slot.wake.set()
        for task in self.preparing:
            task.cancel()
        await asyncio.gather(*self.tasks)

    async def _maintain(self, slot, runtime):
        delay = 5
        while not self.stopping and not slot.blocked:
            profile = REGISTRY[slot.profile_id]
            image = self.manifest[slot.profile_id]["image"]
            engine = None
            slot.wake.clear()
            if self._excess(profile.memory_mb):
                self.capacity_changed.clear()
                await self.capacity_changed.wait()
                continue
            try:
                async with self.parallel:
                    if self.stopping:
                        return
                    if self._excess(profile.memory_mb):
                        continue
                    slot.reserved = True
                    sid = uuid4().hex
                    policy = PeerPolicy(profile, sid, max_pending=self.settings.max_pending_requests,
                                        request_timeout=self.settings.request_timeout_seconds, peers=slot.peers)
                    if slot.peers:
                        engine = await runtime.start(profile, sid, image, peers=slot.peers)
                    else:
                        engine = await runtime.start(profile, sid, image)
                    if self.stopping:
                        return
                    if slot.retiring:
                        continue
                    task = slot.probe = asyncio.create_task(prime(engine, policy))
                    self.preparing.add(task)
                    try:
                        result = await asyncio.wait_for(task, 75)
                    except asyncio.CancelledError:
                        if self.stopping:
                            return
                        if slot.retiring:
                            continue
                        raise
                    finally:
                        slot.probe = None
                        self.preparing.discard(task)
                if slot.retiring:
                    continue
                slot.ready = (engine, policy, result)
                while not slot.wake.is_set() and engine.alive:
                    try:
                        await asyncio.wait_for(slot.wake.wait(), 1)
                    except asyncio.TimeoutError:
                        pass
                if slot.ready is None:  # taken by one authenticated connection
                    engine = None
                    delay = 5
                    # Let a burst of authenticated leases settle before
                    # spawning replacements that may immediately be retired.
                    if self.settings.combined_memory_mb:
                        await asyncio.sleep(.75)
                    continue
                if not self.stopping and not slot.replacement and not slot.retiring:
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
                if slot.reserved:
                    slot.reserved = slot.blocked
                    self.capacity_changed.set()
                retired, slot.retiring = slot.retiring, False
            if self.stopping or slot.blocked:
                return  # Never replace a container whose removal could not be confirmed.
            if retired and not slot.replacement:
                delay = 5
                continue
            if slot.replacement:
                slot.profile_id, slot.replacement = slot.replacement, None
                delay = 5
                continue
            slot.wake.clear()
            try:
                await asyncio.wait_for(slot.wake.wait(), delay)
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, 300)
