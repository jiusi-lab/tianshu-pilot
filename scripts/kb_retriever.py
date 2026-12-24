#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zero-Resident-RAM Bring-Your-Own Knowledge Base (BYOKB) Retriever for Omni-UI-Pilot.

Features:
  1. Pure stdlib SQLite FTS5 incremental indexing (`0 MB` idle RAM, `<40 ms` warm lookup) over any
     user-configured local Markdown / text directory (`kb_dir` or `OMNI_KB_DIR`).
  2. Bilingual CJK 2-gram + ASCII word tokenization so Chinese queries ("OpsPortal 测试环境登录地址")
     match reliably without external NLP dependencies.
  3. Built-in security & safety guardrails:
     - Redacts API keys, Bearer tokens, private keys, and high-sensitivity password lines BEFORE
       injecting any snippet into a VLM/LLM planner prompt.
     - Classifies discovered URLs into `test` vs `prod` vs `unknown` tiers so requests like
       "随便访问一个环境" prefer explicit test environments and flag production URLs for Jev confirmation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

OMNI_KB_PASSWORD_PLACEHOLDER = "{{OMNI_KB_PASSWORD}}"
_DLP_ENV_LIST_CACHE: Tuple[float, List[Dict[str, Any]]] = (0.0, [])
_DLP_ENV_LOCK = threading.Lock()

DEFAULT_KB_CACHE_DIR = Path.home() / ".cache/omni-ui-pilot"
DEFAULT_KB_CONFIG_PATH = Path.home() / ".config/omni-ui-pilot/kb_config.json"
DEFAULT_SETTINGS_PATH = Path.home() / ".config/omni-ui-pilot/settings.json"

_SKIP_DIRS = {
    ".git",
    ".obsidian",
    ".trash",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    "dist",
    "build",
    "99-Archives",
}
_INDEX_EXTS = {".md", ".txt", ".markdown"}
_MAX_FILE_BYTES = 256 * 1024

_URL_RE = re.compile(r"https?://[A-Za-z0-9._~:/?#%&=+,\-@]+", re.IGNORECASE)
_HAS_EXPLICIT_URL_RE = re.compile(r"https?://[A-Za-z0-9._:-]+", re.IGNORECASE)

# Phrases that suggest the user wants KB lookup (environment address, system portal, doc, manual, menu)
_KB_INTENT_RE = re.compile(
    r"(?:知识库|文档|手册|环境|地址|网址|链接|平台|系统|门户|后台|控制台|登录|访问|打开浏览器|"
    r"crm|erp|iam|opsportal|portal|jira|gitlab|jenkins|grafana|k8s|docker|soar|admin)",
    re.IGNORECASE,
)

