"""Bounded Docker-client lifetimes; Docker itself is never invoked here."""
import asyncio
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from zoj_lsp.profiles import REGISTRY
from zoj_lsp.protocol import MAX_MESSAGE_BYTES
from zoj_lsp.runtime import DockerRuntime, RuntimeUnavailable
from zoj_lsp.settings import Settings


async def until(predicate):
    async def observe():
        while not predicate():
            await asyncio.sleep(0)
    await asyncio.wait_for(observe(), 2)


class FakeOutput:
    def __init__(self, process, payload):
        self.process, self.payload = process, payload
        self.position = 0

    async def read(self, size):
        if self.process.killed:
            return b""
        await self.process.read_allowed.wait()
        if self.process.fault == "read":
            raise OSError("private details must not be exposed")
        part = self.payload[self.position:self.position + size]
        self.position += len(part)
        return part


class FakeProcess:
    def __init__(self, controller, kind, fault=None):
        self.controller, self.kind, self.fault = controller, kind, fault
        self.returncode = None
        self.killed = 0
        self.waits = 0
        self.read_allowed, self.reap_allowed = asyncio.Event(), asyncio.Event()
        self.reap_allowed.set()
        if not controller.block:
            self.read_allowed.set()
        payload = b"x" * (MAX_MESSAGE_BYTES + 1) if fault == "oversize" else b"metadata"
        self.stdout = FakeOutput(self, payload)
        self.stderr = asyncio.StreamReader();self.stderr.feed_eof()
        self.stdin = SimpleNamespace(close=lambda: None)

    def kill(self):
        self.killed += 1

    async def wait(self):
        self.waits += 1
        await self.reap_allowed.wait()
        if self.returncode is None:
            self.returncode = -9 if self.killed else 17 if self.fault == "exit" else 0
            if self.kind == "management":
                self.controller.active -= 1
        return self.returncode


