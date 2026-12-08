# Bounded LSP connection tickets

`zoj_lsp_auth` is the canonical, standard-library-only issuer/verifier shared by
the Contest and Problems ticket routes and the separate LSP gateway. It never
handles an SSO cookie, application bearer token, source document, filesystem
workspace, or language-server process.

Build the identical vendored wheel for both applications:

```sh
python3 packages/lsp-auth/build_wheel.py --out /tmp/lsp-auth-wheel
```

The wheel contains the canonical root `zoj_lsp_auth` source, fixed timestamps and
recorded SHA-256 hashes. Copy that one wheel into each application's `vendor/`
directory along with the generated `zoj_lsp_auth.sha256` file, then install the
pinned local requirement. Both Docker recipes verify that checksum before
installation. No registry download is needed for this package.

The package version comes from `zoj_lsp_auth.__version__`. Version 1.1.0 defines all 22 catalogue analysis profiles in `ANALYSIS_PROFILE_IDS` and
`supports_analysis_profile`. Both issuers use that common list before minting a
ticket. A signed ticket does not enable a profile: the gateway additionally requires
a qualified immutable image manifest. Unavailable analysis
must not disable code editing or submission. Ticket wire version 1 is unchanged.

Tickets use HMAC-SHA256 with a dedicated key for each issuer (`contest` and
`problems`), an explicit version/audience, a 30-second maximum authentication
lifetime and a random 128-bit `jti`. The gateway owns atomic single-use/replay and
capacity accounting. Origin, stable principal, resource context, active catalog
digest, profile, and 32-hex session identity are signed. No client filesystem URI
or command is signed or executed. The document URI comes from the trusted catalog
filename and server-assigned workspace identity.

Application routes must recheck current resource/identity/language permissions
on every renewal. A successful ticket grants a 60-second authorization lease;
clients renew after 30 seconds. The gateway response gives the actual remaining
lease, which must never exceed the signed ticket's issue time plus that bound.
Invalid/expired/replayed tickets, or changed account/resource/profile bindings,
cannot renew an existing connection. Disconnecting LSP must not discard a draft
or block submission.

Session request parsing is shared too: JSON only, at most 2 KiB, and only
`profileId`/optional `sessionId`. Source documents travel directly over the
authenticated WebSocket, never through the ticket-issuing application API.
