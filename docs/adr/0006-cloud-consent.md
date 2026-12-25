# ADR-0006: Cloud Escalation Requires Explicit Per-Session Consent and a Separate Broker

- **Status:** Accepted policy/design decision (IMPLEMENTATION Task 20 scope);
  Task 21 records the decision and does not claim cloud implementation
- **Date:** 2026-12-24 (recorded for Task 21; policy inputs recorded in
  `DESIGN.md` / `SAFETY.md` before this ADR)

## Context

`DESIGN.md` §6.2, `SAFETY.md` §4.6, §8.2–§9, and `IMPLEMENTATION.md` Task 20
define local-first behavior: local mode is the default and must have zero
egress, while cloud escalation is optional and must never be silent.
`SAFETY.md` §9.3 limits hybrid sends to one downscaled focused-window frame
plus redacted instruction/history, with a visible badge and audit metadata.
Text redaction does not remove secrets rendered as pixels.

The local agent and model server are intentionally network-isolated:
`config/skynet-agent-local.service` sets `PrivateNetwork=yes`,
`IPAddressDeny=any`, `IPAddressAllow=localhost` and restricts address
families; `config/llama-server.service` sets `PrivateNetwork=yes`,
`IPAddressDeny=any` and `RestrictAddressFamilies=AF_UNIX`. `docs/security.md`
§4 documents these directives and cautions that `AF_UNIX` alone is not
Internet isolation.

`docs/privacy.md` is the companion privacy specification called for by
`IMPLEMENTATION.md` Task 20; that file was not present in this tree when this
ADR was recorded. Until it and its consent/broker tests land, `SAFETY.md` and
Task 20 are the normative privacy specification. This ADR records the binding
consent boundary only.

## Decision

1. **Cloud is off by default.** The default privacy mode is `local`; no
   frames, audio, instructions or history may leave the machine in local
   mode. There is no silent escalation from a local failure or timeout.
2. **Deny escalation for sensitive or uncertain targets.** Secure,
   credential, banking and password-manager targets, and uncertain targets,
   must be denied cloud escalation. Denial is independent of model
   confidence or labels.
3. **Explicit per-session consent with reviewed scope/ROI.** Hybrid/cloud
   escalation requires explicit user consent scoped to the session, provider,
   model and exact region of interest (ROI). The consent object is
   `CloudConsent {provider, model, scope, frames, expires_at}` semantics from
   `IMPLEMENTATION.md` Task 20: visible badge, exact call/frame accounting and
   expiry; no consent means no cloud request. When redaction is offered, the
   user must review the ROI; text redaction alone does not sanitize pixels.
   Canary secrets rendered only as pixels must be covered by tests.
4. **Separate cloud broker, not the local-only agent.** The
   `skynet-cloud-broker` service is packaged separately and disabled by
   default (IMPLEMENTATION Task 19/20). Only an explicitly consented session
   may activate it. On consent, the broker—not the local agent or model
   server—receives exactly the approved crop plus necessary instruction and
   history. The local agent/model server retain no external route.
5. **Bounded calls, audit and immediate revoke.** Cloud calls are capped at
   **10 calls per session** (`SAFETY.md` §4.6 `max_cloud_calls` default) and
   recorded with provider, model, byte size and purpose; audit records never
   contain raw frames or secrets. Consent revocation is immediate and blocks
   further calls. Every hybrid call must have a valid consent and audit
   record; unconsented calls fail closed.

## Evidence

- `SAFETY.md` §4.6 sets the default budget `max_cloud_calls` to `10 / session`
  and §9.1 lists `local` as the default mode; §9.3 specifies one downscaled
  focused-window frame, redacted text/history, visible badge and per-call
  audit metadata (provider, model, byte size, purpose).
- `SAFETY.md` §8.2 requires the cloud traffic to belong to a separately
  consented cloud-broker process receiving only the approved ROI, never the
  full-frame pipe.
- `config/skynet-agent-local.service`, `config/llama-server.service` and
  `docs/security.md` §4 document the local network isolation; tests in
  `tests/security/test_rt01_rt17.py` include local-mode cloud-disabled and
  unit-egress checks (`test_rt09_local_mode_disables_cloud_and_unit_blocks_egress`).
- `IMPLEMENTATION.md` Task 20 defines the `CloudConsent` fields, separate
  broker, pixel-only redaction limitation, canary test, 10-call cap and
  immediate revoke requirements. No cloud broker implementation, `docs/privacy.md`
  or runtime cloud measurement is claimed by this ADR or Task 21; follow
  Task 20 evidence for implementation status.

## Consequences

- Local mode remains usable with zero cloud egress; hybrid/cloud require an
  explicit opt-in broker path and visible consent state.
- The user must review the actual ROI because hidden pixel secrets survive
  text redaction; the consent UI/badge must show what is being sent.
- The local agent and model server remain constrained; any future cloud
  provider integration must use the broker and pass consent, budget, audit and
  revocation checks before any request leaves the machine.
- No claim is made here that the broker is installed; packaging must keep its
  unit disabled by default, and release checks must verify local-only egress
  and the disabled broker state.
