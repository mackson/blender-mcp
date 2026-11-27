# Tasks — blender-mcp-v2

## Completed Tasks

### TASK-001: Harden Blender MCP v2 Security, Transport, Lifecycle, Async Tasks & Contracts
- **Status:** `completed`
- **Created:** `2026-11-26T10:28:00-03:00`
- **Updated:** `2026-11-26T10:39:00-03:00`
- **Objective:** Address all security, WebSocket protocol, lifecycle, async execution, contract consistency, and `bpy`/addon bugs identified in the multi-agent studio diagnostic, adopting the hybrid local runtime architecture.
- **Acceptance Criteria:**
  - [x] P0: Default bind `127.0.0.1`, remote guard (`allow_remote` + token >= 16 chars), Bearer/message token auth with `hmac.compare_digest`, schema validation, and `run_script` AST/permission guard.
  - [x] P0: Replaced `SimpleWebSocket` with `websockets` primary transport (`src/blender-addon/requirements.txt`) + hardened RFC 6455 fallback (`_recv_exact`, fragmentation, Ping/Pong/Close, `sendall`, structured logging).
  - [x] P1: Explicit server lifecycle (`STOPPED`, `STARTING`, `RUNNING`, `STOPPING`, `ERROR`) with clean socket close, thread join, and timer cleanup.
  - [x] P1: Event-driven `TaskManager` (`QUEUED`, `RUNNING`, `COMPLETED`, `FAILED`, `CANCELLED`) supporting non-blocking async execution and `task` MCP tool.
  - [x] P1: Standardized v2 MCP <-> Python contract, unified `status`, `get_scene_info` `filter_type` fix, and addon bug fixes (`L.clear`, `L.mat`, `render_preview`, `bake_textures`, `export_model`, `process_queue`, `server_loop`).
  - [x] P1: Automated Python unit tests (11/11), TypeScript tests (8/8 including cross-language Python <-> TS integration), and Blender 5.3 headless smoke test all pass.
  - [x] P2: Tool-level `PermissionGuard` (`readonly`, `standard`, `full`, allow/deny lists, destructive confirmation).
  - [x] P2: Hybrid multi-instance and session/checkpoint management (`session` and `instance` tools + addon `SessionManager`).
- **Evidence:**
  - Python unit tests: `python.exe -B -m unittest discover -s C:\blender-mcp-v2\tests\python -v` → 11 tests OK.
  - TypeScript build & tests: `npm run build` (exit 0) and `npm test` → 8/8 passing.
  - Blender 5.3 headless smoke test: `BLENDER_SMOKE_OK` (exit 0).
- **Next Action:** Start Blender with `MCP Connector v2` enabled (optionally `pip install -r src/blender-addon/requirements.txt` in Blender's Python) and run `node src/mcp-server/verify_connection.js` outside sandboxed environments.
