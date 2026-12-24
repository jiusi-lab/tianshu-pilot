#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cross-OS Local & Remote-SSH GUI Seat Mutex (`seat_mutex.py`).

Prevents concurrent CI pipelines or parallel test workers from fighting over the same
physical/virtual mouse cursor and foreground window on macOS, Windows Session-1, or Linux desktops.

TypeSafe Jev Certified Invariants:
  1. Zero POSIX `/tmp` hardcoding: uses `tempfile.gettempdir()` locally (works on macOS, Linux, Windows `%TEMP%`),
     and branches PowerShell `$env:TEMP` vs POSIX `${TMPDIR:-/tmp}` over remote SSH.
  2. Bounded Lease TTL (`lease_expires_at`): crashed CI runners self-heal after `lease_ttl_sec` without deadlocking.
  3. Owner-Verified CAS Unlock (`owner_uuid`): an expired/delayed job waking up in `finally` NEVER deletes
     a lock subsequently acquired by a newer job.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Optional


class SeatLockTimeoutError(RuntimeError):
    """Raised when a GUI seat cannot be acquired within `wait_timeout_sec`."""


def _sanitize_seat_id(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (raw or "default").strip()).strip("._-")
    return (cleaned or "default")[:48]


class GuiSeatMutex:
    """Atomic directory-based CAS mutex with TTL lease self-healing (local or remote SSH)."""

    def __init__(
        self,
        seat_id: str = "default",
        *,
        ssh_target: Optional[str] = None,
        ssh_port: int = 22,
        ssh_user: Optional[str] = None,
        ssh_cred_id: Optional[str] = None,
        ssh_auth_mode: Optional[str] = None,
        ssh_key_path: Optional[str] = None,
        remote_os: str = "linux",
        lease_ttl_sec: float = 180.0,
        wait_timeout_sec: float = 90.0,
        poll_interval_sec: float = 0.25,
        base_temp_dir: Optional[Path] = None,
    ) -> None:
        self.seat_id = _sanitize_seat_id(seat_id)
        self.ssh_target = (ssh_target or "").strip() or None
        self.ssh_port = int(ssh_port or 22)
        self.ssh_user = (ssh_user or "").strip() or None
        self.ssh_cred_id = (ssh_cred_id or "").strip() or None
        self.ssh_auth_mode = (ssh_auth_mode or "").strip() or None
        self.ssh_key_path = (ssh_key_path or "").strip() or None
        self.remote_os = (remote_os or "linux").strip().lower()
        self.lease_ttl_sec = max(1.0, float(lease_ttl_sec))
        self.wait_timeout_sec = max(0.0, float(wait_timeout_sec))
        self.poll_interval_sec = max(0.02, float(poll_interval_sec))
        self.owner_uuid = uuid.uuid4().hex
        self.acquired = False
        root = Path(base_temp_dir) if base_temp_dir is not None else Path(tempfile.gettempdir())
        self.local_lock_dir = root / f"omni_gui_seat_{self.seat_id}.lock"

    def _ssh_destination(self) -> str:
        assert self.ssh_target is not None
        if "@" in self.ssh_target or not self.ssh_user:
            return self.ssh_target
        return f"{self.ssh_user}@{self.ssh_target}"

    def _try_acquire_local_once(self) -> bool:
        now = time.time()
        owner_file = self.local_lock_dir / "owner.json"
        try:
            self.local_lock_dir.parent.mkdir(parents=True, exist_ok=True)
            os.mkdir(self.local_lock_dir)
            meta = {
                "owner_uuid": self.owner_uuid,
                "pid": os.getpid(),
                "acquired_at": round(now, 3),
                "lease_expires_at": round(now + self.lease_ttl_sec, 3),
            }
            owner_file.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            self.acquired = True
            return True
        except FileExistsError:
            # Inspect existing lock for stale lease expiry
            try:
                if owner_file.is_file():
                    existing = json.loads(owner_file.read_text(encoding="utf-8"))
                    exp = float(existing.get("lease_expires_at") or 0.0)
                    if exp > 0.0 and now > exp:
                        stale_dir = self.local_lock_dir.parent / f"{self.local_lock_dir.name}.stale.{self.owner_uuid[:8]}"
                        try:
                            os.rename(self.local_lock_dir, stale_dir)
                            shutil.rmtree(stale_dir, ignore_errors=True)
                        except OSError:
                            pass
                else:
                    # Half-created lock dir older than 5s with no owner.json
                    mtime = self.local_lock_dir.stat().st_mtime
                    if now - mtime > max(5.0, self.lease_ttl_sec):
                        shutil.rmtree(self.local_lock_dir, ignore_errors=True)
            except (OSError, ValueError, json.JSONDecodeError):
                pass
            return False

    def _release_local(self) -> bool:
        if not self.local_lock_dir.exists():
            self.acquired = False
            return False
        owner_file = self.local_lock_dir / "owner.json"
        try:
            if owner_file.is_file():
                existing = json.loads(owner_file.read_text(encoding="utf-8"))
                if str(existing.get("owner_uuid") or "") != self.owner_uuid:
                    # CAS guard: lock belongs to a newer owner now — NEVER delete!
                    self.acquired = False
                    return False
            rel_dir = self.local_lock_dir.parent / f"{self.local_lock_dir.name}.rel.{self.owner_uuid[:8]}"
            os.rename(self.local_lock_dir, rel_dir)
            shutil.rmtree(rel_dir, ignore_errors=True)
            self.acquired = False
            return True
        except (OSError, ValueError, json.JSONDecodeError):
            self.acquired = False
            return False

    def _run_ssh(self, remote_cmd: str, timeout: float = 12.0) -> subprocess.CompletedProcess[str]:
        from ssh_auth import build_ssh_command
        base_cmd, ssh_env, _, cfg_err = build_ssh_command(
            self._ssh_destination(),
            self.ssh_port,
            cred_id=self.ssh_cred_id or "",
            auth_mode=self.ssh_auth_mode,
            key_path=self.ssh_key_path,
            connect_timeout=6,
            use_mux=(self.remote_os not in ("win", "windows", "win32")),
        )
        if cfg_err:
            return subprocess.CompletedProcess(base_cmd, 255, "", cfg_err)
        return subprocess.run(
            base_cmd + [remote_cmd],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=ssh_env,
        )

    def _try_acquire_remote_once(self) -> bool:
        ttl_int = max(2, int(round(self.lease_ttl_sec)))
        if self.remote_os in ("win", "windows", "win32"):
            ps = (
                f"$d = Join-Path $env:TEMP 'omni_gui_seat_{self.seat_id}.lock'; "
                f"$f = Join-Path $d 'owner.txt'; "
                f"$now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds(); "
                f"if (Test-Path $d) {{ "
                f"  if (Test-Path $f) {{ "
                f"    $p = (Get-Content $f -Raw).Trim().Split('|'); "
                f"    if ($p.Length -ge 2 -and [long]$p[1] -lt $now) {{ Remove-Item -Recurse -Force $d -ErrorAction SilentlyContinue }} "
                f"  }} "
                f"}}; "
                f"$created = New-Item -ItemType Directory -Path $d -ErrorAction SilentlyContinue; "
                f"if ($created) {{ Set-Content -Path $f -Value ('{self.owner_uuid}|' + ($now + {ttl_int})); Write-Output 'ACQUIRED' }} "
                f"else {{ Write-Output 'BUSY' }}"
            )
            proc = self._run_ssh(f'powershell -NoProfile -NonInteractive -Command "{ps}"')
        else:
            sh = (
                f'D="${{TMPDIR:-/tmp}}/omni_gui_seat_{self.seat_id}.lock"; F="$D/owner.txt"; NOW=$(date +%s); '
                f'if [ -d "$D" ] && [ -f "$F" ]; then EXP=$(cut -d"|" -f2 "$F" 2>/dev/null || echo 0); '
                f'[ "$NOW" -gt "$EXP" ] 2>/dev/null && rm -rf "$D" 2>/dev/null || true; fi; '
                f'if mkdir "$D" 2>/dev/null; then printf "%s|%s\\n" "{self.owner_uuid}" "$((NOW + {ttl_int}))" > "$F" && echo ACQUIRED; '
                f'else echo BUSY; fi'
            )
            proc = self._run_ssh(sh)
        if proc.returncode == 0 and "ACQUIRED" in (proc.stdout or ""):
            self.acquired = True
            return True
        return False

    def _release_remote(self) -> bool:
        if self.remote_os in ("win", "windows", "win32"):
            ps = (
                f"$d = Join-Path $env:TEMP 'omni_gui_seat_{self.seat_id}.lock'; "
                f"$f = Join-Path $d 'owner.txt'; "
                f"if (Test-Path $f) {{ "
                f"  $p = (Get-Content $f -Raw).Trim().Split('|'); "
                f"  if ($p[0] -eq '{self.owner_uuid}') {{ Remove-Item -Recurse -Force $d -ErrorAction SilentlyContinue; Write-Output 'RELEASED' }} "
                f"}}"
            )
            proc = self._run_ssh(f'powershell -NoProfile -NonInteractive -Command "{ps}"')
        else:
            sh = (
                f'D="${{TMPDIR:-/tmp}}/omni_gui_seat_{self.seat_id}.lock"; F="$D/owner.txt"; '
                f'if [ -f "$F" ] && [ "$(cut -d"|" -f1 "$F" 2>/dev/null)" = "{self.owner_uuid}" ]; then rm -rf "$D" && echo RELEASED; fi'
            )
            proc = self._run_ssh(sh)
        self.acquired = False
        return proc.returncode == 0 and "RELEASED" in (proc.stdout or "")

    def acquire(self) -> "GuiSeatMutex":
        deadline = time.monotonic() + self.wait_timeout_sec
        while True:
            ok = self._try_acquire_remote_once() if self.ssh_target else self._try_acquire_local_once()
            if ok:
                return self
            if time.monotonic() >= deadline:
                target_desc = f"{self.ssh_target} ({self.remote_os})" if self.ssh_target else str(self.local_lock_dir)
                raise SeatLockTimeoutError(
                    f"ENV_SEAT_BUSY: Timed out waiting {self.wait_timeout_sec:.1f}s for GUI seat '{self.seat_id}' on {target_desc}"
                )
            time.sleep(self.poll_interval_sec)

    def release(self) -> bool:
        return self._release_remote() if self.ssh_target else self._release_local()

    def __enter__(self) -> "GuiSeatMutex":
        return self.acquire()

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.release()
