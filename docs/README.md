# Social Home — Documentation

Reference material for running and understanding Social Home.

## Contents

- **[principles.md](./principles.md)** — Design principles distilled
  from §2: households first, encryption-first, no third-party trust,
  fail closed on crypto, GPS truncation, layered architecture.
- **[architecture.md](./architecture.md)** — System shape: HFS ↔ GFS
  topology, identity (§4.1), progressive sync (§4.2), space crypto
  (§4.3), resilience (§4.4), and where each concern lives in the
  source tree.
- **[database.md](./database.md)** — Table-by-table reference for the
  v1 SQLite schema, grouped by domain. Source of truth is
  `socialhome/migrations/0001_initial.sql`.
- **[testing.md](./testing.md)** — Test strategy: layout, markers,
  the 90 % branch-coverage gate, the §27.9 release-blocker
  protocol tests under `tests/protocol/`, and the Python dependency
  lock (`uv.lock`) CI and the images install from.
- **[api.md](./api.md)** — REST API reference for the Household Federation
  Server (HFS) and Global Federation Server (GFS), plus WebSocket channels
  and the inbound federation inbox.
- **[crypto.md](./crypto.md)** — Cryptographic design: identity keys,
  pairing DH, per-space session keys, post-quantum migration (§25.8).
- **[protocol/](./protocol/)** — The federation protocol, feature by
  feature. Start with [protocol/README.md](./protocol/README.md) for the
  HFS ↔ GFS architecture overview.
- **[claude-plugins.md](./claude-plugins.md)** — The Claude Code
  plugin stack this repo ships in `.claude/settings.json`, and what
  each plugin contributes to the development workflow.
- **[operations/turn.md](./operations/turn.md)** — Operator recipe
  for deploying a TURN server (coturn) so two households behind
  symmetric NAT / strict firewalls can establish the federation
  WebRTC channel instead of staying on HTTPS-inbox fallback.
- **[operations/gfs-cluster.md](./operations/gfs-cluster.md)** — Running
  a GFS as several nodes on one database behind a load balancer: the
  `[cluster] route_tag` and the HAProxy rules that keep a public-highlight
  viewing session on the node that holds it; also the GFS's `[http]`
  server settings and running it without a reverse proxy (`[tls]`).
- **[display-api/](./display-api/README.md)** — The wall-panel JSON API
  (`/api/display/v1/`): versioning, JSON Schemas, fixtures, emoji
  attribution.
- **[operations/household-dashboard.md](./operations/household-dashboard.md)**
  — Enabling the wall-tablet household dashboard (own port `8100`), the
  Home Assistant App port mapping, keeping it on the home network, and
  ESPHome wall panels (firmware, web installer, pairing, Home Assistant
  privacy lock).

## Glossary

- **HFS — Household Federation Server.** The per-household instance.
  Runs either inside Home Assistant (`SOCIAL_HOME_MODE=ha`) or as a
  standalone service. Source lives under `socialhome/` (excluding
  `socialhome/global_server/`).
- **GFS — Global Federation Server.** A public relay service operated
  per community. Provides the public-space directory, the encrypted relay
  of public / global space content to followers, sealed household-to-
  household envelopes (invite links, and the relay fallback for paired
  households), and public moments and highlights (including the WebRTC
  signalling for a public highlight's viewers). It sends no push; a
  household's own WebRTC signalling travels inside its sealed federation
  envelopes, which a GFS may carry only as ciphertext. Source lives under
  `socialhome/global_server/`.
- **Space.** A group context shared across households — a private
  family space, a neighbourhood watch, a public community. Spaces are
  the unit of content federation.
- **Pairing.** The one-time handshake that establishes an end-to-end
  encrypted trust relationship between two HFS instances.
- **Envelope.** A signed, AES-256-GCM-encrypted JSON payload — the
  unit of federation traffic. Delivered over WebRTC DataChannel when
  possible, falling back to HTTPS inbox.

## Where the spec lives

The authoritative specification is `spec_work.md` in the
meta-repository (`social-home-io/social-home`), at the repo root. These
docs are derived from the current code plus the spec — when they
disagree, the code wins and the docs should be fixed. Spec section
references appear throughout as "§NN".
