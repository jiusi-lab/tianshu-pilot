#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zero-Hardcoded-Path Cross-OS Runtime, Sibling-Skill Discovery & Team Portable Packager."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional

AGENT_SKILL_ROOT_CANDIDATES = (
    ".agents/skills",
    ".claude/skills",
    ".codex/skills",
    ".qoder/skills",
    ".gemini/config/skills",
    ".cursor/skills",
)

# Guard patterns that must NEVER appear inside an externally-distributed portable skill package
_PERSONAL_OR_SECRET_PATTERNS = (
    re.compile(r"/Users/[A-Za-z0-9._-]+/(?:pythonProject|Desktop|Documents)", re.IGNORECASE),
    re.compile(r"(?:TYPESAFE_API_KEY|GEMINI_API_KEY|OPENAI_API_KEY|OMNI_API_KEY)\s*=\s*['\"][A-Za-z0-9_\-]{12,}['\"]"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
)

# Strict generic DLP patterns enforced across ALL packaged files (machine-local org rules may be
# supplied via ~/.config/omni-ui-pilot/dlp_extra_patterns.json or OMNI_DLP_EXTRA_PATTERNS).
_STRICT_ALL_FILES_DLP_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\d{7,11}@qq\.com", re.IGNORECASE),
)


def _load_local_extra_dlp_patterns() -> List[re.Pattern[str]]:
    raw_path = (os.environ.get("OMNI_DLP_EXTRA_PATTERNS") or "").strip()
    p = Path(raw_path).expanduser() if raw_path else (Path.home() / ".config" / "omni-ui-pilot" / "dlp_extra_patterns.json")
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        pats = data if isinstance(data, list) else (data.values() if isinstance(data, dict) else [])
        return [re.compile(str(x), re.IGNORECASE) for x in pats if isinstance(x, str) and x.strip()]
    except Exception:
        return []


def resolve_portable_python() -> str:
    """Resolve active Python 3 interpreter across macOS, Windows, and Linux without personal path hardcoding."""
    env_override = (os.environ.get("OMNI_PYTHON_BIN") or "").strip()
    if env_override and Path(env_override).is_file():
        return env_override
    if sys.executable and Path(sys.executable).is_file():
        return sys.executable
    venv = (os.environ.get("VIRTUAL_ENV") or "").strip()
    if venv:
        for rel in ("bin/python3", "bin/python", "Scripts/python.exe"):
            cand = Path(venv) / rel
            if cand.is_file():
                return str(cand)
    for name in ("python3", "python"):
        found = shutil.which(name)
        if found:
            return found
    return "python3"


def resolve_sibling_skill_path(skill_name: str, rel_subpath: str = "", anchor_dir: Optional[Path] = None) -> Optional[Path]:
    """Locate a sibling skill across relative repo directories or any mainstream AI Agent skill folder."""
    base_skill_root = (anchor_dir or Path(__file__).resolve().parent.parent).resolve()
    search_bases: List[Path] = [base_skill_root.parent / skill_name]
    home = Path.home()
    for rel_root in AGENT_SKILL_ROOT_CANDIDATES:
        search_bases.append(home / rel_root / skill_name)

    for cand_skill in search_bases:
        target = (cand_skill / rel_subpath) if rel_subpath else cand_skill
        if target.exists():
            return target.resolve()
    return None


def build_portable_skill_zip(
    skill_root: Path,
    out_zip_path: Path,
) -> Dict[str, Any]:
    """Package `omni-ui-pilot` into a clean, colleague-ready `.zip` + `.sha256` with zero personal paths or secrets."""
    skill_root = skill_root.resolve()
    out_zip_path = out_zip_path.expanduser().resolve()
    out_zip_path.parent.mkdir(parents=True, exist_ok=True)

    skip_dirs = {"__pycache__", ".git", ".pytest_cache", ".mypy_cache", ".venv", "venv", "dist", "build", ".agents"}
    skip_Exts = {".pyc", ".pyo", ".DS_Store", ".env", ".zip", ".sha256"}

    included_files: List[str] = []
    leak_findings: List[str] = []

    for p in sorted(skill_root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(skill_root)
        if any(part in skip_dirs or part.endswith(".egg-info") for part in rel.parts):
            continue
        if p.name in skip_Exts or p.suffix in skip_Exts or p.name.startswith(".env"):
            continue

        # Scan text, config, test & doc files for personal paths, internal domains/IPs/names, or hardcoded keys
        if p.suffix in (".py", ".js", ".mjs", ".json", ".yml", ".yaml", ".toml", ".sh", ".m", ".txt", ".md", ".html", ".css") or p.name in ("LICENSE", "Makefile"):
            txt = p.read_text(encoding="utf-8", errors="ignore")
            if "portable_runtime.py" not in p.name:
                for pat in (*_STRICT_ALL_FILES_DLP_PATTERNS, *_load_local_extra_dlp_patterns()):
                    m = pat.search(txt)
                    if m:
                        leak_findings.append(f"{rel.as_posix()}: matched '{m.group(0)[:40]}'")
                if "test_" not in p.name:
                    for pat in _PERSONAL_OR_SECRET_PATTERNS:
                        m = pat.search(txt)
                        if m:
                            leak_findings.append(f"{rel.as_posix()}: matched '{m.group(0)[:40]}'")

        included_files.append(rel.as_posix())

    if leak_findings:
        return {
            "ok": False,
            "error": "portable_hygiene_violation",
            "findings": leak_findings,
        }

    with zipfile.ZipFile(out_zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_str in included_files:
            src_file = skill_root / rel_str
            zf.write(src_file, arcname=f"{skill_root.name}/{rel_str}")

    digest = hashlib.sha256(out_zip_path.read_bytes()).hexdigest()
    sha_file = out_zip_path.with_suffix(out_zip_path.suffix + ".sha256")
    sha_file.write_text(f"{digest}  {out_zip_path.name}\n", encoding="utf-8")

    return {
        "ok": True,
        "skill": skill_root.name,
        "file_count": len(included_files),
        "zip_bytes": out_zip_path.stat().st_size,
        "sha256": digest,
        "zip_uri": f"file://{out_zip_path}",
        "sha256_uri": f"file://{sha_file}",
    }
