"""Stateful fake Docker responses for exact-owner cleanup races."""
import asyncio
import json

import pytest

from zoj_lsp.runtime import DockerRuntime, LABEL_INSTANCE, LABEL_MANAGED, RuntimeUnavailable
from zoj_lsp.settings import Settings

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
