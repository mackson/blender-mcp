bl_info = {
    "name": "MCP Connector v2",
    "blender": (4, 0, 0),
    "category": "Interface",
    "author": "Antigravity",
    "description": "Authenticated WebSocket runtime for MCP integration with multi-agent studio support",
    "version": (2, 2, 0),
}

import ast
import base64
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import queue
import random
import secrets
import socket
import struct
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import uuid

try:
    import bpy  # type: ignore
except ImportError:  # pragma: no cover - allows standalone tests to inject mock bpy
    bpy = None  # type: ignore

try:
    import asyncio
    import websockets  # type: ignore
    HAS_WEBSOCKETS_LIB = True
except ImportError:
    asyncio = None  # type: ignore
    websockets = None  # type: ignore
    HAS_WEBSOCKETS_LIB = False


# ============================================================================
# Logging & Constants
# ============================================================================

logger = logging.getLogger("blender_mcp")
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(
        logging.Formatter("[%(asctime)s] [%(levelname)s] [blender_mcp] %(message)s")
    )
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)

PROTOCOL_VERSION = "2.0"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9876
MAX_MESSAGE_BYTES = 4 * 1024 * 1024  # 4 MiB
DEFAULT_SYNC_TIMEOUT_MS = 30000
MAX_SYNC_TIMEOUT_MS = 300000
QUEUE_PROCESS_BUDGET_SECONDS = 0.05


class ServerState(str, Enum):
    STOPPED = "STOPPED"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    STOPPING = "STOPPING"
    ERROR = "ERROR"


