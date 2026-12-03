import base64
import hashlib
import json
import os
import queue
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "blender-addon")))

from mock_bpy import install_mock_bpy

install_mock_bpy()
import mcp_connector_v2 as addon  # noqa: E402


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _ws_connect(host: str, port: int, token: str = None):
    sock = socket.create_connection((host, port), timeout=5.0)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    headers = [
        f"GET / HTTP/1.1",
        f"Host: {host}:{port}",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Key: {key}",
        "Sec-WebSocket-Version: 13",
    ]
    if token is not None:
        headers.append(f"Authorization: Bearer {token}")
    req = ("\r\n".join(headers) + "\r\n\r\n").encode("ascii")
    sock.sendall(req)

    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    status_line = buf.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
    return sock, status_line


def _ws_send_frame(sock: socket.socket, opcode: int, payload: bytes, fin: bool = True):
    b0 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    mask = os.urandom(4)
    length = len(payload)
    header = bytearray([b0])
    if length <= 125:
        header.append(0x80 | length)
    elif length <= 65535:
        header.append(0x80 | 126)
        header.extend(struct.pack(">H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack(">Q", length))
    header.extend(mask)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _ws_recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("closed")
        buf.extend(chunk)
    return bytes(buf)


def _ws_recv_frame(sock: socket.socket):
    h = _ws_recv_exact(sock, 2)
    fin = bool(h[0] & 0x80)
    opcode = h[0] & 0x0F
    masked = bool(h[1] & 0x80)
    length = h[1] & 0x7F
    if length == 126:
        length = struct.unpack(">H", _ws_recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack(">Q", _ws_recv_exact(sock, 8))[0]
    mask = _ws_recv_exact(sock, 4) if masked else b""
    payload = _ws_recv_exact(sock, length) if length else b""
    if masked:
        payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return fin, opcode, payload


class TestSecurityAndPolicy(unittest.TestCase):
    def test_default_host_and_remote_bind_guard(self):
        cfg = addon.ServerConfig()
        self.assertEqual(cfg.host, "127.0.0.1")
        self.assertIsNone(cfg.validate_bind_policy())

        bad_remote = addon.ServerConfig(host="0.0.0.0", allow_remote=False, auth_token="x" * 32)
        self.assertIsNotNone(bad_remote.validate_bind_policy())

        weak_remote = addon.ServerConfig(host="0.0.0.0", allow_remote=True, auth_token="short")
        self.assertIsNotNone(weak_remote.validate_bind_policy())

        valid_remote = addon.ServerConfig(host="0.0.0.0", allow_remote=True, auth_token="a" * 24)
        self.assertIsNone(valid_remote.validate_bind_policy())

    def test_script_safety_ast_policy(self):
        ok, err = addon.validate_script_safety("c = L.cube([0,0,0], 2, 'Test'); result = c.name", restricted=True)
        self.assertTrue(ok, err)

        for bad in [
            "import subprocess; subprocess.run(['dir'])",
            "import os; os.system('whoami')",
            "result = __builtins__['__import__']('os').getcwd()",
            "result = getattr(__builtins__, '__import__')('os').getcwd()",
            "eval('1+1')",
            "().__class__.__bases__[0].__subclasses__()",
        ]:
            ok, err = addon.validate_script_safety(bad, restricted=True)
            self.assertFalse(ok, f"Expected rejection for: {bad}")

    def test_permission_manager_and_request_validation(self):
        cfg = addon.ServerConfig(allow_run_script=False, allow_destructive=False)
        pm = addon.PermissionManager(cfg)

        ok, code, _, _ = pm.check_command("run_script", {"script": "result=1"})
        self.assertFalse(ok)
        self.assertEqual(code, "PERMISSION_DENIED")

        ok, code, _, _ = pm.check_command("clear_scene", {})
        self.assertFalse(ok)
        self.assertEqual(code, "PERMISSION_DENIED")

        ok, _, err = addon.validate_request("not-a-dict")
        self.assertFalse(ok)
        self.assertEqual(err["error"]["code"], "INVALID_REQUEST")

        ok, _, err = addon.validate_request({"id": "1", "type": "unknown_cmd"})
        self.assertFalse(ok)
        self.assertEqual(err["error"]["code"], "UNKNOWN_COMMAND")

    def test_sync_timeout_cancels_queued_work_and_tracks_running_work(self):
        work_queue = queue.Queue()
        manager = addon.TaskManager(work_queue)
        effects = []

        timed_out = manager.run_sync(
            "queued", lambda: effects.append("queued") or addon.make_success_response("queued", {}), 0.01
        )
        self.assertEqual(timed_out["error"]["code"], "TIMEOUT")
        work_queue.get_nowait()()
        self.assertEqual(effects, [])

        started = threading.Event()
        finish = threading.Event()
        response_holder = {}

        def slow_runner():
            started.set()
            finish.wait(2)
            effects.append("running")
            return addon.make_success_response("running", {"done": True})

        waiter = threading.Thread(
            target=lambda: response_holder.update(response=manager.run_sync("running", slow_runner, 0.05))
        )
        waiter.start()
        job = work_queue.get(timeout=1)
        worker = threading.Thread(target=job)
        worker.start()
        self.assertTrue(started.wait(1))
        waiter.join(1)
        self.assertFalse(waiter.is_alive())
        self.assertEqual(response_holder["response"]["error"]["code"], "TASK_STILL_RUNNING")
        running = manager.list_tasks(status_filter="RUNNING")
        self.assertEqual(len(running), 1)

        finish.set()
        worker.join(1)
        self.assertEqual(manager.get_status(running[0]["task_id"])["status"], "COMPLETED")
        self.assertEqual(effects, ["running"])


class TestTransportLifecycleAndTasks(unittest.TestCase):
    def setUp(self):
        addon.bpy = install_mock_bpy()
        self.port = _free_port()
        self.token = "test_token_strong_123456"
        self.cfg = addon.ServerConfig(
            host="127.0.0.1",
            port=self.port,
            auth_token=self.token,
            persist_local_token=False,
            prefer_fallback_transport=True,
        )
        self.ctrl = addon.ServerController(self.cfg)
        self.assertEqual(self.ctrl.state, addon.ServerState.STOPPED)
        ok, err = self.ctrl.start(register_blender_timer=False)
        self.assertTrue(ok, err)
        self.assertEqual(self.ctrl.state, addon.ServerState.RUNNING)

        self._pump_stop = threading.Event()
        self._pump = threading.Thread(target=self._pump_loop, daemon=True)
        self._pump.start()

    def _pump_loop(self):
        while not self._pump_stop.is_set():
            self.ctrl.process_queue()
            time.sleep(0.01)

    def tearDown(self):
        self._pump_stop.set()
        self._pump.join(timeout=2.0)
        self.ctrl.stop()
        self.assertEqual(self.ctrl.state, addon.ServerState.STOPPED)

    def test_auth_rejection_and_message_auth(self):
        # 1) Wrong bearer token returns HTTP 401
        sock, status = _ws_connect("127.0.0.1", self.port, token="wrong_token")
        self.assertIn("401", status)
        sock.close()

        # 2) Missing header auth rejects non-auth command with AUTH_REQUIRED
        sock2, status2 = _ws_connect("127.0.0.1", self.port, token=None)
        self.assertIn("101", status2)
        _ws_send_frame(sock2, 0x1, json.dumps({"id": "r1", "type": "get_version"}).encode("utf-8"))
        _, op, payload = _ws_recv_frame(sock2)
        self.assertEqual(op, 0x1)
        resp = json.loads(payload.decode("utf-8"))
        self.assertFalse(resp["success"])
        self.assertEqual(resp["error"]["code"], "AUTH_REQUIRED")
        sock2.close()

        # 3) Missing header auth succeeds after authenticate message
        sock3, status3 = _ws_connect("127.0.0.1", self.port, token=None)
        self.assertIn("101", status3)
        _ws_send_frame(
            sock3,
            0x1,
            json.dumps({"id": "a1", "type": "authenticate", "params": {"token": self.token}}).encode("utf-8"),
        )
        _, _, auth_payload = _ws_recv_frame(sock3)
        self.assertTrue(json.loads(auth_payload.decode("utf-8"))["success"])

        _ws_send_frame(sock3, 0x1, json.dumps({"id": "v1", "type": "get_version"}).encode("utf-8"))
        _, _, ver_payload = _ws_recv_frame(sock3)
        ver_resp = json.loads(ver_payload.decode("utf-8"))
        self.assertTrue(ver_resp["success"])
        self.assertEqual(ver_resp["data"]["transport"], "rfc6455-fallback")
        sock3.close()

    def test_rfc6455_fragmentation_ping_pong_and_large_payload(self):
        sock, status = _ws_connect("127.0.0.1", self.port, token=self.token)
        self.assertIn("101", status)

        # Ping -> Pong
        _ws_send_frame(sock, 0x9, b"studio-ping")
        fin, op, pong_payload = _ws_recv_frame(sock)
        self.assertTrue(fin)
        self.assertEqual(op, 0xA)
        self.assertEqual(pong_payload, b"studio-ping")

        # Fragmented large script payload (> 70 KB) across 3 frames
        big_comment = "A" * 72000
        req_bytes = json.dumps(
            {
                "id": "frag_1",
                "type": "run_script",
                "params": {"script": f"# {big_comment}\nresult = 'frag_ok'"},
            }
        ).encode("utf-8")
        c1, c2, c3 = req_bytes[:20000], req_bytes[20000:50000], req_bytes[50000:]
        _ws_send_frame(sock, 0x1, c1, fin=False)
        _ws_send_frame(sock, 0x0, c2, fin=False)
        _ws_send_frame(sock, 0x0, c3, fin=True)

        _, op, resp_payload = _ws_recv_frame(sock)
        self.assertEqual(op, 0x1)
        resp = json.loads(resp_payload.decode("utf-8"))
        self.assertTrue(resp["success"])
        self.assertEqual(resp["data"]["output"], "frag_ok")

        # Close frame
        _ws_send_frame(sock, 0x8, struct.pack(">H", 1000))
        sock.close()

    def test_async_task_lifecycle_no_10s_abandonment(self):
        sock, _ = _ws_connect("127.0.0.1", self.port, token=self.token)
        _ws_send_frame(
            sock,
            0x1,
            json.dumps(
                {
                    "id": "sub_1",
                    "type": "submit_task",
                    "params": {
                        "command": "create_primitive",
                        "params": {"primitive_type": "CUBE", "name": "AsyncCube"},
                    },
                }
            ).encode("utf-8"),
        )
        _, _, p1 = _ws_recv_frame(sock)
        sub_resp = json.loads(p1.decode("utf-8"))
        self.assertTrue(sub_resp["success"])
        task_id = sub_resp["data"]["task_id"]

        final_task = None
        for _ in range(50):
            _ws_send_frame(
                sock,
                0x1,
                json.dumps({"id": "st_1", "type": "task_status", "params": {"task_id": task_id}}).encode("utf-8"),
            )
            _, _, p2 = _ws_recv_frame(sock)
            st_resp = json.loads(p2.decode("utf-8"))
            if st_resp["data"]["status"] == "COMPLETED":
                final_task = st_resp["data"]
                break
            time.sleep(0.02)

        self.assertIsNotNone(final_task)
        self.assertEqual(final_task["result"]["name"], "AsyncCube")
        sock.close()

    def test_port_collision_transitions_to_error_state(self):
        ctrl2 = addon.ServerController(
            addon.ServerConfig(
                host="127.0.0.1",
                port=self.port,
                auth_token="another_token_123456",
                persist_local_token=False,
                prefer_fallback_transport=True,
            )
        )
        ok, err = ctrl2.start(register_blender_timer=False)
        self.assertFalse(ok)
        self.assertIsNotNone(err)
        self.assertEqual(ctrl2.state, addon.ServerState.ERROR)
        self.assertIsNotNone(ctrl2.last_error)


class TestBugFixesAndContracts(unittest.TestCase):
    def test_l_clear_only_deletes_meshes_and_preserves_camera_light(self):
        bpy_mod = install_mock_bpy()
        addon.bpy = bpy_mod
        self.assertEqual(len(bpy_mod.data.objects), 3)
        removed = addon.L.clear()
        self.assertEqual(removed, 1)
        remaining_types = {o.type for o in bpy_mod.data.objects}
        self.assertEqual(remaining_types, {"CAMERA", "LIGHT"})

    def test_l_mat_blender_3x_and_4x_sockets(self):
        for variant in ("3.x", "4.x"):
            bpy_mod = install_mock_bpy(bsdf_variant=variant)
            addon.bpy = bpy_mod
            cube = bpy_mod.data.objects.get("Cube")
            mat = addon.L.mat(cube, "GLASS", [0.2, 0.6, 0.9])
            self.assertIsNotNone(mat)
            bsdf = mat.node_tree.nodes.get("Principled BSDF")
            if variant == "3.x":
                self.assertEqual(bsdf.inputs["Transmission"].default_value, 1.0)
            else:
                self.assertEqual(bsdf.inputs["Transmission Weight"].default_value, 1.0)

    def test_render_bake_export_restore_state_on_error(self):
        bpy_mod = install_mock_bpy()
        addon.bpy = bpy_mod
        cfg = addon.ServerConfig()
        scene = bpy_mod.context.scene
        orig_cam = scene.camera
        orig_rx = scene.render.resolution_x
        orig_engine = scene.render.engine
        cube = bpy_mod.data.objects.get("Cube")
        light = bpy_mod.data.objects.get("Light")
        light.select_set(True)
        bpy_mod.context.view_layer.objects.active = light

        # Render failure restores camera & resolution and deletes RenderCam
        bpy_mod.ops.render.render = lambda write_still=True: (_ for _ in ()).throw(RuntimeError("boom render"))
        with tempfile.TemporaryDirectory() as tmp:
            res = addon.handle_render_preview({"output_path": os.path.join(tmp, "out.png"), "resolution": [256, 256]}, cfg)
        self.assertIn("error", res)
        self.assertIs(scene.camera, orig_cam)
        self.assertEqual(scene.render.resolution_x, orig_rx)
        self.assertIsNone(bpy_mod.data.objects.get("RenderCam"))

        # Bake failure restores engine, selection & cleans temp node/images
        bpy_mod.ops.object.bake = lambda type="COMBINED": (_ for _ in ()).throw(RuntimeError("boom bake"))
        with tempfile.TemporaryDirectory() as tmp:
            res_bake = addon.handle_bake_textures({"object_name": "Cube", "output_dir": tmp, "bake_types": ["DIFFUSE"]}, cfg)
        self.assertIn("error", res_bake)
        self.assertEqual(scene.render.engine, orig_engine)
        self.assertTrue(light.select_get())
        self.assertIs(bpy_mod.context.view_layer.objects.active, light)
        self.assertEqual(len(bpy_mod.data.images), 0)

        # Export failure restores selection
        bpy_mod.ops.export_scene.gltf = lambda **kwargs: (_ for _ in ()).throw(RuntimeError("boom export"))
        with tempfile.TemporaryDirectory() as tmp:
            res_exp = addon.handle_export_model({"object_names": ["Cube"], "output_path": os.path.join(tmp, "a.glb")}, cfg)
        self.assertIn("error", res_exp)
        self.assertTrue(light.select_get())
        self.assertFalse(cube.select_get())
        self.assertIs(bpy_mod.context.view_layer.objects.active, light)

    def test_get_scene_info_filter_type_and_session(self):
        addon.bpy = install_mock_bpy()
        res = addon.handle_get_scene_info({"filter_type": "LIGHT", "limit": 10, "offset": 0})
        self.assertEqual(res["pagination"]["total"], 1)
        self.assertEqual(res["objects"][0]["name"], "Light")

        ctrl = addon.ServerController(addon.ServerConfig(persist_local_token=False))
        cp = ctrl.execute_command_on_main_thread("s1", "session_checkpoint", {"label": "cp1"})
        self.assertTrue(cp["success"])
        self.assertEqual(cp["data"]["checkpoint"]["label"], "cp1")


if __name__ == "__main__":
    unittest.main()
