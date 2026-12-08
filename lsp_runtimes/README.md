# Language-server images

Eight adapters cover all 22 submission profiles. Besides clangd and Pyright,
images provide JDTLS, Kotlin LSP, typescript-language-server, csharp-ls, gopls and
rust-analyzer. Each remains unavailable until its immutable image, profile and
resource boundaries have been qualified on the dedicated VM.

`servers.lock.json` pins the upstream server archives and checksums. The SDK layer
comes from the existing, qualified submission toolchain catalogue. Consequently
GCC 11/14 headers, the Python/PyPy interpreter paths and Node 16 stay tied to the
selected submission profile. Clangd uses its own Clang parser, so its diagnostics
remain editing assistance; the submission compiler provides the final result.

## Build on the dedicated LSP VM

First import a qualified toolchain image into the LSP Docker engine and retain
its immutable image ID or registry digest. The build helper verifies its complete
catalogue label. Set `TOOLCHAIN_IMAGE` to that immutable reference, then run from
the repository root:

```sh
python -m lsp_runtimes.build clangd --toolchain-image "$TOOLCHAIN_IMAGE" --tag zoj-lsp:clangd
python -m lsp_runtimes.build pyright --toolchain-image "$TOOLCHAIN_IMAGE" --tag zoj-lsp:pyright
# Other engine names: jdtls kotlin typescript roslyn gopls rust-analyzer
```

BuildKit does not interpret a local config ID as a distribution reference in
`FROM`. After inspecting the exact SDK identity, the helper binds a dedicated
local alias containing its full config ID. An existing alias must already point
to that same ID; a conflicting alias is rejected before tagging or building.
`TOOLCHAIN_BASE` is used only for `FROM`, while `TOOLCHAIN_IMAGE` and the image's
SDK label retain the original immutable reference. The helper checks the alias
before and after the build and passes `--pull=false`; it never falls back to
a registry reference or the legacy builder. Run it only on the dedicated VM's
verified daemon, with image preparation serialized so no other writer changes
the alias during a build. Alias creation leaves the SDK's image/config unchanged.

The installer rejects altered archives, links, device entries, traversal and
excessive extraction sizes. Downloading a server and building an image leaves its
profiles unqualified. Each image has the engine, catalogue digest and SDK image
labels; `/opt/zoj-lsp/installed.json` records the exact server archive and lock.

The gateway starts a single server per admitted editing session. The image runs
as UID 10001, with a read-only root, no network, limited CPU/memory/processes, and
bounded per-container `/workspace` and `/tmp` filesystems. The entry point creates
one generated project from the selected catalogue profile. Its environment has
only the profile/session selectors and runtime directories. Application session
cookies, access tokens and connection-ticket signing keys stay outside it.

## Activation checks

Before adding an immutable image to the gateway's qualified manifest, verify:

- Completion, hover, definition and diagnostics for the intended language
  standard, SDK headers and Python/PyPy minor version.
- Invalid syntax, large inputs, cancellation, rapid edits and stale responses.
- Child-inclusive memory/CPU limits, session quotas and concurrent cold starts.
- Rejected paths/configuration/commands, network isolation and cross-account
  document separation.
- Disconnect, authorization expiry, idle timeout and gateway shutdown cleanup.

Record the image ID, catalogue and configuration digests, and the qualification
report hash together. The gateway checks these bindings before admitting the
profile. The app and frontend feature flags can then be enabled after the WebSocket
route and service-specific signing keys have been configured.

Local stdio smoke tests establish protocol behaviour for the downloaded analysis
engines. Their results do not qualify an image or establish VM concurrency limits.
The application APIs continue to handle access checks and short-lived tickets;
they do not run language servers or relay keystrokes.

The [dedicated VM qualification plan](QUALIFICATION.md) includes an inert-by-default
image fixture runner. Explicit execution uses the production Docker/peer-policy
path and records configured limits and confirmed cleanup, while leaving hostile
isolation, admission/memory and concurrent-load qualification separate. It never
enables a profile automatically.

Upstream references: [clangd releases](https://github.com/clangd/clangd/releases),
[clangd compile commands](https://clangd.llvm.org/design/compile-commands),
[Pyright configuration](https://github.com/microsoft/pyright/blob/main/docs/configuration.md).


The installer can reuse checksum-addressed upstream archives in
`lsp_runtimes/cache/`. A read-only BuildKit bind supplies this optional cache;
archives are checked identically and never copied into the runtime layer. Keep
only `.gitkeep` in version control. Kotlin's bundled JBR is excluded and the SDK
JDK25 launches analysis; Kotlin compilation and APIs still use the selected
1.9/JDK8 or 2.4/JDK21 catalogue. Roslyn's analysis-only .NET10 SDK reads explicit
.NET6 reference assemblies and C#10 projects, with offline restore sources.
The judge runtime image and language catalogue are not modified by these tools.
