#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Secure BYOM API Key Vault (`keychain_vault.py`) — macOS Login Keychain + 0600 File Fallback.

Stores desktop/CLI BYOM API keys in macOS Login Keychain via the native `security` CLI
(SecItem Generic Password) instead of plaintext files whenever running on macOS, while
preserving transparent fallback to `0600` `~/.config/omni-ui-pilot/.api_key` on Linux/Windows
or locked headless CI runners.
"""

from __future__ import annotations

import os
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

KEYCHAIN_SERVICE = "ai.tianshu.omni-ui-pilot.byom"
KEYCHAIN_ACCOUNT = "primary_api_key"
DEFAULT_FILE_VAULT = Path.home() / ".config" / "omni-ui-pilot" / ".api_key"


def _is_macos() -> bool:
    return sys.platform == "darwin" or platform.system().lower() == "darwin"


def _keychain_disabled_by_env() -> bool:
    return str(os.environ.get("OMNI_DISABLE_KEYCHAIN") or "").strip().lower() in ("1", "true", "yes")


def _run_security_cmd(args: list[str], timeout_sec: float = 4.0) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["/usr/bin/security" if sys.platform == "darwin" else "security", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return -2, "", "keychain_timeout"
    except Exception as exc:
        return -1, "", str(exc)


def mask_secret_preview(secret: str) -> str:
    s = str(secret or "").strip()
    if not s:
        return ""
    if len(s) <= 10:
        if len(s) >= 5:
            return f"{s[:2]}••••••{s[-2:]}"
        return "••••••"
    return f"{s[:7]}••••••••••{s[-4:]}"


class KeychainReadError(Exception):
    """The user can retry an explicit, single Keychain read without changing credentials."""

    def __init__(self, rc: int):
        self.timed_out = rc == -2
        super().__init__("钥匙串授权超时，请再次点击并在 60 秒内完成授权。" if self.timed_out
                         else "未获得钥匙串授权，请重试或临时输入密钥。")


def load_byom_api_key(
    *,
    service: str = KEYCHAIN_SERVICE,
    account: str = KEYCHAIN_ACCOUNT,
    fallback_path: Optional[Path] = None,
    prefer_keychain: bool = True,
    interactive: bool = False,
) -> Tuple[str, str]:
    """Return `(secret, source)` where `source` is `'macos_keychain'`, `'file_vault'`, or `''`."""
    if prefer_keychain and _is_macos() and not _keychain_disabled_by_env():
        rc, out, _ = _run_security_cmd(
            ["find-generic-password", "-s", service, "-a", account, "-w"],
            **({"timeout_sec": 60.0} if interactive else {}),
        )
        if rc == 0 and out:
            return out, "macos_keychain"
        if interactive and rc != 44:
            raise KeychainReadError(rc)

    fp = Path(fallback_path) if fallback_path is not None else DEFAULT_FILE_VAULT
    if fp.is_file():
        try:
            raw = fp.read_text(encoding="utf-8").strip()
            if raw:
                return raw, "file_vault"
        except Exception:
            pass
    return "", ""


def store_byom_api_key(
    api_key: str,
    *,
    service: str = KEYCHAIN_SERVICE,
    account: str = KEYCHAIN_ACCOUNT,
    fallback_path: Optional[Path] = None,
    prefer_keychain: bool = True,
    remove_file_on_keychain_ok: bool = True,
) -> Dict[str, Any]:
    """Store BYOM API key in macOS Login Keychain first; fall back to `0600` file if unavailable."""
    secret = str(api_key or "").strip()
    if not secret:
        return {"ok": False, "error": "empty_api_key", "backend": ""}

    fp = Path(fallback_path) if fallback_path is not None else DEFAULT_FILE_VAULT
    if prefer_keychain and _is_macos() and not _keychain_disabled_by_env():
        rc, _, err = _run_security_cmd(
            ["add-generic-password", "-U", "-s", service, "-a", account, "-w", secret]
        )
        if rc == 0:
            removed_legacy = False
            if remove_file_on_keychain_ok and fp.is_file():
                try:
                    fp.unlink()
                    removed_legacy = True
                except OSError:
                    pass
            return {
                "ok": True,
                "backend": "macos_keychain",
                "service": service,
                "account": account,
                "preview": mask_secret_preview(secret),
                "removed_legacy_file": removed_legacy,
            }
        kc_err = err[:160]
    else:
        kc_err = "keychain_not_applicable"

    # Fallback: 0600 local vault file
    try:
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(secret, encoding="utf-8")
        try:
            os.chmod(fp, 0o600)
        except OSError:
            pass
        return {
            "ok": True,
            "backend": "file_vault",
            "path": str(fp),
            "preview": mask_secret_preview(secret),
            "keychain_fallback_reason": kc_err,
        }
    except Exception as exc:
        return {"ok": False, "error": f"store_failed:{exc}", "backend": ""}


def delete_byom_api_key(
    *,
    service: str = KEYCHAIN_SERVICE,
    account: str = KEYCHAIN_ACCOUNT,
    fallback_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Delete BYOM API key from both macOS Login Keychain and legacy `0600` file vault."""
    kc_deleted = False
    if _is_macos() and not _keychain_disabled_by_env():
        rc, _, _ = _run_security_cmd(
            ["delete-generic-password", "-s", service, "-a", account]
        )
        kc_deleted = rc == 0

    fp = Path(fallback_path) if fallback_path is not None else DEFAULT_FILE_VAULT
    file_deleted = False
    if fp.is_file():
        try:
            fp.unlink()
            file_deleted = True
        except OSError:
            pass
    return {
        "ok": True,
        "keychain_deleted": kc_deleted,
        "file_deleted": file_deleted,
    }


def migrate_file_vault_to_keychain(
    *,
    service: str = KEYCHAIN_SERVICE,
    account: str = KEYCHAIN_ACCOUNT,
    fallback_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Migrate an existing plaintext `0600` `.api_key` file into macOS Login Keychain."""
    fp = Path(fallback_path) if fallback_path is not None else DEFAULT_FILE_VAULT
    if not _is_macos() or _keychain_disabled_by_env():
        return {"ok": False, "error": "macos_keychain_unavailable"}
    if not fp.is_file():
        existing, src = load_byom_api_key(service=service, account=account, fallback_path=fp)
        if src == "macos_keychain" and existing:
            return {"ok": True, "migrated": False, "already_in_keychain": True, "preview": mask_secret_preview(existing)}
        return {"ok": False, "error": "no_legacy_file_vault_found"}
    secret = fp.read_text(encoding="utf-8").strip()
    if not secret:
        return {"ok": False, "error": "legacy_file_vault_empty"}
    res = store_byom_api_key(
        secret,
        service=service,
        account=account,
        fallback_path=fp,
        prefer_keychain=True,
        remove_file_on_keychain_ok=True,
    )
    res["migrated"] = res.get("backend") == "macos_keychain"
    return res


def get_vault_status(
    *,
    service: str = KEYCHAIN_SERVICE,
    account: str = KEYCHAIN_ACCOUNT,
    fallback_path: Optional[Path] = None,
) -> Dict[str, Any]:
    fp = Path(fallback_path) if fallback_path is not None else DEFAULT_FILE_VAULT
    secret, src = load_byom_api_key(service=service, account=account, fallback_path=fp)
    return {
        "macos_keychain_supported": _is_macos() and not _keychain_disabled_by_env(),
        "active_backend": src or "none",
        "configured": bool(secret),
        "preview": mask_secret_preview(secret) if secret else "",
        "legacy_file_exists": fp.is_file(),
        "service": service,
    }
