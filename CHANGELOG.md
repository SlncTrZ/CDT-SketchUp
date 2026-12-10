# Changelog — CDT-SketchUp

## [Unreleased]

- Fix provider entrypoint silently ignoring CLI args: `server.main()` now
  parses `--transport/--host/--port` (CLI wins over env, env wins over the
  built-in default); `--transport http` is accepted as an alias for
  `streamable-http`. The shipped start scripts pass `--port 8814`, which
  previously bound 8765 instead.
- Bridge now recovers after a failed start: `AppObserver` restarts it when a
  model is opened or activated, with exponential-backoff retry (1s, doubling,
  capped at 30s) and clear logging instead of dying until a manual menu click.
- Correct the stale bridge port 19876 → 9876 in README and both start scripts.
- Add real logging: Python `logging` (boot + bridge failures, level via
  `CDT_SKETCHUP_LOG_LEVEL`) and Ruby file logging to
  `%LOCALAPPDATA%/CDT-SketchUp/bridge.log`.
- Standalone Ruby bridge tests now run in CI (Linux + Windows).
- Version sync: `contract.py` extension version 0.1 → 0.1.2; doctor reads the
  provider port from `CDT_SKETCHUP_MCP_PORT`; RBZ default output is 0.1.2.
- `execute_geometry` gets a 30s bridge budget instead of the global 5s timeout.
- Remove the `allow_remote` / `allow_remote_bind` escape hatches: the provider
  and workstation agent are loopback-only, unconditionally.
- Deprecated tools: the 13 deprecated compatibility tools remain callable in
  0.1.x and are scheduled for removal in 0.2.0; use their `replacement` tools.

## [0.1.2] — 2026-10-23

- Add OSI-approved MIT License and update repository package metadata.
- Annotate all 68 tool parameters with detailed typed Field descriptions for Glama TDQS Grade A.
- Add ready-to-install MCP client quickstart configurations (Claude Desktop & Cursor) in README.

## [0.1.1] — 2026-10-10

- Documentation maintenance: current stable package 0.1.1 (tag `v.0.1.1`), user-facing installation/release guide and credential-safe rollback instructions.
- API contract remains `0.31`. No native feature or tool registration was changed by this release.
- Source release publication is separate from installed provider state and workstation-native verification.

## [0.1.0] — 2026-10-10

- Initial stable CDT product version under the `v.0.x.x` tag policy. Older benchmark, upstream and R&D evidence retains its original source identity.
