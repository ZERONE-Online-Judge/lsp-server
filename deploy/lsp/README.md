# Shared language assistance

This is code and deployment preparation, not a provisioned VM or an enabled
production service. Existing application/SSO/judge Compose files are unchanged.
Only Contest and Problems code editors are in this first scope. Editing, drafts,
file opening and submission continue when assistance is disabled or unavailable.

## Boundaries

Run one gateway on a dedicated VM in the service CPU pool, separated from judge
CPUs and their SMT siblings. The gateway owns the dedicated VM's Docker socket;
that socket is a privileged control interface. Do not mount it into an existing
application API/SSO/judge container or share this Docker daemon with those
services. Language servers receive no gateway credentials, network, host mounts,
user projects, build commands or environment settings.

Each accepted connection gets one container from an immutable, qualified image.
The container uses runsc in production, a read-only root, no network/capabilities,
UID 10001, child-inclusive CPU/memory/PID/open-file limits, and size-bounded
non-executable tmpfs mounts for `/workspace` and `/tmp`. Trusted code generates
the one-file project from the submission catalogue. Source is sent through LSP
document synchronization; the gateway never persists source or diagnostics.
After disconnect/expiry/shutdown it removes only the exact labelled container.
Unconfirmed cleanup retains its capacity reservation. Startup reaps this
persistent instance's labelled orphans before admitting any sessions.

The persistent private state volume holds the singleton lock, a random instance
identity and a bounded SQLite nonce/expiry replay ledger, never source/account
content. Do not add Uvicorn workers or replicas sharing only an in-memory state.
The state-volume lock refuses another owner. Distributed deployment needs a
separately designed shared replay/admission boundary.

## Language profiles

The registry describes all 22 submission profiles and eight engine families.
Adapters cover all 22 catalogue options: clangd, Pyright, JDTLS, Kotlin LSP,
TypeScript language server, csharp-ls/Roslyn, gopls and rust-analyzer. SDK and
language/API versions come from each selected submission profile, never from
browser settings. An implemented adapter alone does not enable its profile.

Java, Kotlin, JavaScript/TypeScript and Rust diagnostic pulls use an immutable
source snapshot and the selected catalogue compiler when native diagnostics
cannot provide the required version binding. No submitted program, annotation
processor, user build script, package manager or compiler plugin is executed.
Compiler children share the same session cgroup, are time/output bounded and
are killed/reaped on cancellation. Temporary files are removed after a request.
Unversioned native pushes are never stamped with the latest document version.

Active connections share an 8GiB reservation limit, eight total sessions and
two per account. Kotlin sessions reserve 2GiB/2 CPUs; Java/C# 1.5GiB/1 CPU;
JavaScript/TypeScript, Go and Rust 1GiB/1 CPU. Existing C/C++ and Python limits
remain 1GiB/0.5 CPU and 512MiB/0.5 CPU. Heavy sessions therefore reduce admission
before exhausting VM memory. Engine stdout logging is disabled; diagnostics and
code are not retained in Docker logs. Actual judging resources are unchanged.

### Single-use warm analyzers

Warmup is opt-in. On a 20 GiB VM with a 1 GiB gateway and 256 gateway PIDs,
the following profile mix reserves up to 8 GiB in addition to active sessions.

```dotenv
LSP_WARM_PROFILES={"cpp17":1,"python313":1,"java21":1,"kotlin24":1,"cpp20":1,"python311":1,"pypy3":1,"c99":1}
LSP_MAX_WARM_MEMORY_MB=8192
LSP_WARM_PARALLELISM=2
```

Each slot starts a fresh sandbox and checks completion on a built-in document
before closing that document. A valid ticket and available active quota are
required before the slot is claimed. The public document URI stays bound to
the ticket. Used analyzers are destroyed and their replacements start empty.
An unavailable slot falls back to normal on-demand startup. Failed cleanup
blocks replacement. Inspect the warm counters under `/health` for readiness,
hits, misses, failures and pending cleanup. Disable with `LSP_WARM_PROFILES={}`.

`profiles.disabled.json` is generated with:

```sh
python deploy/lsp/generate_manifest.py > deploy/lsp/profiles.disabled.json
```

Every entry starts `qualified:false`. Preparation or a successful local stdio
smoke test is not an image or isolation qualification. Build the checksum-pinned
engine recipes in `lsp_runtimes/` using a qualified immutable judge/toolchain base;
retain the correct GCC headers/sysroots and Python runtime paths. An operator
must verify the exact image/profile configuration and record a qualification
report hash before setting `qualified:true`, an immutable image reference and
that report hash in a separate deployment manifest. The gateway requires the
matching catalogue/configuration digest and image engine/catalogue labels.
No image is pulled automatically and no arbitrary executable is accepted.

