#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zero-Leak SSH Credential & Askpass Helper (`ssh_auth.py`).

Security invariants:
  1. Never stores plaintext SSH passwords in `settings.json`, `remote_targets.json`, or logs.
  2. Never passes passwords via CLI argv (`ps aux`), environment variables, or temp files.
  3. On macOS, stores per-node SSH passwords in Login Keychain (`keychain_vault.py`, service
     `ai.tianshu.omni-ui-pilot.ssh`); falls back to `0600` private files under
     `~/.config/omni-ui-pilot/ssh_vault/` on non-macOS / headless CI runners.
  4. Feeds OpenSSH 8.4+ natively via `SSH_ASKPASS` + `SSH_ASKPASS_REQUIRE=force`, passing only
     the opaque credential ID in `OMNI_SSH_CRED_ID`.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from keychain_vault import (
    delete_byom_api_key,
    load_byom_api_key,
    store_byom_api_key,
)

SSH_KEYCHAIN_SERVICE = "ai.tianshu.omni-ui-pilot.ssh"
DEFAULT_SSH_VAULT_DIR = Path.home() / ".config" / "omni-ui-pilot" / "ssh_vault"
VALID_AUTH_MODES = ("key", "password", "auto")


def normalize_auth_mode(raw: Optional[str]) -> str:
    val = str(raw or "key").strip().lower()
    if val in ("pwd", "pass", "password"):
        return "password"
    if val in ("auto", "key_or_password", "both"):
        return "auto"
    return "key"


def _sanitize_cred_id(cred_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._:@-]+", "_", str(cred_id or "").strip())
    return cleaned[:96] or "default"


def derive_cred_id(node_id: Optional[str] = None, ssh_target: Optional[str] = None, ssh_port: int = 22) -> str:
    nid = str(node_id or "").strip()
    if nid:
        return _sanitize_cred_id(nid)
    tgt = str(ssh_target or "").strip()
    if tgt:
        return _sanitize_cred_id(f"target:{tgt}:{int(ssh_port or 22)}")
    return ""


def _vault_file_for(cred_id: str) -> Path:
    digest = hashlib.sha256(_sanitize_cred_id(cred_id).encode("utf-8")).hexdigest()[:24]
    base = Path(os.environ.get("OMNI_CONFIG_DIR") or (Path.home() / ".config" / "omni-ui-pilot"))
    return base / "ssh_vault" / f"{digest}.secret"


def store_ssh_password(cred_id: str, password: str, *, prefer_keychain: bool = True) -> Dict[str, Any]:
    cid = _sanitize_cred_id(cred_id)
    if not password:
        return {"ok": False, "error": "empty_ssh_password"}
    fp = _vault_file_for(cid)
    res = store_byom_api_key(
        password,
        service=SSH_KEYCHAIN_SERVICE,
        account=cid,
        fallback_path=fp,
        prefer_keychain=prefer_keychain,
        remove_file_on_keychain_ok=True,
    )
    # Never return password or preview of a short SSH password
    return {
        "ok": bool(res.get("ok")),
        "cred_id": cid,
        "backend": str(res.get("backend") or ""),
        "has_password": bool(res.get("ok")),
        "error": str(res.get("error") or ""),
    }


def load_ssh_password(cred_id: str, *, prefer_keychain: bool = True) -> Tuple[str, str]:
    cid = str(cred_id or "").strip()
    if not cid:
        return "", ""
    cid_s = _sanitize_cred_id(cid)
    return load_byom_api_key(
        service=SSH_KEYCHAIN_SERVICE,
        account=cid_s,
        fallback_path=_vault_file_for(cid_s),
        prefer_keychain=prefer_keychain,
    )


def has_ssh_password(cred_id: str) -> bool:
    sec, _ = load_ssh_password(cred_id)
    return bool(sec)


def delete_ssh_password(cred_id: str) -> Dict[str, Any]:
    cid_s = _sanitize_cred_id(cred_id)
    return delete_byom_api_key(
        service=SSH_KEYCHAIN_SERVICE,
        account=cid_s,
        fallback_path=_vault_file_for(cid_s),
    )


def _ssh_cache_dir() -> Path:
    base = Path.home() / ".cache" / "omni-ui-pilot" / "ssh"
    try:
        base.mkdir(parents=True, exist_ok=True)
        os.chmod(base, 0o700)
        return base
    except Exception:
        alt = Path(tempfile.gettempdir()) / f"omni_ssh_{os.getuid() if hasattr(os, 'getuid') else 'u'}"
        alt.mkdir(parents=True, exist_ok=True)
        return alt


