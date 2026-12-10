# Changelog — CDT-SketchUp

## [0.1.3] — 2026-12-10

- TDQS: every served tool description now states its side effects (`Side-effects:` line) and carries `ToolAnnotations(read_only_hint=...)` from the capability registry (20 read-only / 48 mutating); no safety decisions changed — the registry values were already correct.
- `help` and `system_capabilities` accept an optional `tool_filter` (case-insensitive substring on tool names) for discovery; the capability fingerprint still describes the full static contract.
- Deprecated tools are now marked in their served descriptions: the 9 unmarked ones carry `Deprecated: use ...` (including `object_delete` → `delete_entity`); `push_pull_face` gains a registry replacement (`execute_geometry:push_pull_topology_face`). `create_edge`, `material_create`, `tag_create`, `selection_by_ids`, `selection_clear` have no strict replacement and are recorded for removal in 0.2.0.
- Docs: release/operations version strings corrected to 0.1.2; README quickstart no longer uses `uvx cdt-sketchup` (package is not on PyPI) — install from source instead; Tool Guide now documents `move_entity`/`rotate_entity`/`scale_entity` and a tiered workflow, and is dated 2026-12-10.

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

- Release 0.1.3: version bumped in `pyproject.toml`, `contract.py` (provider + extension), the Ruby extension, the RBZ default output and CI artifact name, README and release/operations docs. The managed `.227` service still runs the `v.0.1.2` build; deployment is separate from this source release.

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
