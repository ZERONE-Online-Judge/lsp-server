"""Stateful fake Docker responses for exact-owner cleanup races."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from zoj_lsp.runtime import DockerRuntime, LABEL_INSTANCE, LABEL_MANAGED, RuntimeUnavailable
from zoj_lsp.settings import Settings
import zoj_lsp.runtime as runtime_module

INSTANCE = "d" * 32
CID = "a" * 64
NAME = "zoj-lsp-owned"


def owned_item(name="/" + NAME, cid=CID, instance=INSTANCE):
    return {"Id": cid, "Name": name, "Config": {"Labels": {
        LABEL_INSTANCE: instance, LABEL_MANAGED: "v1"}}}


class FakeDocker:
    def __init__(self, *, metadata_name="/" + NAME, after="absent", replacement_instance="foreign"):
        self.calls = []
        self.removal_attempted = False
        self.metadata_name, self.after, self.replacement_instance = metadata_name, after, replacement_instance

    async def command(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if args[:2] == ("rm", "--force"):
            assert args == ("rm", "--force", CID)
            self.removal_attempted = True
            raise RuntimeUnavailable("auto-removal already won or daemon state unknown")
        if args[0] == "inspect":
            if not self.removal_attempted or self.after == "old_remains":
                return json.dumps([owned_item(self.metadata_name)]).encode()
            if args[1] == NAME and self.after == "replacement":
                return json.dumps([owned_item(cid="b" * 64, instance=self.replacement_instance)]).encode()
            return None
        if args[0] == "ps":
            if self.after == "daemon_down":
                raise RuntimeUnavailable("daemon unreachable")
            if self.after == "old_listed" and args[-1] == "id=" + CID:
                return (CID + "\n").encode()
            if self.after == "name_listed" and args[-1] == "name=^/" + NAME + "$":
                return ("b" * 64 + "\n").encode()
            return b""
        raise AssertionError("Unexpected Docker operation")


def run(fake, lookup=NAME):
    runtime = DockerRuntime(Settings(), INSTANCE)
    runtime.command = fake.command
    return asyncio.run(runtime.remove_owned(lookup))


def test_auto_remove_race_requires_successful_exact_id_and_name_absence():
    fake = FakeDocker()
    run(fake)
    assert [args for args, _ in fake.calls] == [
        ("inspect", NAME), ("rm", "--force", CID), ("inspect", CID),
        ("ps", "-aq", "--filter", "id=" + CID), ("inspect", NAME),
        ("ps", "-aq", "--filter", "name=^/" + NAME + "$"),
    ]
    assert all(kwargs == {"missing_ok": True} for args, kwargs in fake.calls if args[0] == "inspect")
    assert len([args for args, _ in fake.calls if args[0] == "rm"]) == 1


@pytest.mark.parametrize("after", ["daemon_down", "old_remains", "old_listed", "name_listed"])
def test_failed_or_present_container_checks_keep_cleanup_unconfirmed(after):
    fake = FakeDocker(after=after)
    with pytest.raises(RuntimeUnavailable):
        run(fake)
    assert len([args for args, _ in fake.calls if args[0] == "rm"]) == 1


@pytest.mark.parametrize("replacement_instance", ["foreign", INSTANCE])
def test_same_name_replacement_never_gets_removed_or_releases_old_quota(replacement_instance):
    fake = FakeDocker(after="replacement", replacement_instance=replacement_instance)
    with pytest.raises(RuntimeUnavailable):
        run(fake)
    assert [args for args, _ in fake.calls if args[0] == "rm"] == [("rm", "--force", CID)]


@pytest.mark.parametrize("metadata_name", [NAME, "/" + NAME])
@pytest.mark.parametrize("lookup", [NAME, "/" + NAME, CID])
def test_metadata_leading_slash_is_normalized_for_exact_name_absence(metadata_name, lookup):
    fake = FakeDocker(metadata_name=metadata_name)
    run(fake, lookup)
    filters = [args[-1] for args, _ in fake.calls if args[0] == "ps"]
    assert filters == ["id=" + CID, "name=^/" + NAME + "$"]
    assert all("//" not in value for value in filters)


@pytest.mark.parametrize("field,value", [("Id", "not-a-cid"), ("Id", None), ("Name", None),
                                        ("Name", "/foreign"), ("Name", "//" + NAME)])
def test_invalid_metadata_fails_before_any_remove(field, value):
    runtime = DockerRuntime(Settings(), INSTANCE)
    item = owned_item();item[field] = value
    calls = []
    async def command(*args, **kwargs):
        calls.append(args)
        return json.dumps([item]).encode()
    runtime.command = command
    with pytest.raises(RuntimeUnavailable):
        asyncio.run(runtime.remove_owned(NAME))
    assert all(args[0] != "rm" for args in calls)


def test_unrelated_type_error_is_not_misclassified_as_auto_removal():
    runtime = DockerRuntime(Settings(), INSTANCE)
    calls = []
    async def command(*args, **kwargs):
        calls.append(args)
        if args[0] == "inspect": return json.dumps([owned_item()]).encode()
        raise TypeError("unrelated implementation fault")
    runtime.command = command
    with pytest.raises(TypeError):
        asyncio.run(runtime.remove_owned(NAME))
    assert calls == [("inspect", NAME), ("rm", "--force", CID)]


class RemovingDocker(FakeDocker):
    def __init__(self, *, polls=2, replacement=False, daemon_failure=False, successful_rm=False):
        super().__init__()
        self.polls = polls
        self.poll_reads = 0
        self.replacement = replacement
        self.daemon_failure = daemon_failure
        self.successful_rm = successful_rm

    async def command(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if args == ("rm", "--force", CID):
            self.removal_attempted = True
            if self.successful_rm:
                return b"removed"
            raise RuntimeUnavailable("removal of container is already in progress")
        if args[0] == "inspect":
            if not self.removal_attempted:
                return json.dumps([owned_item()]).encode()
            if self.daemon_failure:
                raise RuntimeUnavailable("daemon unreachable")
            if args[1] == CID:
                self.poll_reads += 1
            if self.poll_reads <= self.polls:
                item = owned_item()
                item["State"] = {"Status": "dead", "Running": False, "Pid": 0, "ExitCode": 0}
                if self.replacement and args[1] == NAME:
                    item["Id"] = "b" * 64
                return json.dumps([item]).encode()
            return None
        if args[0] == "ps":
            return b""
        raise AssertionError("Unexpected Docker operation")


def fake_clock(monkeypatch):
    state = SimpleNamespace(now=100.0, sleeps=[])
    monkeypatch.setattr(runtime_module, "monotonic", lambda: state.now)
    async def sleep(delay):
        state.sleeps.append(delay)
        state.now += delay
    monkeypatch.setattr(runtime_module.asyncio, "sleep", sleep)
    return state


def test_already_removing_waits_for_real_absence_without_another_rm(monkeypatch):
    clock = fake_clock(monkeypatch)
    fake = RemovingDocker(polls=2)
    run(fake)
    assert clock.sleeps and fake.poll_reads == 3
    assert sum(args[0] == "rm" for args, _ in fake.calls) == 1
    assert [args[-1] for args, _ in fake.calls if args[0] == "ps"] == ["id=" + CID, "name=^/" + NAME + "$"]


def test_dead_pid_zero_never_substitutes_for_actual_absence(monkeypatch):
    clock = fake_clock(monkeypatch)
    fake = RemovingDocker(polls=1000)
    with pytest.raises(RuntimeUnavailable, match="cleanup could not be confirmed"):
        run(fake)
    assert 1 <= clock.now - 100.0 < 1.01
    assert len(clock.sleeps) <= 21
    assert sum(args[0] == "rm" for args, _ in fake.calls) == 1


@pytest.mark.parametrize("fault", ["replacement", "daemon_failure"])
def test_poll_fails_immediately_on_replacement_or_daemon_error(monkeypatch, fault):
    clock = fake_clock(monkeypatch)
    fake = RemovingDocker(**{fault: True})
    with pytest.raises(RuntimeUnavailable):
        run(fake)
    assert clock.sleeps == []
    assert sum(args[0] == "rm" for args, _ in fake.calls) == 1


def test_successful_rm_still_requires_absence_and_does_not_enable_waiting(monkeypatch):
    clock = fake_clock(monkeypatch)
    fake = RemovingDocker(polls=1, successful_rm=True)
    with pytest.raises(RuntimeUnavailable, match="cleanup could not be confirmed"):
        run(fake)
    assert clock.sleeps == []
    assert sum(args[0] == "rm" for args, _ in fake.calls) == 1


def test_cancellation_during_removal_wait_is_preserved(monkeypatch):
    monkeypatch.setattr(runtime_module, "monotonic", lambda: 100.0)
    async def cancelled(_):
        raise asyncio.CancelledError
    monkeypatch.setattr(runtime_module.asyncio, "sleep", cancelled)
    fake = RemovingDocker(polls=2)
    with pytest.raises(asyncio.CancelledError):
        run(fake)
    assert sum(args[0] == "rm" for args, _ in fake.calls) == 1


def test_removal_deadline_also_bounds_a_stalled_metadata_read(monkeypatch):
    original_wait_for = asyncio.wait_for
    async def short_deadline(awaitable, timeout):
        assert timeout == 1.0
        return await original_wait_for(awaitable, 0.01)
    monkeypatch.setattr(runtime_module.asyncio, "wait_for", short_deadline)
    fake = RemovingDocker()
    original_command = fake.command
    cancelled = []
    async def command(*args, **kwargs):
        if args[0] == "inspect" and fake.removal_attempted:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(True)
        return await original_command(*args, **kwargs)
    fake.command = command
    with pytest.raises(RuntimeUnavailable, match="cleanup could not be confirmed"):
        run(fake)
    assert cancelled == [True]


def test_early_cleanup_waits_for_docker_registration_before_owned_removal():
    async def run():
        session = runtime_module.ContainerSession.__new__(runtime_module.ContainerSession)
        session.process = SimpleNamespace(returncode=None)
        session.name = NAME
        states = [None, b"created\n", b"running\n"]

        async def command(*args, **kwargs):
            assert args[-1] == NAME and kwargs["missing_ok"]
            return states.pop(0)

        session.runtime = SimpleNamespace(command=command)
        await session._wait_for_registration()
        assert states == []
        session.process.returncode = 1
        await session._wait_for_registration()

    asyncio.run(run())
