"""Standalone runner that boots the real mcp_connector_v2 ServerController with mock bpy."""

import argparse
import os
import signal
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "blender-addon")))

from mock_bpy import install_mock_bpy

install_mock_bpy()

import mcp_connector_v2 as addon  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=19876)
    parser.add_argument("--token", required=True)
    parser.add_argument("--fallback", action="store_true")
    args = parser.parse_args()

    cfg = addon.ServerConfig(
        host=args.host,
        port=args.port,
        allow_remote=False,
        auth_token=args.token,
        persist_local_token=False,
        prefer_fallback_transport=args.fallback,
        instance_id="integration-test",
    )
    ctrl = addon.ServerController(cfg)
    ok, err = ctrl.start(register_blender_timer=False)
    if not ok:
        print(f"START_ERROR: {err}", flush=True)
        sys.exit(1)

    stop_flag = threading.Event()

    def handle_sig(signum, frame):
        stop_flag.set()

    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    print(f"READY port={args.port} transport={ctrl.transport_name}", flush=True)

    try:
        while not stop_flag.is_set():
            ctrl.process_queue()
            time.sleep(0.02)
    finally:
        ctrl.stop()


if __name__ == "__main__":
    main()