class Controller:
    def __init__(self, *, block=False, fault=None):
        self.block, self.fault = block, fault
        self.processes, self.calls = [], []
        self.active = self.peak = 0

    async def spawn(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        fault, self.fault = self.fault, None
        if fault == "spawn":
            raise OSError("private details must not be exposed")
        kind = "attach" if args[3] == "run" else "management"
        process = FakeProcess(self, kind, fault)
        self.processes.append(process)
        if kind == "management":
            self.active += 1
            self.peak = max(self.peak, self.active)
        return process


def test_eight_management_commands_never_spawn_more_than_two_clients(monkeypatch):
    async def run():
        controller = Controller(block=True)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", controller.spawn)
        runtime = DockerRuntime(Settings(), "d" * 32)
        tasks = [asyncio.create_task(runtime.command("inspect", str(i))) for i in range(8)]
        await until(lambda: len(controller.processes) == 2)
        await asyncio.sleep(0)
        assert len(controller.processes) == controller.active == controller.peak == 2
        for index in range(8):
            await until(lambda: len(controller.processes) > index)
            controller.processes[index].read_allowed.set()
        assert await asyncio.gather(*tasks) == [b"metadata"] * 8
        assert controller.active == 0 and controller.peak == 2
    asyncio.run(run())


def test_cancelled_waiter_never_spawns_or_steals_a_command_slot(monkeypatch):
    async def run():
        controller = Controller(block=True)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", controller.spawn)
        runtime = DockerRuntime(Settings(), "d" * 32)
        running = [asyncio.create_task(runtime.command("inspect", str(i))) for i in range(2)]
        await until(lambda: len(controller.processes) == 2)
        waiting = asyncio.create_task(runtime.command("inspect", "cancelled-waiter"))
        await asyncio.sleep(0);waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert len(controller.processes) == 2
        for process in controller.processes:
            process.read_allowed.set()
        await asyncio.gather(*running)
        controller.block = False
        assert await runtime.command("inspect", "next") == b"metadata"
        assert len(controller.processes) == 3 and controller.active == 0 and controller.peak == 2
    asyncio.run(run())


def test_repeated_execution_cancel_keeps_slot_until_child_is_reaped(monkeypatch):
    async def run():
        controller = Controller(block=True)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", controller.spawn)
        runtime = DockerRuntime(Settings(), "d" * 32)
        first = asyncio.create_task(runtime.command("inspect", "first"))
        second = asyncio.create_task(runtime.command("inspect", "second"))
        await until(lambda: len(controller.processes) == 2)
        victim = controller.processes[0];victim.reap_allowed.clear()
        first.cancel();await until(lambda: victim.killed == 1 and victim.waits > 0)
        third = asyncio.create_task(runtime.command("rm", "--force", "third"))
        for _ in range(2):
            first.cancel();await asyncio.sleep(0)
        assert len(controller.processes) == controller.active == 2
        assert not first.done() and not third.done()
        victim.reap_allowed.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        await until(lambda: len(controller.processes) == 3)
        for process in controller.processes[1:]:
            process.read_allowed.set()
        assert await asyncio.gather(second, third) == [b"metadata", b"metadata"]
        assert victim.killed == 1 and controller.active == 0 and controller.peak == 2
    asyncio.run(run())


@pytest.mark.parametrize("fault", ["spawn", "read", "oversize", "exit", "output_timeout", "wait_timeout"])
def test_command_failure_reaps_client_and_returns_slot(monkeypatch, fault):
    async def run():
        controller = Controller(fault=fault)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", controller.spawn)
        wait_for = asyncio.wait_for
        injected = []
        async def timeout(awaitable, seconds):
            name = getattr(getattr(awaitable, "cr_code", None), "co_name", "")
            if not injected and ((fault == "output_timeout" and name == "bounded_output")
                                 or (fault == "wait_timeout" and name == "wait")):
                assert seconds == 10
                injected.append(name);awaitable.close()
                raise asyncio.TimeoutError
            return await wait_for(awaitable, seconds)
        monkeypatch.setattr(asyncio, "wait_for", timeout)
        runtime = DockerRuntime(Settings(), "d" * 32)
        with pytest.raises(RuntimeUnavailable) as caught:
            await runtime.command("inspect", "failure")
        assert "private details" not in str(caught.value)
        assert all(p.returncode is not None for p in controller.processes)
        assert controller.active == 0
        assert await runtime.command("inspect", "next") == b"metadata"
        assert controller.active == 0
    asyncio.run(run())


def test_missing_ok_still_returns_none_after_exact_failed_cli_is_reaped(monkeypatch):
    async def run():
        controller = Controller(fault="exit")
        monkeypatch.setattr(asyncio, "create_subprocess_exec", controller.spawn)
        runtime = DockerRuntime(Settings(), "d" * 32)
        assert await runtime.command("inspect", "absent", missing_ok=True) is None
        assert controller.processes[0].returncode == 17 and controller.active == 0
        assert await runtime.command("ps", "-aq") == b"metadata"
    asyncio.run(run())


def test_all_clients_use_clean_go_environment_without_changing_analyzers(monkeypatch):
    async def run():
        monkeypatch.setenv("GOMAXPROCS", "99")
        monkeypatch.setenv("SSO_SIGNING_KEY", "private-test-only-key")
        controller = Controller(block=True)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", controller.spawn)
        runtime = DockerRuntime(Settings(), "d" * 32)
        commands = [asyncio.create_task(runtime.command("inspect", str(i))) for i in range(2)]
        await until(lambda: len(controller.processes) == 2)
        # Long-lived attach clients remain governed by admission, not the two
        # metadata slots. Existing two blocked metadata clients cannot block 8.
        sessions = [await runtime.start(REGISTRY["cpp17"], format(i, "032x"), "sha256:" + "a" * 64)
                    for i in range(8)]
        assert len(sessions) == 8 and len(controller.processes) == 10
        assert controller.active == controller.peak == 2
        for args, kwargs in controller.calls:
            assert kwargs["env"] == {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent",
                                     "LANG": "C.UTF-8", "GOMAXPROCS": "1"}
            assert "SSO_SIGNING_KEY" not in str(args) + str(kwargs)
            assert "GOMAXPROCS" not in str(args)  # No --env forwarded into an analyzer.
            if args[3] == "run":
                assert kwargs["limit"] == 8192 and kwargs["stderr"] == asyncio.subprocess.PIPE
                assert args[args.index("--pids-limit") + 1] == "96"
                assert args[args.index("--memory") + 1] == "1024m"
        assert os.environ["GOMAXPROCS"] == "99"
        for process in controller.processes[:2]:
            process.read_allowed.set()
        await asyncio.gather(*commands)
        async def remove_owned(name):
            return None
        runtime.remove_owned = remove_owned
        async def registered(*args, **kwargs):
            assert args[0] == "inspect" and args[-1] in {s.name for s in sessions}
            return b"running"
        runtime.command = registered
        for session in sessions:
            assert await session.close() is True
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["oversize", "cancel"])
def test_real_local_python_pipe_is_drained_reaped_and_does_not_leak_fds(monkeypatch, mode):
    async def run():
        original = asyncio.create_subprocess_exec
        children = []
        async def local_child(*args, **kwargs):
            if children:
                program = "import sys;sys.stdout.buffer.write(b'ok')"
            elif mode == "oversize":
                program = f"import sys,time;sys.stdout.buffer.write(b'x'*{MAX_MESSAGE_BYTES + 65536});sys.stdout.flush();time.sleep(30)"
            else:
                program = "import time;time.sleep(30)"
            process = await original(sys.executable, "-u", "-c", program, **kwargs)
            children.append(process)
            return process
        monkeypatch.setattr(asyncio, "create_subprocess_exec", local_child)
        runtime = DockerRuntime(Settings(), "d" * 32)
        baseline = len(list(Path("/proc/self/fd").iterdir()))
        task = asyncio.create_task(runtime.command("inspect", "trusted-local-child-only"))
        try:
            await until(lambda: bool(children))
            if mode == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 5)
            else:
                with pytest.raises(RuntimeUnavailable, match="too large"):
                    await asyncio.wait_for(task, 5)
            assert children[0].returncode is not None
            assert await runtime.command("inspect", "next-local-child") == b"ok"
            await asyncio.sleep(0)
            assert all(child.returncode is not None for child in children)
            assert len(list(Path("/proc/self/fd").iterdir())) == baseline
        finally:
            for child in children:
                if child.returncode is None:
                    child.kill()
                    await child.communicate()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    asyncio.run(run())
