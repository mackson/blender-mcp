# Project Context — Blender MCP v2

## Overview
`blender-mcp-v2` bridges AI/multi-agent MCP clients (Antigravity IDE, VSCode/Codex, and compatible stdio MCP clients) with Blender (`4.0+` / `5.x`) through a TypeScript MCP Gateway (`src/mcp-server/`) and a self-contained Blender Python Runtime addon (`src/blender-addon/mcp_connector_v2.py`).

## Architecture (Cinematic Studio — Blender Runtime)
- **Execution Model (Hybrid)**: One shared default Blender instance (`127.0.0.1:9876`) for integration/orchestration plus optional isolated Blender instances on local ports (`BLENDER_INSTANCES` / `instance` tool) for parallel agent production and experimentation.
- **Communication Model (Local-first)**: Binds `127.0.0.1` by default. Remote binding requires explicit opt-in (`allow_remote=True` / `BLENDER_MCP_ALLOW_REMOTE=1`) AND a token of at least 16 characters.
- **MCP Gateway (`src/mcp-server/`)**:
  - Protocol: MCP over stdio (`@modelcontextprotocol/sdk`), Zod v4 (`^4.6.7`).
  - Security: Bearer token auth (`Authorization: Bearer` + `authenticate` message fallback) and tool/tier permission guard (`read`, `write`, `destructive`, `script`).
  - Bridge: Reconnecting WebSocket client (`ws`) with Ping/Pong heartbeat, per-request timeouts, and async task polling (`executeLongRunning`).
  - Managers: `TaskManagerService` (async task status/list/cancel/wait) and `SessionAndInstanceManager` (hybrid instance routing + project/checkpoint operations).
- **Blender Runtime (`src/blender-addon/mcp_connector_v2.py`)**:
  - Transport: Pluggable WebSocket server using `websockets` when installed (`src/blender-addon/requirements.txt`) with a hardened RFC 6455 fallback (`_recv_exact`, fragmentation reassembly, Ping/Pong/Close, locked `sendall`, multi-client).
  - Lifecycle: Explicit `ServerState` (`STOPPED`, `STARTING`, `RUNNING`, `STOPPING`, `ERROR`) managed by `ServerController` with clean thread join and timer unregistration.
  - Execution: Thread-safe `queue.Queue` processed on Blender's main thread via `bpy.app.timers` + `TaskManager` (`QUEUED`, `RUNNING`, `COMPLETED`, `FAILED`, `CANCELLED`).
  - Contract: Standardized Protocol v2.0 envelope (`{id, protocol_version, success, data, error, _meta}`).

## Tech Stack & Environment
- **TypeScript / Node.js**: Node `>=20.0.0`, TypeScript `5.7.2`, `@modelcontextprotocol/sdk`, `ws`, `zod` v4 (`^4.6.7`).
- **Python / Blender**: Blender 4.0+ / 5.3 (Python 3.13.13). Addon must remain a single self-contained `.py` file for Blender Add-on installation.

## Commands
- Build MCP server: `cd src/mcp-server && npm run build`
- Type-check MCP server: `cd src/mcp-server && npx tsc --noEmit`
- Run TypeScript tests: `cd src/mcp-server && npm test`
- Run Python tests (using Blender's Python or Python 3.10+): `python -m unittest discover -s tests/python -v`

## Security Rules
- Never bind `0.0.0.0` by default.
- Never log raw auth tokens or store secrets/credentials in `.session-manager/` or `PROJECT_CONTEXT.md`.
- `run_script` is gated by `allow_run_script` and restricted AST validation by default (`script_sandbox_mode="restricted"`), which enforces policy checks rather than an OS-level sandbox.