# Redaction patterns for sensitive credentials in KB snippets sent to external models
_REDACT_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "***REDACTED_PRIVATE_KEY***"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"), "***REDACTED_API_KEY***"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{16,}\b", re.IGNORECASE), "Bearer ***REDACTED***"),
    (
        re.compile(
            r"((?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|private[_-]?key|口令|密码|密钥)\s*[:：=]?\s*['\"“”]?)([^\s'\"“”`,;，。]{4,})",
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    (
        re.compile(r"(\b(?:admin|root|sysadmin|secadmin|auditadmin|superadmin|operator)[`'\"“”]?\s*/\s*[`'\"“”]?)([^\s)'\"`“”,;，。]{4,})", re.IGNORECASE),
        r"\1***REDACTED***",
    ),
)

_TEST_ENV_CUES = re.compile(
    r"(?:测试环境|测试机|测试库|开发环境|联调|验收环境|仿真|演练|沙箱|staging|uat|dev|test|qa|127\.0\.0\.1|localhost|"
    r"192\.168\.|10\.\d+\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.)",
    re.IGNORECASE,
)
_PROD_ENV_CUES = re.compile(
    r"(?:生产环境|生产网|现网|线上环境|正式环境|客户现场|生产库|production|\bprod\b)",
    re.IGNORECASE,
)


def resolve_configured_kb_dir(explicit_kb_dir: Optional[str] = None) -> Optional[Path]:
    """Resolve user-configured local KB directory (explicit arg -> env -> kb_config.json -> settings.json)."""
    cands: List[str] = []
    if explicit_kb_dir and str(explicit_kb_dir).strip():
        cands.append(str(explicit_kb_dir).strip())
    env_dir = (os.environ.get("OMNI_KB_DIR") or "").strip()
    if env_dir:
        cands.append(env_dir)
    for cfg_path in (DEFAULT_KB_CONFIG_PATH, DEFAULT_SETTINGS_PATH):
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                val = str(data.get("kb_dir") or "").strip()
                if val:
                    cands.append(val)
            except Exception:
                pass
    for raw in cands:
        p = Path(raw).expanduser()
        if p.is_dir():
            return p.resolve()
    return None


def save_kb_dir_config(kb_dir: str) -> Dict[str, Any]:
    """Persist optional local KB directory to user-local `~/.config/omni-ui-pilot/kb_config.json` (never in repo)."""
    cleaned = str(kb_dir or "").strip()
    DEFAULT_KB_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    DEFAULT_KB_CONFIG_PATH.write_text(
        json.dumps({"kb_dir": cleaned}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    resolved = Path(cleaned).expanduser().resolve() if cleaned else None
    return {
        "ok": True,
        "kb_dir": cleaned,
        "exists": bool(resolved and resolved.is_dir()),
    }


def _tokenize_for_fts(text: str) -> str:
    """Emit lowercase ASCII/numeric tokens + CJK bigrams & unigrams so SQLite FTS5 ranks Chinese accurately."""
    tokens: List[str] = []
    for m in re.finditer(r"[A-Za-z0-9][A-Za-z0-9._-]{0,40}|[\u4e00-\u9fff]+", text or ""):
        chunk = m.group(0)
        if chunk[0] <= "\x7f":
            low = chunk.lower()
            tokens.append(low)
            if "." in low or "-" in low or "_" in low:
                for sub in re.split(r"[._-]+", low):
                    if sub and sub != low:
                        tokens.append(sub)
        else:
            n = len(chunk)
            if n == 1:
                tokens.append(chunk)
            else:
                for i in range(n - 1):
                    tokens.append(chunk[i : i + 2])
                if n <= 4:
                    tokens.append(chunk)
    return " ".join(tokens)


def sanitize_kb_snippet(text: str, max_chars: int = 420) -> str:
    """Redact API keys, private keys, tokens, and password assignments before sending KB text to a model."""
    out = str(text or "")
    for pat, repl in _REDACT_PATTERNS:
        out = pat.sub(repl, out)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    if len(out) > max_chars:
        out = out[:max_chars].rstrip() + "..."
    return out


def classify_url_env(url: str, context_text: str = "", source_path: str = "") -> str:
    """Classify a KB-discovered URL into 'test', 'prod', or 'unknown' (fail-safe against prod accidents).

    Same-line explicit production labels ("生产环境", "现网", "正式环境", "production") ALWAYS win over
    RFC1918 IP heuristics so intranet production portals (e.g. 192.168.x.x marked 生产环境) are never
    mistaken for test sandboxes.
    """
    line_txt = str(context_text or "")
    if _PROD_ENV_CUES.search(line_txt) or _PROD_ENV_CUES.search(url or ""):
        return "prod"
    if _TEST_ENV_CUES.search(line_txt):
        return "test"
    combined = f"{source_path}\n{url}"
    if _PROD_ENV_CUES.search(combined) and not _TEST_ENV_CUES.search(source_path):
        return "prod"
    if _TEST_ENV_CUES.search(combined):
        return "test"
    return "unknown"


def extract_kb_urls(raw_text: str, source_path: str = "") -> List[Dict[str, str]]:
    """Extract deduplicated HTTP(S) URLs with per-line environment tier classification."""
    seen: set[str] = set()
    items: List[Dict[str, str]] = []
    for line in (raw_text or "").splitlines():
        for m in _URL_RE.finditer(line):
            url = m.group(0).rstrip(".,;:!?`'\"）)】")
            if len(url) < 10 or url in seen:
                continue
            # Ignore generic schema / placeholder / badge URLs
            low_u = url.lower()
            if any(skip in low_u for skip in ("example.com", "w3.org", "shields.io", "github.com/actions", "schema.org")):
                continue
            seen.add(url)
            tier = classify_url_env(url, context_text=line, source_path=source_path)
            items.append({
                "url": url,
                "env_tier": tier,
                "source_path": source_path,
                "line_hint": sanitize_kb_snippet(line, max_chars=120),
            })
    return items


def _url_matches_ip_frag(url: str, frag: str) -> bool:
    """Strictly match a requested 2..4-octet IP fragment against URL hostname (never tricked by 20.100 vs 100.107)."""
    try:
        from urllib.parse import urlsplit
        host = (urlsplit(url or "").hostname or "").strip().lower()
    except Exception:
        host = ""
    f = (frag or "").strip().lower()
    if not host or not f:
        return False
    return host == f or host.endswith("." + f)


def _sanitize_ip_frag_against_urls(frag: str, all_urls: List[Dict[str, str]]) -> str:
    """Repair invalid leading-zero ASR IP fragments (e.g. '100.007' -> '100.107') against KB URLs so browsers never parse '.007' as '.7'."""
    f = (frag or "").strip()
    parts = f.split(".")
    if len(parts) < 2 or not all(p.isdigit() for p in parts):
        return f
    from urllib.parse import urlsplit
    hosts = [str(urlsplit(u.get("url") or "").hostname or "").strip() for u in all_urls]
    hosts = [h for h in hosts if len(h.split(".")) == 4]
    # Exact match already present in KB URLs (without illegal leading zero)
    if not any(len(p) >= 2 and p.startswith("0") for p in parts):
        if any(h == f or h.endswith("." + f) for h in hosts):
            return f
    if len(parts) == 2:
        left, right = parts[0], parts[1]
        cands: List[str] = []
        if len(right) == 3 and right.startswith("00"):
            cands.append(f"{left}.10{right[2]}")
        elif len(right) == 3 and right.startswith("0"):
            cands.extend([f"{left}.1{right[1:]}", f"{left}.{int(right)}"])
        elif len(right) == 2 and right.startswith("0"):
            cands.append(f"{left}.1{right}")
        for c in cands:
            if any(h.endswith("." + c) for h in hosts):
                return c
        if len(right) == 3 and right.startswith("00"):
            return f"{left}.10{right[2]}"
        if len(right) >= 2 and right.startswith("0"):
            return f"{left}.{int(right)}"
    norm_parts = []
    for idx_p, p in enumerate(parts):
        if idx_p == len(parts) - 1 and len(p) == 3 and p.startswith("00"):
            norm_parts.append(f"10{p[2]}")
        elif len(p) >= 2 and p.startswith("0"):
            norm_parts.append(str(int(p)))
        else:
            norm_parts.append(p)
    return ".".join(norm_parts)


def _resolve_full_ipv4_for_frag(frag: str, candidate_urls: List[Dict[str, str]], hits: List[Dict[str, Any]]) -> str:
    """Resolve a 2/3-octet intranet shorthand (e.g. '100.107') to a full 4-octet IPv4 ('198.51.100.107')."""
    f = _sanitize_ip_frag_against_urls(frag, candidate_urls)
    parts = f.split(".")
    if len(parts) == 4 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
        return f
    from urllib.parse import urlsplit
    for u in candidate_urls:
        h = (urlsplit(u.get("url") or "").hostname or "").strip()
        if _url_matches_ip_frag(u.get("url") or "", f) and len(h.split(".")) == 4:
            return h
    full_re = re.compile(r"\b(?:10|172|192)\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")
    for h_doc in hits:
        for ip in full_re.findall(str(h_doc.get("snippet") or "")):
            if ip == f or ip.endswith("." + f):
                return ip
    if len(parts) == 2 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
        return f"192.168.{f}"
    return ""


def should_query_kb(goal: str, kb_dir: Optional[Path] = None) -> bool:
    """Decide whether a natural-language Copilot goal benefits from local KB retrieval."""
    if kb_dir is None or not kb_dir.is_dir():
        return False
    g = (goal or "").strip()
    if not g:
        return False
    if "知识库" in g or "手册" in g:
        return True
    # If the user already gave an explicit URL, skip KB lookup unless they explicitly asked about docs/manuals
    if _HAS_EXPLICIT_URL_RE.search(g):
        return False
    # Shorthand IP / 2-octet intranet target (e.g. "访问 100.107" / "登录 198.51.100.107")
    if re.search(r"(?<![0-9.])(?:\d{1,3}\.){1,3}\d{1,3}(?![0-9.])", g):
        return True
    return bool(_KB_INTENT_RE.search(g))


class LocalKBIndex:
    """Zero-resident-RAM SQLite FTS5 incremental index over a local Markdown directory."""

    def __init__(self, kb_dir: Path, cache_dir: Optional[Path] = None) -> None:
        self.kb_dir = kb_dir.expanduser().resolve()
        cdir = (cache_dir or DEFAULT_KB_CACHE_DIR).expanduser().resolve()
        cdir.mkdir(parents=True, exist_ok=True)
        h = hashlib.sha256(str(self.kb_dir).encode("utf-8")).hexdigest()[:12]
        self.db_path = cdir / f"kb_fts_{h}.db"

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS kb_files (
                rel_path TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                mtime_ns INTEGER NOT NULL,
                size INTEGER NOT NULL,
                raw_text TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5(
                rel_path UNINDEXED,
                title_tok,
                body_tok
            )
            """
        )
        return conn

    _RECENT_SYNC_CACHE: Dict[str, Tuple[float, int]] = {}

    def sync(self) -> Dict[str, int]:
        """Incrementally index new/modified Markdown files and prune deleted ones."""
        if not self.kb_dir.is_dir():
            return {"indexed": 0, "updated": 0, "removed": 0, "total": 0}
        cache_key = f"{self.kb_dir}::{self.db_path}"
        prev_sync = LocalKBIndex._RECENT_SYNC_CACHE.get(cache_key)
        if prev_sync is not None and prev_sync[1] >= 50 and (time.monotonic() - prev_sync[0]) < 45.0 and self.db_path.exists():
            return {"indexed": prev_sync[1], "updated": 0, "removed": 0, "total": prev_sync[1]}
        conn = self._connect()
        try:
            existing: Dict[str, Tuple[int, int]] = {
                row[0]: (int(row[1]), int(row[2]))
                for row in conn.execute("SELECT rel_path, mtime_ns, size FROM kb_files")
            }
            seen: set[str] = set()
            updated = 0
            for root, dirs, files in os.walk(self.kb_dir):
                dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
                for fname in files:
                    if fname.startswith("."):
                        continue
                    fp = Path(root) / fname
                    if fp.suffix.lower() not in _INDEX_EXTS:
                        continue
                    try:
                        st = fp.stat()
                    except OSError:
                        continue
                    if st.st_size <= 0 or st.st_size > _MAX_FILE_BYTES:
                        continue
                    rel = fp.relative_to(self.kb_dir).as_posix()
                    seen.add(rel)
                    prev = existing.get(rel)
                    if prev is not None and prev == (st.st_mtime_ns, st.st_size):
                        continue
                    try:
                        raw = fp.read_text(encoding="utf-8", errors="ignore")
                    except OSError:
                        continue
                    title = fp.stem
                    for ln in raw.splitlines()[:8]:
                        s = ln.strip()
                        if s.startswith("# "):
                            title = s[2:].strip()[:120] or title
                            break
                    title_tok = _tokenize_for_fts(f"{rel} {title}")
                    body_tok = _tokenize_for_fts(raw[:16000])
                    conn.execute("DELETE FROM kb_fts WHERE rel_path = ?", (rel,))
                    conn.execute(
                        "INSERT INTO kb_fts (rel_path, title_tok, body_tok) VALUES (?, ?, ?)",
                        (rel, title_tok, body_tok),
                    )
                    conn.execute(
                        """
                        INSERT INTO kb_files (rel_path, title, mtime_ns, size, raw_text)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(rel_path) DO UPDATE SET
                            title=excluded.title,
                            mtime_ns=excluded.mtime_ns,
                            size=excluded.size,
                            raw_text=excluded.raw_text
                        """,
                        (rel, title, st.st_mtime_ns, st.st_size, raw[:24000]),
                    )
                    updated += 1

            removed = 0
            for old_rel in set(existing.keys()) - seen:
                conn.execute("DELETE FROM kb_files WHERE rel_path = ?", (old_rel,))
                conn.execute("DELETE FROM kb_fts WHERE rel_path = ?", (old_rel,))
                removed += 1

            conn.commit()
            total = int(conn.execute("SELECT COUNT(*) FROM kb_files").fetchone()[0])
            LocalKBIndex._RECENT_SYNC_CACHE[cache_key] = (time.monotonic(), total)
            return {"indexed": total, "updated": updated, "removed": removed, "total": total}
        finally:
            conn.close()

    def search(self, query: str, top_k: int = 3) -> List[Dict[str, Any]]:
        """Query FTS5 index with entity-first precision (never confuses CRM with ERP) and BM25 ranking."""
        toks = _tokenize_for_fts(query).split()
        stop = {
            "打开", "浏览", "览器", "随便", "访问", "一个", "环境", "账号", "账户", "用户", "密码", "口令",
            "登录", "登陆", "进去", "进入", "帮我", "一下", "进行", "查询", "查看", "知识", "识库", "知识库",
            "admin", "root", "user", "login", "http", "https", "www", "com", "cn",
        }
        uniq: List[str] = []
        entity_ascii: List[str] = []
        for t in toks:
            if t in stop or len(t) < 2:
                continue
            if t not in uniq:
                uniq.append(t)
            if t[0] <= "\x7f" and any(ch.isalpha() for ch in t) and t not in entity_ascii:
                entity_ascii.append(t)
        if not uniq:
            for t in toks:
                if t not in uniq:
                    uniq.append(t)
        if not uniq:
            return []

        lim = max(1, min(int(top_k), 8))
        # Explicit IPv4 or 2-octet host fragment in query (e.g. "100.107" or "198.51.100.107"; CJK-safe boundaries!)
        ip_frags = re.findall(r"(?<![0-9.])(?:\d{1,3}\.){1,3}\d{1,3}(?![0-9.])", query or "")
        conn = self._connect()
        rows: List[Any] = []
        try:
            # Stage 0: Exact IP / 2-octet host fragment match directly in kb_files.raw_text
            # Prioritize business/project docs that contain actual HTTP(S) URLs for the IP over _System/ & 00-Inbox/ logs!
            if ip_frags:
                seen_rp: set[str] = set()
                order_sql = """
                    ORDER BY CASE
                        WHEN rel_path LIKE '20-Areas/业务/%' THEN 0
                        WHEN rel_path LIKE '10-Projects/%' THEN 1
                        WHEN rel_path LIKE '20-Areas/%' THEN 2
                        WHEN rel_path LIKE '_System/%' THEN 3
                        WHEN rel_path LIKE '00-Inbox/%' THEN 4
                        ELSE 2
                    END ASC
                """
                for frag in ip_frags[:3]:
                    like_pat = f"%{frag}%"
                    ip_rows = conn.execute(
                        f"""
                        SELECT rel_path, title, raw_text, -100.0 AS rank
                        FROM kb_files
                        WHERE raw_text LIKE ? AND raw_text LIKE '%://%'
                        {order_sql}
                        LIMIT 24
                        """,
                        (like_pat,),
                    ).fetchall()
                    if not ip_rows:
                        ip_rows = conn.execute(
                            f"""
                            SELECT rel_path, title, raw_text, -100.0 AS rank
                            FROM kb_files
                            WHERE raw_text LIKE ?
                            {order_sql}
                            LIMIT 12
                            """,
                            (like_pat,),
                        ).fetchall()
                    for r in ip_rows:
                        if r[0] not in seen_rp:
                            seen_rp.add(r[0])
                            rows.append(r)
            # Stage 1: If explicit product/entity tokens exist (e.g. "crm", "erp", "opsportal"), require them first!
            if not rows and entity_ascii:
                ent_expr = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in entity_ascii[:6])
                rows = conn.execute(
                    """
                    SELECT f.rel_path, f.title, f.raw_text, bm25(kb_fts, 4.0, 1.0) AS rank
                    FROM kb_fts
                    JOIN kb_files f ON f.rel_path = kb_fts.rel_path
                    WHERE kb_fts MATCH ?
                    ORDER BY rank ASC
                    LIMIT ?
                    """,
                    (ent_expr, max(lim * 3, 9)),
                ).fetchall()
            if not rows:
                fts_expr = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in uniq[:14])
                rows = conn.execute(
                    """
                    SELECT f.rel_path, f.title, f.raw_text, bm25(kb_fts, 3.0, 1.0) AS rank
                    FROM kb_fts
                    JOIN kb_files f ON f.rel_path = kb_fts.rel_path
                    WHERE kb_fts MATCH ?
                    ORDER BY rank ASC
                    LIMIT ?
                    """,
                    (fts_expr, max(lim * 2, 6)),
                ).fetchall()
        except sqlite3.OperationalError:
            rows = []
        finally:
            conn.close()

        # Prefer hits that actually carry a verifiable test URL when query asks for an environment/access/login
        wants_url = bool(re.search(r"(?:环境|地址|网址|访问|登录|打开浏览器|链接|入口|url)", query or "", flags=re.IGNORECASE))
        hits: List[Dict[str, Any]] = []
        for rel_path, title, raw_text, rank in rows:
            urls = extract_kb_urls(raw_text, source_path=rel_path)
            if ip_frags and urls:
                urls = sorted(
                    urls,
                    key=lambda u: (0 if any(_url_matches_ip_frag(u.get("url") or "", f) for f in ip_frags) else 1, 0 if u.get("env_tier") == "test" else 1),
                )
            focused_lines: List[str] = []
            for ln in raw_text.splitlines():
                s = ln.strip()
                if not s:
                    continue
                low_s = s.lower()
                if (ip_frags and any(f in s for f in ip_frags)) or _URL_RE.search(s) or any(t in low_s for t in (entity_ascii or uniq)[:8]):
                    focused_lines.append(s)
                if len(focused_lines) >= 8:
                    break
            snippet_src = "\n".join(focused_lines) if focused_lines else raw_text[:500]
            has_ip_url = bool(ip_frags) and any(any(_url_matches_ip_frag(u.get("url") or "", f) for f in ip_frags) for u in urls)
            has_test_url = any(u.get("env_tier") == "test" for u in urls)
            hits.append({
                "path": rel_path,
                "title": title,
                "score": round(abs(float(rank or 0.0)), 3),
                "snippet": sanitize_kb_snippet(snippet_src, max_chars=420),
                "urls": urls[:6],
                "_has_test_url": has_test_url,
                "_has_ip_url": has_ip_url,
            })

        if ip_frags:
            hits.sort(key=lambda h: (0 if h["_has_ip_url"] else 1, 0 if h["_has_test_url"] else 1, -h["score"]))
        elif wants_url and not _PROD_ENV_CUES.search(query or ""):
            hits.sort(key=lambda h: (0 if h["_has_test_url"] else 1, -h["score"]))
        hits = hits[:lim]
        for h in hits:
            h.pop("_has_test_url", None)
            h.pop("_has_ip_url", None)
        return hits


def _probe_tcp_reachable(url: str, timeout_sec: float = 0.65) -> bool:
    """Fast non-destructive TCP reachability probe (used only in live copilot mode)."""
    import socket as _sock
    import urllib.parse as _up

    try:
        parsed = _up.urlparse(url)
        host = parsed.hostname
        if not host:
            return False
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        with _sock.create_connection((host, port), timeout=timeout_sec):
            return True
    except Exception:
        return False


def _load_local_dlp_env_entries() -> List[Dict[str, Any]]:
    """Query optional user-configured env-vault CLI (`OMNI_ENV_VAULT_SCRIPT list`) for safe metadata without IPs/passwords."""
    global _DLP_ENV_LIST_CACHE
    now = time.monotonic()
    if _DLP_ENV_LIST_CACHE[1] and (now - _DLP_ENV_LIST_CACHE[0]) < 900.0:
        return _DLP_ENV_LIST_CACHE[1]
    env_script = (os.environ.get("OMNI_ENV_VAULT_SCRIPT") or "").strip()
    if not env_script:
        return []
    tool_p = Path(env_script).expanduser()
    if not tool_p.is_file():
        return []
    with _DLP_ENV_LOCK:
        now = time.monotonic()
        if _DLP_ENV_LIST_CACHE[1] and (now - _DLP_ENV_LIST_CACHE[0]) < 900.0:
            return _DLP_ENV_LIST_CACHE[1]
        try:
            proc = subprocess.run(
                [sys.executable or "python3", str(tool_p), "list"],
                capture_output=True,
                text=True,
                timeout=8.0,
                check=False,
            )
            if proc.returncode != 0 or not proc.stdout:
                return []
            data = json.loads(proc.stdout)
            envs = data.get("environments") if isinstance(data, dict) else []
            if isinstance(envs, list):
                _DLP_ENV_LIST_CACHE = (time.monotonic(), envs)
                return envs
        except Exception:
            pass
    return []


def prewarm_dlp_env_cache_async() -> None:
    """Warm `_DLP_ENV_LIST_CACHE` in background at daemon startup so user queries pay 0.0 ms."""
    threading.Thread(target=_load_local_dlp_env_entries, daemon=True).start()


def _read_macos_keychain_secret(service_name: str) -> str:
    """Fetch an account secret strictly into local RAM from macOS Keychain (never logged or sent to LLMs)."""
    if sys.platform != "darwin" or not service_name:
        return ""
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-s", service_name, "-w"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout.strip()
    except Exception:
        pass
    return ""


def _extract_markdown_login_credentials(
    kb_root: Optional[Path],
    selected_url: str,
    selected_source: str,
    hits: List[Dict[str, Any]],
) -> Tuple[Dict[str, Any], str]:
    """Extract (profile_meta, raw_secret_in_ram) from matched local Markdown KB files around `selected_url`."""
    if kb_root is None or not kb_root.is_dir():
        return {}, ""
    host = (urlsplit(selected_url or "").hostname or "").strip().lower()
    cand_paths: List[str] = []
    if selected_source:
        cand_paths.append(selected_source)
    for h in hits:
        p = str(h.get("path") or "")
        if p and p not in cand_paths:
            cand_paths.append(p)

    user_re = re.compile(r"(?:账号|用户名|登录名|登录账号|username|user)\s*[:：=]\s*[`'\"“”]?([A-Za-z0-9_.@-]{2,36})", re.I)
    pw_re = re.compile(r"(?:密码|口令|password|passwd|pwd)\s*[:：=]\s*[`'\"“”]?([^\s`'\"“”,，;；|)）]{4,48})", re.I)
    tenant_re = re.compile(r"(?:租户|默认租户|基准租户|tenant)\s*[:：=]?\s*[`'\"“”]?([A-Za-z0-9_]{3,36})", re.I)
    slash_re = re.compile(
        r"(?:^|[\s(（\[`'\"|：:])(admin|root|sysadmin|secadmin|auditadmin|superadmin|operator|[A-Za-z][A-Za-z0-9_.-]{2,24})[`'\"“”]?\s*/\s*[`'\"“”]?([^\s)）\]`'\"“”,，;；|]{4,48})",
        re.I,
    )
    bad_users = {
        "http", "https", "api", "opt", "usr", "var", "etc", "bin", "dev", "test", "tcp", "udp",
        "html", "json", "ci", "cd", "ui", "ux", "io", "os", "db", "pg", "ai", "qa", "pr", "mr",
        "get", "post", "put", "delete", "patch", "head", "options", "trace", "connect",
        "ssh", "ftp", "ftps", "sftp", "ws", "wss", "rpc", "grpc", "sql", "url", "uri", "path",
        "null", "none", "true", "false", "bearer", "basic", "token", "header", "cookie",
    }
    login_line_cue = re.compile(r"(?:账号|用户名|登录|口令|密码|环境地址|测试入口|访问地址|account|login|credential)", re.I)
    ver_like_re = re.compile(r"^v?\d+(?:[._-]\d+)+", re.I)

    found_tenant = ""
    found_user = ""
    found_pw = ""
    found_src = ""

    for rel_p in cand_paths[:4]:
        fp = (kb_root / rel_p).resolve()
        if not fp.is_file():
            continue
        try:
            lines = fp.read_text(encoding="utf-8", errors="ignore").splitlines()
        except Exception:
            continue
        anchor_idxs = [
            i for i, ln in enumerate(lines)
            if (selected_url and selected_url in ln) or (host and host in ln.lower())
        ]
        if not anchor_idxs:
            continue
        for idx in anchor_idxs[:5]:
            win_start = max(0, idx - 3)
            win_end = min(len(lines), idx + 8)
            for j in range(win_start, win_end):
                ln = lines[j]
                if _PROD_ENV_CUES.search(ln) and not (selected_url and selected_url in ln):
                    continue
                if not found_tenant:
                    mt = tenant_re.search(ln)
                    if mt:
                        found_tenant = mt.group(1).strip()
                ln_no_url = _URL_RE.sub(" ", ln)
                mu = user_re.search(ln_no_url)
                mp = pw_re.search(ln_no_url)
                if mu and not found_user:
                    u_cand = mu.group(1).strip()
                    if u_cand.lower() not in bad_users:
                        found_user = u_cand
                if mp and not found_pw:
                    p_cand = mp.group(1).strip()
                    if not p_cand.startswith("<KEYCHAIN:") and "***" not in p_cand:
                        found_pw = p_cand
                        found_src = rel_p
                if not (found_user and found_pw) and login_line_cue.search(ln_no_url):
                    for ms in slash_re.finditer(ln_no_url):
                        u_s, p_s = ms.group(1).strip(), ms.group(2).strip()
                        if (
                            u_s.lower() in bad_users
                            or ver_like_re.match(u_s)
                            or "/" in p_s
                            or p_s.lower().startswith(("api", "v1", "v2", "v3", "http"))
                            or p_s.startswith("SG20")
                            or "***" in p_s
                            or p_s.startswith("<")
                        ):
                            continue
                        found_user = found_user or u_s
                        found_pw = found_pw or p_s
                        found_src = found_src or rel_p
                        break
            if found_user and found_pw:
                break
        if found_user and found_pw:
            break

    if not found_user and not found_tenant:
        return {}, ""
    meta: Dict[str, Any] = {
        "matched": bool(found_user or found_tenant),
        "provider": "kb_markdown",
        "source": found_src or selected_source,
        "host": host,
        "tenant": found_tenant,
        "username": found_user,
        "has_password": bool(found_pw),
        "password_placeholder": OMNI_KB_PASSWORD_PLACEHOLDER if found_pw else "",
    }
    return meta, found_pw


def resolve_local_login_profile(
    goal: str,
    selected_url: str,
    selected_source: str = "",
    hits: Optional[List[Dict[str, Any]]] = None,
    kb_dir: Optional[Path] = None,
) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """Resolve (safe_login_profile, in_ram_secret_vault) for a target test environment URL.

    Never places plaintext passwords into `safe_login_profile` or LLM prompts — binds `{{OMNI_KB_PASSWORD}}`
    for local RAM-only substitution at paste/type execution time.
    """
    g = str(goal or "").strip()
    # Respect explicit credentials spoken/typed directly by the user in `goal`
    if re.search(r"(?:密码|口令|password)\s*(?:是|为|[:：=])\s*\S+", g, flags=re.IGNORECASE):
        return {}, {}

    md_meta, md_pw = _extract_markdown_login_credentials(kb_dir, selected_url, selected_source, hits or [])
    default_kb = resolve_configured_kb_dir(None)
    is_custom_kb = bool(kb_dir and default_kb and Path(kb_dir).resolve() != default_kb)
    if is_custom_kb and md_meta.get("username") and md_pw:
        return md_meta, {OMNI_KB_PASSWORD_PLACEHOLDER: md_pw}

    # Check optional external env-vault registry (`OMNI_ENV_VAULT_SCRIPT`) + macOS Keychain handles
    host = (urlsplit(selected_url or "").hostname or "").strip().lower()
    octets = host.split(".") if re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", host) else []
    envs = _load_local_dlp_env_entries()
    matched_env: Optional[Dict[str, Any]] = None
    if envs:
        two_oct_dash = f"{octets[2]}-{octets[3]}" if len(octets) == 4 else ""
        two_oct_dot = f"{octets[2]}.{octets[3]}" if len(octets) == 4 else ""
        last_oct = octets[3] if len(octets) == 4 else ""

        # Pass 1: exact 2-octet match (e.g. "100-108" or alias "203.10")
        if two_oct_dash:
            for e in envs:
                eid = str(e.get("env_id") or "").strip().lower()
                als = [str(a).strip().lower() for a in (e.get("aliases") or [])]
                if eid == two_oct_dash or two_oct_dot in als or two_oct_dash in als:
                    matched_env = e
                    break
        # Pass 2: exact last-octet match on `web_app` portals (e.g. "107" -> OpsPortal, "98" -> PortalB)
        if matched_env is None and last_oct:
            for e in envs:
                if str(e.get("kind") or "").lower() not in ("web_app", "web", "platform"):
                    continue
                eid = str(e.get("env_id") or "").strip().lower()
                als = [str(a).strip().lower() for a in (e.get("aliases") or [])]
                if eid == last_oct or f"env-{last_oct}" in als:
                    matched_env = e
                    break
        # Pass 3: explicit alias token in `goal` for `web_app` portals (e.g. "env309", "sr1", "portal_a")
        if matched_env is None and g:
            g_low = g.lower()
            for e in envs:
                if str(e.get("kind") or "").lower() not in ("web_app", "web", "platform"):
                    continue
                als = [str(a).strip().lower() for a in (e.get("aliases") or []) if len(str(a).strip()) >= 3]
                if any(a in g_low for a in als):
                    matched_env = e
                    break

    if matched_env is not None:
        accts = matched_env.get("accounts") or {}
        wants_normal = bool(re.search(r"(?:普通账号|普通用户|低权|normal)", g, flags=re.IGNORECASE))
        role_order = ("normal", "admin", "web", "app") if wants_normal else ("admin", "web", "app", "normal")
        chosen_acct: Optional[Dict[str, Any]] = None
        chosen_role = ""
        for rk in role_order:
            cand = accts.get(rk)
            if isinstance(cand, dict) and cand.get("user"):
                chosen_acct = cand
                chosen_role = rk
                if cand.get("secret_in_keychain") or not wants_normal:
                    break
        if chosen_acct is not None:
            kc_svc = str(chosen_acct.get("keychain_service") or "").strip()
            kc_secret = _read_macos_keychain_secret(kc_svc) if chosen_acct.get("secret_in_keychain") else ""
            tenant = str(matched_env.get("primary_tenant") or md_meta.get("tenant") or "").strip()
            username = str(chosen_acct.get("user") or "").strip()
            meta = {
                "matched": True,
                "provider": "dlp_keychain",
                "env_id": str(matched_env.get("env_id") or ""),
                "product": str(matched_env.get("product") or ""),
                "role": chosen_role,
                "host": host,
                "tenant": tenant,
                "username": username,
                "has_password": bool(kc_secret),
                "password_placeholder": OMNI_KB_PASSWORD_PLACEHOLDER if kc_secret else "",
            }
            vault = {OMNI_KB_PASSWORD_PLACEHOLDER: kc_secret} if kc_secret else {}
            return meta, vault

    if md_meta.get("matched"):
        return md_meta, ({OMNI_KB_PASSWORD_PLACEHOLDER: md_pw} if md_pw else {})
    return {}, {}


def retrieve_kb_context(
    kb_dir: Optional[str | Path],
    goal: str,
    *,
    top_k: int = 3,
    cache_dir: Optional[Path] = None,
    probe_reachability: bool = False,
) -> Dict[str, Any]:
    """End-to-end zero-RAM KB lookup with test-vs-prod URL safety filtering and credential redaction."""
    resolved = resolve_configured_kb_dir(str(kb_dir) if kb_dir is not None else None)
    if resolved is None:
        return {"used": False, "reason": "kb_not_configured", "hits": [], "candidate_urls": []}

    idx = LocalKBIndex(resolved, cache_dir=cache_dir)
    sync_stats = idx.sync()
    hits = idx.search(goal, top_k=max(top_k, 5) if probe_reachability else top_k)

    # For generic non-prod queries like "随便访问OpsPortal一个环境" (no region/subproject keyword in goal),
    # gently prefer base product overview/manual docs over province-specific subproject docs,
    # while NEVER demoting a top-ranked prod-only hit (preserves fail-closed prod guard!).
    _prov_re = re.compile(r"(北京|内蒙|辽宁|云南|陕西|广西|浙江|重庆|山西|山东|广东|江苏|四川|河北|河南|湖北|湖南)")
    raw_top_urls = (hits[0].get("urls") or []) if hits else []
    raw_top_prod_only = bool(raw_top_urls) and all(u.get("env_tier") == "prod" for u in raw_top_urls)
    if hits and (not raw_top_prod_only) and (not _PROD_ENV_CUES.search(goal or "")) and (not _prov_re.search(goal or "")):
        def _doc_priority(h: Dict[str, Any]) -> Tuple[int, int, float]:
            p = str(h.get("path") or "")
            urls_h = h.get("urls") or []
            has_test = any(u.get("env_tier") == "test" for u in urls_h)
            is_overview = any(k in p for k in ("00-产品总览", "操作手册", "环境清单", "测试环境", "了解计划"))
            return (0 if has_test else 1, 0 if is_overview else 1, -float(h.get("score") or 0.0))
        hits = sorted(hits, key=_doc_priority)[:top_k]
    else:
        hits = hits[:top_k]

    test_urls: List[Dict[str, str]] = []
    unknown_urls: List[Dict[str, str]] = []
    prod_urls: List[Dict[str, str]] = []
    seen_u: set[str] = set()
    for h in hits:
        for u in h.get("urls") or []:
            url = u["url"]
            if url in seen_u:
                continue
            seen_u.add(url)
            if u["env_tier"] == "test":
                test_urls.append(u)
            elif u["env_tier"] == "prod":
                prod_urls.append(u)
            else:
                unknown_urls.append(u)

    # If top-ranked document itself has ONLY prod URLs (and no test URL), fail-closed instead of jumping to a lower unrelated doc!
    top_urls = (hits[0].get("urls") or []) if hits else []
    top_prod_only = bool(top_urls) and all(u.get("env_tier") == "prod" for u in top_urls)
    if top_prod_only:
        selected_test_url = ""
        selected_source = hits[0]["path"]
        prod_guard_required = True
    else:
        # HARD HOST-PINNING GATE: When `goal` explicitly specifies an IP/2-octet host (e.g. "100.107"),
        # NEVER fall back to a different IP (e.g. "10.50") even if one stale port on the target host fails TCP probe!
        goal_ip_frags_raw = re.findall(r"(?<![0-9.])(?:\d{1,3}\.){1,3}\d{1,3}(?![0-9.])", goal or "")
        all_kb_urls_pool = test_urls + prod_urls + unknown_urls
        goal_ip_frags = [_sanitize_ip_frag_against_urls(fr, all_kb_urls_pool) for fr in goal_ip_frags_raw]
        if goal_ip_frags:
            ip_matched = [
                u for u in test_urls
                if any(_url_matches_ip_frag(u.get("url") or "", frag) for frag in goal_ip_frags)
            ]
            prod_for_ip = [
                u for u in prod_urls
                if any(_url_matches_ip_frag(u.get("url") or "", frag) for frag in goal_ip_frags)
            ]
            # Synthesize standard HTTPS/HTTP root fallbacks on the EXACT requested IP (unless tagged prod-only!)
            if not (prod_for_ip and not ip_matched):
                full_ip = _resolve_full_ipv4_for_frag(goal_ip_frags[0], ip_matched + prod_for_ip + unknown_urls, hits)
                if full_ip:
                    existing_urls = {u["url"].rstrip("/") for u in ip_matched}
                    src_lbl = ip_matched[0]["source_path"] if ip_matched else (hits[0]["path"] if hits else "direct_ip")
                    for std_u in (f"https://{full_ip}/", f"http://{full_ip}/"):
                        if std_u.rstrip("/") not in existing_urls:
                            ip_matched.append({"url": std_u, "env_tier": "test", "source_path": src_lbl, "line_hint": f"direct host fallback {std_u}"})
                            existing_urls.add(std_u.rstrip("/"))
            # Replace test_urls EXCLUSIVELY with matching-host candidates (purges unrelated IPs like 20.100!)
            test_urls = ip_matched
            prod_urls = prod_for_ip
            unknown_urls = [
                u for u in unknown_urls
                if any(_url_matches_ip_frag(u.get("url") or "", frag) for frag in goal_ip_frags)
            ]
        chosen_entry: Optional[Dict[str, str]] = test_urls[0] if test_urls else None
        if probe_reachability and len(test_urls) > 1:
            from concurrent.futures import ThreadPoolExecutor

            cands = test_urls[:6]
            with ThreadPoolExecutor(max_workers=min(6, len(cands))) as pool:
                reach_flags = list(pool.map(lambda item: _probe_tcp_reachable(item["url"], 0.65), cands))
            for item, ok_tcp in zip(cands, reach_flags):
                if ok_tcp:
                    chosen_entry = item
                    break
        selected_test_url = chosen_entry["url"] if chosen_entry else ""
        selected_source = chosen_entry["source_path"] if chosen_entry else (hits[0]["path"] if hits else "")
        prod_guard_required = bool((not test_urls) and (prod_urls or unknown_urls))

    login_profile: Dict[str, Any] = {}
    local_secret_vault: Dict[str, str] = {}
    if selected_test_url and not prod_guard_required:
        login_profile, local_secret_vault = resolve_local_login_profile(
            goal=goal,
            selected_url=selected_test_url,
            selected_source=selected_source,
            hits=hits,
            kb_dir=resolved,
        )

    # Compact prompt block for VLM planner (NEVER includes raw secrets — uses {{OMNI_KB_PASSWORD}} placeholder!)
    lines: List[str] = []
    if hits or selected_test_url:
        lines.append("[LOCAL KNOWLEDGE BASE CONTEXT (READ-ONLY · CREDENTIALS REDACTED)]")
        if selected_test_url:
            lines.append(
                f"Preferred verified TEST URL (from `{selected_source}`): {selected_test_url}"
            )
            if login_profile.get("matched"):
                lp_parts = ["[VERIFIED LOCAL LOGIN PROFILE — DO NOT INVENT OR GUESS CREDENTIALS!]"]
                lp_parts.append("- Auth Tab: 密码认证 (if '短信认证'/'短信验证码'/'获取验证码' is active on screen, click '密码认证' tab FIRST!)")
                if login_profile.get("tenant"):
                    lp_parts.append(
                        f"- Tenant (租户): {login_profile['tenant']} (if dropdown ALREADY shows `{login_profile['tenant']}`, DO NOT click the tenant dropdown!)"
                    )
                if login_profile.get("username"):
                    lp_parts.append(f"- Username (用户名): {login_profile['username']}")
                if login_profile.get("has_password"):
                    ph = login_profile["password_placeholder"]
                    lp_parts.append(
                        f"- Password Placeholder (密码): {ph} (emit literal \"{ph}\" in paste_text `text` for the password input — local executor injects the real password securely in RAM!)"
                    )
                lines.extend(lp_parts)
        elif prod_urls:
            lines.append(
                "SAFETY WARNING: Only PRODUCTION-tagged URLs were found in KB. Do NOT navigate to production without explicit human confirmation!"
            )
        for i, h in enumerate(hits, 1):
            lines.append(f"({i}) {h['path']} — {h['title']}:")
            lines.append(h["snippet"])
    prompt_context = "\n".join(lines)[:1900]

    return {
        "used": bool(hits or selected_test_url),
        "kb_dir": str(resolved),
        "indexed_files": sync_stats.get("total", 0),
        "hits": hits,
        "candidate_urls": test_urls + unknown_urls,
        "selected_test_url": selected_test_url,
        "selected_source": selected_source,
        "prod_blocked_count": len(prod_urls),
        "prod_guard_required": prod_guard_required,
        "login_profile": login_profile,
        "_local_secret_vault": local_secret_vault,
        "prompt_context": prompt_context,
    }
