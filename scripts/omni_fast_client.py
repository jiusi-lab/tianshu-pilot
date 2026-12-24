#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zero-Heavy-Import (<18ms startup) Stdlib Thin Client for `omni_daemon.py`."""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any, Dict


def default_socket_path() -> str:
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return f"/tmp/omni-ui-pilot-{uid}.sock"


def send_rpc(payload: Dict[str, Any], sock_path: str = "", timeout_sec: float = 45.0) -> Dict[str, Any]:
    sp = sock_path or default_socket_path()
    t0 = time.perf_counter()
    cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    cli.settimeout(timeout_sec)
    try:
        cli.connect(sp)
        cli.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        chunks = []
        while True:
            buf = cli.recv(65536)
            if not buf:
                break
            chunks.append(buf)
            if b"\n" in buf:
                break
        res = json.loads(b"".join(chunks).decode("utf-8", errors="replace").strip())
        res["client_rtt_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        return res
    finally:
        try:
            cli.close()
        except OSError:
            pass


def main() -> int:
    if len(sys.argv) < 2:
        print(json.dumps({"ok": False, "usage": "omni_fast_client.py '<json_payload>' [socket_path]"}))
        return 1
    payload = json.loads(sys.argv[1])
    sp = sys.argv[2] if len(sys.argv) > 2 else default_socket_path()
    res = send_rpc(payload, sock_path=sp)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok", True) and res.get("status", "PASS") in ("PASS", None) else 2


if __name__ == "__main__":
    raise SystemExit(main())
