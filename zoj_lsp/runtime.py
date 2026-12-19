"""A fixed Docker-only production runner, isolated from application and judge VMs."""
import asyncio
from contextlib import suppress
import json
import re
from time import monotonic
from uuid import uuid4

from zoj_judge_formats.catalog import CATALOG_DIGEST

from .protocol import MAX_MESSAGE_BYTES, ProtocolError, encode_frame, read_frame
from .server_entrypoint import MULTI_ROOT

LABEL_INSTANCE = "kr.zoj.lsp.instance"
LABEL_MANAGED = "kr.zoj.lsp.managed"


class RuntimeUnavailable(RuntimeError):
    pass


class DockerRuntime:
    def __init__(self, settings, instance_id):
        self.settings, self.instance_id = settings, instance_id
        self.prefix = [settings.docker_binary, "--host", "unix:///var/run/docker.sock"]
        # This is only the Docker client's environment, never a container env.
        self.environment = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LANG": "C.UTF-8",
                            "GOMAXPROCS": "1"}
        self._command_slots = asyncio.Semaphore(6 if settings.max_sessions >= 32 else 2)

    async def command(self, *args, missing_ok=False):
        # Long-lived attach clients have separate active and warm bounds.
        # Metadata/removal clients must not double that PID burst on close.
        async with self._command_slots:
            return await self._command(*args, missing_ok=missing_ok)

    async def _command(self, *args, missing_ok=False):
        try:
            process = await asyncio.create_subprocess_exec(*self.prefix, *args,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=self.environment)
            try:
                async def bounded_output():
                    chunks, length = [], 0
                    while chunk := await process.stdout.read(16384):
                        length += len(chunk)
                        if length > MAX_MESSAGE_BYTES:
                            raise RuntimeUnavailable("Container metadata is too large")
                        chunks.append(chunk)
                    return b"".join(chunks)
                output = await asyncio.wait_for(bounded_output(), 10)
                await asyncio.wait_for(process.wait(), 10)
                if len(output) > MAX_MESSAGE_BYTES or (process.returncode and not missing_ok):
                    raise RuntimeUnavailable("Container command did not complete")
                return output if not process.returncode else None
            finally:
                # Keep the slot until the child and its output pipe are reaped,
                # including repeated cancellation while cleanup is in flight.
                cleanup = asyncio.create_task(self._finish_command(process))
                cancelled = False
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        cancelled = True
                cleanup.result()
                if cancelled:
                    raise asyncio.CancelledError
        except (OSError, asyncio.TimeoutError) as error:
            raise RuntimeUnavailable("Language container runtime is unavailable") from error

    async def _finish_command(self, process):
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        try:
            # A size violation or cancellation may leave a paused PIPE reader.
            # Discard bounded chunks so process.wait cannot await its EOF forever.
            while await process.stdout.read(16384):
                pass
        finally:
            await process.wait()

    async def inspect(self, name):
        raw = await self.command("inspect", name, missing_ok=True)
        if raw is None:
            # A failed inspect can mean a dead daemon, not an absent container.
            # Confirm absence using a successful listing before freeing quota.
            selector = "id=" + name if re.fullmatch(r"[0-9a-f]{12,64}", name) else "name=^/" + name + "$"
            remaining = await self.command("ps", "-aq", "--filter", selector)
            if remaining.strip():
                raise RuntimeUnavailable("Container cleanup could not be confirmed")
            return None
        try:
            return json.loads(raw)[0]
        except (ValueError, TypeError, IndexError) as error:
            raise RuntimeUnavailable("Invalid container metadata") from error

    async def verify_profiles(self, manifest):
        checked = set()
        for profile_id, item in manifest.items():
            identity = (item["image"], item["engine"])
            if identity in checked:
                continue
            raw = await self.command("image", "inspect", item["image"])
            try:
                image = json.loads(raw)[0]
                labels = image["Config"].get("Labels") or {}
                identity_matches = image["Id"] == item["image"] if item["image"].startswith("sha256:") else item["image"] in image.get("RepoDigests", [])
                if (not identity_matches or labels.get("kr.zoj.lsp.engine") != item["engine"]
                        or labels.get("kr.zoj.lsp.catalog-digest") != CATALOG_DIGEST):
                    raise RuntimeUnavailable("Language image attestation mismatch")
                if (item["engine"] in MULTI_ROOT and item["engine"] in self.settings.warm_engines
                        and labels.get("kr.zoj.lsp.pool-layout") != "v1"):
                    raise RuntimeUnavailable("Analysis image lacks qualified workspace layout")
                checked.add(identity)
            except (ValueError, TypeError, IndexError, KeyError) as error:
                raise RuntimeUnavailable("Language image attestation mismatch") from error

    async def remove_owned(self, name):
        if not isinstance(name, str):
            raise RuntimeUnavailable("Invalid container cleanup identity")
        lookup = name.removeprefix("/")
        by_id = re.fullmatch(r"[0-9a-f]{12,64}", lookup) is not None
        if not by_id and (not lookup.startswith("zoj-lsp-") or "/" in lookup):
            raise RuntimeUnavailable("Invalid container cleanup identity")
        item = await self.inspect(lookup)
        if item is None:
            return
        labels = item["Config"].get("Labels") or {}
        container_id, metadata_name = item.get("Id"), item.get("Name")
        if not isinstance(container_id, str) or not re.fullmatch(r"[0-9a-f]{64}", container_id):
            raise RuntimeUnavailable("Invalid container cleanup identity")
        if not isinstance(metadata_name, str):
            raise RuntimeUnavailable("Container cleanup ownership mismatch")
        container_name = metadata_name.removeprefix("/")
        if (labels.get(LABEL_INSTANCE) != self.instance_id or labels.get(LABEL_MANAGED) != "v1"
                or not container_name.startswith("zoj-lsp-") or "/" in container_name
                or (by_id and not container_id.startswith(lookup))
                or (not by_id and container_name != lookup)):
            raise RuntimeUnavailable("Container cleanup ownership mismatch")
        try:
            await self.command("rm", "--force", container_id)
        except RuntimeUnavailable:
            # --rm may already be removing this exact, previously verified
            # container. Wait only for positive absence, never another rm.
            try:
                await asyncio.wait_for(self._confirm_removed(container_id, container_name, wait=True), 1.0)
            except asyncio.TimeoutError as error:
                raise RuntimeUnavailable("Container cleanup could not be confirmed") from error
            return
        await self._confirm_removed(container_id, container_name, wait=False)

    async def _confirm_removed(self, container_id, container_name, *, wait):
        deadline = monotonic() + (1.0 if wait else 0.0)
        while True:
            remaining = False
            for lookup in (container_id, container_name):
                item = await self.inspect(lookup)
                if item is None:
                    continue
                labels = item.get("Config", {}).get("Labels") or {}
                metadata_name = item.get("Name")
                if (item.get("Id") != container_id or not isinstance(metadata_name, str)
                        or metadata_name.removeprefix("/") != container_name
                        or labels.get(LABEL_INSTANCE) != self.instance_id
                        or labels.get(LABEL_MANAGED) != "v1"):
                    raise RuntimeUnavailable("Container cleanup ownership mismatch")
                remaining = True
            if not remaining:
                return
            delay = deadline - monotonic()
            if delay <= 0:
                raise RuntimeUnavailable("Container cleanup could not be confirmed")
            await asyncio.sleep(min(0.05, delay))

    async def reap_owned(self):
        raw = await self.command("ps", "-aq", "--no-trunc", "--filter", f"label={LABEL_INSTANCE}={self.instance_id}")
        for value in raw.decode().splitlines():
            if not re.fullmatch(r"[0-9a-f]{64}", value):
                raise RuntimeUnavailable("Invalid orphan container identity")
            await self.remove_owned(value)

    def arguments(self, profile, session_id, image, name, *, peers=()):
        return [*self.prefix, "run", "--rm", "-i", "--pull=never", "--name", name,
                "--runtime", self.settings.container_runtime,
                "--label", LABEL_MANAGED + "=v1", "--label", LABEL_INSTANCE + "=" + self.instance_id,
                "--network", "none", "--read-only", "--cap-drop", "ALL", "--log-driver", "none",
                "--security-opt", "no-new-privileges=true", "--user", "10001:10001",
                "--pids-limit", str(profile.pids), "--cpus", str(profile.cpu),
                "--memory", f"{profile.memory_mb}m", "--memory-swap", f"{profile.memory_mb}m",
                "--ulimit", f"nproc={profile.pids}:{profile.pids}",
                "--ulimit", f"nofile={profile.open_files}:{profile.open_files}", "--ulimit", "core=0:0", "--workdir", "/",
                "--tmpfs", f"/workspace:rw,noexec,nosuid,nodev,size={profile.workspace_mb}m,uid=10001,gid=10001,mode=0700",
                "--tmpfs", f"/tmp:rw,noexec,nosuid,nodev,size={profile.temporary_mb}m,uid=10001,gid=10001,mode=0700",
                *(["--env", "ZOJ_LSP_POOL_PROFILES=" + ",".join(peers)] if peers else []),
                "--env", "ZOJ_LSP_PROFILE_ID=" + profile.id, "--env", "ZOJ_LSP_SESSION_ID=" + session_id,
                "--env", "PYTHONDONTWRITEBYTECODE=1", "--env", "PYTHONUNBUFFERED=1",
                "--env", "HOME=/tmp/home", "--env", "XDG_CACHE_HOME=/tmp/cache", "--env", "TMPDIR=/tmp",
                "--entrypoint", "python", image, "-m", "zoj_lsp.server_entrypoint"]

    async def start(self, profile, session_id, image, *, peers=()):
        name = "zoj-lsp-" + session_id + "-" + uuid4().hex[:12]
        try:
            process = await asyncio.create_subprocess_exec(*self.arguments(profile, session_id, image, name, peers=peers),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env=self.environment, limit=8192)
        except OSError as error:
            raise RuntimeUnavailable("Language container could not start") from error
        return ContainerSession(self, name, process)


