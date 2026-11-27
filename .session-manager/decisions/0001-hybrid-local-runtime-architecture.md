# ADR-0001: Hybrid Local Runtime Architecture & Security Baseline

- **Status:** Accepted
- **Date:** 2026-11-26
- **Context:** The multi-agent Cinematic Studio diagnostic identified critical gaps in `blender-mcp-v2`: unauthenticated `0.0.0.0:9876` binding with open `exec()`, a fragile manual WebSocket implementation (`SimpleWebSocket`), a 10s busy-wait queue timeout that abandons renders/bakes, implicit daemon thread lifecycle, inconsistent MCP <-> Python response keys, and `bpy` state leakage across tools.
- **Decision:**
  1. **Hybrid Execution, Local-First Transport:** Default to a single shared Blender instance bound to `127.0.0.1:9876`, while supporting optional isolated Blender instances on separate local ports via `BLENDER_INSTANCES` and the `instance` MCP tool. Remote non-loopback binding is disabled by default and requires explicit `allow_remote=True` plus a token of at least 16 characters.
  2. **Authentication & Permission Tiers:** Require token authentication (`Authorization: Bearer <token>` on WebSocket upgrade with `authenticate` message fallback, verified via `hmac.compare_digest`). Partition commands/tools into `read`, `write`, `destructive`, and `script` tiers, enforced on both the TypeScript Gateway (`PermissionGuard`) and Blender Runtime (`PermissionManager`, plus AST restriction for `run_script` in restricted mode).
  3. **Pluggable WebSocket Transport:** Use the mature `websockets` library as primary transport when installed (`src/blender-addon/requirements.txt`) and provide a hardened, full RFC 6455 fallback transport (`_recv_exact`, fragmentation reassembly, Ping/Pong/Close, locked `sendall`, explicit logging) so the single-file addon works out-of-the-box in standard Blender Python environments.
  4. **Explicit Lifecycle & Event-Driven Async Tasks:** Introduce `ServerState` (`STOPPED`, `STARTING`, `RUNNING`, `STOPPING`, `ERROR`) and an event-driven `TaskManager` (`QUEUED`, `RUNNING`, `COMPLETED`, `FAILED`, `CANCELLED`) so long-running renders/bakes never time out or drop results.
  5. **Standardized Protocol v2.0:** Normalize all responses to `{id, protocol_version, success, data, error, _meta}` with consistent semantic field names while preserving backward compatibility for legacy compact fields in the TS response schema.
- **Alternatives Considered:**
  - *Remote distributed cluster immediately:* Rejected to avoid premature complexity in v2.2; local hybrid + explicit remote opt-in preserves the path to distributed workers later.
  - *Hard requirement on `websockets` wheel:* Rejected because Blender's bundled Python does not ship `websockets` by default and addon installation is single-file `.py`.
- **Consequences:**
  - Existing local clients must pass or auto-discover the local token (`~/.blender-mcp/token-<port>` or `BLENDER_AUTH_TOKEN`) when connecting to Blender.
  - `L.clear()` only removes `MESH` objects by default, preserving cameras and lights.
