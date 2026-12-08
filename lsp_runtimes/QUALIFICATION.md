# Dedicated VM qualification

All application and gateway flags stay off during this work. The first analysis
scope is the common `zoj_lsp_auth.ANALYSIS_PROFILE_IDS` list of 11 C/C++/Python
profiles. The 22-language submission catalogue is unchanged.

`python -m lsp_runtimes.qualify` prepares a plan without contacting Docker.
Supply the imported SDK image and the two built engine images by immutable image
ID or registry digest:

```sh
python -m lsp_runtimes.qualify \
  --toolchain-image "$SDK_IMAGE" \
  --clangd-image "$CLANGD_IMAGE" \
  --pyright-image "$PYRIGHT_IMAGE"
```

Building requires the exact catalogue SDK label and the checksum-locked archives
in `servers.lock.json`. Keep the build receipt and `docker image inspect` image
IDs. No build or qualification command may contact a production judge container,
copy its work volumes, register an agent, or warm a judge queue. Import an SDK
image into the dedicated LSP daemon instead.

After a dedicated test VM and its memory reservation have been approved, adding
`--execute --report /private/new-receipt.json` runs one owned analysis container
at a time through the production `DockerRuntime` and `PeerPolicy`. It requires
the daemon's `runsc` runtime, checks immutable engine/catalogue/SDK image labels,
and verifies the installed server-lock receipt and trusted source file hashes.
No image is pulled and the daemon configuration is never changed. The report
path is reserved with mode 0600 before Docker is contacted; source, diagnostics,
credentials and raw container environments are never written to it.

For each profile the runner checks production configuration, semantic completion,
hover, same-file definition, versioned diagnostics, correction, SDK header/stdlib
availability and language-standard boundaries. The configured container memory,
CPU, PID and tmpfs limits are recorded. Every exit attempts removal of only the
exact instance-labelled container and then verifies absence. A failed or uncertain
cleanup fails the trial, stops later profiles and preserves the instance and
container names for recovery. Do not restart until those owned resources have
been checked. Never remove containers using a broad shared name pattern.

These results establish **functional image checks and configured limits only**.
They do not measure working memory, prove isolation under hostile pressure,
exercise gateway admission, or establish simultaneous-session capacity. Reports
keep `runtimeImageQualified:false`, leave isolation/load categories incomplete,
and never write an enabled deployment manifest. Local stdio tests use substitute
SDKs and cannot satisfy this image check.

The remaining independent gates are:

| Gate | Evidence required before enabling a profile |
| --- | --- |
| Isolation | Exact runsc version/configuration; no-network attempts; read-only root; UID/capability checks; child-inclusive OOM/PID enforcement; temporary filesystem exhaustion; cancellation and cleanup after forced analyzer death. |
| Admission and memory | Real gateway current/peak working memory; measured per-engine idle/active/cold memory; configured reservation totals; rejected sessions at account/global/memory caps; no quota release until removal is confirmed. |
| Lifecycle | Disconnect, authorization expiry/revocation on renewal, idle expiry, gateway shutdown/restart, durable nonce replay rejection and owned orphan cleanup. Source from one synthetic account must never appear in another session. |
| Concurrent load | Start with one session, then two; add later levels only when the approved VM's total memory budget allows them. Record cold/warm startup, completion latency, CPU and memory, and cleanup at every level. |
| Platform | Both Contest and Problems, private/read-only contexts, final contest/problem language intersection, global operator grants, participant preview, expired/suspended identities, reconnect, profile changes and submission while assistance is unavailable. |

The total memory budget must include the gateway, operating system and cold-start
headroom in addition to reserved analyzer memory. Docker memory limits and the
example session count are not measured usage or a capacity promise. Choose the
initial session/memory caps from the approved VM allocation and measurements,
never from currently unused host RAM alone. Keep the VM off judge CPU cores and
their SMT siblings. VM placement, new resource allocation, public DNS/proxy and
production flags are separate actions.

Both the host cgroup PID budget and the analyzer's soft/hard `RLIMIT_NPROC` are
now set from `profile.pids` (currently 96). This is an explicit policy addition
after the initial source-only runtime: the earlier command set `--pids-limit`
without an `nproc` ulimit. Neither source version has been qualified or enabled.
The fixed runsc release implements [per-user NPROC enforcement](https://github.com/google/gvisor/blob/release-20260921.0/pkg/sentry/kernel/kernel.go),
but its [resource model](https://gvisor.dev/docs/architecture_guide/resources/)
does not map virtual tasks one-to-one to host processes. Keep UID 10001,
capability drop and no-new-privileges unchanged, verify the actual Ulimits in
Docker metadata, and separately test bounded virtual process rejection and
clangd/Pyright functionality. A configured host `pids.max` alone does not prove
the virtual process ceiling, and a successful metadata check does not qualify
the changed policy.

Only after all independent gates pass should an operator bind the exact image,
catalogue/configuration digests and qualification report hash in a separate
manifest. Review that manifest before enabling gateway/backend/frontend flags.
