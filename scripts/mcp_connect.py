#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""One-Command MCP Client Auto-Registration (`mcp_connect.py`, v1.0.0).

Inspired by single-command client setup (`connect <claude|cursor|codex|antigravity|qoder|all>`),
safely registers or removes the Tianshu (`omni-ui-pilot`) MCP server in local AI coding clients:
  - Supports both `stdio` (zero-config local IPC) and `http` (`127.0.0.1:8765/mcp` + `${OMNI_MCP_HTTP_TOKEN}` placeholder,
    NEVER writes plaintext Bearer tokens to disk!).
  - Creates a timestamped `.bak` backup before modifying any existing config file.
  - Preserves all existing MCP servers and unrelated keys/TOML sections intact.
  - Supports `--dry-run`, `--status`, `--disconnect`, and `--home` (for isolated test sandboxes).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SUPPORTED_CLIENTS = ("claude", "cursor", "codex", "antigravity", "qoder")
MCP_SERVER_KEY = "omni-ui-pilot"
CODEX_TABLE_NAME = "mcp_servers.omni_ui_pilot"


def _resolve_python_and_server_script(
    python_bin: Optional[str] = None,
    server_script: Optional[Path] = None,
) -> Tuple[str, str]:
    script_dir = Path(__file__).resolve().parent
    repo_root = script_dir.parent
    if python_bin:
        py = str(python_bin)
    else:
        venv_py = repo_root / ".venv" / "bin" / "python3"
        py = str(venv_py) if venv_py.is_file() else sys.executable
    srv = str(Path(server_script).resolve()) if server_script else str((script_dir / "omni_mcp_server.py").resolve())
    return py, srv


def _client_config_spec(client: str, home: Path) -> Dict[str, Any]:
    c = (client or "").strip().lower()
    mapping = {
        "claude": {
            "client": "claude",
            "label": "Claude Code",
            "format": "json",
            "path": home / ".claude.json",
            "detect_dir": home / ".claude",
        },
        "cursor": {
            "client": "cursor",
            "label": "Cursor",
            "format": "json",
            "path": home / ".cursor" / "mcp.json",
            "detect_dir": home / ".cursor",
        },
        "codex": {
            "client": "codex",
            "label": "OpenAI Codex CLI",
            "format": "toml",
            "path": home / ".codex" / "config.toml",
            "detect_dir": home / ".codex",
        },
        "antigravity": {
            "client": "antigravity",
            "label": "Antigravity",
            "format": "json",
            "path": home / ".gemini" / "antigravity" / "mcp_config.json",
            "detect_dir": home / ".gemini" / "antigravity",
        },
        "qoder": {
            "client": "qoder",
            "label": "Qoder",
            "format": "json",
            "path": home / ".qoder" / "mcp.json",
            "detect_dir": home / ".qoder",
        },
    }
    if c not in mapping:
        raise ValueError(f"Unsupported client '{client}'. Expected one of: {', '.join(SUPPORTED_CLIENTS)} or 'all'")
    return mapping[c]


def _build_json_entry(transport: str, py_bin: str, server_script: str, http_url: str) -> Dict[str, Any]:
    if transport == "http":
        return {
            "url": http_url or "http://127.0.0.1:8765/mcp",
            "headers": {
                "Authorization": "Bearer ${OMNI_MCP_HTTP_TOKEN}",
            },
        }
    return {
        "command": py_bin,
        "args": [server_script],
    }


def _build_codex_toml_block(transport: str, py_bin: str, server_script: str, http_url: str) -> str:
    if transport == "http":
        u = (http_url or "http://127.0.0.1:8765/mcp").replace('"', '\\"')
        return (
            f"[{CODEX_TABLE_NAME}]\n"
            f'url = "{u}"\n'
            'bearer_token_env_var = "OMNI_MCP_HTTP_TOKEN"\n'
        )
    py_esc = py_bin.replace("\\", "\\\\").replace('"', '\\"')
    srv_esc = server_script.replace("\\", "\\\\").replace('"', '\\"')
    return (
        f"[{CODEX_TABLE_NAME}]\n"
        f'command = "{py_esc}"\n'
        f'args = ["{srv_esc}"]\n'
    )