## VM configuration and activation

1. Provision and qualify the separate VM/runtime without changing judge resource
   reservations. Install gVisor/runsc and verify Docker limits, no-network,
   child-inclusive OOM/PID handling, tmpfs quotas and cleanup. Measure real
   cold/active/idle sessions before increasing concurrency. Defaults are cautious
   limits, **not measured capacity for a particular number of students**.
2. Copy `gateway.env.example` to a protected environment file. Give Contest and
   Problems different dedicated signing secrets and configure each backend with
   only its corresponding key and fixed public WebSocket URL. Keep all feature
   flags disabled until the end-to-end qualification passes.
3. Pin `LSP_GATEWAY_BASE_IMAGE` and `LSP_DOCKER_CLI_IMAGE` by immutable digest and
   set the dedicated Docker socket group. Supply a reviewed manifest. Build/run
   only `compose.lsp.yml`; do not combine it with existing platform stacks.
4. Install the dedicated proxy example, add the public TLS route, and validate
   Upgrade/Origin/timeouts. The browser connects directly to that gateway. No
   platform API worker handles source typing or WebSocket byte proxying. The
   proxy strips SSO cookies and Authorization and disables WS access logging.
5. Verify existing platform permission/language restrictions, ticket replay and
   expiry, two-account/source isolation, disconnect/reconnect/profile changes,
   max-size source, completion/hover/definition/diagnostics, cleanup and resource
   pressure. Enable only qualified profiles and then the platform/editor flags.

The gateway binds container port 8190 on `0.0.0.0`; the production Compose default
exposes it only on host loopback for the dedicated reverse proxy. An explicit
remote development run can bind `0.0.0.0` and use approved exact development
origins. Do not advertise a loopback-only preview as remotely accessible.

## Authentication and wire contract

Backends authorize the current account/resource and effective submission language
before signing a 30-second, single-use ticket using `zoj_lsp_auth`. Browser cookies,
service tokens, source code and arbitrary paths are not ticket fields. Browser
WebSocket URLs must have no query string. The first text frame is:

```json
{"type":"authenticate","ticket":"SIGNED_TICKET"}
```

The gateway checks issuer, audience/version, exact Origin, catalogue, profile,
session and timestamps. It consumes the nonce durably before granting/spawning.
Even unauthenticated first-frame sockets are bounded before acceptance. `ready`
returns `sessionId`, `documentUri`, `profileId`, byte limits and actual
`authorizationExpiresAt`/`authorizationLeaseSeconds`/`renewAfterSeconds`.
Authorization lasts until `min(ticket.iat+60, now+60)`, not connection-time plus
ticket age. It is not a claim of instantaneous server-side logout revocation.
Every renewal requires a fresh backend-authorized ticket with the same
issuer/account/context/profile/session/Origin and a new nonce:

```json
{"type":"renew","ticket":"NEW_SIGNED_TICKET"}
```

Renewals do not reset document idle time. Account/profile/context changes use a
new connection and ticket. `unavailable` controls describe capacity, authorization
or analysis failure without modifying code or disabling submission. Auth failure
must not force the main platform session to log out.

After `ready`, WS text frames contain one JSON-RPC object each. stdio framing uses
strict Content-Length bytes. Source is limited to 1 MiB UTF-8 and frames to 2 MiB;
oversize is rejected, never truncated. UTF-16 incremental changes are validated
atomically with increasing versions. Initialization/configuration/paths are
server-generated. Only completion, hover, signatures, current-file definitions,
references and document symbols are admitted. No task execution, arbitrary file
reads, workspace edits or dynamic configuration is forwarded. Definition links
outside the owned document are filtered. User-selected completion edits remain a
client action; server commands are stripped. Unversioned or old diagnostics are
dropped rather than relabelled, and changed-document responses are cancelled.

## Checks

Run the gateway/auth tests and checksum-locked real stdio smoke tests in a local
test environment. ASGI tests inject a fake engine; production offers only the
fixed Docker runner, with no environment-selectable host process runner. Local
SDK substitutions in smoke tests do not enable a production manifest entry.
Full VM isolation, exact toolchain images and concurrency/load qualification
remain mandatory before activation. No VM/domain/production setting is changed
by this source tree.
