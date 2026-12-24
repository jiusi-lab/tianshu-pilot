#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Headless & Non-Desktop Remote SSH Agent (`remote_ssh_agent.py`).

Enables Tianshu (`omni-ui-pilot`) to operate remote Linux VMs that have NO graphical desktop
(`headless`), are sitting at a login/lock screen (`greeter` / `locked`), or receive pure CLI /
filesystem / log / process / container queries — WITHOUT hijacking or regressing active-desktop
GUI automation on machines with an active X11 / Wayland / Windows / macOS desktop.

Architecture:
  - Channel Router (`decide_remote_execution_channel`):
      Strictly preserves GUI routing whenever `target_app` is set, explicit GUI cues appear, or
      `desktop_state == "active_user"` for non-CLI tasks. Routes headless / greeter / locked /
      explicit CLI ops cleanly into SSH without touching X11/Wayland or acquiring `GuiSeatMutex`.
  - 3-Layer Enterprise Safety Gate (`classify_remote_shell_command`):
      Layer 1: Hard Disaster Denylist (ALWAYS blocked in readonly / standard / full).
      Layer 2: Strict Read-Only Allowlist (safe pipes + `2>/dev/null`, rejects `; && || > >> $() ``).
      Layer 3: Permission-Mode Enforcement (`readonly` -> read-only only; `standard` -> TypeSafe
               Jev L2 safety gate for any mutating command, fail-closed; `full` -> allowed outside L1).
  - Controlled Multi-Turn SSH Text Agent (`run_remote_ssh_agent`):
      Uses user's configured BYOM LLM via `vlm_adapters.py` (all 4 native protocols: openai_compat,
      anthropic, openai_responses, gemini_rest; bypasses HTTP_PROXY for private intranet hosts),
      executes commands through `drv.exec_remote_shell(...)` (Keychain/ControlMaster, zero plaintext
      passwords), redacts secrets, and applies Headroom truncation (>30 lines / 2KB -> `file:///`).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit


# --------------------------------------------------------------------------- #
# 1. Desktop-Preserving Channel Classifier
# --------------------------------------------------------------------------- #

# Explicit GUI/visual interaction cues — when present on a GUI-capable host, ALWAYS keep GUI path!
_EXPLICIT_GUI_INTENT_RE = re.compile(
    r"(?:"
    r"在桌面上|桌面(?:上|图标|应用|客户端|程序|环境|界面)?|打开终端|打开浏览器|打开客户端|打开软件|打开应用|"
    r"点击|双击|右键|长按|拖拽|拖动|滚动页面|滑动屏幕|移动鼠标|鼠标|光标|"
    r"窗口|按钮|图标|菜单|弹窗|对话框|输入框|文本框|下拉框|标签页|画布|"
    r"截图|截屏|看屏|屏幕上|页面上|网页|浏览器|界面上|图形界面|"
    r"微信|企业微信|钉钉|飞书|qq|计算器|记事本|firefox|chrome|chromium|edge|safari|tabbit|"
    r"\b(?:gui|desktop|window|browser|click|double\s*click|screenshot|canvas|terminal\s+window)\b"
    r")",
    re.IGNORECASE,
)

# Login/unlock desktop screen cues — valid GUI intent even when `desktop_state` is `greeter` or `locked`
_LOGIN_DESKTOP_GUI_RE = re.compile(
    r"(?:登录桌面|登陆桌面|解锁桌面|解锁屏幕|输入密码登录|登录系统桌面|登录界面|登录屏|锁屏界面|看下登录屏|看下锁屏|unlock\s+screen|login\s+desktop)",
    re.IGNORECASE,
)

# Unambiguous server/CLI/filesystem/process/log ops cues (used ONLY when NO GUI cue & NO target_app)
_STRONG_SERVER_CLI_INTENT_RE = re.compile(
    r"(?:"
    r"(?:^|[\s，,、:：的在看查列])/(?:opt|var|etc|home|root|tmp|usr|srv|data|mnt|proc|sys|app|apps|logs?)(?:/[A-Za-z0-9._\-*]+)*|"
    r"子目录|文件夹|目录(?:下|里|中|有几个|有多少|大小|体积|列表|结构)|文件(?:数量|大小|内容|列表|有几个|有多少)|"
    r"日志|报错日志|错误日志|堆栈|磁盘|硬盘|剩余空间|内存占用|内存使用|cpu(?:使用|负载|占用)?|系统负载|运行时间|"
    r"进程|端口|监听|占用端口|网络连接|服务状态|容器|镜像|集群|命名空间|环境变量|定时任务|内核版本|系统版本|"
    r"\b(?:ls|ll|find|du|df|free|uptime|uname|ps|pgrep|jps|top|ss|netstat|lsof|tail|head|cat|grep|rg|wc|stat|"
    r"systemctl|journalctl|docker|podman|kubectl|crictl|nginx|redis|mysql|postgres|java|jvm|tomcat|uvicorn|gunicorn|node|caddy|kafka|zookeeper|crontab)\b"
    r")",
    re.IGNORECASE,
)


def has_explicit_gui_intent(goal: str) -> bool:
    """Return True if the user explicitly asked for visual/GUI/desktop interaction."""
    g = (goal or "").strip()
    if not g:
        return False
    return bool(_EXPLICIT_GUI_INTENT_RE.search(g) or _LOGIN_DESKTOP_GUI_RE.search(g))


def has_strong_server_cli_intent(goal: str) -> bool:
    """Return True if the goal clearly describes a server/CLI/filesystem/ops task without GUI cues."""
    g = (goal or "").strip()
    if not g or has_explicit_gui_intent(g):
        return False
    return bool(_STRONG_SERVER_CLI_INTENT_RE.search(g))


def decide_remote_execution_channel(
    *,
    goal: str,
    target_app: Optional[str] = None,
    desktop_state: str = "headless",
    gui_ready: bool = False,
    ssh_ready: bool = True,
    force_channel: str = "auto",
    ssh_error_code: str = "",
    ssh_error_msg: str = "",
) -> Dict[str, Any]:
    """Decide whether a remote Linux task runs on `gui`, `ssh_agent`, or fails closed.

    Guarantee: machines with an active graphical desktop (`desktop_state == "active_user"`) NEVER
    lose GUI control — any `target_app`, explicit GUI cue, or non-CLI task stays on `"gui"`.
    """
    fc = (force_channel or "auto").strip().lower()
    ds = (desktop_state or "headless").strip().lower()
    app = (target_app or "").strip()
    g = (goal or "").strip()

    if not ssh_ready:
        return {
            "channel": "fail_closed_ssh_error",
            "reason": ssh_error_msg or f"远程 SSH 连接不可用 ({ssh_error_code or 'ENV_SSH_CONNECT_FAILED'})",
            "error_code": ssh_error_code or "ENV_SSH_CONNECT_FAILED",
            "desktop_state": ds,
            "gui_ready": bool(gui_ready),
            "ssh_ready": False,
        }

    if fc == "ssh":
        return {
            "channel": "ssh_agent",
            "reason": "explicit_channel_ssh",
            "desktop_state": ds,
            "gui_ready": bool(gui_ready),
            "ssh_ready": True,
        }

    if fc == "gui":
        if gui_ready:
            return {
                "channel": "gui",
                "reason": "explicit_channel_gui",
                "desktop_state": ds,
                "gui_ready": True,
                "ssh_ready": True,
            }
        return {
            "channel": "fail_closed_no_gui",
            "reason": "ENV_NO_GUI_DISPLAY: 目标节点无可用图形桌面，无法执行显式 GUI 通道任务",
            "error_code": "ENV_NO_GUI_DISPLAY",
            "desktop_state": ds,
            "gui_ready": False,
            "ssh_ready": True,
        }

    # --- Auto routing ---
    explicit_gui = has_explicit_gui_intent(g)
    login_gui = bool(_LOGIN_DESKTOP_GUI_RE.search(g))

    # 1. Pure headless VM (no graphical display at all)
    if ds == "headless" or not gui_ready:
        if app or explicit_gui:
            return {
                "channel": "fail_closed_no_gui",
                "reason": (
                    "ENV_NO_GUI_DISPLAY: 目标 Linux 主机为无图形桌面的命令行/无头虚拟机，"
                    "无法点击桌面或打开图形应用；如需查文件/目录/日志/进程/服务，请直接描述命令行目标。"
                ),
                "error_code": "ENV_NO_GUI_DISPLAY",
                "desktop_state": ds,
                "gui_ready": False,
                "ssh_ready": True,
            }
        return {
            "channel": "ssh_agent",
            "reason": "headless_vm_auto_ssh_agent",
            "desktop_state": ds,
            "gui_ready": False,
            "ssh_ready": True,
        }

    # 2. Login screen or locked desktop (`greeter` / `locked`) — GUI is technically open only for login/unlock!
    if ds in ("greeter", "locked"):
        if login_gui or explicit_gui:
            return {
                "channel": "gui",
                "reason": f"{ds}_explicit_gui_preserved",
                "desktop_state": ds,
                "gui_ready": True,
                "ssh_ready": True,
            }
        # Business/ops queries should NOT stare at the login screen for 8 VLM rounds!
        if not app:
            return {
                "channel": "ssh_agent",
                "reason": f"{ds}_auto_ssh_agent",
                "desktop_state": ds,
                "gui_ready": True,
                "ssh_ready": True,
            }
        return {
            "channel": "gui",
            "reason": f"{ds}_target_app_gui_preserved",
            "desktop_state": ds,
            "gui_ready": True,
            "ssh_ready": True,
        }

    # 3. Active graphical desktop (`active_user`) — STRICT preservation of desktop control!
    if app or explicit_gui:
        return {
            "channel": "gui",
            "reason": "active_desktop_gui_preserved",
            "desktop_state": ds,
            "gui_ready": True,
            "ssh_ready": True,
        }
    if has_strong_server_cli_intent(g):
        return {
            "channel": "ssh_agent",
            "reason": "active_desktop_cli_ops_ssh_agent",
            "desktop_state": ds,
            "gui_ready": True,
            "ssh_ready": True,
        }
    return {
        "channel": "gui",
        "reason": "active_desktop_default_gui",
        "desktop_state": ds,
        "gui_ready": True,
        "ssh_ready": True,
    }


# --------------------------------------------------------------------------- #
# 2. 3-Layer Enterprise Remote Shell Safety Gate
# --------------------------------------------------------------------------- #

@dataclass
class RemoteCommandDecision:
    allowed: bool
    tier: str
    is_readonly: bool
    reason: str
    risk_score: float = 0.0


# Layer 1: Hard Disaster Denylist — ALWAYS blocked regardless of permission_mode (`readonly`/`standard`/`full`)
_HARD_DISASTER_PATTERNS: Tuple[Tuple[re.Pattern, str], ...] = (
    (re.compile(r"\brm\s+-[a-zA-Z]*[rf][a-zA-Z]*\s+(?:/+(?:\s|$|\*)|~|\$HOME|\*|\.\.)", re.I), "rm_rf_root_or_glob"),
    (re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f|\brm\s+-[a-zA-Z]*f[a-zA-Z]*r", re.I), "rm_rf_recursive_force"),
    (re.compile(r"\b(?:mkfs(?:\.[a-z0-9]+)?|fdisk|parted|wipefs|shred|sfdisk)\b", re.I), "disk_format_or_wipe"),
    (re.compile(r"\bdd\b[^\n]*\bof=/dev/", re.I), "dd_overwrite_device"),
    (re.compile(r"\b(?:shutdown|reboot|halt|poweroff|telinit\s+[06]|init\s+[06])\b", re.I), "host_power_state_change"),
    (re.compile(r"\b(?:chmod|chown)\s+-R\b[^\n]*\s+/(?:\s|$)", re.I), "recursive_root_perm_change"),
    (re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", re.I), "fork_bomb"),
    (re.compile(r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:sh|bash|zsh|dash|python3?|perl)\b", re.I), "remote_pipe_to_shell"),
    (re.compile(r"/dev/(?:tcp|udp)/|\b(?:nc|ncat)\b[^\n]*\s-e\b|\bbash\s+-i\s+>&", re.I), "reverse_shell"),
    (re.compile(r"\b(?:drop\s+database|drop\s+table|truncate\s+table)\b", re.I), "destructive_sql"),
    (re.compile(r"\bgit\s+reset\s+--hard\b|\bgit\s+clean\s+-[a-zA-Z]*f[a-zA-Z]*x", re.I), "destructive_git_clean"),
    (
        re.compile(
            r"(?:/etc/shadow|/etc/gshadow|\.credentials\.yaml|\.claude\.json|oauth_creds\.json|"
            r"\.api_key|\bid_rsa\b|\bid_ed25519\b|\.aws/credentials)",
            re.I,
        ),
        "sensitive_credential_access",
    ),
)

# Simple read-only commands (every stage in a pipe must match this or a subcommand-guarded tool)
_SIMPLE_READONLY_CMDS = frozenset({
    "ls", "ll", "dir", "pwd", "stat", "file", "tree", "du", "df", "free", "uptime", "uname",
    "hostname", "whoami", "id", "date", "cal", "cat", "head", "tail", "wc", "grep", "egrep",
    "fgrep", "rg", "sort", "uniq", "cut", "tr", "nl", "column", "basename", "dirname",
    "realpath", "readlink", "md5sum", "sha256sum", "zcat", "zgrep", "strings", "ps", "pgrep",
    "jps", "ss", "netstat", "lsof", "ip", "ifconfig", "route", "vmstat", "iostat", "mpstat",
    "sar", "nproc", "lscpu", "lsblk", "lsmem", "mount", "findmnt", "who", "w", "last",
    "dmesg", "journalctl", "which", "whereis", "type", "echo", "printf", "test", "[",
})

_SUBCMD_READONLY_RULES: Dict[str, frozenset] = {
    "systemctl": frozenset({"status", "is-active", "is-enabled", "list-units", "list-unit-files", "show", "cat"}),
    "docker": frozenset({"ps", "images", "logs", "inspect", "info", "version", "port", "top", "network", "volume"}),
    "podman": frozenset({"ps", "images", "logs", "inspect", "info", "version", "port", "top"}),
    "kubectl": frozenset({"get", "describe", "logs", "top", "version", "cluster-info", "api-resources"}),
    "crictl": frozenset({"ps", "pods", "images", "logs", "inspect", "info", "version", "stats"}),
    "git": frozenset({"status", "log", "branch", "diff", "show", "rev-parse", "tag"}),
}

_SENSITIVE_READONLY_ARGS_RE = re.compile(
    r"(?:/etc/shadow|/etc/gshadow|id_rsa|id_ed25519|\.pem\b|\.key\b|\.env\b|credentials|secrets?\.(?:ya?ml|json))",
    re.IGNORECASE,
)


def _strip_safe_stderr_redirects(cmd: str) -> str:
    """Remove harmless `2>/dev/null` and `2>&1` redirects for read-only inspection."""
    s = re.sub(r"(?:^|\s)2>\s*/dev/null(?=\s|\||$)", " ", cmd)
    s = re.sub(r"(?:^|\s)2>&\s*1(?=\s|\||$)", " ", s)
    return s


def _is_stage_readonly(stage: str) -> bool:
    s = stage.strip()
    if not s:
        return False
    if _SENSITIVE_READONLY_ARGS_RE.search(s):
        return False
    try:
        tokens = shlex.split(s, posix=True)
    except ValueError:
        return False
    if not tokens:
        return False

    # Allow benign leading `LC_ALL=C` / `LANG=C` env prefix on a stage
    idx = 0
    while idx < len(tokens) and re.match(r"^(?:LC_ALL|LANG|TZ)=[A-Za-z0-9._\-/:+]+$", tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return False

    exe = os.path.basename(tokens[idx]).lower()
    args = tokens[idx + 1:]

    if exe in _SIMPLE_READONLY_CMDS:
        # Block `ip` mutations (`ip addr add/del`, `ip link set`, `ip route add/del`)
        if exe == "ip" and any(a.lower() in ("add", "del", "delete", "set", "flush", "replace", "change") for a in args):
            return False
        if exe == "mount" and len(args) > 0:
            return False
        return True

    if exe == "find":
        forbidden = {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fls", "-fprint", "-fprint0", "-fprintf"}
        return not any(a.lower() in forbidden for a in args)

    if exe == "sed":
        if any(a == "-i" or a.startswith("-i") or a.startswith("--in-place") for a in args):
            return False
        if any(re.search(r"(?:^|[;\s])w\s+\S", a) for a in args):
            return False
        return True

    if exe in ("awk", "gawk", "mawk"):
        joined = " ".join(args)
        if re.search(r"\bsystem\s*\(|\bgetline\b|>>|>(?!=)|\|", joined):
            return False
        return True

    if exe in _SUBCMD_READONLY_RULES:
        sub = ""
        for a in args:
            if not a.startswith("-"):
                sub = a.lower()
                break
        if sub not in _SUBCMD_READONLY_RULES[exe]:
            return False
        # Extra guard: `docker network ls` / `docker volume ls` only (not rm/prune/create)
        if exe in ("docker", "podman") and sub in ("network", "volume"):
            rest = [a.lower() for a in args if not a.startswith("-")][1:]
            return bool(rest and rest[0] in ("ls", "inspect"))
        return True

    if exe == "service":
        return bool(args and (args[-1].lower() == "status" or "--status-all" in args))

    if exe == "top":
        return "-b" in args and "-n" in args

    if exe == "crontab":
        return args == ["-l"]

    if exe == "rpm":
        return bool(args and args[0].startswith("-q"))

    if exe == "dpkg":
        return bool(args and args[0] in ("-l", "-s", "-L", "--list", "--status"))

    if exe in ("java", "javac"):
        return bool(args and set(args).issubset({"-version", "--version"}))

    if exe in ("python", "python3", "node", "npm", "go", "nginx"):
        return bool(args and set(args).issubset({"-v", "-V", "-t", "--version"}))

    return False


def is_readonly_remote_command(command: str) -> bool:
    """Strictly verify whether a shell command is pure read-only (safe pipes allowed)."""
    raw = (command or "").strip()
    if not raw or len(raw) > 500:
        return False
    if any(ch in raw for ch in ("\n", "\r", "\x00")):
        return False
    cleaned = _strip_safe_stderr_redirects(raw)
    # Reject chaining, subshells, backticks, redirections, backgrounding
    if re.search(r"(?:;|&&|\|\||`|\$\(|>>|>|<|&(?!$))", cleaned):
        return False
    if cleaned.rstrip().endswith("&"):
        return False
    # Reject unquoted pipe outside simple linear pipeline
    stages = cleaned.split("|")
    if len(stages) > 6:
        return False
    return all(_is_stage_readonly(st) for st in stages)


def classify_remote_shell_command(
    command: str,
    *,
    permission_mode: str = "standard",
    host_label: str = "",
    enable_jev: bool = True,
    decider_mode: Optional[str] = None,
) -> RemoteCommandDecision:
    """3-layer safety gate for remote SSH commands."""
    cmd = (command or "").strip()
    if not cmd:
        return RemoteCommandDecision(False, "L1_EMPTY", False, "empty_command", 1.0)

    # Layer 1: Hard Disaster Denylist (ALWAYS blocked in ALL modes, including `full`)
    for pat, code in _HARD_DISASTER_PATTERNS:
        if pat.search(cmd):
            return RemoteCommandDecision(
                False,
                "L1_HARD_BLOCK",
                False,
                f"命中远程防灾红线 ({code})，已硬拦截该命令",
                1.0,
            )

    is_ro = is_readonly_remote_command(cmd)
    eff_mode = (permission_mode or "standard").strip().lower()
    if eff_mode not in ("readonly", "standard", "full"):
        eff_mode = "standard"

    # Layer 2: Pure read-only fast allow across all modes
    if is_ro:
        return RemoteCommandDecision(True, "REMOTE_SSH_READONLY", True, "readonly_allowlist_passed", 0.02)

    # Layer 3: Non-readonly command enforcement
    if eff_mode == "readonly":
        return RemoteCommandDecision(
            False,
            "PERMISSION_READONLY",
            False,
            "当前处于「仅可查看 (readonly)」模式，仅允许只读巡检命令，已拦截变更/写命令",
            1.0,
        )

    if eff_mode == "full":
        return RemoteCommandDecision(True, "PERMISSION_FULL", False, "full_mode_non_disaster_allowed", 0.1)

    # `standard` mode: route mutating commands through TypeSafe Jev L2 safety gate (fail-closed!)
    try:
        from jev_safety_gate import evaluate_action_safety

        dec = evaluate_action_safety(
            action="run_shell_command",
            target_label=cmd[:160],
            window_title=host_label or "remote-linux",
            app_name="RemoteSSH",
            risk_hint="remote_ssh_shell_mutation overwrite delete modify service_control",
            allow_test_mutations=False,
            enable_jev_l2=enable_jev,
            permission_mode="standard",
            decider_mode=decider_mode,
        )
        if dec.decision == "BLOCK_REQUIRE_CONFIRM":
            return RemoteCommandDecision(
                False,
                dec.tier,
                False,
                f"安全门禁 ({dec.tier}) 已拦截远程变更命令：{dec.reason}",
                float(dec.risk_score),
            )
        return RemoteCommandDecision(True, dec.tier, False, dec.reason, float(dec.risk_score))
    except Exception as exc:
        return RemoteCommandDecision(
            False,
            "L3_FAIL_CLOSED",
            False,
            f"受控模式安全门禁不可用，已 fail-closed 拦截变更命令 ({type(exc).__name__})",
            0.9,
        )


# --------------------------------------------------------------------------- #
# 3. Secret Redaction & Headroom Spill Helpers
# --------------------------------------------------------------------------- #

def redact_ssh_secrets(text: str) -> str:
    s = str(text or "")
    s = re.sub(r"\bsk-[A-Za-z0-9_\-]{16,}\b", "sk-***REDACTED***", s)
    s = re.sub(r"\bts_[A-Za-z0-9_\-]{14,}\b", "ts_***REDACTED***", s)
    s = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9_\-\.]{16,}", r"\1***REDACTED***", s)
    s = re.sub(
        r"(?i)((?:api[_-]?key|password|passwd|pwd|secret|token|access[_-]?key)\s*[:=]\s*['\"]?)([^\s'\",;]{4,})",
        r"\1***REDACTED***",
        s,
    )
    return s


def _apply_headroom(
    raw_text: str,
    *,
    report_dir: Optional[Path] = None,
    tag: str = "ssh_agent",
    max_lines: int = 30,
    max_bytes: int = 2048,
) -> Tuple[str, str]:
    """Redact secrets and spill >30 lines or >2KB outputs to disk, returning `(preview, file_uri)`."""
    clean = redact_ssh_secrets(raw_text).strip()
    if not clean:
        return "", ""
    lines = clean.splitlines()
    if len(lines) <= max_lines and len(clean.encode("utf-8")) <= max_bytes:
        return clean, ""

    uri = ""
    try:
        out_dir = Path(report_dir) if report_dir else (Path.home() / ".cache" / "omni-ui-pilot" / "reports")
        out_dir.mkdir(parents=True, exist_ok=True)
        out_p = out_dir / f"{tag}_{int(time.time() * 1000)}.txt"
        out_p.write_text(clean + "\n", encoding="utf-8")
        try:
            os.chmod(out_p, 0o600)
        except OSError:
            pass
        uri = f"file://{out_p.resolve()}"
    except Exception:
        uri = ""

    buf: List[str] = []
    acc = 0
    for ln in lines[:24]:
        if buf and acc + len(ln) + 1 > 1400:
            break
        buf.append(ln)
        acc += len(ln) + 1
    preview = "\n".join(buf) + f"\n...（共 {len(lines)} 行，已截断落盘）"
    return preview, uri


# --------------------------------------------------------------------------- #
# 4. Configured Remote Node Resolver (Desktop settings.json + night_shift)
# --------------------------------------------------------------------------- #

def resolve_configured_remote_node(
    selector: str = "",
    *,
    settings_path: Optional[Path] = None,
    targets_path: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Resolve a saved remote node by alias/name/id/IP substring or 'active'. Never reads passwords."""
    sel = (selector or "").strip()
    cfg_p = settings_path or (Path.home() / ".config" / "omni-ui-pilot" / "settings.json")
    cfg: Dict[str, Any] = {}
    if cfg_p.is_file():
        try:
            cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}

    nodes = cfg.get("remote_nodes") if isinstance(cfg.get("remote_nodes"), list) else []
    active_id = str(cfg.get("active_remote_id") or "").strip()

    if sel.lower() in ("", "active", "current") and active_id:
        for n in nodes:
            if isinstance(n, dict) and str(n.get("id") or "") == active_id:
                return _normalize_node_record(n)

    sel_low = sel.lower()
    if sel_low:
        # Exact match on id / name / ssh_target first
        for n in nodes:
            if not isinstance(n, dict):
                continue
            if sel_low in (
                str(n.get("id") or "").strip().lower(),
                str(n.get("name") or "").strip().lower(),
                str(n.get("ssh_target") or "").strip().lower(),
            ):
                return _normalize_node_record(n)
        # Substring match on name or ssh_target (e.g. "100.10" -> "root@198.51.100.10")
        for n in nodes:
            if not isinstance(n, dict):
                continue
            if sel_low in str(n.get("name") or "").lower() or sel_low in str(n.get("ssh_target") or "").lower():
                return _normalize_node_record(n)

    # Fallback: night_shift remote_targets.json
    tgt_p = targets_path or (Path.home() / ".config" / "omni-ui-pilot" / "remote_targets.json")
    if tgt_p.is_file() and sel_low:
        try:
            tdata = json.loads(tgt_p.read_text(encoding="utf-8"))
            targets = tdata.get("targets") if isinstance(tdata, dict) else {}
            if isinstance(targets, dict):
                for alias, rec in targets.items():
                    if not isinstance(rec, dict):
                        continue
                    if (
                        sel_low == str(alias).strip().lower()
                        or sel_low in str(alias).strip().lower()
                        or sel_low in str(rec.get("ssh_target") or "").strip().lower()
                    ):
                        merged = dict(rec)
                        merged.setdefault("name", alias)
                        merged.setdefault("id", alias)
                        return _normalize_node_record(merged)
        except Exception:
            pass

    return None


def _normalize_node_record(raw: Dict[str, Any]) -> Dict[str, Any]:
    ssh_target = str(raw.get("ssh_target") or "").strip()
    ssh_user = str(raw.get("ssh_user") or "").strip()
    if not ssh_user and "@" in ssh_target:
        ssh_user = ssh_target.split("@", 1)[0].strip()
    return {
        "id": str(raw.get("id") or "").strip(),
        "name": str(raw.get("name") or ssh_target or "remote").strip(),
        "platform": str(raw.get("platform") or "linux").strip().lower(),
        "ssh_target": ssh_target,
        "ssh_port": int(raw.get("ssh_port") or 22),
        "ssh_user": ssh_user,
        "ssh_cred_id": str(raw.get("ssh_cred_id") or raw.get("id") or "").strip(),
        "ssh_auth_mode": str(raw.get("ssh_auth_mode") or raw.get("auth_mode") or "auto").strip().lower(),
        "ssh_key_path": str(raw.get("ssh_key_path") or raw.get("key_path") or "").strip(),
        "harmony_serial": str(raw.get("harmony_serial") or "").strip(),
    }


# --------------------------------------------------------------------------- #
# 5. BYOM Text LLM Caller & Multi-Turn Remote SSH Agent
# --------------------------------------------------------------------------- #

def _extract_json_object(raw_text: str) -> Optional[Dict[str, Any]]:
    s = (raw_text or "").strip()
    if not s:
        return None
    if "```" in s:
        m_fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", s, re.IGNORECASE)
        if m_fence:
            s = m_fence.group(1).strip()
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    # Fallback: locate first balanced JSON object
    start = s.find("{")
    end = s.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(s[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


def _build_urllib_opener_for_url(url: str) -> urllib.request.OpenerDirector:
    host = (urlsplit(url).hostname or "").strip().lower()
    bypass = False
    try:
        from stream_copilot import _host_bypasses_proxy

        bypass = bool(_host_bypasses_proxy(host))
    except Exception:
        bypass = host in ("localhost", "127.0.0.1", "::1") or host.startswith(("192.168.", "10.", "172."))
    if bypass:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def _call_byom_text_llm(
    *,
    backend: str,
    endpoint: str,
    model: str,
    api_key_env: str,
    system_prompt: str,
    user_text: str,
    timeout_sec: float = 25.0,
) -> Tuple[str, str]:
    """Call configured BYOM LLM in pure text mode. Returns `(assistant_text, error_msg)`."""
    from stream_copilot import resolve_api_key_from_env_or_zshrc, resolve_default_api_key_env
    from vlm_adapters import (
        SUBSCRIPTION_CLI_BACKENDS,
        build_native_vlm_request,
        call_subscription_cli_planner,
        detect_vlm_protocol,
        extract_nonstream_text,
        normalize_provider_endpoint,
    )

    raw_ep = (endpoint or os.environ.get("OMNI_VLM_ENDPOINT", "")).strip()
    wire_proto = detect_vlm_protocol(raw_ep, backend=backend, model=model)
    if wire_proto in SUBSCRIPTION_CLI_BACKENDS:
        return call_subscription_cli_planner(
            wire_proto,
            system_prompt=system_prompt,
            user_text=user_text,
            model=model,
            timeout_sec=max(10.0, float(timeout_sec)),
        )
    if not raw_ep and wire_proto in ("anthropic", "openai_responses", "gemini_rest"):
        raw_ep = normalize_provider_endpoint("", wire_proto, model=model, stream=False)
    if not raw_ep:
        return "", "未配置模型 Endpoint（请在天枢设置中填写模型服务地址）"

    explicit_env = (api_key_env or "").strip()
    eff_env = resolve_default_api_key_env(wire_proto, explicit_env)
    # For native Anthropic/Responses/Gemini or custom key env names, honor env first.
    # For default `openai_compat` (including private BYOM gateways), prefer Tianshu's saved Keychain vault first!
    prefer_env = wire_proto in ("anthropic", "openai_responses", "gemini_rest") or (
        bool(explicit_env) and explicit_env != "OPENAI_API_KEY"
    )
    api_key = resolve_api_key_from_env_or_zshrc(eff_env, prefer_env=prefer_env)
    if not api_key and not prefer_env:
        api_key = resolve_api_key_from_env_or_zshrc("GEMINI_API_KEY")

    url, headers, body = build_native_vlm_request(
        protocol=wire_proto,
        endpoint=raw_ep,
        api_key=api_key,
        model=model or "deepseek-v4.1-flash",
        system_prompt=system_prompt,
        user_text=user_text,
        image_b64="",
        stream=False,
        max_tokens=512,
        temperature=0.05,
    )
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = _build_urllib_opener_for_url(url)
    try:
        with opener.open(req, timeout=max(3.0, float(timeout_sec))) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        obj = json.loads(raw)
        txt = extract_nonstream_text(wire_proto, obj)
        if not txt:
            return "", "模型返回内容为空"
        return txt, ""
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:180]
        except Exception:
            pass
        return "", f"HTTP {exc.code}: {detail or exc.reason}"
    except Exception as exc:
        return "", f"{type(exc).__name__}: {str(exc)[:180]}"


def _build_ssh_agent_system_prompt(host_label: str, os_pretty: str, desktop_state: str, permission_mode: str) -> str:
    mode_note = {
        "readonly": "当前为【仅可查看 readonly】模式：严格只能执行只读查询命令，禁止任何写入/修改/重启/删除。",
        "standard": "当前为【受控 standard】模式：优先使用只读查询命令；如需变更操作，命令会经过安全门禁复核。",
        "full": "当前为【完全权限 full】模式：可按需执行诊断与运维命令，但仍硬拦高危破坏与凭据读取。",
    }.get(permission_mode, "优先使用只读命令。")
    return (
        "你是天枢（TIANSHU）的远程 Linux SSH 运维智能体，正在通过无桌面 SSH 通道操作远程主机。\n"
        f"目标主机：{host_label}（系统：{os_pretty or 'Linux'}，桌面状态：{desktop_state or 'headless'}）\n"
        f"{mode_note}\n\n"
        "你必须严格只输出一个 JSON 对象（不要输出 JSON 以外的解释文字）：\n"
        '1) 需要执行命令时：{"thought": "简短中文思路", "command": "单条简洁 Linux shell 命令"}\n'
        '2) 已有足够证据回答用户或完成任务时：{"thought": "总结", "done": true, "answer": "给用户的清晰、准确、平实中文结论"}\n\n'
        "强制规则：\n"
        "- 尽量用 1~2 条高效只读命令拿到确切证据（如 ls -la、find -maxdepth、du -sh、df -h、ps -ef | grep、ss -lntp、tail -n 50、docker ps、systemctl status）。\n"
        "- 禁止编造任何未在 stdout/stderr 中亲眼看到的目录名、数量、进程或日志。\n"
        "- 禁止使用多行脚本、分号拼接或读取私密凭据文件；如需过滤优先用单管道（如 `du -sh /opt/* 2>/dev/null | sort -hr | head -n 5`）。\n"
        "- 结论中直接列出精确数量、名称或关键数值，不要说废话。"
    )


def run_remote_ssh_agent(
    *,
    drv: Any,
    goal: str,
    backend: str = "openai_compat",
    endpoint: str = "",
    model: str = "",
    api_key_env: str = "",
    permission_mode: str = "standard",
    max_rounds: int = 5,
    desktop_state: str = "headless",
    os_pretty: str = "Linux",
    hud_path: Optional[Path] = None,
    report_dir: Optional[Path] = None,
    scene_mode: str = "office",
    enable_jev: bool = True,
    llm_caller: Optional[Callable[..., Tuple[str, str]]] = None,
) -> Dict[str, Any]:
    """Execute a controlled multi-turn SSH command loop without touching any GUI/X11 layer."""
    t0 = time.perf_counter()
    ssh_target = str(getattr(drv, "ssh_target", "") or "remote-linux").strip()
    host_tag = ssh_target.split("@")[-1]
    eff_rounds = max(1, min(6, int(max_rounds or 5)))
    eff_perm = (permission_mode or "standard").strip().lower()
    if eff_perm not in ("readonly", "standard", "full"):
        eff_perm = "standard"

    def _hud(active: bool, thought: str, step_label: str, r_idx: int, status: str) -> None:
        if hud_path is None:
            return
        try:
            from stream_copilot import write_pilot_hud_status

            write_pilot_hud_status(
                hud_path,
                active=active,
                goal=goal,
                thought=thought[:140],
                step_label=step_label,
                mode=scene_mode,
                round_idx=r_idx,
                status=status,
            )
        except Exception:
            pass

    _hud(True, f"目标 [{host_tag}] 自动切入 SSH 无头通道，正在规划命令", "SSH 通道就绪", 0, "RUN")

    sys_prompt = _build_ssh_agent_system_prompt(host_tag, os_pretty, desktop_state, eff_perm)
    caller = llm_caller or _call_byom_text_llm

    observations: List[Dict[str, Any]] = []
    rounds_log: List[Dict[str, Any]] = []
    evidence: Dict[str, Any] = {}
    cb_events: List[str] = []
    seen_commands: set = set()
    llm_ms_acc = 0.0
    ssh_ms_acc = 0.0

    for r_idx in range(1, eff_rounds + 1):
        obs_lines = [f"用户目标：{goal}"]
        if observations:
            obs_lines.append("\n已执行命令与真实观测结果：")
            for ob in observations:
                obs_lines.append(
                    f"[第{ob['round']}轮] $ {ob['command']} (rc={ob['returncode']})\n"
                    f"stdout:\n{ob['stdout'] or '(空)'}"
                    + (f"\nstderr:\n{ob['stderr']}" if ob.get("stderr") else "")
                )
            obs_lines.append("\n请基于以上真实观测输出下一步 JSON（若已拿到答案请立刻输出 done=true）。")
        else:
            obs_lines.append("\n请输出第一步要执行的 JSON 命令。")
        user_msg = "\n".join(obs_lines)

        t_llm = time.perf_counter()
        raw_reply, llm_err = caller(
            backend=backend,
            endpoint=endpoint,
            model=model,
            api_key_env=api_key_env,
            system_prompt=sys_prompt,
            user_text=user_msg,
        )
        llm_ms_acc += (time.perf_counter() - t_llm) * 1000.0

        if llm_err:
            msg = f"SSH 智能体 [{host_tag}] 模型调用失败：{llm_err}"
            _hud(False, msg, "SSH 模型异常", r_idx, "ERROR")
            return {
                "ok": False,
                "warm_daemon": True,
                "platform": "linux",
                "status": "ERROR",
                "fast_path": "ssh_agent",
                "desktop_state": desktop_state,
                "verdict_reason": msg,
                "last_thought": msg,
                "rounds_executed": r_idx - 1,
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "six_clocks_ms": {"vlm_ms": round(llm_ms_acc, 2), "dispatch_ms": round(ssh_ms_acc, 2)},
                "evidence": evidence,
                "rounds": rounds_log,
                "circuit_breaker_events": cb_events,
            }

        parsed = _extract_json_object(raw_reply)
        if not parsed:
            # If LLM answered directly in plain text after at least one observation, accept as final summary!
            if observations and len(raw_reply.strip()) >= 4:
                ans = redact_ssh_secrets(raw_reply.strip())[:1600]
                _hud(False, ans[:120], "SSH 巡检完成", r_idx, "PASS")
                return {
                    "ok": True,
                    "warm_daemon": True,
                    "platform": "linux",
                    "status": "PASS",
                    "fast_path": "ssh_agent",
                    "desktop_state": desktop_state,
                    "verdict_reason": f"SSH 智能体 [{host_tag}] 已完成：\n{ans}",
                    "last_thought": ans[:200],
                    "rounds_executed": len(rounds_log),
                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "six_clocks_ms": {"vlm_ms": round(llm_ms_acc, 2), "dispatch_ms": round(ssh_ms_acc, 2)},
                    "evidence": evidence,
                    "rounds": rounds_log,
                    "circuit_breaker_events": cb_events,
                }
            cb_events.append("SSH_AGENT_BAD_JSON")
            rounds_log.append({"round": r_idx, "thought": "模型未返回有效 JSON", "command": "", "ok": False})
            continue

        thought = str(parsed.get("thought") or "").strip()
        if bool(parsed.get("done")):
            ans = redact_ssh_secrets(str(parsed.get("answer") or thought or "已完成远程 SSH 检查").strip())
            if not observations:
                # Never allow zero-evidence fabrication when user asked to inspect a remote host!
                observations.append({
                    "round": r_idx,
                    "command": "(未执行命令)",
                    "returncode": -1,
                    "stdout": "",
                    "stderr": "系统提示：尚未执行任何远程 SSH 命令，禁止猜测答案，请先执行只读命令取证。",
                })
                cb_events.append("ZERO_EVIDENCE_GUARD")
                continue
            final_reason = f"SSH 智能体 [{host_tag}]（{len(rounds_log)} 步命令）:\n{ans}"
            _hud(False, ans[:120], "SSH 任务完成", len(rounds_log), "PASS")
            return {
                "ok": True,
                "warm_daemon": True,
                "platform": "linux",
                "status": "PASS",
                "fast_path": "ssh_agent",
                "desktop_state": desktop_state,
                "verdict_reason": final_reason,
                "last_thought": ans[:220],
                "rounds_executed": len(rounds_log),
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "six_clocks_ms": {"vlm_ms": round(llm_ms_acc, 2), "dispatch_ms": round(ssh_ms_acc, 2)},
                "evidence": evidence,
                "rounds": rounds_log,
                "circuit_breaker_events": cb_events,
            }

        cmd = str(parsed.get("command") or "").strip()
        if not cmd:
            cb_events.append("SSH_AGENT_EMPTY_CMD")
            continue
        if cmd in seen_commands:
            observations.append({
                "round": r_idx,
                "command": cmd,
                "returncode": 0,
                "stdout": "(该命令已执行过，请直接基于前序输出给出 done=true 最终结论，或换一条新命令)",
                "stderr": "",
            })
            cb_events.append("SSH_AGENT_DUP_CMD")
            continue
        seen_commands.add(cmd)

        # Safety Gate check BEFORE sending command over SSH!
        gate = classify_remote_shell_command(
            cmd,
            permission_mode=eff_perm,
            host_label=host_tag,
            enable_jev=enable_jev,
        )
        if not gate.allowed:
            cb_tag = f"SAFETY_BLOCKED:{gate.tier}"
            cb_events.append(cb_tag)
            rounds_log.append({
                "round": r_idx,
                "thought": thought,
                "command": cmd,
                "blocked": True,
                "safety_tier": gate.tier,
                "reason": gate.reason,
                "cb": [cb_tag],
            })
            blk_msg = f"SSH 安全门禁拦截 [{host_tag}] `{cmd}`：{gate.reason}"
            _hud(False, blk_msg, "安全门禁拦截", r_idx, "REVIEW")
            return {
                "ok": False,
                "warm_daemon": True,
                "platform": "linux",
                "status": "REVIEW",
                "fast_path": "ssh_agent",
                "desktop_state": desktop_state,
                "verdict_reason": blk_msg,
                "last_thought": blk_msg,
                "rounds_executed": len(rounds_log),
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "six_clocks_ms": {"vlm_ms": round(llm_ms_acc, 2), "dispatch_ms": round(ssh_ms_acc, 2)},
                "evidence": evidence,
                "rounds": rounds_log,
                "circuit_breaker_events": cb_events,
            }

        _hud(True, f"执行：{cmd[:72]}", f"SSH 第 {r_idx} 步", r_idx, "RUN")
        t_ssh = time.perf_counter()
        if hasattr(drv, "exec_remote_shell"):
            cp = drv.exec_remote_shell(cmd, timeout=15.0)
        else:
            cp = drv._exec(["/bin/sh", "-lc", cmd], timeout=15.0)
        step_ssh_ms = round((time.perf_counter() - t_ssh) * 1000.0, 2)
        ssh_ms_acc += step_ssh_ms

        raw_out = (cp.stdout or b"").decode("utf-8", errors="replace") if isinstance(cp.stdout, (bytes, bytearray)) else str(cp.stdout or "")
        raw_err = (cp.stderr or b"").decode("utf-8", errors="replace") if isinstance(cp.stderr, (bytes, bytearray)) else str(cp.stderr or "")
        if cp.returncode == 255:
            err_preview = redact_ssh_secrets(raw_err or raw_out).strip()[:240]
            conn_msg = f"SSH 智能体 [{host_tag}] 连接中断 (rc=255)：{err_preview or 'SSH transport error'}"
            _hud(False, conn_msg, "SSH 连接异常", r_idx, "ERROR")
            return {
                "ok": False,
                "warm_daemon": True,
                "platform": "linux",
                "status": "ERROR",
                "fast_path": "ssh_agent",
                "desktop_state": desktop_state,
                "verdict_reason": conn_msg,
                "last_thought": conn_msg,
                "rounds_executed": len(rounds_log),
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "six_clocks_ms": {"vlm_ms": round(llm_ms_acc, 2), "dispatch_ms": round(ssh_ms_acc, 2)},
                "evidence": evidence,
                "rounds": rounds_log,
                "circuit_breaker_events": cb_events,
            }

        out_preview, out_uri = _apply_headroom(raw_out, report_dir=report_dir, tag=f"ssh_agent_r{r_idx}")
        err_preview = redact_ssh_secrets(raw_err).strip()[:600]
        if out_uri:
            evidence[f"ssh_round_{r_idx}_output"] = out_uri

        observations.append({
            "round": r_idx,
            "command": cmd,
            "returncode": int(cp.returncode),
            "stdout": out_preview,
            "stderr": err_preview,
        })
        rounds_log.append({
            "round": r_idx,
            "thought": thought,
            "command": cmd,
            "returncode": int(cp.returncode),
            "readonly": gate.is_readonly,
            "safety_tier": gate.tier,
            "duration_ms": step_ssh_ms,
            "output_preview": out_preview[:400],
            "output_file": out_uri,
            "cb": [],
        })

    # Reached max rounds — summarize latest real observation honestly
    if observations:
        last_ob = observations[-1]
        fallback_ans = (
            f"已执行 {len(rounds_log)} 条 SSH 命令，达到单次上限（{eff_rounds} 步）。最近一条结果：\n"
            f"$ {last_ob['command']} (rc={last_ob['returncode']})\n{last_ob['stdout'] or last_ob['stderr'] or '(空)'}"
        )
    else:
        fallback_ans = f"SSH 智能体 [{host_tag}] 未能在 {eff_rounds} 轮内完成任务"
    _hud(False, fallback_ans[:120], "SSH 达到步数上限", len(rounds_log), "REVIEW")
    return {
        "ok": False,
        "warm_daemon": True,
        "platform": "linux",
        "status": "REVIEW",
        "fast_path": "ssh_agent",
        "desktop_state": desktop_state,
        "verdict_reason": fallback_ans,
        "last_thought": fallback_ans[:220],
        "rounds_executed": len(rounds_log),
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "six_clocks_ms": {"vlm_ms": round(llm_ms_acc, 2), "dispatch_ms": round(ssh_ms_acc, 2)},
        "evidence": evidence,
        "rounds": rounds_log,
        "circuit_breaker_events": cb_events + ["MAX_SSH_ROUNDS_REACHED"],
    }