def _upsert_toml_section(raw_toml: str, table_name: str, new_block: Optional[str]) -> Tuple[str, bool]:
    """Replace or append `[table_name]` section without disturbing any other TOML sections.
    When `new_block` is None, removes the section. Returns `(updated_text, changed)`.
    """
    pat = re.compile(
        rf"(?ms)^\[{re.escape(table_name)}\]\s*\n.*?(?=^\[|\Z)"
    )
    existing = pat.search(raw_toml)
    if new_block is None:
        if not existing:
            return raw_toml, False
        updated = pat.sub("", raw_toml).rstrip() + ("\n" if raw_toml.strip() else "")
        return updated, True

    block_clean = new_block.strip() + "\n"
    if existing:
        old_seg = existing.group(0).strip() + "\n"
        if old_seg == block_clean:
            return raw_toml, False
        updated = raw_toml[: existing.start()] + block_clean + "\n" + raw_toml[existing.end() :].lstrip("\n")
        return updated.rstrip() + "\n", True

    base = raw_toml.rstrip()
    if base:
        return base + "\n\n" + block_clean, True
    return block_clean, True


def _backup_file_if_exists(path: Path) -> str:
    if not path.is_file():
        return ""
    bak = path.with_name(f"{path.name}.bak.{int(time.time())}")
    shutil.copy2(path, bak)
    try:
        os.chmod(bak, 0o600)
    except OSError:
        pass
    return str(bak)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def inspect_client_registration(client: str, *, home_dir: Optional[Path] = None) -> Dict[str, Any]:
    home = Path(home_dir) if home_dir else Path.home()
    spec = _client_config_spec(client, home)
    cfg_p: Path = spec["path"]
    detect_dir: Path = spec["detect_dir"]
    detected = cfg_p.is_file() or detect_dir.is_dir()
    registered = False
    transport = ""
    if cfg_p.is_file():
        try:
            raw = cfg_p.read_text(encoding="utf-8")
            if spec["format"] == "json":
                obj = json.loads(raw) if raw.strip() else {}
                servers = obj.get("mcpServers") if isinstance(obj, dict) else {}
                if isinstance(servers, dict) and MCP_SERVER_KEY in servers:
                    registered = True
                    ent = servers[MCP_SERVER_KEY]
                    transport = "http" if isinstance(ent, dict) and ent.get("url") else "stdio"
            else:
                if re.search(rf"(?m)^\[{re.escape(CODEX_TABLE_NAME)}\]\s*$", raw):
                    registered = True
                    transport = "http" if "bearer_token_env_var" in raw else "stdio"
        except Exception:
            pass
    return {
        "client": spec["client"],
        "label": spec["label"],
        "config_path": str(cfg_p),
        "installed_detected": detected,
        "registered": registered,
        "transport": transport,
    }