class ContainerSession:
    def __init__(self, runtime, name, process):
        self.runtime, self.name, self.process = runtime, name, process
        self.write_lock = asyncio.Lock()
        self.close_lock = asyncio.Lock()
        self.closed = False
        self.observed = False
        self.stderr_task = asyncio.create_task(self._discard_stderr())

    @property
    def alive(self):
        return not self.closed and self.process.returncode is None and not self.process.stdout.at_eof()

    async def _discard_stderr(self):
        # Compiler/LS stderr can contain the source. It is neither retained nor
        # reflected to a browser, and is drained without accumulating a buffer.
        while await self.process.stderr.read(4096):
            pass

    async def read(self):
        try:
            message = await read_frame(self.process.stdout)
            self.observed = True
            return message
        except ProtocolError as error:
            # An analyzer killed by its resource limit ends this byte stream.
            # It is an unavailable analysis service, not a browser violation.
            if self.process.stdout.at_eof():
                raise RuntimeUnavailable("Language process ended its output stream") from error
            raise

    async def send(self, message):
        body = encode_frame(message)
        async with self.write_lock:
            try:
                self.process.stdin.write(body)
                await asyncio.wait_for(self.process.stdin.drain(), 5)
            except (OSError, asyncio.TimeoutError) as error:
                raise RuntimeUnavailable("Language process stopped accepting messages") from error

    async def _wait_for_registration(self):
        # docker run can exist before Docker has registered its name. Until
        # then an empty inspect result cannot prove the worker is gone.
        while self.process.returncode is None:
            state = await self.runtime.command("inspect", "--type=container", "--format",
                                               "{{.State.Status}}", self.name, missing_ok=True)
            if state and state.strip() in (b"running", b"exited", b"dead"):
                return
            await asyncio.sleep(.05)

    async def close(self):
        # Remove only this exact, labelled analysis container. Removing an
        # analyzer is unrelated to (and cannot cancel) a judge assignment.
        async with self.close_lock:
            if self.closed:
                return True
            clean = False
            try:
                if not self.observed:
                    await asyncio.wait_for(self._wait_for_registration(), 6)
                await self.runtime.remove_owned(self.name)
                clean = True
                self.closed = True
            finally:
                with suppress(OSError):
                    self.process.stdin.close()
                with suppress(OSError, asyncio.TimeoutError):
                    await asyncio.wait_for(self.process.wait(), 3)
                if self.process.returncode is None:
                    self.process.kill()
                    await self.process.wait()
                self.stderr_task.cancel()
                await asyncio.gather(self.stderr_task, return_exceptions=True)
            return clean