def _ensure_askpass_script() -> str:
    """Create/refresh the 0700 SSH_ASKPASS wrapper that invokes this module with ONLY the cred_id."""
    script_path = _ssh_cache_dir() / "omni_ssh_askpass.sh"
    py_exe = sys.executable or shutil.which("python3") or "/usr/bin/python3"
    self_path = str(Path(__file__).resolve())
    content = (
        "#!/bin/sh\n"
        f"exec {shlex.quote(py_exe)} -B {shlex.quote(self_path)} --askpass \"$OMNI_SSH_CRED_ID\"\n"
    )
    need_write = True
    if script_path.is_file():
        try:
            need_write = script_path.read_text(encoding="utf-8") != content
        except Exception:
            need_write = True
    if need_write:
        script_path.write_text(content, encoding="utf-8")
    os.chmod(script_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return str(script_path)


def _resolve_auth_options(
    *,
    cred_id: str,
    auth_mode: Optional[str],
    key_path: Optional[str],
) -> Tuple[List[str], Optional[Dict[str, str]], str, Optional[str]]:
    """Return `(ssh_opts, env_override, effective_mode, config_error)`."""
    mode = normalize_auth_mode(auth_mode)
    opts: List[str] = []
    expanded_key = os.path.expanduser(str(key_path or "").strip()) if str(key_path or "").strip() else ""
    if expanded_key and mode != "password":
        if not os.path.isfile(expanded_key):
            return [], None, mode, f"ENV_SSH_KEY_NOT_FOUND: 未找到指定私钥文件 ({expanded_key})"
        opts.extend(["-i", expanded_key, "-o", "IdentitiesOnly=yes"])

    pw_avail = bool(cred_id and has_ssh_password(cred_id))
    use_askpass = (mode == "password") or (mode == "auto" and pw_avail)
    if mode == "password" and not pw_avail:
        return [], None, mode, "ENV_SSH_PASSWORD_MISSING: 当前节点设为密码登录，但尚未保存 SSH 密码（请在节点设置中填写）"

    if use_askpass:
        askpass_bin = _ensure_askpass_script()
        opts.extend([
            "-o", "BatchMode=no",
            "-o", "NumberOfPasswordPrompts=1",
        ])
        if mode == "password":
            opts.extend([
                "-o", "PreferredAuthentications=password,keyboard-interactive",
                "-o", "PubkeyAuthentication=no",
            ])
        else:
            opts.extend([
                "-o", "PreferredAuthentications=publickey,password,keyboard-interactive",
            ])
        env = dict(os.environ)
        env["SSH_ASKPASS"] = askpass_bin
        env["SSH_ASKPASS_REQUIRE"] = "force"
        env["DISPLAY"] = env.get("DISPLAY") or "omni-askpass:0"
        env["OMNI_SSH_CRED_ID"] = _sanitize_cred_id(cred_id)
        return opts, env, ("password" if mode == "password" else "auto_with_password"), None

    opts.append("-o")
    opts.append("BatchMode=yes")
    return opts, None, "key", None


def compute_control_path(ssh_target: str, ssh_port: int, cred_id: str = "") -> Optional[str]:
    digest = hashlib.sha256(f"{ssh_target}:{ssh_port}:{cred_id}".encode("utf-8")).hexdigest()[:12]
    cand = str(_ssh_cache_dir() / f"s_{digest}")
    if len(cand.encode("utf-8")) > 92:
        alt = str(Path(tempfile.gettempdir()) / f"omni_ssh_{digest}")
        return alt if len(alt.encode("utf-8")) <= 92 else None
    return cand


def build_ssh_command(
    ssh_target: str,
    ssh_port: int = 22,
    *,
    cred_id: str = "",
    auth_mode: Optional[str] = None,
    key_path: Optional[str] = None,
    connect_timeout: int = 6,
    use_mux: bool = True,
) -> Tuple[List[str], Optional[Dict[str, str]], str, Optional[str]]:
    eff_cred = derive_cred_id(cred_id, ssh_target, ssh_port)
    auth_opts, env, eff_mode, cfg_err = _resolve_auth_options(
        cred_id=eff_cred,
        auth_mode=auth_mode,
        key_path=key_path,
    )
    if cfg_err:
        return [], None, eff_mode, cfg_err
    cmd = [
        "ssh",
        "-o", f"ConnectTimeout={int(connect_timeout)}",
        "-o", "ServerAliveInterval=5",
        "-o", "ServerAliveCountMax=2",
        "-o", "StrictHostKeyChecking=accept-new",
        "-p", str(int(ssh_port or 22)),
    ]
    cmd.extend(auth_opts)
    if use_mux:
        ctrl = compute_control_path(ssh_target, int(ssh_port or 22), eff_cred)
        if ctrl:
            cmd.extend([
                "-o", "ControlMaster=auto",
                "-o", f"ControlPath={ctrl}",
                "-o", "ControlPersist=60",
            ])
    cmd.append(ssh_target)
    return cmd, env, eff_mode, None


def build_scp_command(
    ssh_target: str,
    ssh_port: int,
    local_path: str,
    remote_path: str,
    *,
    cred_id: str = "",
    auth_mode: Optional[str] = None,
    key_path: Optional[str] = None,
    connect_timeout: int = 10,
) -> Tuple[List[str], Optional[Dict[str, str]], str, Optional[str]]:
    eff_cred = derive_cred_id(cred_id, ssh_target, ssh_port)
    auth_opts, env, eff_mode, cfg_err = _resolve_auth_options(
        cred_id=eff_cred,
        auth_mode=auth_mode,
        key_path=key_path,
    )
    if cfg_err:
        return [], None, eff_mode, cfg_err
    cmd = [
        "scp", "-q",
        "-o", f"ConnectTimeout={int(connect_timeout)}",
        "-o", "ServerAliveInterval=5",
        "-o", "ServerAliveCountMax=2",
        "-o", "StrictHostKeyChecking=accept-new",
        "-P", str(int(ssh_port or 22)),
    ]
    cmd.extend(auth_opts)
    cmd.extend([local_path, f"{ssh_target}:{remote_path}"])
    return cmd, env, eff_mode, None


def classify_ssh_error(
    returncode: int,
    stderr_bytes: bytes,
    stdout_bytes: bytes = b"",
    *,
    used_password: bool = False,
    ssh_target: str = "",
    ssh_port: int = 22,
) -> Tuple[str, str, str]:
    """Return `(error_code, reason_zh, remediation_zh)`."""
    raw = (stderr_bytes or stdout_bytes).decode("utf-8", errors="replace")
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip() and "authorized users only" not in ln.lower()]
    snippet = " | ".join(lines[-2:])[:220] if lines else f"ssh exit code {returncode}"
    low = raw.lower()
    if any(k in low for k in ("permission denied", "publickey", "authentication failed", "too many authentication")):
        if used_password:
            return (
                "ENV_SSH_PASSWORD_WRONG",
                f"ENV_SSH_PASSWORD_WRONG: SSH 密码或用户名认证失败 ({snippet})",
                "请在远程节点编辑中核对 SSH 用户名与密码（密码仅存系统钥匙串）",
            )
        remed = (
            f"可在节点设置中切换为「密码登录」或运行 ssh-copy-id -p {int(ssh_port or 22)} {ssh_target}".strip()
            if ssh_target
            else "可在节点设置中切换为「密码登录」或配置 SSH 公钥免密"
        )
        return ("ENV_SSH_AUTH_FAILED", f"ENV_SSH_AUTH_FAILED: SSH 免密认证失败 ({snippet})", remed)
    if "host key verification failed" in low or "remote host identification has changed" in low:
        return (
            "ENV_SSH_HOSTKEY_MISMATCH",
            f"ENV_SSH_HOSTKEY_MISMATCH: 主机指纹校验失败 ({snippet})",
            "请核实主机后更新 known_hosts（ssh-keygen -R <host>）",
        )
    if any(
        k in low
        for k in (
            "connection refused",
            "no route to host",
            "network is unreachable",
            "connection timed out",
            "operation timed out",
            "could not resolve hostname",
            "connection reset",
            "kex_exchange_identification",
        )
    ):
        return (
            "ENV_SSH_CONNECT_FAILED",
            f"ENV_SSH_CONNECT_FAILED: SSH 连接失败 ({snippet})",
            f"请检查目标 IP、端口 {int(ssh_port or 22)}、网络连通性及 sshd 服务状态",
        )
    return (
        "ENV_SSH_ERROR",
        f"ENV_SSH_ERROR: SSH 执行异常 rc={returncode} ({snippet})",
        "请检查目标 SSH 服务日志与网络状态",
    )