def connect_mcp_client(
    client: str,
    *,
    transport: str = "stdio",
    http_url: str = "http://127.0.0.1:8765/mcp",
    dry_run: bool = False,
    disconnect: bool = False,
    home_dir: Optional[Path] = None,
    python_bin: Optional[str] = None,
    server_script: Optional[Path] = None,
) -> Dict[str, Any]:
    """Register or remove Tianshu MCP in one or all (`client='all'`) supported AI clients."""
    home = Path(home_dir) if home_dir else Path.home()
    eff_transport = (transport or "stdio").strip().lower()
    if eff_transport not in ("stdio", "http"):
        return {"ok": False, "error": f"invalid_transport:{eff_transport}"}

    c_norm = (client or "").strip().lower()
    if c_norm == "all":
        targets = []
        for cand in SUPPORTED_CLIENTS:
            info = inspect_client_registration(cand, home_dir=home)
            if info["installed_detected"] or (disconnect and info["registered"]):
                targets.append(cand)
        if not targets:
            return {
                "ok": True,
                "action": "disconnect" if disconnect else "connect",
                "dry_run": bool(dry_run),
                "results": [],
                "message": "未检测到已安装的受支持客户端配置目录；可显式指定 claude/cursor/codex/antigravity/qoder。",
            }
        results = [
            connect_mcp_client(
                t,
                transport=eff_transport,
                http_url=http_url,
                dry_run=dry_run,
                disconnect=disconnect,
                home_dir=home,
                python_bin=python_bin,
                server_script=server_script,
            )
            for t in targets
        ]
        return {
            "ok": all(r.get("ok") for r in results),
            "action": "disconnect" if disconnect else "connect",
            "dry_run": bool(dry_run),
            "results": results,
        }

    spec = _client_config_spec(c_norm, home)
    cfg_p: Path = spec["path"]
    py_bin, srv_script = _resolve_python_and_server_script(python_bin, server_script)

    if spec["format"] == "json":
        obj: Dict[str, Any] = {}
        if cfg_p.is_file():
            raw = cfg_p.read_text(encoding="utf-8")
            if raw.strip():
                try:
                    loaded = json.loads(raw)
                    if not isinstance(loaded, dict):
                        return {"ok": False, "client": c_norm, "error": "config_root_not_json_object", "config_path": str(cfg_p)}
                    obj = loaded
                except json.JSONDecodeError as exc:
                    return {"ok": False, "client": c_norm, "error": f"invalid_existing_json:{exc}", "config_path": str(cfg_p)}

        servers = obj.get("mcpServers")
        if not isinstance(servers, dict):
            servers = {}
        else:
            servers = dict(servers)

        if disconnect:
            changed = MCP_SERVER_KEY in servers
            servers.pop(MCP_SERVER_KEY, None)
            if changed:
                obj["mcpServers"] = servers
            new_entry: Optional[Dict[str, Any]] = None
        else:
            new_entry = _build_json_entry(eff_transport, py_bin, srv_script, http_url)
            changed = servers.get(MCP_SERVER_KEY) != new_entry
            servers[MCP_SERVER_KEY] = new_entry
            obj["mcpServers"] = servers

        backup_path = ""
        if changed and not dry_run:
            backup_path = _backup_file_if_exists(cfg_p)
            _atomic_write_text(cfg_p, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")

        return {
            "ok": True,
            "client": c_norm,
            "label": spec["label"],
            "action": "disconnect" if disconnect else "connect",
            "transport": eff_transport,
            "config_path": str(cfg_p),
            "changed": changed,
            "dry_run": bool(dry_run),
            "backup_path": backup_path,
            "entry": new_entry,
        }

    # TOML (`codex`)
    raw_toml = cfg_p.read_text(encoding="utf-8") if cfg_p.is_file() else ""
    new_block = None if disconnect else _build_codex_toml_block(eff_transport, py_bin, srv_script, http_url)
    updated_toml, changed = _upsert_toml_section(raw_toml, CODEX_TABLE_NAME, new_block)
    backup_path = ""
    if changed and not dry_run:
        backup_path = _backup_file_if_exists(cfg_p)
        _atomic_write_text(cfg_p, updated_toml)
    return {
        "ok": True,
        "client": c_norm,
        "label": spec["label"],
        "action": "disconnect" if disconnect else "connect",
        "transport": eff_transport,
        "config_path": str(cfg_p),
        "changed": changed,
        "dry_run": bool(dry_run),
        "backup_path": backup_path,
        "entry": new_block.strip() if new_block else None,
    }


def list_all_client_registrations(*, home_dir: Optional[Path] = None) -> Dict[str, Any]:
    items = [inspect_client_registration(c, home_dir=home_dir) for c in SUPPORTED_CLIENTS]
    return {
        "ok": True,
        "clients": items,
        "registered_count": sum(1 for x in items if x["registered"]),
    }