class TaskStatus(str, Enum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class CommandScope(str, Enum):
    READ = "read"
    WRITE = "write"
    DESTRUCTIVE = "destructive"
    SCRIPT = "script"


COMMAND_SCOPES: Dict[str, CommandScope] = {
    "ping": CommandScope.READ,
    "authenticate": CommandScope.READ,
    "get_version": CommandScope.READ,
    "get_scene_info": CommandScope.READ,
    "task_status": CommandScope.READ,
    "task_list": CommandScope.READ,
    "session_info": CommandScope.READ,
    "create_primitive": CommandScope.WRITE,
    "apply_texture": CommandScope.WRITE,
    "set_material": CommandScope.WRITE,
    "generate_procedural": CommandScope.WRITE,
    "optimize_mesh": CommandScope.WRITE,
    "render_preview": CommandScope.WRITE,
    "bake_textures": CommandScope.WRITE,
    "export_model": CommandScope.WRITE,
    "submit_task": CommandScope.WRITE,
    "task_cancel": CommandScope.WRITE,
    "session_save": CommandScope.WRITE,
    "session_checkpoint": CommandScope.WRITE,
    "clear_scene": CommandScope.DESTRUCTIVE,
    "delete_objects": CommandScope.DESTRUCTIVE,
    "session_new": CommandScope.DESTRUCTIVE,
    "session_open": CommandScope.DESTRUCTIVE,
    "run_script": CommandScope.SCRIPT,
}

# Commands that cannot be wrapped as nested tasks
NON_TASKABLE_COMMANDS = {"ping", "authenticate", "submit_task", "task_status", "task_list", "task_cancel"}

BLOCKED_SCRIPT_MODULES = {
    "os",
    "subprocess",
    "sys",
    "shutil",
    "socket",
    "pathlib",
    "ctypes",
    "importlib",
    "pty",
    "fcntl",
    "multiprocessing",
    "urllib",
    "http",
    "requests",
    "asyncio",
    "builtins",
}

BLOCKED_SCRIPT_CALLS = {
    "eval",
    "exec",
    "compile",
    "__import__",
    "open",
    "breakpoint",
    "input",
    "getattr",
    "setattr",
    "delattr",
    "globals",
    "locals",
    "vars",
}

BLOCKED_SCRIPT_ATTRS = {
    "__subclasses__",
    "__globals__",
    "__builtins__",
    "__code__",
    "__closure__",
    "__class__",
    "__bases__",
    "__mro__",
    "__import__",
    "__dict__",
}


def _env_bool(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _default_token_file(port: int) -> str:
    return str(Path.home() / ".blender-mcp" / f"token-{port}")


def is_loopback_host(host: str) -> bool:
    if not host:
        return False
    normalized = host.strip().lower()
    if normalized in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        ip = ipaddress.ip_address(normalized)
        return ip.is_loopback
    except ValueError:
        return False


# ============================================================================
# Configuration, Auth & Permissions
# ============================================================================

@dataclass
class ServerConfig:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    allow_remote: bool = False
    auth_token: str = ""
    token_file: str = ""
    persist_local_token: bool = True
    allow_run_script: bool = True
    allow_destructive: bool = True
    script_sandbox_mode: str = "restricted"  # "restricted" | "unrestricted"
    allowed_roots: List[str] = field(default_factory=list)
    instance_id: str = "default"
    max_message_bytes: int = MAX_MESSAGE_BYTES
    sync_timeout_ms: int = DEFAULT_SYNC_TIMEOUT_MS
    prefer_fallback_transport: bool = False

    def validate_bind_policy(self) -> Optional[str]:
        if is_loopback_host(self.host):
            return None
        if not self.allow_remote:
            return (
                f"Refusing to bind non-loopback host '{self.host}' while allow_remote is disabled. "
                "Enable allow_remote and configure a strong token (>= 16 chars) to expose externally."
            )
        if len(self.auth_token or "") < 16:
            return (
                f"Refusing to bind non-loopback host '{self.host}' without a strong auth token "
                "(minimum 16 characters required)."
            )
        return None

    @classmethod
    def from_env_and_prefs(cls, prefs: Any = None) -> "ServerConfig":
        host = os.environ.get("BLENDER_MCP_HOST")
        if not host and prefs is not None:
            host = getattr(prefs, "host", None)
        host = (host or DEFAULT_HOST).strip()

        port_str = os.environ.get("BLENDER_MCP_PORT")
        if port_str and port_str.isdigit():
            port = int(port_str)
        elif prefs is not None and getattr(prefs, "port", None):
            port = int(getattr(prefs, "port"))
        else:
            port = DEFAULT_PORT

        allow_remote = _env_bool(
            "BLENDER_MCP_ALLOW_REMOTE",
            bool(getattr(prefs, "allow_remote", False)) if prefs is not None else False,
        )

        auth_token = (
            os.environ.get("BLENDER_MCP_TOKEN")
            or os.environ.get("BLENDER_AUTH_TOKEN")
            or (getattr(prefs, "auth_token", "") if prefs is not None else "")
            or ""
        ).strip()

        token_file = os.environ.get("BLENDER_MCP_TOKEN_FILE") or _default_token_file(port)

        allow_run_script = _env_bool(
            "BLENDER_MCP_ALLOW_RUN_SCRIPT",
            bool(getattr(prefs, "allow_run_script", True)) if prefs is not None else True,
        )
        allow_destructive = _env_bool(
            "BLENDER_MCP_ALLOW_DESTRUCTIVE",
            bool(getattr(prefs, "allow_destructive", True)) if prefs is not None else True,
        )
        sandbox_mode = (
            os.environ.get("BLENDER_MCP_SCRIPT_SANDBOX")
            or (getattr(prefs, "script_sandbox_mode", "restricted") if prefs is not None else "restricted")
        ).strip().lower()
        if sandbox_mode not in ("restricted", "unrestricted"):
            sandbox_mode = "restricted"

        roots_raw = os.environ.get("BLENDER_MCP_ALLOWED_ROOTS", "")
        allowed_roots = [r.strip() for r in roots_raw.split(os.pathsep) if r.strip()]

        instance_id = (
            os.environ.get("BLENDER_MCP_INSTANCE_ID")
            or (getattr(prefs, "instance_id", "default") if prefs is not None else "default")
            or "default"
        ).strip()

        prefer_fallback = _env_bool("BLENDER_MCP_PREFER_FALLBACK_TRANSPORT", False)

        return cls(
            host=host,
            port=port,
            allow_remote=allow_remote,
            auth_token=auth_token,
            token_file=token_file,
            persist_local_token=True,
            allow_run_script=allow_run_script,
            allow_destructive=allow_destructive,
            script_sandbox_mode=sandbox_mode,
            allowed_roots=allowed_roots,
            instance_id=instance_id,
            prefer_fallback_transport=prefer_fallback,
        )


class AuthManager:
    """Manages server authentication token generation, persistence, and verification."""

    def __init__(self, config: ServerConfig):
        self.config = config
        self._token: str = ""
        self._ephemeral_generated: bool = False
        self.ensure_token()

    @property
    def token(self) -> str:
        return self._token

    def ensure_token(self) -> str:
        if self.config.auth_token:
            self._token = self.config.auth_token
            self._ephemeral_generated = False
            return self._token

        self._token = secrets.token_urlsafe(32)
        self._ephemeral_generated = True
        self.config.auth_token = self._token

        if self.config.persist_local_token and is_loopback_host(self.config.host) and self.config.token_file:
            self._write_token_file(self.config.token_file, self._token)
        return self._token

    def regenerate_token(self) -> str:
        self.config.auth_token = ""
        return self.ensure_token()

    def _write_token_file(self, path_str: str, token: str) -> None:
        try:
            path = Path(path_str)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(token, encoding="utf-8")
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except OSError as exc:
            logger.warning("Could not persist local auth token file %s: %s", path_str, exc)

    def verify_token(self, candidate: Optional[str]) -> bool:
        if not candidate or not isinstance(candidate, str):
            return False
        if not self._token:
            return False
        return hmac.compare_digest(candidate.strip(), self._token)

    def extract_header_token(self, headers: Dict[str, str]) -> Optional[str]:
        lowered = {k.lower(): v for k, v in headers.items()}
        auth = lowered.get("authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        x_token = lowered.get("x-mcp-token", "")
        if x_token:
            return x_token.strip()
        return None

    def masked_token(self) -> str:
        if not self._token:
            return "<unset>"
        if len(self._token) <= 6:
            return "******"
        return f"***{self._token[-4:]}"


def validate_script_safety(script: str, restricted: bool = True) -> Tuple[bool, Optional[str]]:
    """
    AST policy guard for run_script when script_sandbox_mode == 'restricted'.

    Note: Python exec() is never a hardened OS sandbox. Authentication + restricted AST
    checks enforce studio policy and reduce accidental or unauthorized host access.
    """
    if not isinstance(script, str) or not script.strip():
        return False, "Script must be a non-empty string"

    try:
        tree = ast.parse(script)
    except SyntaxError as exc:
        return False, f"SyntaxError in script: {exc.msg} (line {exc.lineno})"

    if not restricted:
        return True, None

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id.startswith("__"):
            return False, f"Restricted script policy blocks name '{node.id}'"
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in BLOCKED_SCRIPT_MODULES:
                    return False, f"Restricted script policy blocks importing '{root}'"
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".")[0]
            if mod in BLOCKED_SCRIPT_MODULES:
                return False, f"Restricted script policy blocks importing from '{mod}'"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in BLOCKED_SCRIPT_CALLS:
                return False, f"Restricted script policy blocks call '{node.func.id}()'"
            if isinstance(node.func, ast.Attribute) and node.func.attr in BLOCKED_SCRIPT_CALLS:
                return False, f"Restricted script policy blocks call '.{node.func.attr}()'"
        elif isinstance(node, ast.Attribute):
            if node.attr in BLOCKED_SCRIPT_ATTRS or node.attr.startswith("__"):
                return False, f"Restricted script policy blocks attribute '{node.attr}'"

    return True, None


def validate_file_path(file_path: str, allowed_roots: List[str]) -> Tuple[bool, Optional[str]]:
    """Validate path against configured allowed_roots (if any)."""
    if not file_path or not isinstance(file_path, str):
        return False, "Path must be a non-empty string"
    if not allowed_roots:
        return True, None
    resolved = os.path.realpath(file_path)
    for root in allowed_roots:
        root_resolved = os.path.realpath(root)
        try:
            if os.path.commonpath([resolved, root_resolved]) == root_resolved:
                return True, None
        except ValueError:
            continue
    return False, f"Path '{file_path}' is outside allowed_roots"


class PermissionManager:
    """Enforces command-level permissions and script/path policies."""

    def __init__(self, config: ServerConfig):
        self.config = config

    def check_command(self, cmd: str, params: Dict[str, Any]) -> Tuple[bool, Optional[str], Optional[str], Optional[str]]:
        scope = COMMAND_SCOPES.get(cmd)
        if scope is None:
            return False, "UNKNOWN_COMMAND", f"Unknown command: {cmd}", "Check supported command list"

        if cmd == "submit_task":
            inner_cmd = params.get("command") or params.get("type")
            if not isinstance(inner_cmd, str) or inner_cmd not in COMMAND_SCOPES:
                return False, "INVALID_PARAMS", f"Unknown task command: {inner_cmd}", "Provide a valid command name"
            if inner_cmd in NON_TASKABLE_COMMANDS:
                return False, "INVALID_PARAMS", f"Command '{inner_cmd}' cannot be submitted as an async task", None
            inner_params = params.get("params")
            if inner_params is None:
                inner_params = {}
            if not isinstance(inner_params, dict):
                return False, "INVALID_PARAMS", "Task params must be an object", None
            return self.check_command(inner_cmd, inner_params)

        if scope == CommandScope.SCRIPT and not self.config.allow_run_script:
            return (
                False,
                "PERMISSION_DENIED",
                "run_script is disabled by server policy",
                "Enable allow_run_script in MCP addon preferences if script execution is required",
            )

        if scope == CommandScope.DESTRUCTIVE and not self.config.allow_destructive:
            return (
                False,
                "PERMISSION_DENIED",
                f"Destructive command '{cmd}' is disabled by server policy",
                "Enable allow_destructive in MCP addon preferences to allow scene-resetting actions",
            )

        if cmd == "run_script":
            script = params.get("script", "")
            ok, reason = validate_script_safety(
                script, restricted=(self.config.script_sandbox_mode == "restricted")
            )
            if not ok:
                return (
                    False,
                    "SCRIPT_POLICY_VIOLATION",
                    reason or "Script rejected by security policy",
                    "Use bpy/L APIs without restricted OS/process/reflection calls",
                )

        return True, None, None, None


def validate_request(raw: Any) -> Tuple[bool, Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Validate incoming JSON message structure against Protocol v2.0 contract."""
    if not isinstance(raw, dict):
        return False, None, make_error_response(
            "invalid", "INVALID_REQUEST", "Request payload must be a JSON object"
        )

    rid = raw.get("id")
    if not isinstance(rid, str) or not rid or len(rid) > 128:
        return False, None, make_error_response(
            "invalid", "INVALID_REQUEST", "Request 'id' must be a non-empty string (<= 128 chars)"
        )

    cmd = raw.get("type")
    if not isinstance(cmd, str) or not cmd:
        return False, None, make_error_response(
            rid, "INVALID_REQUEST", "Request 'type' must be a non-empty string"
        )
    if cmd not in COMMAND_SCOPES:
        return False, None, make_error_response(
            rid, "UNKNOWN_COMMAND", f"Unknown command: {cmd}"
        )

    params = raw.get("params")
    if params is None:
        params = {}
    elif not isinstance(params, dict):
        return False, None, make_error_response(
            rid, "INVALID_PARAMS", "Request 'params' must be an object when provided"
        )

    is_async = raw.get("async", False)
    if not isinstance(is_async, bool):
        return False, None, make_error_response(
            rid, "INVALID_PARAMS", "Request 'async' must be a boolean"
        )

    timeout_ms = raw.get("timeout_ms")
    if timeout_ms is not None:
        if not isinstance(timeout_ms, (int, float)) or isinstance(timeout_ms, bool) or timeout_ms <= 0:
            return False, None, make_error_response(
                rid, "INVALID_PARAMS", "Request 'timeout_ms' must be a positive number"
            )

    normalized = {
        "id": rid,
        "type": cmd,
        "params": params,
        "async": is_async,
        "timeout_ms": int(min(timeout_ms, MAX_SYNC_TIMEOUT_MS)) if timeout_ms is not None else DEFAULT_SYNC_TIMEOUT_MS,
    }
    return True, normalized, None


def make_success_response(
    request_id: str, data: Any, duration_ms: Optional[float] = None
) -> Dict[str, Any]:
    resp: Dict[str, Any] = {
        "id": request_id,
        "protocol_version": PROTOCOL_VERSION,
        "success": True,
        "data": data,
    }
    if duration_ms is not None:
        resp["_meta"] = {"duration_ms": round(duration_ms, 2)}
    return resp


def make_error_response(
    request_id: str,
    code: str,
    message: str,
    suggestion: Optional[str] = None,
    duration_ms: Optional[float] = None,
) -> Dict[str, Any]:
    err: Dict[str, Any] = {"code": code, "message": str(message)[:500]}
    if suggestion:
        err["suggestion"] = suggestion
    resp: Dict[str, Any] = {
        "id": request_id,
        "protocol_version": PROTOCOL_VERSION,
        "success": False,
        "error": err,
    }
    if duration_ms is not None:
        resp["_meta"] = {"duration_ms": round(duration_ms, 2)}
    return resp


# ============================================================================
# OBJECT LIBRARY (L) - Token-Efficient Pre-built Functions
# ============================================================================

def _set_bsdf_input(bsdf: Any, names: Tuple[str, ...], value: Any) -> bool:
    """Safely set a Principled BSDF input across Blender 3.x / 4.x / 5.x socket renames."""
    if bsdf is None or not hasattr(bsdf, "inputs"):
        return False
    for name in names:
        sock = bsdf.inputs.get(name) if hasattr(bsdf.inputs, "get") else None
        if sock is None and name in bsdf.inputs:
            sock = bsdf.inputs[name]
        if sock is not None:
            sock.default_value = value
            return True
    return False


class L:
    """
    Object Library for token-efficient 3D creation.
    All functions use short parameter names to minimize tokens.
    """

    # ========== PRIMITIVES ==========
    @staticmethod
    def cube(l=None, s=1, n=None):
        """Create cube. l=location, s=size, n=name"""
        loc = tuple(l if l is not None else [0, 0, 0])
        bpy.ops.mesh.primitive_cube_add(size=s, location=loc)
        o = bpy.context.active_object
        if n:
            o.name = n
        return o

    @staticmethod
    def sphere(l=None, r=0.5, seg=16, n=None):
        """Create sphere. l=location, r=radius, seg=segments, n=name"""
        loc = tuple(l if l is not None else [0, 0, 0])
        bpy.ops.mesh.primitive_uv_sphere_add(
            radius=r, segments=seg, ring_count=max(4, seg // 2), location=loc
        )
        o = bpy.context.active_object
        if n:
            o.name = n
        return o

    @staticmethod
    def cyl(l=None, r=0.5, h=1, n=None):
        """Create cylinder. l=location, r=radius, h=height, n=name"""
        loc = tuple(l if l is not None else [0, 0, 0])
        bpy.ops.mesh.primitive_cylinder_add(radius=r, depth=h, location=loc)
        o = bpy.context.active_object
        if n:
            o.name = n
        return o

    @staticmethod
    def cone(l=None, r=0.5, h=1, n=None):
        """Create cone. l=location, r=radius, h=height, n=name"""
        loc = tuple(l if l is not None else [0, 0, 0])
        bpy.ops.mesh.primitive_cone_add(radius1=r, depth=h, location=loc)
        o = bpy.context.active_object
        if n:
            o.name = n
        return o

    @staticmethod
    def plane(l=None, s=1, n=None):
        """Create plane. l=location, s=size, n=name"""
        loc = tuple(l if l is not None else [0, 0, 0])
        bpy.ops.mesh.primitive_plane_add(size=s, location=loc)
        o = bpy.context.active_object
        if n:
            o.name = n
        return o

    @staticmethod
    def torus(l=None, R=1, r=0.25, n=None):
        """Create torus. l=location, R=major radius, r=minor radius, n=name"""
        loc = tuple(l if l is not None else [0, 0, 0])
        bpy.ops.mesh.primitive_torus_add(major_radius=R, minor_radius=r, location=loc)
        o = bpy.context.active_object
        if n:
            o.name = n
        return o

    @staticmethod
    def ico(l=None, r=0.5, sub=2, n=None):
        """Create icosphere. l=location, r=radius, sub=subdivisions, n=name"""
        loc = tuple(l if l is not None else [0, 0, 0])
        bpy.ops.mesh.primitive_ico_sphere_add(radius=r, subdivisions=sub, location=loc)
        o = bpy.context.active_object
        if n:
            o.name = n
        return o

    # ========== FURNITURE ==========
    @staticmethod
    def table(l=None, s=1, n=None):
        """Create table with legs. l=location, s=scale, n=name"""
        loc = l if l is not None else [0, 0, 0]
        bpy.ops.mesh.primitive_cube_add(size=1, location=(loc[0], loc[1], loc[2] + s * 0.45))
        top = bpy.context.active_object
        top.name = n or f"Table_{random.randint(1000, 9999)}"
        top.scale = (s * 1.2, s * 0.8, s * 0.05)

        legs = []
        for x, y in [(-0.5, -0.35), (0.5, -0.35), (-0.5, 0.35), (0.5, 0.35)]:
            bpy.ops.mesh.primitive_cube_add(
                size=1, location=(loc[0] + x * s, loc[1] + y * s, loc[2] + s * 0.2)
            )
            leg = bpy.context.active_object
            leg.scale = (s * 0.05, s * 0.05, s * 0.4)
            legs.append(leg)

        bpy.ops.object.select_all(action="DESELECT")
        top.select_set(True)
        for leg in legs:
            leg.select_set(True)
        bpy.context.view_layer.objects.active = top
        bpy.ops.object.join()
        bpy.ops.object.transform_apply(scale=True)
        return top

    @staticmethod
    def chair(l=None, s=1, n=None):
        """Create simple chair. l=location, s=scale, n=name"""
        loc = l if l is not None else [0, 0, 0]
        bpy.ops.mesh.primitive_cube_add(size=1, location=(loc[0], loc[1], loc[2] + s * 0.25))
        seat = bpy.context.active_object
        seat.name = n or f"Chair_{random.randint(1000, 9999)}"
        seat.scale = (s * 0.4, s * 0.4, s * 0.05)

        bpy.ops.mesh.primitive_cube_add(
            size=1, location=(loc[0], loc[1] + s * 0.18, loc[2] + s * 0.5)
        )
        back = bpy.context.active_object
        back.scale = (s * 0.4, s * 0.03, s * 0.3)

        parts = [back]
        for x, y in [(-0.15, -0.15), (0.15, -0.15), (-0.15, 0.15), (0.15, 0.15)]:
            bpy.ops.mesh.primitive_cube_add(
                size=1, location=(loc[0] + x * s, loc[1] + y * s, loc[2] + s * 0.12)
            )
            leg = bpy.context.active_object
            leg.scale = (s * 0.03, s * 0.03, s * 0.25)
            parts.append(leg)

        bpy.ops.object.select_all(action="DESELECT")
        seat.select_set(True)
        for p in parts:
            p.select_set(True)
        bpy.context.view_layer.objects.active = seat
        bpy.ops.object.join()
        bpy.ops.object.transform_apply(scale=True)
        return seat

    @staticmethod
    def shelf(l=None, s=1, shelves=4, n=None):
        """Create bookshelf. l=location, s=scale, shelves=number of shelves, n=name"""
        loc = l if l is not None else [0, 0, 0]
        parts = []

        for x in [-0.45, 0.45]:
            bpy.ops.mesh.primitive_cube_add(size=1, location=(loc[0] + x * s, loc[1], loc[2] + s))
            side = bpy.context.active_object
            side.scale = (s * 0.03, s * 0.3, s * 1)
            parts.append(side)

        bpy.ops.mesh.primitive_cube_add(size=1, location=(loc[0], loc[1] + s * 0.14, loc[2] + s))
        back = bpy.context.active_object
        back.scale = (s * 0.9, s * 0.02, s * 1)
        parts.append(back)

        for i in range(shelves):
            h = loc[2] + (i + 0.5) * s * 2 / shelves
            bpy.ops.mesh.primitive_cube_add(size=1, location=(loc[0], loc[1], h))
            sh = bpy.context.active_object
            sh.scale = (s * 0.9, s * 0.3, s * 0.02)
            parts.append(sh)

        base = parts[0]
        base.name = n or f"Shelf_{random.randint(1000, 9999)}"
        bpy.ops.object.select_all(action="DESELECT")
        for p in parts:
            p.select_set(True)
        bpy.context.view_layer.objects.active = base
        bpy.ops.object.join()
        bpy.ops.object.transform_apply(scale=True)
        return base

    # ========== SPECIAL OBJECTS ==========
    @staticmethod
    def cauldron(l=None, s=1, n=None):
        """Create cauldron/pot. l=location, s=scale, n=name"""
        loc = l if l is not None else [0, 0, 0]
        bpy.ops.mesh.primitive_cylinder_add(
            radius=s * 0.4, depth=s * 0.5, location=(loc[0], loc[1], loc[2] + s * 0.25)
        )
        pot = bpy.context.active_object
        pot.name = n or f"Cauldron_{random.randint(1000, 9999)}"
        return pot

    @staticmethod
    def potion(l=None, s=0.3, color=None, n=None):
        """Create potion bottle. l=location, s=scale, color=[r,g,b], n=name"""
        loc = l if l is not None else [0, 0, 0]
        bpy.ops.mesh.primitive_cylinder_add(
            radius=s * 0.3, depth=s * 0.6, location=(loc[0], loc[1], loc[2] + s * 0.3)
        )
        body = bpy.context.active_object
        body.name = n or f"Potion_{random.randint(1000, 9999)}"

        bpy.ops.mesh.primitive_cylinder_add(
            radius=s * 0.1, depth=s * 0.3, location=(loc[0], loc[1], loc[2] + s * 0.75)
        )
        neck = bpy.context.active_object

        bpy.ops.object.select_all(action="DESELECT")
        body.select_set(True)
        neck.select_set(True)
        bpy.context.view_layer.objects.active = body
        bpy.ops.object.join()

        if color:
            L.mat(body, "GLASS", color)

        return body

    @staticmethod
    def book(l=None, s=0.3, n=None):
        """Create book. l=location, s=scale, n=name"""
        loc = tuple(l if l is not None else [0, 0, 0])
        bpy.ops.mesh.primitive_cube_add(size=1, location=loc)
        book = bpy.context.active_object
        book.name = n or f"Book_{random.randint(1000, 9999)}"
        book.scale = (s * 0.7, s * 1, s * 0.1)
        bpy.ops.object.transform_apply(scale=True)
        return book

    @staticmethod
    def candle(l=None, s=0.2, n=None):
        """Create candle. l=location, s=scale, n=name"""
        loc = l if l is not None else [0, 0, 0]
        bpy.ops.mesh.primitive_cylinder_add(
            radius=s * 0.2, depth=s * 1, location=(loc[0], loc[1], loc[2] + s * 0.5)
        )
        candle = bpy.context.active_object
        candle.name = n or f"Candle_{random.randint(1000, 9999)}"
        return candle

    # ========== ENVIRONMENT ==========
    @staticmethod
    def room(size=None, l=None, n=None):
        """Create room (floor + walls, no ceiling). size=[w,d,h], l=location, n=name"""
        sz = size if size is not None else [10, 10, 3]
        loc = l if l is not None else [0, 0, 0]
        parts = []
        w, d, h = sz

        bpy.ops.mesh.primitive_plane_add(size=1, location=(loc[0], loc[1], loc[2]))
        floor = bpy.context.active_object
        floor.scale = (w / 2, d / 2, 1)
        parts.append(floor)

        walls_data = [
            ((0, -d / 2, h / 2), (w, 0.1, h)),
            ((0, d / 2, h / 2), (w, 0.1, h)),
            ((-w / 2, 0, h / 2), (0.1, d, h)),
            ((w / 2, 0, h / 2), (0.1, d, h)),
        ]
        for pos, scale in walls_data:
            bpy.ops.mesh.primitive_cube_add(
                size=1, location=(loc[0] + pos[0], loc[1] + pos[1], loc[2] + pos[2])
            )
            wall = bpy.context.active_object
            wall.scale = (scale[0] / 2, scale[1] / 2, scale[2] / 2)
            parts.append(wall)

        base = parts[0]
        base.name = n or "Room"
        bpy.ops.object.select_all(action="DESELECT")
        for p in parts:
            p.select_set(True)
        bpy.context.view_layer.objects.active = base
        bpy.ops.object.join()
        bpy.ops.object.transform_apply(scale=True)
        return base

    @staticmethod
    def tree(l=None, s=2, style="LOW_POLY", n=None):
        """Create tree. l=location, s=size, style=LOW_POLY/REALISTIC, n=name"""
        loc = l if l is not None else [0, 0, 0]
        bpy.ops.mesh.primitive_cylinder_add(
            radius=s * 0.1, depth=s, location=(loc[0], loc[1], loc[2] + s / 2)
        )
        trunk = bpy.context.active_object
        trunk.name = n or f"Tree_{random.randint(1000, 9999)}"

        if style == "LOW_POLY":
            bpy.ops.mesh.primitive_ico_sphere_add(
                radius=s * 0.5, subdivisions=2, location=(loc[0], loc[1], loc[2] + s * 1.2)
            )
        else:
            bpy.ops.mesh.primitive_uv_sphere_add(
                radius=s * 0.5, location=(loc[0], loc[1], loc[2] + s * 1.2)
            )
        foliage = bpy.context.active_object

        bpy.ops.object.select_all(action="DESELECT")
        trunk.select_set(True)
        foliage.select_set(True)
        bpy.context.view_layer.objects.active = trunk
        bpy.ops.object.join()
        return trunk

    @staticmethod
    def rock(l=None, s=1, n=None):
        """Create rock. l=location, s=size, n=name"""
        loc = tuple(l if l is not None else [0, 0, 0])
        bpy.ops.mesh.primitive_ico_sphere_add(radius=s / 2, subdivisions=2, location=loc)
        rock = bpy.context.active_object
        rock.name = n or f"Rock_{random.randint(1000, 9999)}"

        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="SELECT")
        bpy.ops.transform.vertex_random(offset=s * 0.15, seed=random.randint(0, 9999))
        bpy.ops.object.mode_set(mode="OBJECT")

        rock.scale = (
            1 + random.uniform(-0.2, 0.2),
            1 + random.uniform(-0.2, 0.2),
            0.7 + random.uniform(-0.2, 0.2),
        )
        bpy.ops.object.transform_apply(scale=True)
        return rock

    # ========== MATERIALS ==========
    @staticmethod
    def mat(obj, preset="MATTE", c=None):
        """Apply material. obj=object, preset=MATTE/METAL/GLASS/WOOD/GLOW, c=color[r,g,b]"""
        color = c if c is not None else [0.8, 0.8, 0.8]
        presets = {
            "MATTE": {"m": 0.0, "r": 1.0},
            "METAL": {"m": 1.0, "r": 0.3},
            "METALLIC": {"m": 1.0, "r": 0.3},
            "GLASS": {"m": 0.0, "r": 0.0, "t": 1.0},
            "PLASTIC": {"m": 0.0, "r": 0.4},
            "WOOD": {"m": 0.0, "r": 0.7},
            "STONE": {"m": 0.0, "r": 0.8},
            "FABRIC": {"m": 0.0, "r": 0.9},
            "GLOW": {"m": 0.0, "r": 0.5, "e": 5.0},
            "EMISSIVE": {"m": 0.0, "r": 0.5, "e": 5.0},
        }
        cfg = presets.get(preset.upper(), presets["MATTE"])

        mat = bpy.data.materials.new(name=f"{obj.name}_{preset}")
        mat.use_nodes = True
        bsdf = mat.node_tree.nodes.get("Principled BSDF")
        if bsdf:
            rgba = (color[0], color[1], color[2], 1.0)
            _set_bsdf_input(bsdf, ("Base Color",), rgba)
            _set_bsdf_input(bsdf, ("Metallic",), cfg.get("m", 0.0))
            _set_bsdf_input(bsdf, ("Roughness",), cfg.get("r", 0.5))
            if "t" in cfg:
                _set_bsdf_input(bsdf, ("Transmission Weight", "Transmission"), cfg["t"])
            if "e" in cfg:
                _set_bsdf_input(bsdf, ("Emission Color", "Emission"), rgba)
                _set_bsdf_input(bsdf, ("Emission Strength",), cfg["e"])

        if obj.data.materials:
            obj.data.materials[0] = mat
        else:
            obj.data.materials.append(mat)
        return mat

    # ========== UTILITIES ==========
    @staticmethod
    def dup(obj, l=None):
        """Duplicate object. obj=source, l=new location"""
        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj
        bpy.ops.object.duplicate()
        new = bpy.context.active_object
        if l is not None:
            new.location = tuple(l)
        return new

    @staticmethod
    def scatter(obj, n=5, area=None, seed=None):
        """Scatter copies. obj=source, n=count, area=[x,y,z] spread, seed=random seed"""
        spread = area if area is not None else [2, 2, 0]
        if seed is not None:
            random.seed(seed)
        copies = []
        for _ in range(n):
            new = L.dup(
                obj,
                [
                    obj.location.x + random.uniform(-spread[0], spread[0]),
                    obj.location.y + random.uniform(-spread[1], spread[1]),
                    obj.location.z + random.uniform(-spread[2], spread[2]),
                ],
            )
            new.rotation_euler[2] = random.uniform(0, math.pi * 2)
            scale = random.uniform(0.8, 1.2)
            new.scale = (scale, scale, scale)
            copies.append(new)
        return copies

    @staticmethod
    def clear(include_all: bool = False):
        """Delete mesh objects in scene (or all objects if include_all=True)."""
        targets = [
            obj
            for obj in list(bpy.data.objects)
            if include_all or getattr(obj, "type", None) == "MESH"
        ]
        for obj in targets:
            bpy.data.objects.remove(obj, do_unlink=True)
        return len(targets)

    @staticmethod
    def move(obj, l):
        """Move object. obj=object, l=[x,y,z]"""
        obj.location = tuple(l)
        return obj

    @staticmethod
    def rot(obj, r):
        """Rotate object. obj=object, r=[x,y,z] in degrees"""
        obj.rotation_euler = (
            math.radians(r[0]),
            math.radians(r[1]),
            math.radians(r[2]),
        )
        return obj

    @staticmethod
    def scale(obj, s):
        """Scale object. obj=object, s=scale or [x,y,z]"""
        if isinstance(s, (int, float)):
            obj.scale = (s, s, s)
        else:
            obj.scale = tuple(s)
        return obj


# ============================================================================
# Task Manager & Session Manager
# ============================================================================

@dataclass
class TaskRecord:
    task_id: str
    command: str
    params: Dict[str, Any]
    request_id: str
    status: TaskStatus = TaskStatus.QUEUED
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    completed_at: Optional[float] = None
    result: Optional[Any] = None
    error: Optional[Dict[str, Any]] = None

    def to_dict(self, include_result: bool = True) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "task_id": self.task_id,
            "command": self.command,
            "status": self.status.value,
            "created_at": round(self.created_at, 3),
            "started_at": round(self.started_at, 3) if self.started_at is not None else None,
            "completed_at": round(self.completed_at, 3) if self.completed_at is not None else None,
        }
        if self.started_at is not None and self.completed_at is not None:
            payload["duration_ms"] = round((self.completed_at - self.started_at) * 1000, 2)
        if include_result and self.result is not None:
            payload["result"] = self.result
        if self.error is not None:
            payload["error"] = self.error
        return payload


class TaskManager:
    """Manages synchronous and asynchronous main-thread bpy task execution."""

    def __init__(self, execution_queue: "queue.Queue[Callable[[], None]]", max_history: int = 200):
        self._queue = execution_queue
        self._max_history = max_history
        self._tasks: Dict[str, TaskRecord] = {}
        self._lock = threading.Lock()

    def counts(self) -> Dict[str, int]:
        with self._lock:
            queued = sum(1 for t in self._tasks.values() if t.status == TaskStatus.QUEUED)
            running = sum(1 for t in self._tasks.values() if t.status == TaskStatus.RUNNING)
            total = len(self._tasks)
        return {"queued": queued, "running": running, "total": total}

    def _prune_locked(self) -> None:
        if len(self._tasks) <= self._max_history:
            return
        completed_ids = [
            tid
            for tid, rec in sorted(self._tasks.items(), key=lambda kv: kv[1].created_at)
            if rec.status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED)
        ]
        while len(self._tasks) > self._max_history and completed_ids:
            self._tasks.pop(completed_ids.pop(0), None)

    def submit(
        self,
        command: str,
        params: Dict[str, Any],
        request_id: str,
        runner: Callable[[], Dict[str, Any]],
    ) -> TaskRecord:
        task_id = f"task_{uuid.uuid4().hex[:12]}"
        record = TaskRecord(
            task_id=task_id,
            command=command,
            params=params,
            request_id=request_id,
            status=TaskStatus.QUEUED,
        )
        with self._lock:
            self._tasks[task_id] = record
            self._prune_locked()

        def job() -> None:
            with self._lock:
                if record.status == TaskStatus.CANCELLED:
                    return
                record.status = TaskStatus.RUNNING
                record.started_at = time.time()

            try:
                response = runner()
                with self._lock:
                    record.completed_at = time.time()
                    if response.get("success"):
                        record.status = TaskStatus.COMPLETED
                        record.result = response.get("data")
                    else:
                        record.status = TaskStatus.FAILED
                        record.error = response.get("error") or {
                            "code": "TASK_FAILED",
                            "message": "Task execution failed",
                        }
            except Exception as exc:
                logger.exception("Unhandled error in async task %s (%s)", task_id, command)
                with self._lock:
                    record.completed_at = time.time()
                    record.status = TaskStatus.FAILED
                    record.error = {"code": "INTERNAL_ERROR", "message": str(exc)[:500]}

        self._queue.put(job)
        return record

    def run_sync(
        self,
        request_id: str,
        runner: Callable[[], Dict[str, Any]],
        timeout_s: float,
    ) -> Dict[str, Any]:
        done = threading.Event()
        holder: Dict[str, Any] = {}

        def runner_with_signal() -> Dict[str, Any]:
            try:
                holder["response"] = runner()
            except Exception as exc:
                logger.exception("Unhandled error executing sync request %s", request_id)
                holder["response"] = make_error_response(
                    request_id, "INTERNAL_ERROR", str(exc)
                )
            finally:
                done.set()
            return holder["response"]

        record = self.submit("sync_request", {}, request_id, runner_with_signal)
        if not done.wait(timeout=timeout_s):
            cancelled, _, _ = self.cancel_task(record.task_id)
            if not cancelled:
                if done.is_set():
                    with self._lock:
                        self._tasks.pop(record.task_id, None)
                    return holder["response"]
                return make_error_response(
                    request_id,
                    "TASK_STILL_RUNNING",
                    f"Request is still running as task {record.task_id}",
                    f"Poll task({{action:'status',task_id:'{record.task_id}'}}) for the result",
                )
            with self._lock:
                self._tasks.pop(record.task_id, None)
            return make_error_response(
                request_id,
                "TIMEOUT",
                f"Request was cancelled before execution after {round(timeout_s * 1000)}ms",
                "Use async=true or submit_task for long-running operations",
            )
        with self._lock:
            self._tasks.pop(record.task_id, None)
        return holder.get(
            "response",
            make_error_response(request_id, "INTERNAL_ERROR", "Missing response from execution queue"),
        )

    def get_status(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            rec = self._tasks.get(task_id)
            return rec.to_dict(include_result=True) if rec else None

    def list_tasks(self, limit: int = 20, status_filter: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            records = list(self._tasks.values())
        records.sort(key=lambda r: r.created_at, reverse=True)
        if status_filter:
            records = [r for r in records if r.status.value == status_filter.upper()]
        return [r.to_dict(include_result=False) for r in records[: max(1, min(limit, 100))]]

    def cancel_task(self, task_id: str) -> Tuple[bool, Optional[Dict[str, Any]], Optional[str]]:
        with self._lock:
            rec = self._tasks.get(task_id)
            if rec is None:
                return False, None, f"Task not found: {task_id}"
            if rec.status == TaskStatus.QUEUED:
                rec.status = TaskStatus.CANCELLED
                rec.completed_at = time.time()
                return True, rec.to_dict(include_result=False), None
            if rec.status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED):
                return False, rec.to_dict(include_result=False), f"Task already in terminal state {rec.status.value}"
            return False, rec.to_dict(include_result=False), "Cannot cancel a task that is already RUNNING on Blender main thread"

    def fail_queued_on_shutdown(self) -> None:
        with self._lock:
            now = time.time()
            for rec in self._tasks.values():
                if rec.status == TaskStatus.QUEUED:
                    rec.status = TaskStatus.CANCELLED
                    rec.completed_at = now
                    rec.error = {"code": "SERVER_STOPPING", "message": "Server stopped before task ran"}


class SessionManager:
    """Tracks project/session metadata and checkpoints for studio workflows."""

    def __init__(self, instance_id: str):
        self.instance_id = instance_id
        self.session_id = f"sess_{uuid.uuid4().hex[:10]}"
        self.project_name = "Untitled"
        self.created_at = time.time()
        self.last_saved_at: Optional[float] = None
        self.checkpoints: List[Dict[str, Any]] = []

    def info(self) -> Dict[str, Any]:
        blend_filepath = getattr(getattr(bpy, "data", None), "filepath", "") or ""
        scene = getattr(getattr(bpy, "context", None), "scene", None)
        scene_name = getattr(scene, "name", "Scene") if scene else "Scene"
        obj_count = len(getattr(getattr(bpy, "data", None), "objects", [])) if bpy else 0
        return {
            "session_id": self.session_id,
            "instance_id": self.instance_id,
            "project_name": self.project_name,
            "blend_filepath": blend_filepath,
            "scene_name": scene_name,
            "objects_count": obj_count,
            "checkpoints_count": len(self.checkpoints),
            "checkpoints": self.checkpoints[-10:],
            "created_at": round(self.created_at, 3),
            "last_saved_at": round(self.last_saved_at, 3) if self.last_saved_at else None,
        }


# ============================================================================
# Scene & Blender Command Handlers
# ============================================================================

def _snapshot_selection() -> Tuple[Any, List[Any]]:
    view_layer = bpy.context.view_layer
    active = getattr(view_layer.objects, "active", None)
    selected = []
    for obj in list(bpy.data.objects):
        try:
            if obj.select_get():
                selected.append(obj)
        except Exception:
            pass
    return active, selected


def _restore_selection(active: Any, selected: List[Any]) -> None:
    try:
        bpy.ops.object.select_all(action="DESELECT")
    except Exception:
        pass
    for obj in selected:
        try:
            if obj and obj.name in bpy.data.objects:
                obj.select_set(True)
        except Exception:
            pass
    try:
        if active and active.name in bpy.data.objects:
            bpy.context.view_layer.objects.active = active
        else:
            bpy.context.view_layer.objects.active = None
    except Exception:
        pass


def _select_eevee_engine() -> str:
    """Resolve valid EEVEE engine identifier across Blender 4.x and 5.x."""
    scene = bpy.context.scene
    render_enum = scene.render.bl_rna.properties.get("engine") if hasattr(scene.render, "bl_rna") else None
    if render_enum is not None:
        identifiers = {item.identifier for item in render_enum.enum_items}
        for candidate in ("BLENDER_EEVEE_NEXT", "BLENDER_EEVEE"):
            if candidate in identifiers:
                return candidate
    return "BLENDER_EEVEE_NEXT"


def handle_create_primitive(params: Dict[str, Any]) -> Dict[str, Any]:
    primitive_type = str(params.get("primitive_type", "CUBE")).upper()
    name = params.get("name")
    size = float(params.get("size", 1.0))
    location = tuple(params.get("location", [0, 0, 0]))
    rotation = params.get("rotation", [0, 0, 0])
    segments = int(params.get("segments", 32))

    primitive_ops = {
        "CUBE": lambda: bpy.ops.mesh.primitive_cube_add(size=size, location=location),
        "SPHERE": lambda: bpy.ops.mesh.primitive_uv_sphere_add(
            radius=size / 2, segments=segments, ring_count=max(4, segments // 2), location=location
        ),
        "CYLINDER": lambda: bpy.ops.mesh.primitive_cylinder_add(
            radius=size / 2, depth=size, vertices=segments, location=location
        ),
        "CONE": lambda: bpy.ops.mesh.primitive_cone_add(
            radius1=size / 2, depth=size, vertices=segments, location=location
        ),
        "PLANE": lambda: bpy.ops.mesh.primitive_plane_add(size=size, location=location),
        "TORUS": lambda: bpy.ops.mesh.primitive_torus_add(
            major_radius=size / 2, minor_radius=size / 6, location=location
        ),
        "MONKEY": lambda: bpy.ops.mesh.primitive_monkey_add(size=size, location=location),
        "CIRCLE": lambda: bpy.ops.mesh.primitive_circle_add(
            radius=size / 2, vertices=segments, location=location
        ),
        "GRID": lambda: bpy.ops.mesh.primitive_grid_add(size=size, location=location),
    }

    if primitive_type not in primitive_ops:
        return {
            "error": f"Unknown primitive: {primitive_type}",
            "available": list(primitive_ops.keys()),
        }

    # Primitive operators add geometry to the *active object's mesh* when Blender is
    # in Edit Mode (no new object, location is local to the edited object). Always
    # create in Object Mode so a brand-new object is made.
    if bpy.context.mode != "OBJECT":
        try:
            bpy.ops.object.mode_set(mode="OBJECT")
        except RuntimeError:
            pass
        if bpy.context.mode != "OBJECT":
            return {
                "error": f"Cannot create primitive: Blender is in {bpy.context.mode} mode",
                "code": "INVALID_MODE",
            }

    before = {o.as_pointer() for o in bpy.data.objects}
    result = primitive_ops[primitive_type]()
    new_objs = [o for o in bpy.data.objects if o.as_pointer() not in before]
    if "FINISHED" not in result or len(new_objs) != 1:
        return {
            "error": f"Primitive creation did not create exactly one new object (result={set(result)}, new={len(new_objs)})",
            "code": "CREATE_PRIMITIVE_FAILED",
        }
    obj = new_objs[0]
    if name:
        obj.name = name
    obj.location = tuple(float(v) for v in location)
    if any(float(r) != 0.0 for r in rotation):
        obj.rotation_euler = tuple(float(r) for r in rotation)

    return {
        "name": obj.name,
        "type": obj.type,
        "primitive_type": primitive_type,
        "location": [round(float(v), 3) for v in obj.location],
    }


def handle_export_model(params: Dict[str, Any], config: ServerConfig) -> Dict[str, Any]:
    object_names = params.get("object_names", [])
    format_type = str(params.get("format", "GLB")).upper()
    output_path = params.get("output_path", "")
    apply_modifiers = bool(params.get("apply_modifiers", True))

    if not output_path:
        return {"error": "output_path is required"}

    path_ok, path_err = validate_file_path(output_path, config.allowed_roots)
    if not path_ok:
        return {"error": path_err or "Invalid output_path"}

    output_dir = os.path.dirname(output_path)
    if output_dir and not os.path.exists(output_dir):
        os.makedirs(output_dir, exist_ok=True)

    prev_active, prev_selected = _snapshot_selection()
    try:
        bpy.ops.object.select_all(action="DESELECT")
        objects_to_export = []

        if object_names:
            for name in object_names:
                obj = bpy.data.objects.get(name)
                if obj:
                    obj.select_set(True)
                    objects_to_export.append(obj)
        else:
            for obj in bpy.data.objects:
                if obj.visible_get() and obj.type == "MESH":
                    obj.select_set(True)
                    objects_to_export.append(obj)

        if not objects_to_export:
            return {"error": "No objects to export"}

        if format_type == "FBX":
            bpy.ops.export_scene.fbx(
                filepath=output_path, use_selection=True, use_mesh_modifiers=apply_modifiers
            )
        elif format_type in ("GLB", "GLTF"):
            bpy.ops.export_scene.gltf(
                filepath=output_path,
                use_selection=True,
                export_apply=apply_modifiers,
                export_format="GLB" if format_type == "GLB" else "GLTF_SEPARATE",
            )
        elif format_type == "OBJ":
            bpy.ops.wm.obj_export(
                filepath=output_path, export_selected_objects=True, apply_modifiers=apply_modifiers
            )
        else:
            return {"error": f"Unsupported format: {format_type}"}

        file_size_kb = (
            round(os.path.getsize(output_path) / 1024, 2) if os.path.exists(output_path) else 0
        )
        return {
            "output_path": output_path,
            "format": format_type,
            "objects_count": len(objects_to_export),
            "file_size_kb": file_size_kb,
        }
    except Exception as exc:
        logger.exception("Error in handle_export_model")
        return {"error": str(exc)}
    finally:
        _restore_selection(prev_active, prev_selected)


def handle_apply_texture(params: Dict[str, Any], config: ServerConfig) -> Dict[str, Any]:
    object_name = params.get("object_name", "")
    texture_path = params.get("texture_path", "")
    material_name = params.get("material_name")
    uv_project = str(params.get("uv_project", "AUTO")).upper()
    tiling = params.get("tiling", [1, 1])

    if not object_name:
        return {"error": "object_name is required"}

    path_ok, path_err = validate_file_path(texture_path, config.allowed_roots)
    if not path_ok:
        return {"error": path_err or "Invalid texture_path"}
    if not os.path.exists(texture_path):
        return {"error": f"Texture file not found: {texture_path}"}

    obj = bpy.data.objects.get(object_name)
    if not obj:
        return {"error": f"Object not found: {object_name}"}
    if obj.type != "MESH":
        return {"error": f"Object must be MESH, got {obj.type}"}

    uv_generated = False
    prev_active, prev_selected = _snapshot_selection()
    try:
        if not obj.data.uv_layers:
            uv_generated = True
            bpy.ops.object.select_all(action="DESELECT")
            bpy.context.view_layer.objects.active = obj
            obj.select_set(True)
            bpy.ops.object.mode_set(mode="EDIT")
            bpy.ops.mesh.select_all(action="SELECT")
            if uv_project in ("AUTO", "SMART"):
                bpy.ops.uv.smart_project()
            elif uv_project == "BOX":
                bpy.ops.uv.cube_project()
            elif uv_project == "SPHERE":
                bpy.ops.uv.sphere_project()
            elif uv_project == "CYLINDER":
                bpy.ops.uv.cylinder_project()
            bpy.ops.object.mode_set(mode="OBJECT")
    finally:
        _restore_selection(prev_active, prev_selected)

    mat_name = material_name or f"{object_name}_textured"
    mat = bpy.data.materials.new(name=mat_name)
    mat.use_nodes = True
    nodes = mat.node_tree.nodes
    links = mat.node_tree.links
    nodes.clear()

    output = nodes.new("ShaderNodeOutputMaterial")
    output.location = (400, 0)
    bsdf = nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.location = (0, 0)
    tex_image = nodes.new("ShaderNodeTexImage")
    tex_image.location = (-400, 0)
    tex_image.image = bpy.data.images.load(texture_path)
    mapping = nodes.new("ShaderNodeMapping")
    mapping.location = (-600, 0)
    mapping.inputs["Scale"].default_value[0] = tiling[0]
    mapping.inputs["Scale"].default_value[1] = tiling[1]
    tex_coord = nodes.new("ShaderNodeTexCoord")
    tex_coord.location = (-800, 0)

    links.new(tex_coord.outputs["UV"], mapping.inputs["Vector"])
    links.new(mapping.outputs["Vector"], tex_image.inputs["Vector"])
    links.new(tex_image.outputs["Color"], bsdf.inputs["Base Color"])
    links.new(bsdf.outputs["BSDF"], output.inputs["Surface"])

    if obj.data.materials:
        obj.data.materials[0] = mat
    else:
        obj.data.materials.append(mat)

    return {
        "object_name": object_name,
        "material_name": mat.name,
        "texture_applied": True,
        "uv_generated": uv_generated,
    }


def handle_set_material(params: Dict[str, Any]) -> Dict[str, Any]:
    object_name = params.get("object_name", "")
    preset = str(params.get("preset", "MATTE")).upper()
    color = params.get("color", [0.8, 0.8, 0.8])
    roughness = params.get("roughness")
    metallic = params.get("metallic")

    if not object_name:
        return {"error": "object_name is required"}

    obj = bpy.data.objects.get(object_name)
    if not obj:
        return {"error": f"Object not found: {object_name}"}
    if not hasattr(obj.data, "materials"):
        return {"error": f"Object {object_name} does not support materials"}

    presets = {
        "METALLIC": {"metallic": 1.0, "roughness": 0.3},
        "PLASTIC": {"metallic": 0.0, "roughness": 0.4},
        "GLASS": {"metallic": 0.0, "roughness": 0.0, "transmission": 1.0},
        "WOOD": {"metallic": 0.0, "roughness": 0.7},
        "STONE": {"metallic": 0.0, "roughness": 0.8},
        "FABRIC": {"metallic": 0.0, "roughness": 0.9},
        "EMISSIVE": {"metallic": 0.0, "roughness": 0.5, "emission": 5.0},
        "MATTE": {"metallic": 0.0, "roughness": 1.0},
    }

    if preset not in presets:
        return {"error": f"Unknown preset: {preset}", "available": list(presets.keys())}

    mat_cfg = presets[preset].copy()
    if roughness is not None:
        mat_cfg["roughness"] = roughness
    if metallic is not None:
        mat_cfg["metallic"] = metallic

    mat_name = f"{object_name}_{preset.lower()}"
    mat = bpy.data.materials.new(name=mat_name)
    mat.use_nodes = True
    # Look the node up by type, not by name: node names are localized by the
    # Blender UI language (e.g. "BSDF - Pré-fundamentado"), so
    # nodes.get("Principled BSDF") returns None and the values were silently skipped.
    nodes = mat.node_tree.nodes
    bsdf = next((n for n in nodes if n.bl_idname == "ShaderNodeBsdfPrincipled"), None)
    if bsdf is None:
        bsdf = nodes.new("ShaderNodeBsdfPrincipled")
        out = next((n for n in nodes if n.bl_idname == "ShaderNodeOutputMaterial"), None)
        if out is None:
            out = nodes.new("ShaderNodeOutputMaterial")
        mat.node_tree.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])

    if bsdf:
        rgba = (color[0], color[1], color[2], 1.0)
        _set_bsdf_input(bsdf, ("Base Color",), rgba)
        _set_bsdf_input(bsdf, ("Metallic",), mat_cfg.get("metallic", 0.0))
        _set_bsdf_input(bsdf, ("Roughness",), mat_cfg.get("roughness", 0.5))
        if "transmission" in mat_cfg:
            _set_bsdf_input(bsdf, ("Transmission Weight", "Transmission"), mat_cfg["transmission"])
        if "emission" in mat_cfg:
            _set_bsdf_input(bsdf, ("Emission Color", "Emission"), rgba)
            _set_bsdf_input(bsdf, ("Emission Strength",), mat_cfg["emission"])

    if obj.data.materials:
        obj.data.materials[0] = mat
    else:
        obj.data.materials.append(mat)

    return {
        "object_name": object_name,
        "material_name": mat.name,
        "preset": preset,
    }


def handle_generate_procedural(params: Dict[str, Any]) -> Dict[str, Any]:
    proc_type = str(params.get("proc_type", "TREE")).upper()
    style = str(params.get("style", "LOW_POLY")).upper()
    size = float(params.get("size", 2.0))
    seed = params.get("seed", random.randint(0, 99999))
    location = tuple(params.get("location", [0, 0, 0]))
    complexity = str(params.get("complexity", "MEDIUM")).upper()

    rng = random.Random(seed)
    complexity_map = {
        "SIMPLE": {"branches": 3, "segments": 4, "rocks": 3},
        "MEDIUM": {"branches": 6, "segments": 8, "rocks": 6},
        "COMPLEX": {"branches": 12, "segments": 16, "rocks": 12},
    }
    settings = complexity_map.get(complexity, complexity_map["MEDIUM"])

    try:
        if proc_type == "TREE":
            bpy.ops.mesh.primitive_cylinder_add(
                radius=size * 0.1,
                depth=size,
                vertices=settings["segments"],
                location=(location[0], location[1], location[2] + size / 2),
            )
            trunk = bpy.context.active_object
            trunk.name = f"Tree_{seed}"

            foliage_radius = size * 0.6
            if style == "LOW_POLY":
                bpy.ops.mesh.primitive_ico_sphere_add(
                    radius=foliage_radius,
                    subdivisions=2,
                    location=(location[0], location[1], location[2] + size * 1.2),
                )
            else:
                bpy.ops.mesh.primitive_uv_sphere_add(
                    radius=foliage_radius,
                    segments=16,
                    ring_count=12,
                    location=(location[0], location[1], location[2] + size * 1.2),
                )
            foliage = bpy.context.active_object
            foliage.name = f"Foliage_{seed}"

            bpy.ops.object.select_all(action="DESELECT")
            trunk.select_set(True)
            foliage.select_set(True)
            bpy.context.view_layer.objects.active = trunk
            bpy.ops.object.join()

            obj = bpy.context.active_object
            return {
                "object_name": obj.name,
                "type": proc_type,
                "vertices": len(obj.data.vertices),
                "faces": len(obj.data.polygons),
            }

        if proc_type == "ROCK":
            subdivisions = 2 if style == "LOW_POLY" else 3
            bpy.ops.mesh.primitive_ico_sphere_add(
                radius=size / 2, subdivisions=subdivisions, location=location
            )
            rock = bpy.context.active_object
            rock.name = f"Rock_{seed}"

            bpy.ops.object.mode_set(mode="EDIT")
            bpy.ops.mesh.select_all(action="SELECT")
            bpy.ops.transform.vertex_random(offset=size * 0.15, seed=int(seed))
            bpy.ops.object.mode_set(mode="OBJECT")

            rock.scale = (
                1 + rng.uniform(-0.3, 0.3),
                1 + rng.uniform(-0.3, 0.3),
                0.7 + rng.uniform(-0.2, 0.2),
            )
            bpy.ops.object.transform_apply(scale=True)

            return {
                "object_name": rock.name,
                "type": proc_type,
                "vertices": len(rock.data.vertices),
                "faces": len(rock.data.polygons),
            }

        if proc_type == "TERRAIN":
            subdivisions = settings["segments"] * 2
            bpy.ops.mesh.primitive_grid_add(
                size=size * 2,
                x_subdivisions=subdivisions,
                y_subdivisions=subdivisions,
                location=location,
            )
            terrain = bpy.context.active_object
            terrain.name = f"Terrain_{seed}"

            bpy.ops.object.mode_set(mode="EDIT")
            bpy.ops.mesh.select_all(action="SELECT")
            bpy.ops.transform.vertex_random(offset=size * 0.2, seed=int(seed))
            bpy.ops.object.mode_set(mode="OBJECT")
            bpy.ops.object.shade_smooth()

            return {
                "object_name": terrain.name,
                "type": proc_type,
                "vertices": len(terrain.data.vertices),
                "faces": len(terrain.data.polygons),
            }

        if proc_type == "BUILDING":
            bpy.ops.mesh.primitive_cube_add(
                size=size, location=(location[0], location[1], location[2] + size / 2)
            )
            building = bpy.context.active_object
            building.name = f"Building_{seed}"

            building.scale[2] = 1.5 + rng.uniform(0, 1)
            bpy.ops.object.transform_apply(scale=True)

            roof_height = size * 0.3
            bpy.ops.mesh.primitive_cone_add(
                radius1=size * 0.75,
                depth=roof_height,
                vertices=4,
                location=(location[0], location[1], location[2] + size * building.scale[2] + roof_height / 2),
            )
            roof = bpy.context.active_object
            roof.rotation_euler[2] = math.radians(45)

            bpy.ops.object.select_all(action="DESELECT")
            building.select_set(True)
            roof.select_set(True)
            bpy.context.view_layer.objects.active = building
            bpy.ops.object.join()

            obj = bpy.context.active_object
            return {
                "object_name": obj.name,
                "type": proc_type,
                "vertices": len(obj.data.vertices),
                "faces": len(obj.data.polygons),
            }

        return {"error": f"Unknown procedural type: {proc_type}"}
    except Exception as exc:
        logger.exception("Error in handle_generate_procedural")
        return {"error": str(exc)}


def handle_optimize_mesh(params: Dict[str, Any]) -> Dict[str, Any]:
    object_name = params.get("object_name", "")
    target_ratio = float(params.get("target_ratio", 0.5))
    preserve_bounds = bool(params.get("preserve_bounds", True))
    symmetry = bool(params.get("symmetry", False))

    if not object_name:
        return {"error": "object_name is required"}

    obj = bpy.data.objects.get(object_name)
    if not obj:
        return {"error": f"Object not found: {object_name}"}
    if obj.type != "MESH":
        return {"error": f"Object must be MESH, got {obj.type}"}

    prev_active, prev_selected = _snapshot_selection()
    try:
        original_verts = len(obj.data.vertices)
        original_faces = len(obj.data.polygons)

        bpy.ops.object.select_all(action="DESELECT")
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)

        modifier = obj.modifiers.new(name="Decimate", type="DECIMATE")
        modifier.ratio = target_ratio
        modifier.use_symmetry = symmetry
        if preserve_bounds:
            modifier.decimate_type = "COLLAPSE"

        bpy.ops.object.modifier_apply(modifier=modifier.name)

        new_verts = len(obj.data.vertices)
        new_faces = len(obj.data.polygons)
        reduction = round((1 - new_faces / original_faces) * 100, 1) if original_faces > 0 else 0.0

        return {
            "object_name": object_name,
            "original_vertices": original_verts,
            "original_faces": original_faces,
            "new_vertices": new_verts,
            "new_faces": new_faces,
            "reduction_percent": reduction,
        }
    except Exception as exc:
        logger.exception("Error in handle_optimize_mesh")
        return {"error": str(exc)}
    finally:
        _restore_selection(prev_active, prev_selected)


def handle_render_preview(params: Dict[str, Any], config: ServerConfig) -> Dict[str, Any]:
    output_path = params.get("output_path", "")
    resolution = params.get("resolution", [512, 512])
    camera_angle = str(params.get("camera_angle", "ISOMETRIC")).upper()
    samples = int(params.get("samples", 32))
    transparent = bool(params.get("transparent", False))

    if not output_path:
        return {"error": "output_path is required"}

    path_ok, path_err = validate_file_path(output_path, config.allowed_roots)
    if not path_ok:
        return {"error": path_err or "Invalid output_path"}

    output_dir = os.path.dirname(output_path)
    if output_dir and not os.path.exists(output_dir):
        os.makedirs(output_dir, exist_ok=True)

    scene = bpy.context.scene
    orig_camera = scene.camera
    orig_res_x = scene.render.resolution_x
    orig_res_y = scene.render.resolution_y
    orig_res_pct = scene.render.resolution_percentage
    orig_filepath = scene.render.filepath
    orig_file_format = scene.render.image_settings.file_format
    orig_transparent = scene.render.film_transparent
    orig_cycles_samples = getattr(getattr(scene, "cycles", None), "samples", None)
    orig_eevee_samples = getattr(getattr(scene, "eevee", None), "taa_render_samples", None)

    temp_cam = None
    temp_cam_data = None
    try:
        start_time = time.time()

        if camera_angle == "CURRENT" and orig_camera is not None:
            cam = orig_camera
        else:
            temp_cam_data = bpy.data.cameras.new(name="RenderCam")
            temp_cam = bpy.data.objects.new("RenderCam", temp_cam_data)
            bpy.context.collection.objects.link(temp_cam)
            cam = temp_cam

            distance = 10
            if camera_angle == "FRONT":
                cam.location = (0, -distance, 0)
                cam.rotation_euler = (math.radians(90), 0, 0)
            elif camera_angle == "TOP":
                cam.location = (0, 0, distance)
                cam.rotation_euler = (0, 0, 0)
            elif camera_angle == "SIDE":
                cam.location = (distance, 0, 0)
                cam.rotation_euler = (math.radians(90), 0, math.radians(90))
            else:
                cam.location = (distance * 0.7, -distance * 0.7, distance * 0.7)
                cam.rotation_euler = (math.radians(55), 0, math.radians(45))

        scene.camera = cam
        scene.render.resolution_x = int(resolution[0])
        scene.render.resolution_y = int(resolution[1])
        scene.render.resolution_percentage = 100
        scene.render.filepath = output_path
        scene.render.image_settings.file_format = (
            "PNG" if output_path.lower().endswith(".png") else "JPEG"
        )
        scene.render.film_transparent = transparent

        if scene.render.engine == "CYCLES" and hasattr(scene, "cycles"):
            scene.cycles.samples = samples
        elif scene.render.engine in ("BLENDER_EEVEE_NEXT", "BLENDER_EEVEE") and hasattr(scene, "eevee"):
            scene.eevee.taa_render_samples = samples

        bpy.ops.render.render(write_still=True)

        render_time = round(time.time() - start_time, 2)
        file_size_kb = (
            round(os.path.getsize(output_path) / 1024, 2) if os.path.exists(output_path) else 0
        )

        return {
            "output_path": output_path,
            "resolution": [int(resolution[0]), int(resolution[1])],
            "render_time_seconds": render_time,
            "file_size_kb": file_size_kb,
        }
    except Exception as exc:
        logger.exception("Error in handle_render_preview")
        return {"error": str(exc)}
    finally:
        scene.camera = orig_camera
        scene.render.resolution_x = orig_res_x
        scene.render.resolution_y = orig_res_y
        scene.render.resolution_percentage = orig_res_pct
        scene.render.filepath = orig_filepath
        scene.render.image_settings.file_format = orig_file_format
        scene.render.film_transparent = orig_transparent
        if orig_cycles_samples is not None and hasattr(scene, "cycles"):
            scene.cycles.samples = orig_cycles_samples
        if orig_eevee_samples is not None and hasattr(scene, "eevee"):
            scene.eevee.taa_render_samples = orig_eevee_samples
        if temp_cam is not None:
            try:
                bpy.data.objects.remove(temp_cam, do_unlink=True)
            except Exception:
                pass
        if temp_cam_data is not None:
            try:
                bpy.data.cameras.remove(temp_cam_data)
            except Exception:
                pass


def handle_bake_textures(params: Dict[str, Any], config: ServerConfig) -> Dict[str, Any]:
    object_name = params.get("object_name", "")
    bake_types = params.get("bake_types", ["DIFFUSE", "NORMAL", "AO"])
    output_dir = params.get("output_dir", "")
    resolution = int(params.get("resolution", 1024))
    samples = int(params.get("samples", 64))
    margin = int(params.get("margin", 4))
    highpoly_source = params.get("highpoly_source")
    cage_extrusion = float(params.get("cage_extrusion", 0.1))

    if not object_name:
        return {"error": "object_name is required"}
    if not output_dir:
        return {"error": "output_dir is required"}

    path_ok, path_err = validate_file_path(output_dir, config.allowed_roots)
    if not path_ok:
        return {"error": path_err or "Invalid output_dir"}

    obj = bpy.data.objects.get(object_name)
    if not obj:
        return {"error": f"Object not found: {object_name}"}
    if obj.type != "MESH":
        return {"error": f"Object must be MESH, got {obj.type}"}

    if not obj.data.uv_layers:
        return {"error": f"Object {object_name} has no UV map. Run UV unwrap first."}

    if not os.path.exists(output_dir):
        os.makedirs(output_dir, exist_ok=True)

    scene = bpy.context.scene
    bake_cfg = scene.render.bake
    orig_engine = scene.render.engine
    orig_cycles_samples = getattr(getattr(scene, "cycles", None), "samples", None)
    orig_cycles_bake_type = getattr(getattr(scene, "cycles", None), "bake_type", None)
    orig_margin = bake_cfg.margin
    orig_use_clear = bake_cfg.use_clear
    orig_selected_to_active = bake_cfg.use_selected_to_active
    orig_cage_extrusion = bake_cfg.cage_extrusion
    orig_pass_direct = bake_cfg.use_pass_direct
    orig_pass_indirect = bake_cfg.use_pass_indirect
    orig_pass_color = bake_cfg.use_pass_color

    prev_active, prev_selected = _snapshot_selection()
    created_tex_node = None
    mat_nodes = None
    temp_images: List[Any] = []

    try:
        start_time = time.time()
        baked_maps: List[str] = []

        scene.render.engine = "CYCLES"
        if hasattr(scene, "cycles"):
            scene.cycles.samples = samples
            scene.cycles.bake_type = "COMBINED"

        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj

        if not obj.data.materials:
            mat = bpy.data.materials.new(name=f"{object_name}_bake_mat")
            obj.data.materials.append(mat)
        else:
            mat = obj.data.materials[0]

        mat.use_nodes = True
        mat_nodes = mat.node_tree.nodes

        bake_type_map = {
            "COMBINED": "COMBINED",
            "DIFFUSE": "DIFFUSE",
            "NORMAL": "NORMAL",
            "AO": "AO",
            "ROUGHNESS": "ROUGHNESS",
            "METALLIC": "EMIT",
            "EMIT": "EMIT",
            "SHADOW": "SHADOW",
        }

        tex_node = None
        for node in mat_nodes:
            if node.type == "TEX_IMAGE" and node.name == "BakeTarget":
                tex_node = node
                break
        if tex_node is None:
            tex_node = mat_nodes.new("ShaderNodeTexImage")
            tex_node.name = "BakeTarget"
            created_tex_node = tex_node

        for bake_type in bake_types:
            img_name = f"{object_name}_{bake_type.lower()}"
            if bake_type == "NORMAL":
                color_space = "Non-Color"
                use_float = True
            elif bake_type in ("ROUGHNESS", "METALLIC", "AO"):
                color_space = "Non-Color"
                use_float = False
            else:
                color_space = "sRGB"
                use_float = False

            img = bpy.data.images.new(
                name=img_name,
                width=resolution,
                height=resolution,
                alpha=False,
                float_buffer=use_float,
            )
            img.colorspace_settings.name = color_space
            temp_images.append(img)
            tex_node.image = img

            for node in mat_nodes:
                node.select = False
            tex_node.select = True
            mat_nodes.active = tex_node

            bake_cfg.margin = margin
            bake_cfg.use_clear = True

            if bake_type == "NORMAL" and highpoly_source:
                highpoly = bpy.data.objects.get(highpoly_source)
                if highpoly:
                    bake_cfg.use_selected_to_active = True
                    bake_cfg.cage_extrusion = cage_extrusion
                    highpoly.select_set(True)
                else:
                    bake_cfg.use_selected_to_active = False
            else:
                bake_cfg.use_selected_to_active = False

            blender_bake_type = bake_type_map.get(bake_type, "COMBINED")
            if bake_type == "DIFFUSE":
                bake_cfg.use_pass_direct = False
                bake_cfg.use_pass_indirect = False
                bake_cfg.use_pass_color = True
            bpy.ops.object.bake(type=blender_bake_type)

            output_path = os.path.join(output_dir, f"{img_name}.png")
            img.filepath_raw = output_path
            img.file_format = "PNG"
            img.save()
            baked_maps.append(output_path)

            bpy.data.images.remove(img)
            temp_images.remove(img)

        total_time = round(time.time() - start_time, 2)
        return {
            "object_name": object_name,
            "baked_maps": baked_maps,
            "output_dir": output_dir,
            "resolution": resolution,
            "total_time_seconds": total_time,
        }
    except Exception as exc:
        logger.exception("Error in handle_bake_textures")
        return {"error": str(exc)}
    finally:
        for img in temp_images:
            try:
                bpy.data.images.remove(img)
            except Exception:
                pass
        if created_tex_node is not None and mat_nodes is not None:
            try:
                mat_nodes.remove(created_tex_node)
            except Exception:
                pass
        scene.render.engine = orig_engine
        if orig_cycles_samples is not None and hasattr(scene, "cycles"):
            scene.cycles.samples = orig_cycles_samples
        if orig_cycles_bake_type is not None and hasattr(scene, "cycles"):
            scene.cycles.bake_type = orig_cycles_bake_type
        bake_cfg.margin = orig_margin
        bake_cfg.use_clear = orig_use_clear
        bake_cfg.use_selected_to_active = orig_selected_to_active
        bake_cfg.cage_extrusion = orig_cage_extrusion
        bake_cfg.use_pass_direct = orig_pass_direct
        bake_cfg.use_pass_indirect = orig_pass_indirect
        bake_cfg.use_pass_color = orig_pass_color
        _restore_selection(prev_active, prev_selected)


def handle_get_scene_info(params: Dict[str, Any]) -> Dict[str, Any]:
    limit = max(1, min(int(params.get("limit", 20)), 100))
    offset = max(0, int(params.get("offset", 0)))
    filter_type = str(params.get("filter_type", "ALL")).upper()
    verbosity = str(params.get("verbosity", "standard")).lower()

    matching = [
        obj
        for obj in bpy.data.objects
        if filter_type == "ALL" or getattr(obj, "type", "").upper() == filter_type
    ]
    total = len(matching)
    sliced = matching[offset : offset + limit]

    objs = []
    for obj in sliced:
        if verbosity == "minimal":
            objs.append({"name": obj.name})
        elif verbosity == "detailed":
            info: Dict[str, Any] = {
                "name": obj.name,
                "type": obj.type,
                "location": [round(float(v), 2) for v in obj.location],
                "rotation": [round(float(v), 2) for v in obj.rotation_euler],
                "scale": [round(float(v), 2) for v in obj.scale],
            }
            if obj.type == "MESH" and obj.data:
                info["vertices"] = len(obj.data.vertices)
                info["faces"] = len(obj.data.polygons)
            objs.append(info)
        else:
            objs.append(
                {
                    "name": obj.name,
                    "type": obj.type,
                    "location": [round(float(v), 2) for v in obj.location],
                }
            )

    return {
        "scene_name": bpy.context.scene.name,
        "filter_type": filter_type,
        "objects": objs,
        "pagination": {
            "offset": offset,
            "limit": limit,
            "total": total,
            "has_more": total > offset + limit,
        },
    }


def handle_run_script(params: Dict[str, Any], config: ServerConfig) -> Dict[str, Any]:
    script = params.get("script", "")
    ok, reason = validate_script_safety(
        script, restricted=(config.script_sandbox_mode == "restricted")
    )
    if not ok:
        return {"error": reason or "Invalid script", "code": "SCRIPT_POLICY_VIOLATION"}

    local_vars: Dict[str, Any] = {}
    exec(
        script,
        {
            "bpy": bpy,
            "L": L,
            "math": math,
            "random": random,
            "__builtins__": __builtins__,
        },
        local_vars,
    )
    out = local_vars.get("result", "ok")
    return {"output": out, "result_type": type(out).__name__}


# ============================================================================
# WebSocket Transports (websockets primary + RFC 6455 fallback)
# ============================================================================

class BaseWebSocketTransport:
    transport_name = "base"

    def __init__(
        self,
        config: ServerConfig,
        auth_manager: AuthManager,
        on_message: Callable[[str, str], None],
        on_client_closed: Optional[Callable[[str], None]] = None,
    ):
        self.config = config
        self.auth_manager = auth_manager
        self.on_message = on_message
        self.on_client_closed = on_client_closed

    def start(self, started_event: threading.Event, error_holder: Dict[str, str]) -> None:
        raise NotImplementedError

    def stop(self) -> None:
        raise NotImplementedError

    def send_text(self, client_id: str, text: str) -> bool:
        raise NotImplementedError

    def close_client(self, client_id: str, code: int = 1000, reason: str = "") -> None:
        raise NotImplementedError


@dataclass
class _FallbackClient:
    client_id: str
    conn: socket.socket
    addr: Any
    authenticated: bool = False
    send_lock: threading.Lock = field(default_factory=threading.Lock)
    closed: bool = False
    last_pong: float = field(default_factory=time.time)
    thread: Optional[threading.Thread] = None


class RFC6455FallbackTransport(BaseWebSocketTransport):
    """Hardened RFC 6455 WebSocket server over stdlib sockets."""

    transport_name = "rfc6455-fallback"
    GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    def __init__(
        self,
        config: ServerConfig,
        auth_manager: AuthManager,
        on_message: Callable[[str, str], None],
        on_client_closed: Optional[Callable[[str], None]] = None,
    ):
        super().__init__(config, auth_manager, on_message, on_client_closed)
        self._socket: Optional[socket.socket] = None
        self._running = False
        self._clients: Dict[str, _FallbackClient] = {}
        self._clients_lock = threading.Lock()
        self._client_seq = 0

    def start(self, started_event: threading.Event, error_holder: Dict[str, str]) -> None:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.settimeout(0.5)
            sock.bind((self.config.host, self.config.port))
            sock.listen(16)
            self._socket = sock
            self._running = True
            logger.info(
                "MCP WebSocket (%s) listening on ws://%s:%s (token=%s)",
                self.transport_name,
                self.config.host,
                self.config.port,
                self.auth_manager.masked_token(),
            )
            started_event.set()
        except OSError as exc:
            try:
                sock.close()
            except OSError:
                pass
            error_holder["error"] = f"Failed to bind ws://{self.config.host}:{self.config.port}: {exc}"
            logger.error(error_holder["error"])
            started_event.set()
            return

        try:
            while self._running:
                try:
                    conn, addr = self._socket.accept()
                except socket.timeout:
                    continue
                except OSError:
                    if self._running:
                        logger.exception("Socket accept error")
                    break

                conn.settimeout(1.0)
                with self._clients_lock:
                    self._client_seq += 1
                    client_id = f"c_{self._client_seq}"
                client = _FallbackClient(client_id=client_id, conn=conn, addr=addr)
                t = threading.Thread(
                    target=self._handle_client,
                    args=(client,),
                    name=f"mcp-ws-{client_id}",
                    daemon=False,
                )
                client.thread = t
                with self._clients_lock:
                    self._clients[client_id] = client
                t.start()
        finally:
            self._cleanup_all_clients()

    def stop(self) -> None:
        self._running = False
        if self._socket is not None:
            try:
                self._socket.close()
            except OSError:
                pass
            self._socket = None
        self._cleanup_all_clients()

    def _cleanup_all_clients(self) -> None:
        with self._clients_lock:
            clients = list(self._clients.values())
        for client in clients:
            self._close_client_obj(client, 1001, "Server stopping")
        for client in clients:
            if client.thread and client.thread.is_alive() and client.thread is not threading.current_thread():
                client.thread.join(timeout=2.0)

    def send_text(self, client_id: str, text: str) -> bool:
        with self._clients_lock:
            client = self._clients.get(client_id)
        if not client or client.closed:
            return False
        return self._send_frame(client, 0x1, text.encode("utf-8"))

    def close_client(self, client_id: str, code: int = 1000, reason: str = "") -> None:
        with self._clients_lock:
            client = self._clients.get(client_id)
        if client:
            self._close_client_obj(client, code, reason)

    def _close_client_obj(self, client: _FallbackClient, code: int = 1000, reason: str = "") -> None:
        if client.closed:
            return
        client.closed = True
        try:
            payload = struct.pack(">H", code) + reason.encode("utf-8")[:120]
            self._send_frame(client, 0x8, payload)
        except Exception:
            pass
        try:
            client.conn.close()
        except OSError:
            pass
        with self._clients_lock:
            self._clients.pop(client.client_id, None)
        if self.on_client_closed:
            try:
                self.on_client_closed(client.client_id)
            except Exception:
                pass

    def _send_frame(self, client: _FallbackClient, opcode: int, data: bytes) -> bool:
        length = len(data)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length <= 125:
            header.append(length)
        elif length <= 65535:
            header.append(126)
            header.extend(struct.pack(">H", length))
        else:
            header.append(127)
            header.extend(struct.pack(">Q", length))
        frame = bytes(header) + data
        try:
            with client.send_lock:
                client.conn.sendall(frame)
            return True
        except OSError as exc:
            logger.debug("Send failed to %s: %s", client.client_id, exc)
            return False

    def _recv_until_headers_end(self, conn: socket.socket, limit: int = 16384) -> Optional[bytes]:
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            if len(buf) >= limit:
                return None
            try:
                chunk = conn.recv(4096)
            except socket.timeout:
                if not self._running:
                    return None
                continue
            except OSError:
                return None
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _recv_exact(self, conn: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            if not self._running:
                raise EOFError("Server stopping")
            try:
                chunk = conn.recv(n - len(buf))
            except socket.timeout:
                if len(buf) == 0:
                    raise TimeoutError()
                continue
            if not chunk:
                raise EOFError("Socket closed during recv")
            buf.extend(chunk)
        return bytes(buf)

    def _handshake(self, client: _FallbackClient) -> Tuple[bool, Optional[bytes]]:
        raw = self._recv_until_headers_end(client.conn)
        if not raw:
            return False, None
        sep_idx = raw.find(b"\r\n\r\n")
        header_bytes = raw[:sep_idx]
        leftover = raw[sep_idx + 4 :]

        try:
            text = header_bytes.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            return False, None

        lines = text.split("\r\n")
        if not lines or "HTTP/" not in lines[0]:
            return False, None

        headers: Dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        if headers.get("upgrade", "").lower() != "websocket":
            return False, None

        key = headers.get("sec-websocket-key", "")
        if not key:
            return False, None

        header_token = self.auth_manager.extract_header_token(headers)
        if header_token is not None:
            if not self.auth_manager.verify_token(header_token):
                try:
                    client.conn.sendall(
                        b"HTTP/1.1 401 Unauthorized\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
                    )
                except OSError:
                    pass
                logger.warning("Rejected WebSocket handshake with invalid token from %s", client.addr)
                return False, None
            client.authenticated = True

        accept = base64.b64encode(
            hashlib.sha1((key + self.GUID).encode("ascii")).digest()
        ).decode("ascii")
        response = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        )
        client.conn.sendall(response.encode("ascii"))
        return True, leftover

    def _handle_client(self, client: _FallbackClient) -> None:
        leftover_buffer = bytearray()
        try:
            ok, leftover = self._handshake(client)
            if not ok:
                self._close_client_obj(client, 1002, "Handshake failed")
                return
            if leftover:
                leftover_buffer.extend(leftover)

            fragments: List[bytes] = []
            fragment_opcode: Optional[int] = None
            total_frag_len = 0
            last_ping_sent = time.time()

            def read_bytes(n: int) -> bytes:
                if len(leftover_buffer) >= n:
                    out = bytes(leftover_buffer[:n])
                    del leftover_buffer[:n]
                    return out
                if leftover_buffer:
                    prefix = bytes(leftover_buffer)
                    leftover_buffer.clear()
                    return prefix + self._recv_exact(client.conn, n - len(prefix))
                return self._recv_exact(client.conn, n)

            while self._running and not client.closed:
                try:
                    header = read_bytes(2)
                except TimeoutError:
                    now = time.time()
                    if now - last_ping_sent >= 20.0:
                        self._send_frame(client, 0x9, b"hb")
                        last_ping_sent = now
                    continue

                b0, b1 = header[0], header[1]
                fin = bool(b0 & 0x80)
                opcode = b0 & 0x0F
                masked = bool(b1 & 0x80)
                length = b1 & 0x7F

                if length == 126:
                    length = struct.unpack(">H", read_bytes(2))[0]
                elif length == 127:
                    length = struct.unpack(">Q", read_bytes(8))[0]

                if length > self.config.max_message_bytes:
                    self._close_client_obj(client, 1009, "Message too big")
                    return

                mask = read_bytes(4) if masked else b""
                payload = read_bytes(length) if length > 0 else b""
                if masked and payload:
                    payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))

                # Control frames (RFC 6455 Section 5.5)
                if opcode >= 0x8:
                    if not fin or length > 125:
                        self._close_client_obj(client, 1002, "Invalid control frame")
                        return
                    if opcode == 0x8:
                        self._close_client_obj(client, 1000, "Client closed")
                        return
                    if opcode == 0x9:
                        self._send_frame(client, 0xA, payload)
                        continue
                    if opcode == 0xA:
                        client.last_pong = time.time()
                        continue
                    self._close_client_obj(client, 1002, "Unknown control opcode")
                    return

                # Data frames & fragmentation
                if opcode in (0x1, 0x2):
                    if fragment_opcode is not None:
                        self._close_client_obj(client, 1002, "Expected continuation frame")
                        return
                    if fin:
                        full_payload = payload
                        msg_opcode = opcode
                    else:
                        fragment_opcode = opcode
                        fragments = [payload]
                        total_frag_len = len(payload)
                        continue
                elif opcode == 0x0:
                    if fragment_opcode is None:
                        self._close_client_obj(client, 1002, "Unexpected continuation frame")
                        return
                    total_frag_len += len(payload)
                    if total_frag_len > self.config.max_message_bytes:
                        self._close_client_obj(client, 1009, "Fragmented message too big")
                        return
                    fragments.append(payload)
                    if not fin:
                        continue
                    full_payload = b"".join(fragments)
                    msg_opcode = fragment_opcode
                    fragments.clear()
                    fragment_opcode = None
                    total_frag_len = 0
                else:
                    self._close_client_obj(client, 1003, "Unsupported opcode")
                    return

                if msg_opcode != 0x1:
                    self._close_client_obj(client, 1003, "Only UTF-8 text frames supported")
                    return

                try:
                    text = full_payload.decode("utf-8")
                except UnicodeDecodeError:
                    self._close_client_obj(client, 1007, "Invalid UTF-8")
                    return

                self._dispatch_text(client, text)
        except (EOFError, OSError):
            pass
        except Exception:
            logger.exception("Unexpected error in fallback WebSocket client loop (%s)", client.client_id)
        finally:
            self._close_client_obj(client, 1000, "")

    def _dispatch_text(self, client: _FallbackClient, text: str) -> None:
        if not client.authenticated:
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                self.send_text(
                    client.client_id,
                    json.dumps(make_error_response("auth", "INVALID_JSON", "Invalid JSON")),
                )
                self._close_client_obj(client, 4001, "Authentication required")
                return

            if isinstance(parsed, dict) and parsed.get("type") == "authenticate":
                rid = str(parsed.get("id") or "auth")
                tok = (parsed.get("params") or {}).get("token") if isinstance(parsed.get("params"), dict) else None
                if self.auth_manager.verify_token(tok):
                    client.authenticated = True
                    self.send_text(
                        client.client_id,
                        json.dumps(make_success_response(rid, {"authenticated": True})),
                    )
                    return
                self.send_text(
                    client.client_id,
                    json.dumps(make_error_response(rid, "AUTH_FAILED", "Invalid authentication token")),
                )
                self._close_client_obj(client, 4001, "Invalid token")
                return

            rid = str(parsed.get("id") or "auth") if isinstance(parsed, dict) else "auth"
            self.send_text(
                client.client_id,
                json.dumps(
                    make_error_response(
                        rid,
                        "AUTH_REQUIRED",
                        "Authentication required before sending commands",
                        "Provide Authorization: Bearer <token> or send authenticate message first",
                    )
                ),
            )
            self._close_client_obj(client, 4001, "Authentication required")
            return

        self.on_message(client.client_id, text)


class WebsocketsLibTransport(BaseWebSocketTransport):
    """Primary WebSocket transport backed by the mature `websockets` library."""

    transport_name = "websockets"

    def __init__(
        self,
        config: ServerConfig,
        auth_manager: AuthManager,
        on_message: Callable[[str, str], None],
        on_client_closed: Optional[Callable[[str], None]] = None,
    ):
        super().__init__(config, auth_manager, on_message, on_client_closed)
        self._loop: Optional[Any] = None
        self._stop_future: Optional[Any] = None
        self._clients: Dict[str, Any] = {}
        self._client_seq = 0
        self._clients_lock = threading.Lock()

    def start(self, started_event: threading.Event, error_holder: Dict[str, str]) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._serve_main(started_event, error_holder))
        except Exception as exc:
            if not started_event.is_set():
                error_holder["error"] = f"WebSocket server error: {exc}"
                started_event.set()
            logger.exception("WebsocketsLibTransport crashed")
        finally:
            try:
                self._loop.close()
            except Exception:
                pass

    async def _serve_main(self, started_event: threading.Event, error_holder: Dict[str, str]) -> None:
        self._stop_future = self._loop.create_future()

        # Support websockets 13+ (websockets.asyncio.server) and 10-12 (websockets.serve)
        asyncio_srv_mod = getattr(websockets, "asyncio", None)
        if asyncio_srv_mod is not None and hasattr(asyncio_srv_mod, "server"):
            serve_fn = asyncio_srv_mod.server.serve
            is_new_api = True
        else:
            serve_fn = websockets.serve
            is_new_api = False

        async def process_request_new(connection: Any, request: Any) -> Any:
            headers = {k: v for k, v in request.headers.items()}
            header_token = self.auth_manager.extract_header_token(headers)
            if header_token is not None and not self.auth_manager.verify_token(header_token):
                return connection.respond(401, "Unauthorized\n")
            return None

        async def process_request_old(path: str, request_headers: Any) -> Any:
            headers = {k: v for k, v in request_headers.items()}
            header_token = self.auth_manager.extract_header_token(headers)
            if header_token is not None and not self.auth_manager.verify_token(header_token):
                return (401, [], b"Unauthorized\n")
            return None

        async def handler(ws: Any, *args: Any) -> None:
            with self._clients_lock:
                self._client_seq += 1
                client_id = f"ws_{self._client_seq}"
                self._clients[client_id] = ws

            headers_obj = getattr(getattr(ws, "request", None), "headers", None) or getattr(
                ws, "request_headers", {}
            )
            headers = {k: v for k, v in headers_obj.items()} if headers_obj else {}
            header_token = self.auth_manager.extract_header_token(headers)
            authenticated = bool(header_token and self.auth_manager.verify_token(header_token))

            try:
                async for raw_msg in ws:
                    if not isinstance(raw_msg, str):
                        await ws.close(1003, "Text frames only")
                        break
                    if not authenticated:
                        try:
                            parsed = json.loads(raw_msg)
                        except json.JSONDecodeError:
                            await ws.send(
                                json.dumps(make_error_response("auth", "INVALID_JSON", "Invalid JSON"))
                            )
                            await ws.close(4001, "Authentication required")
                            break
                        if isinstance(parsed, dict) and parsed.get("type") == "authenticate":
                            rid = str(parsed.get("id") or "auth")
                            tok = (
                                (parsed.get("params") or {}).get("token")
                                if isinstance(parsed.get("params"), dict)
                                else None
                            )
                            if self.auth_manager.verify_token(tok):
                                authenticated = True
                                await ws.send(
                                    json.dumps(make_success_response(rid, {"authenticated": True}))
                                )
                                continue
                            await ws.send(
                                json.dumps(make_error_response(rid, "AUTH_FAILED", "Invalid token"))
                            )
                            await ws.close(4001, "Invalid token")
                            break
                        rid = str(parsed.get("id") or "auth") if isinstance(parsed, dict) else "auth"
                        await ws.send(
                            json.dumps(
                                make_error_response(
                                    rid,
                                    "AUTH_REQUIRED",
                                    "Authentication required before sending commands",
                                )
                            )
                        )
                        await ws.close(4001, "Authentication required")
                        break

                    self.on_message(client_id, raw_msg)
            except Exception as exc:
                logger.debug("WebSocket client %s closed: %s", client_id, exc)
            finally:
                with self._clients_lock:
                    self._clients.pop(client_id, None)
                if self.on_client_closed:
                    self.on_client_closed(client_id)

        try:
            server = await serve_fn(
                handler,
                self.config.host,
                self.config.port,
                ping_interval=20,
                ping_timeout=20,
                max_size=self.config.max_message_bytes,
                process_request=process_request_new if is_new_api else process_request_old,
            )
        except OSError as exc:
            error_holder["error"] = f"Failed to bind ws://{self.config.host}:{self.config.port}: {exc}"
            logger.error(error_holder["error"])
            started_event.set()
            return

        logger.info(
            "MCP WebSocket (%s) listening on ws://%s:%s (token=%s)",
            self.transport_name,
            self.config.host,
            self.config.port,
            self.auth_manager.masked_token(),
        )
        started_event.set()

        await self._stop_future
        server.close()
        await server.wait_closed()

    def stop(self) -> None:
        if self._loop and self._stop_future and not self._stop_future.done():
            try:
                self._loop.call_soon_threadsafe(self._stop_future.set_result, True)
            except RuntimeError:
                pass

    def send_text(self, client_id: str, text: str) -> bool:
        with self._clients_lock:
            ws = self._clients.get(client_id)
        if ws is None or self._loop is None:
            return False
        try:
            fut = asyncio.run_coroutine_threadsafe(ws.send(text), self._loop)
            fut.result(timeout=5.0)
            return True
        except Exception as exc:
            logger.debug("Failed to send via websockets to %s: %s", client_id, exc)
            return False

    def close_client(self, client_id: str, code: int = 1000, reason: str = "") -> None:
        with self._clients_lock:
            ws = self._clients.get(client_id)
        if ws is not None and self._loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(ws.close(code, reason), self._loop)
            except Exception:
                pass


# ============================================================================
# Server Controller & Command Dispatcher
# ============================================================================

class ServerController:
    """Owns explicit server lifecycle, auth, permissions, transport, queue, and tasks."""

    def __init__(self, config: Optional[ServerConfig] = None):
        self.config = config or ServerConfig()
        self.auth_manager = AuthManager(self.config)
        self.permission_manager = PermissionManager(self.config)
        self.execution_queue: "queue.Queue[Callable[[], None]]" = queue.Queue()
        self.task_manager = TaskManager(self.execution_queue)
        self.session_manager = SessionManager(self.config.instance_id)

        self._state = ServerState.STOPPED
        self._last_error: Optional[str] = None
        self._state_lock = threading.Lock()
        self._transport: Optional[BaseWebSocketTransport] = None
        self._server_thread: Optional[threading.Thread] = None
        self._worker_pool_lock = threading.Lock()

    @property
    def state(self) -> ServerState:
        with self._state_lock:
            return self._state

    @property
    def last_error(self) -> Optional[str]:
        with self._state_lock:
            return self._last_error

    @property
    def transport_name(self) -> str:
        if self._transport is not None:
            return self._transport.transport_name
        if HAS_WEBSOCKETS_LIB and not self.config.prefer_fallback_transport:
            return "websockets"
        return "rfc6455-fallback"

    def configure(self, config: ServerConfig) -> None:
        with self._state_lock:
            if self._state in (ServerState.RUNNING, ServerState.STARTING, ServerState.STOPPING):
                raise RuntimeError("Cannot reconfigure while server is active")
            self.config = config
            self.auth_manager = AuthManager(self.config)
            self.permission_manager = PermissionManager(self.config)
            self.session_manager.instance_id = self.config.instance_id

    def _create_transport(self) -> BaseWebSocketTransport:
        if HAS_WEBSOCKETS_LIB and not self.config.prefer_fallback_transport:
            return WebsocketsLibTransport(
                self.config, self.auth_manager, self._on_client_message
            )
        return RFC6455FallbackTransport(
            self.config, self.auth_manager, self._on_client_message
        )

    def start(self, register_blender_timer: bool = True) -> Tuple[bool, Optional[str]]:
        with self._state_lock:
            if self._state in (ServerState.RUNNING, ServerState.STARTING):
                return True, None
            policy_err = self.config.validate_bind_policy()
            if policy_err:
                self._state = ServerState.ERROR
                self._last_error = policy_err
                logger.error(policy_err)
                return False, policy_err

            self.auth_manager.ensure_token()
            self._last_error = None
            self._state = ServerState.STARTING

        started_event = threading.Event()
        error_holder: Dict[str, str] = {}
        transport = self._create_transport()
        self._transport = transport

        if register_blender_timer and bpy is not None and hasattr(bpy, "app") and hasattr(bpy.app, "timers"):
            if not bpy.app.timers.is_registered(process_queue_timer):
                bpy.app.timers.register(process_queue_timer)

        def run_server() -> None:
            transport.start(started_event, error_holder)

        t = threading.Thread(target=run_server, name="mcp-ws-server", daemon=False)
        self._server_thread = t
        t.start()

        if not started_event.wait(timeout=5.0):
            err = "Timed out waiting for WebSocket server startup"
            logger.error(err)
            transport.stop()
            t.join(timeout=2.0)
            self._unregister_timer()
            with self._state_lock:
                self._state = ServerState.ERROR
                self._last_error = err
            return False, err

        if "error" in error_holder:
            err = error_holder["error"]
            t.join(timeout=2.0)
            self._unregister_timer()
            with self._state_lock:
                self._state = ServerState.ERROR
                self._last_error = err
            return False, err

        with self._state_lock:
            self._state = ServerState.RUNNING
        return True, None

    def stop(self) -> None:
        with self._state_lock:
            if self._state == ServerState.STOPPED:
                return
            self._state = ServerState.STOPPING

        if self._transport is not None:
            try:
                self._transport.stop()
            except Exception:
                logger.exception("Error stopping transport")

        if self._server_thread is not None and self._server_thread.is_alive():
            self._server_thread.join(timeout=5.0)
            if self._server_thread.is_alive():
                logger.warning("Server thread did not exit within timeout")

        self.task_manager.fail_queued_on_shutdown()
        self._unregister_timer()
        self._transport = None
        self._server_thread = None

        with self._state_lock:
            self._state = ServerState.STOPPED

    def _unregister_timer(self) -> None:
        if bpy is not None and hasattr(bpy, "app") and hasattr(bpy.app, "timers"):
            try:
                if bpy.app.timers.is_registered(process_queue_timer):
                    bpy.app.timers.unregister(process_queue_timer)
            except Exception:
                logger.exception("Failed to unregister process_queue_timer")

    def process_queue(self, budget_s: float = QUEUE_PROCESS_BUDGET_SECONDS) -> int:
        processed = 0
        start = time.monotonic()
        while not self.execution_queue.empty():
            try:
                job = self.execution_queue.get_nowait()
            except queue.Empty:
                break
            try:
                job()
            except Exception:
                logger.exception("Unhandled exception inside queued Blender job")
            processed += 1
            if time.monotonic() - start >= budget_s:
                break
        return processed

    def _on_client_message(self, client_id: str, raw_text: str) -> None:
        # Handle each message in a short-lived worker thread so one slow sync request
        # does not block pings or async submissions from other requests/clients.
        t = threading.Thread(
            target=self._handle_client_message_sync,
            args=(client_id, raw_text),
            daemon=True,
        )
        t.start()

    def _handle_client_message_sync(self, client_id: str, raw_text: str) -> None:
        start_time = time.monotonic()
        try:
            raw_obj = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            resp = make_error_response("invalid", "INVALID_JSON", f"Malformed JSON: {exc.msg}")
            self._send_response(client_id, resp)
            return

        valid, req, err_resp = validate_request(raw_obj)
        if not valid or req is None:
            self._send_response(client_id, err_resp or make_error_response("invalid", "INVALID_REQUEST", "Invalid request"))
            return

        rid = req["id"]
        cmd = req["type"]
        params = req["params"]

        if cmd == "ping":
            self._send_response(
                client_id,
                make_success_response(rid, {"pong": 1, "ts": round(time.time(), 3)}, (time.monotonic() - start_time) * 1000),
            )
            return

        if cmd == "authenticate":
            self._send_response(
                client_id,
                make_success_response(rid, {"authenticated": True}),
            )
            return

        allowed, err_code, err_msg, suggestion = self.permission_manager.check_command(cmd, params)
        if not allowed:
            self._send_response(
                client_id,
                make_error_response(rid, err_code or "PERMISSION_DENIED", err_msg or "Denied", suggestion),
            )
            return

        # Task introspection commands can answer directly without waiting on bpy main thread
        if cmd == "task_status":
            task_id = str(params.get("task_id", ""))
            info = self.task_manager.get_status(task_id)
            if info is None:
                self._send_response(client_id, make_error_response(rid, "NOT_FOUND", f"Task not found: {task_id}"))
            else:
                self._send_response(client_id, make_success_response(rid, info))
            return

        if cmd == "task_list":
            limit = int(params.get("limit", 20))
            status_filter = params.get("status")
            tasks = self.task_manager.list_tasks(limit=limit, status_filter=status_filter)
            self._send_response(client_id, make_success_response(rid, {"tasks": tasks, "count": len(tasks)}))
            return

        if cmd == "task_cancel":
            task_id = str(params.get("task_id", ""))
            ok, info, err = self.task_manager.cancel_task(task_id)
            if not ok:
                self._send_response(client_id, make_error_response(rid, "CANCEL_FAILED", err or "Cannot cancel task"))
            else:
                self._send_response(client_id, make_success_response(rid, info))
            return

        # Async submission
        if cmd == "submit_task" or req["async"]:
            target_cmd = str(params.get("command") or params.get("type") or cmd) if cmd == "submit_task" else cmd
            target_params = (params.get("params") or {}) if cmd == "submit_task" else params
            rec = self.task_manager.submit(
                target_cmd,
                target_params,
                rid,
                lambda: self.execute_command_on_main_thread(rid, target_cmd, target_params),
            )
            self._send_response(
                client_id,
                make_success_response(rid, rec.to_dict(include_result=False)),
            )
            return

        # Synchronous execution on main thread via queue + Event
        timeout_s = max(0.5, req["timeout_ms"] / 1000.0)
        resp = self.task_manager.run_sync(
            rid,
            lambda: self.execute_command_on_main_thread(rid, cmd, params),
            timeout_s=timeout_s,
        )
        self._send_response(client_id, resp)

    def _send_response(self, client_id: str, resp: Dict[str, Any]) -> None:
        if self._transport is not None:
            self._transport.send_text(client_id, json.dumps(resp, separators=(",", ":")))

    def execute_command_on_main_thread(
        self, rid: str, cmd: str, params: Dict[str, Any]
    ) -> Dict[str, Any]:
        t0 = time.monotonic()
        try:
            data_or_err = self._dispatch_bpy_command(cmd, params)
            duration_ms = (time.monotonic() - t0) * 1000
            if isinstance(data_or_err, dict) and "error" in data_or_err:
                return make_error_response(
                    rid,
                    data_or_err.get("code", cmd.upper()),
                    data_or_err["error"],
                    data_or_err.get("suggestion"),
                    duration_ms=duration_ms,
                )
            return make_success_response(rid, data_or_err, duration_ms=duration_ms)
        except Exception as exc:
            duration_ms = (time.monotonic() - t0) * 1000
            logger.exception("Command %s failed", cmd)
            return make_error_response(rid, "EXECUTION_ERROR", str(exc), duration_ms=duration_ms)

    def _dispatch_bpy_command(self, cmd: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if cmd == "get_version":
            return {
                "blender_version": bpy.app.version_string,
                "addon_version": ".".join(map(str, bl_info["version"])),
                "scene_name": bpy.context.scene.name,
                "server_state": self.state.value,
                "transport": self.transport_name,
                "protocol_version": PROTOCOL_VERSION,
                "host": self.config.host,
                "port": self.config.port,
                "auth_required": True,
                "instance_id": self.config.instance_id,
            }

        if cmd == "get_scene_info":
            return handle_get_scene_info(params)
        if cmd == "run_script":
            return handle_run_script(params, self.config)
        if cmd == "create_primitive":
            return handle_create_primitive(params)
        if cmd == "export_model":
            return handle_export_model(params, self.config)
        if cmd == "apply_texture":
            return handle_apply_texture(params, self.config)
        if cmd == "set_material":
            return handle_set_material(params)
        if cmd == "generate_procedural":
            return handle_generate_procedural(params)
        if cmd == "optimize_mesh":
            return handle_optimize_mesh(params)
        if cmd == "render_preview":
            return handle_render_preview(params, self.config)
        if cmd == "bake_textures":
            return handle_bake_textures(params, self.config)

        if cmd == "clear_scene":
            include_all = bool(params.get("include_all", False))
            removed = L.clear(include_all=include_all)
            return {"removed_count": removed, "include_all": include_all}

        if cmd == "delete_objects":
            names = params.get("object_names", [])
            if not isinstance(names, list) or not names:
                return {"error": "object_names must be a non-empty list", "code": "INVALID_PARAMS"}
            deleted = []
            missing = []
            for name in names:
                obj = bpy.data.objects.get(name)
                if obj:
                    bpy.data.objects.remove(obj, do_unlink=True)
                    deleted.append(name)
                else:
                    missing.append(name)
            return {"deleted": deleted, "missing": missing}

        if cmd == "session_info":
            return self.session_manager.info()

        if cmd == "session_save":
            filepath = params.get("filepath") or getattr(bpy.data, "filepath", "")
            if not filepath:
                return {"error": "No filepath specified and blend file has not been saved yet", "code": "NO_FILEPATH"}
            path_ok, path_err = validate_file_path(filepath, self.config.allowed_roots)
            if not path_ok:
                return {"error": path_err or "Invalid filepath", "code": "INVALID_PATH"}
            out_dir = os.path.dirname(filepath)
            if out_dir and not os.path.exists(out_dir):
                os.makedirs(out_dir, exist_ok=True)
            bpy.ops.wm.save_as_mainfile(filepath=filepath)
            self.session_manager.project_name = Path(filepath).stem
            self.session_manager.last_saved_at = time.time()
            return self.session_manager.info()

        if cmd == "session_checkpoint":
            label = str(params.get("label") or f"checkpoint_{len(self.session_manager.checkpoints) + 1}")
            filepath = params.get("filepath")
            if filepath:
                path_ok, path_err = validate_file_path(filepath, self.config.allowed_roots)
                if not path_ok:
                    return {"error": path_err or "Invalid filepath", "code": "INVALID_PATH"}
                out_dir = os.path.dirname(filepath)
                if out_dir and not os.path.exists(out_dir):
                    os.makedirs(out_dir, exist_ok=True)
                bpy.ops.wm.save_as_mainfile(filepath=filepath, copy=True)
            entry = {
                "checkpoint_id": f"cp_{uuid.uuid4().hex[:8]}",
                "label": label,
                "filepath": filepath,
                "created_at": round(time.time(), 3),
                "objects_count": len(bpy.data.objects),
            }
            self.session_manager.checkpoints.append(entry)
            return {"checkpoint": entry, "session": self.session_manager.info()}

        if cmd == "session_new":
            project_name = str(params.get("project_name") or "Untitled")
            bpy.ops.wm.read_factory_settings(use_empty=bool(params.get("use_empty", False)))
            self.session_manager = SessionManager(self.config.instance_id)
            self.session_manager.project_name = project_name
            return self.session_manager.info()

        if cmd == "session_open":
            filepath = params.get("filepath", "")
            if not filepath or not os.path.exists(filepath):
                return {"error": f"Blend file not found: {filepath}", "code": "FILE_NOT_FOUND"}
            path_ok, path_err = validate_file_path(filepath, self.config.allowed_roots)
            if not path_ok:
                return {"error": path_err or "Invalid filepath", "code": "INVALID_PATH"}
            bpy.ops.wm.open_mainfile(filepath=filepath)
            self.session_manager = SessionManager(self.config.instance_id)
            self.session_manager.project_name = Path(filepath).stem
            return self.session_manager.info()

        return {"error": f"Unknown command: {cmd}", "code": "UNKNOWN_COMMAND"}


# Singleton controller used by Blender operators & timers
_controller: Optional[ServerController] = None


def get_controller() -> ServerController:
    global _controller
    if _controller is None:
        _controller = ServerController(ServerConfig.from_env_and_prefs(_get_addon_prefs()))
    return _controller


def process_queue_timer() -> float:
    ctrl = get_controller()
    ctrl.process_queue()
    return 0.05


def _get_addon_prefs() -> Any:
    if bpy is None:
        return None
    try:
        addon = bpy.context.preferences.addons.get(__name__)
        return addon.preferences if addon else None
    except Exception:
        return None


# ============================================================================
# Blender Addon Preferences, Operators & UI
# ============================================================================

if bpy is not None and hasattr(bpy, "types"):

    class MCPAddonPreferences(bpy.types.AddonPreferences):
        bl_idname = __name__

        host: bpy.props.StringProperty(
            name="Host",
            description="Bind address (127.0.0.1 recommended for local use)",
            default=DEFAULT_HOST,
        )
        port: bpy.props.IntProperty(
            name="Port",
            description="WebSocket server port",
            default=DEFAULT_PORT,
            min=1024,
            max=65535,
        )
        allow_remote: bpy.props.BoolProperty(
            name="Allow Remote Connections",
            description="Allow binding non-loopback interfaces (requires token >= 16 chars)",
            default=False,
        )
        auth_token: bpy.props.StringProperty(
            name="Auth Token",
            description="Bearer token (auto-generated if blank)",
            default="",
            subtype="PASSWORD",
        )
        allow_run_script: bpy.props.BoolProperty(
            name="Allow run_script",
            description="Permit Python script execution via MCP",
            default=True,
        )
        allow_destructive: bpy.props.BoolProperty(
            name="Allow Destructive Commands",
            description="Permit scene clear / delete / session reset commands",
            default=True,
        )
        script_sandbox_mode: bpy.props.EnumProperty(
            name="Script Policy",
            description="AST policy applied to run_script",
            items=[
                ("restricted", "Restricted", "Block OS/process/reflection imports & calls"),
                ("unrestricted", "Unrestricted", "Allow full Python execution (trusted local only)"),
            ],
            default="restricted",
        )
        instance_id: bpy.props.StringProperty(
            name="Instance ID",
            description="Identifier for this Blender runtime in multi-instance studio setups",
            default="default",
        )

        def draw(self, context):
            layout = self.layout
            layout.prop(self, "instance_id")
            layout.prop(self, "host")
            layout.prop(self, "port")
            layout.prop(self, "allow_remote")
            layout.prop(self, "auth_token")
            layout.prop(self, "allow_run_script")
            layout.prop(self, "allow_destructive")
            layout.prop(self, "script_sandbox_mode")

    class MCP_OT_StartServer(bpy.types.Operator):
        """Start the authenticated MCP WebSocket Server"""
        bl_idname = "mcp.start_server"
        bl_label = "Start Server"

        def execute(self, context):
            ctrl = get_controller()
            if ctrl.state in (ServerState.STOPPED, ServerState.ERROR):
                ctrl.configure(ServerConfig.from_env_and_prefs(_get_addon_prefs()))
            ok, err = ctrl.start(register_blender_timer=True)
            if not ok:
                self.report({"ERROR"}, err or "Failed to start MCP server")
                return {"CANCELLED"}
            self.report(
                {"INFO"},
                f"MCP Server Running on ws://{ctrl.config.host}:{ctrl.config.port} ({ctrl.transport_name})",
            )
            return {"FINISHED"}

    class MCP_OT_StopServer(bpy.types.Operator):
        """Stop the MCP WebSocket Server cleanly"""
        bl_idname = "mcp.stop_server"
        bl_label = "Stop Server"

        def execute(self, context):
            ctrl = get_controller()
            ctrl.stop()
            self.report({"INFO"}, "MCP Server Stopped")
            return {"FINISHED"}

    class MCP_OT_RegenerateToken(bpy.types.Operator):
        """Regenerate local authentication token"""
        bl_idname = "mcp.regenerate_token"
        bl_label = "Regenerate Token"

        def execute(self, context):
            ctrl = get_controller()
            ctrl.auth_manager.regenerate_token()
            self.report({"INFO"}, f"Token regenerated ({ctrl.auth_manager.masked_token()})")
            return {"FINISHED"}

    class MCP_PT_Panel(bpy.types.Panel):
        """MCP Panel in 3D View Sidebar"""
        bl_label = "MCP Connector v2"
        bl_idname = "MCP_PT_main_panel"
        bl_space_type = "VIEW_3D"
        bl_region_type = "UI"
        bl_category = "MCP"

        def draw(self, context):
            layout = self.layout
            ctrl = get_controller()
            box = layout.box()
            state = ctrl.state
            icon = "CHECKBOX_HLT" if state == ServerState.RUNNING else (
                "ERROR" if state == ServerState.ERROR else "CHECKBOX_DEHLT"
            )
            box.label(text=f"Status: {state.value}", icon=icon)
            box.label(text=f"Transport: {ctrl.transport_name}")
            box.label(text=f"Endpoint: ws://{ctrl.config.host}:{ctrl.config.port}")
            box.label(text=f"Auth: {ctrl.auth_manager.masked_token()}")
            counts = ctrl.task_manager.counts()
            box.label(text=f"Tasks: {counts['running']} running / {counts['queued']} queued")

            if state == ServerState.ERROR and ctrl.last_error:
                err_box = layout.box()
                err_box.label(text=ctrl.last_error[:64], icon="ERROR")

            if state in (ServerState.RUNNING, ServerState.STARTING):
                box.operator("mcp.stop_server", icon="CANCEL")
            else:
                box.operator("mcp.start_server", icon="PLAY")
            box.operator("mcp.regenerate_token", icon="KEYINGSET")

            info_box = layout.box()
            info_box.label(text=f"Version: {'.'.join(map(str, bl_info['version']))}")
            info_box.label(text=f"Instance: {ctrl.config.instance_id}")

    classes = (
        MCPAddonPreferences,
        MCP_OT_StartServer,
        MCP_OT_StopServer,
        MCP_OT_RegenerateToken,
        MCP_PT_Panel,
    )
else:
    classes = ()


def register():
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    try:
        get_controller().stop()
    except Exception:
        logger.exception("Error stopping MCP server during unregister")
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