def _find_or_create_local_pubkey(preferred_key_path: Optional[str] = None) -> Tuple[Optional[Path], str]:
    ssh_dir = Path.home() / ".ssh"
    candidates: List[Path] = []
    if preferred_key_path:
        kp = Path(os.path.expanduser(preferred_key_path))
        candidates.append(Path(str(kp) + ".pub") if kp.suffix != ".pub" else kp)
    candidates.extend([ssh_dir / "id_ed25519.pub", ssh_dir / "id_ecdsa.pub", ssh_dir / "id_rsa.pub"])
    for pub in candidates:
        if pub.is_file():
            return pub, ""
    ssh_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(ssh_dir, 0o700)
    priv = ssh_dir / "id_ed25519"
    pub = ssh_dir / "id_ed25519.pub"
    if not priv.exists():
        proc = subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(priv), "-C", "omni-ui-pilot"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0 or not pub.is_file():
            return None, f"ssh-keygen failed: {(proc.stderr or proc.stdout)[:160]}"
    return pub, ""


def deploy_ssh_public_key(
    ssh_target: str,
    ssh_port: int = 22,
    *,
    cred_id: str = "",
    auth_mode: str = "password",
    key_path: Optional[str] = None,
    platform: str = "linux",
) -> Dict[str, Any]:
    """Install local public key into remote authorized_keys using the stored Keychain password,
    then verify passwordless `BatchMode=yes` login succeeds.
    """
    pub_path, err = _find_or_create_local_pubkey(key_path)
    if not pub_path:
        return {"ok": False, "error_code": "ENV_SSH_KEYGEN_FAILED", "reason": err}
    pub_line = pub_path.read_text(encoding="utf-8").strip()
    if not pub_line:
        return {"ok": False, "error_code": "ENV_SSH_KEYGEN_FAILED", "reason": "local public key is empty"}

    ssh_cmd, env, eff_mode, cfg_err = build_ssh_command(
        ssh_target,
        ssh_port,
        cred_id=cred_id,
        auth_mode=auth_mode,
        key_path=key_path,
        use_mux=False,
    )
    if cfg_err:
        code = cfg_err.split(":", 1)[0]
        return {"ok": False, "error_code": code, "reason": cfg_err}

    if platform == "windows":
        remote_script = (
            "powershell -NoProfile -Command \""
            "$k = [Console]::In.ReadLine().Trim(); "
            "$d = Join-Path $env:ProgramData 'ssh'; "
            "New-Item -ItemType Directory -Force -Path $d | Out-Null; "
            "$f = Join-Path $d 'administrators_authorized_keys'; "
            "if (!(Test-Path $f) -or !(Select-String -Path $f -SimpleMatch -Quiet $k)) { Add-Content -Path $f -Value $k }; "
            "icacls $f /inheritance:r /grant 'Administrators:F' /grant 'SYSTEM:F' | Out-Null; "
            "Write-Output OMNI_KEY_INSTALLED\""
        )
    else:
        remote_script = (
            "umask 077; mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
            "KEY=$(cat) && "
            "(grep -qxF \"$KEY\" ~/.ssh/authorized_keys 2>/dev/null || printf '%s\\n' \"$KEY\" >> ~/.ssh/authorized_keys) && "
            "chmod 600 ~/.ssh/authorized_keys && echo OMNI_KEY_INSTALLED"
        )

    proc = subprocess.run(
        ssh_cmd + [remote_script],
        input=(pub_line + "\n").encode("utf-8"),
        capture_output=True,
        timeout=15.0,
        env=env,
        check=False,
    )
    if proc.returncode != 0 or b"OMNI_KEY_INSTALLED" not in (proc.stdout or b""):
        code, reason, remed = classify_ssh_error(
            proc.returncode,
            proc.stderr,
            proc.stdout,
            used_password=("password" in eff_mode),
            ssh_target=ssh_target,
            ssh_port=ssh_port,
        )
        return {"ok": False, "error_code": code, "reason": reason, "remediation": remed}

    # Verify strict key-only login (zero password fallback)
    priv_path = Path(str(pub_path)[:-4]) if str(pub_path).endswith(".pub") else None
    verify_opts = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "-o", "StrictHostKeyChecking=accept-new", "-p", str(int(ssh_port or 22))]
    if priv_path and priv_path.is_file():
        verify_opts.extend(["-i", str(priv_path), "-o", "IdentitiesOnly=yes"])
    v_proc = subprocess.run(
        ["ssh"] + verify_opts + [ssh_target, "echo OMNI_KEY_OK"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=10.0,
        check=False,
    )
    if v_proc.returncode == 0 and b"OMNI_KEY_OK" in (v_proc.stdout or b""):
        return {
            "ok": True,
            "pubkey_path": str(pub_path),
            "verified_key_login": True,
            "reason": "已部署本机公钥并验证免密登录成功，后续可直接使用免密模式",
        }
    return {
        "ok": False,
        "error_code": "ENV_SSH_KEY_VERIFY_FAILED",
        "reason": f"公钥已写入，但免密回验失败：{(v_proc.stderr or v_proc.stdout).decode('utf-8', errors='replace')[:180]}",
    }


def _askpass_main() -> int:
    if len(sys.argv) < 3 or sys.argv[1] != "--askpass":
        return 1
    cid = sys.argv[2].strip()
    if not cid:
        return 1
    sec, _ = load_ssh_password(cid)
    if not sec:
        return 1
    sys.stdout.write(sec + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(_askpass_main())
