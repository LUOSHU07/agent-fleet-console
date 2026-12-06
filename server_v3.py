# -*- coding: utf-8 -*-
"""本地 Agent 舰队实时监管服务（只读快照，零第三方依赖）.

用法:
  python D:\\hermeswork\\agent-fleet\\server.py
  然后打开 http://127.0.0.1:8787
"""
from __future__ import annotations

import faulthandler
import json
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

try:
    from adapters import describe_discovery, run_adapters
except ImportError:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from adapters import describe_discovery, run_adapters

ROOT = Path(__file__).resolve().parent
STATIC_HTML = ROOT / "index.html"
ASSETS_DIR = ROOT / "assets"

# 默认只绑回环，避免把进程/路径信息暴露到局域网。
# Windows 上 localhost 常优先 IPv6(::1)，因此额外起一个 ::1 监听。
HOST = os.environ.get("AGENT_FLEET_HOST", "127.0.0.1")
HOST_V6 = os.environ.get("AGENT_FLEET_HOST_V6", "::1")
PORT = int(os.environ.get("AGENT_FLEET_PORT", "8787"))

SQLITE_CANDIDATES = [
    r"D:\Agent\miniconda3\Library\bin\sqlite3.exe",
    r"D:\Agent\sqlite3.exe",
    "sqlite3",
]


def _load_fleet_config() -> dict:
    try:
        p = ROOT / "config.json"
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception:
        pass
    return {}


_FLEET_CFG = _load_fleet_config()
_paths = _FLEET_CFG.get("paths") or {}


def _discover_paths() -> dict:
    """自动发现常见 Agent 数据源路径（config 优先，其次 env，再次探测）。"""
    home = Path.home()
    user = os.environ.get("USERNAME") or home.name
    found: dict[str, str] = {}

    def pick(cands, key):
        for c in cands:
            if not c:
                continue
            p = Path(c)
            if p.exists():
                found[key] = str(p)
                return
        # 保留第一个非空候选作为默认（即使不存在，扫描时会降级）
        valid = [c for c in cands if c]
        if valid:
            found[key] = str(Path(valid[0]))

    pick(
        [
            _paths.get("mimo_db"),
            os.environ.get("MIMO_DB"),
            home / ".local/share/mimocode/mimocode.db",
            home / ".local/share/mimocode/mimo.db",
            Path(f"C:/Users/{user}/.local/share/mimocode/mimocode.db"),
        ],
        "mimo_db",
    )
    pick(
        [
            _paths.get("hermes_db"),
            os.environ.get("HERMES_DB"),
            Path("D:/Agent/state.db"),
            Path("D:/hermes-agent/state.db"),
            home / ".hermes/state.db",
        ],
        "hermes_db",
    )
    codex_home = os.environ.get("CODEX_HOME") or str(home)
    pick(
        [
            _paths.get("codex_sessions"),
            Path(codex_home) / ".codex/sessions",
            Path("D:/Agent/.codex/sessions"),
        ],
        "codex_sessions",
    )
    pick(
        [
            _paths.get("gateway_state"),
            Path("D:/Agent/gateway_state.json"),
            home / ".hermes/gateway_state.json",
        ],
        "gateway_state",
    )
    pick(
        [
            _paths.get("cron_jobs"),
            Path("D:/Agent/cron/jobs.json"),
            home / ".hermes/cron/jobs.json",
        ],
        "cron_jobs",
    )
    pick(
        [
            _paths.get("hermes_config"),
            Path("D:/Agent/config.yaml"),
            home / ".hermes/config.yaml",
        ],
        "hermes_config",
    )
    pick(
        [
            _paths.get("codex_proc"),
            Path("D:/Agent/processes.json"),
        ],
        "codex_proc",
    )
    pick(
        [
            _paths.get("llama_runtime"),
            Path("D:/TemporaryAPP/hermes/runtimes/llamacpp"),
            home / ".hermes/runtimes/llamacpp",
        ],
        "llama_runtime",
    )
    return found


_DISCOVERED = _discover_paths()
HERMES_DB = Path(_DISCOVERED["hermes_db"])
MIMO_DB = Path(_DISCOVERED["mimo_db"])
CODEX_DIR = Path(_DISCOVERED["codex_sessions"])
CODEX_PROC = Path(_DISCOVERED["codex_proc"])
CRON_JOBS = Path(_DISCOVERED["cron_jobs"])
GATEWAY = Path(_DISCOVERED["gateway_state"])
HERMES_CONFIG = Path(_DISCOVERED["hermes_config"])
LLAMA_RUNTIME_ROOT = Path(_DISCOVERED["llama_runtime"])
if _FLEET_CFG.get("port") and not os.environ.get("AGENT_FLEET_PORT"):
    PORT = int(_FLEET_CFG["port"])
if _FLEET_CFG.get("host") and not os.environ.get("AGENT_FLEET_HOST"):
    HOST = _FLEET_CFG["host"]
TOKEN_THRESHOLD_DAILY = int(_FLEET_CFG.get("token_threshold_daily") or 2_000_000)

OLLAMA_TAGS = "http://127.0.0.1:11434/api/tags"
OLLAMA_PS = "http://127.0.0.1:11434/api/ps"
LLAMA_SERVER_PORTS = (8080, 8081, 8000, 1234, 18080, 11434)

# Hermes 网关 REST API（只读探测）+ 审批写路径（控制管道 + WebSocket RPC，见 hermes_control.py）。
HERMES_API_PORT = 9120
HERMES_API_BASE = f"http://127.0.0.1:{HERMES_API_PORT}"
HERMES_ENV = Path("D:/Agent/.env")

# 审批写路径本地令牌：跨重启稳定（持久化到 0600 文件），经 HttpOnly+SameSite=Strict Cookie 下发。
# 写端点 POST /api/approve 校验令牌（Cookie 优先，头部/body 兼容）+ 回环 Origin + 危险方向二次确认。
CONTROL_TOKEN_FILE = ROOT / "control-token"


def _load_or_create_control_token() -> str:
    """加载或生成本地审批令牌。持久化让 Cookie 在服务重启后仍有效；文件不可写则退回内存令牌。"""
    try:
        if CONTROL_TOKEN_FILE.exists():
            raw = CONTROL_TOKEN_FILE.read_text(encoding="utf-8").strip()
            if raw and len(raw) >= 32:
                return raw
        token = secrets.token_urlsafe(32)
        CONTROL_TOKEN_FILE.write_text(token, encoding="utf-8")
        try:
            os.chmod(CONTROL_TOKEN_FILE, 0o600)
        except OSError:
            pass
        return token
    except OSError:
        return secrets.token_urlsafe(32)


CONTROL_TOKEN = _load_or_create_control_token()
# Hermes 网关实时待审批队列缓存（approval.pending 走 WebSocket，成本高于 REST，节流 30s）。
# 写端点（POST /api/approve）成功后会失效该缓存，跨线程读写需用锁避免「失效被并发扫描覆盖」。
_approvals_control_cache: dict[str, Any] = {"ts": 0.0, "data": None}
_approvals_control_lock = threading.Lock()
_APPROVALS_CONTROL_TTL = 30.0

_lock = threading.RLock()
_cache: dict[str, Any] = {
    "snapshot": None,
    "ts": 0.0,
    "error": None,
    "refreshing": False,
    "refresh_started": 0.0,
    "generation": 0,
    "last_success_at": None,
}
_SERVER_STARTED = time.time()
_procs_cache: dict[str, Any] = {"data": [], "ts": 0.0, "history": []}
_refresh_lock = threading.Lock()
_codex_cache: dict[str, Any] = {"files": [], "ts": 0.0}
# 通用 Agent 注册表：agents.json 为可发现 Agent 目录，agent-registry.json 持久化安装/卸载历史。
AGENTS_CATALOG_FILE = ROOT / "agents.json"
AGENT_STATE_FILE = ROOT / "agent-registry.json"
AGENT_UNINSTALL_THRESHOLD = 3  # 连续 N 次快照无证据才判已卸载（≈90s 宽限，避免抖动）
_agent_registry_lock = threading.Lock()
_agent_registry_state: dict[str, Any] = {}
_agent_registry_loaded = False
PROC_TTL = 12.0
CODEX_TTL = 15.0
SNAP_TTL = 2.0
# 刷新卡死自愈阈值： refreshing 超过该秒数即视为卡死，允许重新发起刷新
STALE_REFRESH_LIMIT = 60.0
# 快照绝对新鲜度上限（秒）：/api/ready 据此判定 stale，独立于自适应告警阈值
HARD_STALE_AFTER = 180.0
# 后台静默刷新最小间隔：快照过期时立即返回旧值并后台刷新，两次实际扫描至少间隔该秒数，
# 避免高频轮询（SSE 每 tick）引发连续 60s 级全量扫描占满线程池
SNAP_BG_MIN = 30.0

_db_conn: dict[str, sqlite3.Connection] = {}
_db_lock = threading.RLock()


def _conn(db: Path) -> sqlite3.Connection | None:
    if not db.exists():
        return None
    key = str(db)
    with _db_lock:
        c = _db_conn.get(key)
        if c is not None:
            return c
        try:
            uri = f"file:{db.as_posix()}?mode=ro"
            c = sqlite3.connect(uri, uri=True, timeout=8, check_same_thread=False)
            c.row_factory = sqlite3.Row
            _db_conn[key] = c
            return c
        except Exception:
            return None


def run_sql(db: Path, sql: str, timeout: float = 8.0) -> list[dict]:
    """优先用 Python sqlite3 只读连接，避免每次 spawn 子进程。"""
    c = _conn(db)
    if c is not None:
        try:
            # 共享连接必须串行 execute，避免 ThreadPool 并发踩踏
            with _db_lock:
                cur = c.execute(sql)
                rows = [dict(r) for r in cur.fetchall()]
            return rows
        except Exception:
            # 崩溃根因：close 曾在锁外与并发 execute 踩踏（0xC0000005），
            # 连接的替换与关闭必须与 execute 同锁串行。
            with _db_lock:
                if _db_conn.get(str(db)) is c:
                    _db_conn.pop(str(db), None)
                    try:
                        c.close()
                    except Exception:
                        pass
            # fall through to CLI
    if not db.exists():
        return []
    exe = "sqlite3"
    for p in SQLITE_CANDIDATES:
        if Path(p).exists():
            exe = p
            break
    try:
        r = subprocess.run(
            [exe, "-readonly", "-json", str(db)],
            input=sql,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        out = (r.stdout or "").strip()
        if not out:
            return []
        return json.loads(out)
    except Exception as e:
        return [{"_error": str(e)}]


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return default if default is not None else {}


def http_json(url: str, timeout: float = 2.0) -> tuple[bool, Any]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return True, json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        return False, str(e)


def file_freshness(p: Path) -> dict:
    if not p.exists():
        return {"exists": False}
    st = p.stat()
    age = time.time() - st.st_mtime
    return {
        "exists": True,
        "size": st.st_size,
        "mtime": st.st_mtime,
        "age_sec": round(age, 1),
    }


def list_processes(force: bool = False) -> list[dict]:
    """扫描本机 agent 相关进程。优先 CIM（比 Get-Process JSON 快）。"""
    now = time.time()
    with _lock:
        if not force and _procs_cache["data"] and now - _procs_cache["ts"] < PROC_TTL:
            return _procs_cache["data"]
    rows: list[dict] = []
    ps = (
        "$ErrorActionPreference='SilentlyContinue';"
        "Get-CimInstance Win32_Process | Where-Object { "
        "$_.Name -match 'node|python|ollama|Xiaomi MiMo|Codex|ChatGPT|WorkBuddy|Trae|TRAE|llama|claude|gemini|cursor|aider|opencode|windsurf|cline|goose|copilot|devin|crush|scix|folia' "
        "} | ForEach-Object {"
        "  [pscustomobject]@{"
        "    Id=$_.ProcessId; ProcessName=$_.Name; MainWindowTitle='';"
        "    CPU=[math]::Round((($_.UserModeTime+$_.KernelModeTime)/1e7),2);"
        "    WorkingSet64=$_.WorkingSetSize; StartTime=$_.CreationDate;"
        "    CommandLine=$_.CommandLine"
        "  }"
        "} | ConvertTo-Json -Depth 3 -Compress"
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
        )
        raw = (r.stdout or "").strip()
        if raw:
            data = json.loads(raw)
            if isinstance(data, dict):
                data = [data]
            for p in data:
                name = (p.get("ProcessName") or "").lower()
                cmd = (p.get("CommandLine") or "").lower()
                cpu = p.get("CPU")
                mem = p.get("WorkingSet64")
                st = p.get("StartTime")
                system = "other"
                # 先看进程名，再看命令行（node/python 托管的 CLI agent 进程名是 node.exe/python.exe，
                # 真正的身份在命令行里）
                blob = f"{name} {cmd}"
                if "hermes" in blob:
                    system = "Hermes"
                elif "xiaomi" in name or "mimo" in name or "mimocode" in cmd:
                    system = "MiMo"
                elif "ollama" in name:
                    system = "Ollama"
                elif "llama" in name:
                    system = "Llama"
                elif "codex" in blob or "chatgpt" in name:
                    system = "Codex"
                elif "workbuddy" in name:
                    system = "WorkBuddy"
                elif "trae" in name:
                    system = "Trae"
                elif "claude" in blob:
                    system = "Claude Code"
                elif "gemini" in blob:
                    system = "Gemini CLI"
                elif "cursor" in blob:
                    system = "Cursor"
                elif "aider" in blob:
                    system = "Aider"
                elif "opencode" in blob:
                    system = "OpenCode"
                elif "windsurf" in blob:
                    system = "Windsurf"
                elif "cline" in blob:
                    system = "Cline"
                elif "goose" in blob:
                    system = "Goose"
                elif "copilot" in blob:
                    system = "Copilot CLI"
                elif "devin" in blob:
                    system = "Devin"
                elif "crush" in blob:
                    system = "Crush"
                elif "scix" in name or "brain-node" in name:
                    system = "玻尔"
                elif "folia" in name:
                    system = "Folia"
                elif name.startswith("python"):
                    system = "Python/Hermes?"
                elif name.startswith("node"):
                    system = "Node"
                rows.append({
                    "pid": p.get("Id"),
                    "name": p.get("ProcessName"),
                    "title": p.get("MainWindowTitle") or "",
                    "cmdline": (p.get("CommandLine") or "")[:300],
                    "cpu": round(cpu, 2) if isinstance(cpu, (int, float)) else cpu,
                    "mem_mb": round(mem / 1024 / 1024, 1) if isinstance(mem, (int, float)) else None,
                    "started": str(st) if st is not None else None,
                    "system": system,
                })
    except Exception as e:
        rows = [{"_error": str(e)}]
    if rows and "_error" not in rows[0]:
        with _lock:
            _procs_cache["data"] = rows
            _procs_cache["ts"] = now
        # 滚动历史：按 system 汇总 CPU/MEM，供 sparkline
        hist: dict[str, dict] = {}
        for p in rows:
            sysname = p.get("system") or "other"
            h = hist.setdefault(sysname, {"cpu": 0.0, "mem_mb": 0.0, "n": 0})
            if isinstance(p.get("cpu"), (int, float)):
                h["cpu"] += float(p["cpu"])
            if isinstance(p.get("mem_mb"), (int, float)):
                h["mem_mb"] += float(p["mem_mb"])
            h["n"] += 1
        point = {
            "ts": now,
            "systems": {
                k: {
                    "cpu": round(v["cpu"], 2),
                    "mem_mb": round(v["mem_mb"], 1),
                    "n": v["n"],
                }
                for k, v in hist.items()
            },
        }
        with _lock:
            ph = _procs_cache.setdefault("history", [])
            ph.append(point)
            if len(ph) > 60:
                del ph[:-60]
    return rows


def _load_agent_catalog() -> list[dict]:
    """读取 agents.json 可发现 Agent 目录（核心 6 个不在其中，由 _core_agent_defs 提供）。"""
    try:
        if AGENTS_CATALOG_FILE.exists():
            data = json.loads(AGENTS_CATALOG_FILE.read_text(encoding="utf-8-sig"))
            return data.get("agents") or []
    except Exception:
        pass
    return []


def _expand_agent_path(tmpl: str) -> str:
    """展开 agents.json 的路径模板：~/ {appdata} {localappdata} {user}。"""
    home = str(Path.home())
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    localappdata = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    s = tmpl
    if s == "~":
        s = home
    elif s.startswith("~/"):
        s = home + s[1:]
    s = s.replace("{appdata}", appdata).replace("{localappdata}", localappdata)
    s = s.replace("{user}", os.environ.get("USERNAME") or "")
    return s


def _load_agent_state() -> dict:
    global _agent_registry_loaded, _agent_registry_state
    with _agent_registry_lock:
        if _agent_registry_loaded:
            return _agent_registry_state
        try:
            if AGENT_STATE_FILE.exists():
                raw = json.loads(AGENT_STATE_FILE.read_text(encoding="utf-8"))
                _agent_registry_state = raw.get("agents") or {}
        except Exception:
            _agent_registry_state = {}
        _agent_registry_loaded = True
        return _agent_registry_state


def _save_agent_state() -> None:
    with _agent_registry_lock:
        try:
            tmp = AGENT_STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"agents": _agent_registry_state}, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, AGENT_STATE_FILE)
        except OSError:
            pass


def _probe_api(url: str, timeout: float = 1.5) -> bool:
    """探测本地 HTTP 端点可达性（可选目录项，用于没有持久配置目录的服务型 agent）。"""
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return 200 <= r.status < 500
    except Exception:
        return False


_API_PROVIDER_HINTS: tuple[tuple[str, str], ...] = (
    ("token-plan", "MiMo"),
    ("mimo", "MiMo"),
    ("openai", "OpenAI"),
    ("anthropic", "Anthropic"),
    ("generativelanguage", "Gemini"),
    ("gemini", "Gemini"),
    ("deepseek", "DeepSeek"),
    ("dashscope", "DashScope"),
    ("integrate.api.nvidia", "NVIDIA"),
    ("groq", "Groq"),
    ("together", "Together"),
    ("openrouter", "OpenRouter"),
    ("moonshot", "Moonshot"),
    ("siliconflow", "SiliconFlow"),
    ("zhipu", "Zhipu"),
    ("ollama", "Ollama"),
    ("11434", "本地模型"),
)
_API_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+")


def _extract_api_endpoints(text: str) -> list[dict]:
    """从配置文件文本里抽取 AI API 端点并按域名归类提供商。

    只保留能归到已知 AI 提供商的 URL，忽略更新检查/文档链接等噪音；不含密钥值。
    """
    out: list[dict] = []
    seen: set[str] = set()
    for m in _API_URL_RE.finditer(text or ""):
        url = m.group(0).rstrip(".,;")
        if len(url) > 200:
            continue
        host = url.split("://", 1)[1].split("/", 1)[0].lower()
        provider = None
        for hint, name in _API_PROVIDER_HINTS:
            if hint in host:
                provider = name
                break
        if provider is None or provider in seen:
            continue
        seen.add(provider)
        out.append({"provider": provider, "url": url})
    return out[:4]


def _core_agent_defs() -> list[dict]:
    """六个核心 agent：安装证据=已知数据源路径存在，运行证据=进程名/命令行匹配。"""
    wb_paths = _FLEET_CFG.get("workbuddy_paths") or []
    tr_paths = _FLEET_CFG.get("trae_paths") or []
    codex_root = CODEX_DIR.parent  # .codex 根目录
    return [
        {"id": "hermes", "name": "Hermes", "logo": "HE", "sub": "Gateway · Agent",
         "paths": [HERMES_DB, HERMES_CONFIG, GATEWAY], "processes": ["hermes"],
         "api_configs": ["D:/Agent/config.yaml", "D:/Agent/.env"], "core": True},
        {"id": "mimo", "name": "MiMo", "logo": "MI", "sub": "SQLite 数据源",
         "paths": [MIMO_DB], "processes": ["mimo", "mimocode"],
         "api_configs": ["~/.config/mimocode/mimocode.jsonc"], "core": True},
        {"id": "codex", "name": "Codex", "logo": "CO", "sub": "CLI",
         "paths": [CODEX_DIR, codex_root], "processes": ["codex", "chatgpt"],
         "api_configs": ["~/.codex/config.toml", "D:/Agent/.codex/config.toml"], "core": True},
        {"id": "llama", "name": "Llama", "logo": "LL", "sub": "llama.cpp",
         "paths": [LLAMA_RUNTIME_ROOT], "processes": ["llama", "ollama"], "core": True},
        {"id": "workbuddy", "name": "WorkBuddy", "logo": "WB", "sub": "Desktop",
         "paths": wb_paths, "processes": ["workbuddy"], "core": True},
        {"id": "trae", "name": "Trae", "logo": "TR", "sub": "Desktop",
         "paths": tr_paths, "processes": ["trae"], "core": True},
    ]


def scan_agent_registry(procs: list[dict]) -> dict:
    """通用 Agent 注册表：安装即自动发现并展示，卸载后连续无证据即标记已卸载。

    安装判定以「路径存在」为准（稳定信号），运行判定以「进程/API」为准（瞬时信号）。
    任一无证据缺失在 AGENT_UNINSTALL_THRESHOLD 次内不判卸载，避免进程短暂退出造成抖动。
    """
    catalog = _core_agent_defs() + _load_agent_catalog()
    state = _load_agent_state()
    now = time.time()
    proc_blobs = [
        f"{(p.get('name') or '').lower()} {(p.get('cmdline') or '').lower()}"
        for p in procs if isinstance(p, dict) and p.get("name")
    ]
    out: list[dict] = []
    for entry in catalog:
        eid = entry.get("id") or entry.get("name") or "agent"
        path_hits: list[str] = []
        for tmpl in entry.get("paths") or []:
            s = str(tmpl)
            try:
                s = _expand_agent_path(s)
            except Exception:
                pass
            if s and Path(s).exists():
                path_hits.append(s)
        proc_hits: list[str] = []
        for pat in entry.get("processes") or []:
            try:
                rx = re.compile(pat, re.IGNORECASE)
            except re.error:
                rx = re.compile(re.escape(pat), re.IGNORECASE)
            if any(rx.search(b) for b in proc_blobs):
                proc_hits.append(pat)
        api_hits: list[str] = []
        for url in entry.get("apis") or []:
            if _probe_api(url):
                api_hits.append(url)
        # API 配置文件：文件存在=接入证据；顺带解析出接入的 AI 端点
        # 跨所有配置文件按提供商去重，并全局封顶 4 个，避免网关类配置过度罗列
        api_cfg_hits: list[str] = []
        api_endpoints: list[dict] = []
        seen_providers: set[str] = set()
        for tmpl in entry.get("api_configs") or []:
            s = str(tmpl)
            try:
                s = _expand_agent_path(s)
            except Exception:
                continue
            if not s or not Path(s).exists():
                continue
            api_cfg_hits.append(s)
            try:
                text = Path(s).read_text(encoding="utf-8", errors="replace")[:200_000]
                for ep in _extract_api_endpoints(text):
                    if ep["provider"] in seen_providers or len(api_endpoints) >= 4:
                        continue
                    seen_providers.add(ep["provider"])
                    api_endpoints.append(ep)
            except Exception:
                pass
        installed = bool(path_hits) or bool(api_cfg_hits)
        running = bool(proc_hits) or bool(api_hits)
        st = state.setdefault(eid, {})
        first_seen = st.get("first_seen")
        if installed or running:
            if first_seen is None:
                first_seen = now
            st["first_seen"] = first_seen
            st["last_seen"] = now
            st["missing_count"] = 0
        elif first_seen is not None:
            st["missing_count"] = int(st.get("missing_count", 0)) + 1
        missing = int(st.get("missing_count", 0))
        if installed or running:
            status = "installed"
        elif first_seen is not None and missing >= AGENT_UNINSTALL_THRESHOLD:
            status = "removed"
        elif first_seen is not None:
            status = "installed"  # 宽限期内仍按已安装展示，避免抖动
        else:
            status = "never"
        out.append({
            "id": eid, "name": entry.get("name", eid), "logo": entry.get("logo", ""),
            "sub": entry.get("sub", ""), "core": bool(entry.get("core")),
            "installed": installed, "running": running, "status": status,
            "evidence": {"paths": path_hits[:5], "processes": proc_hits[:5],
                         "apis": api_hits, "api_configs": api_cfg_hits[:5]},
            "api_endpoints": api_endpoints,
            "proc_count": len(proc_hits),
            "first_seen": first_seen, "last_seen": st.get("last_seen"),
            "missing_count": missing,
        })
    _save_agent_state()
    return {
        "agents": out,
        "installed": sum(1 for a in out if a["status"] == "installed"),
        "removed": sum(1 for a in out if a["status"] == "removed"),
        "checked_at": datetime.now().isoformat(timespec="seconds"),
    }


def list_codex_rollouts(force: bool = False) -> list[Path]:
    now = time.time()
    with _lock:
        if not force and _codex_cache["files"] and now - _codex_cache["ts"] < CODEX_TTL:
            return _codex_cache["files"]
    files: list[Path] = []
    if CODEX_DIR.exists():
        try:
            files = list(CODEX_DIR.rglob("rollout-*.jsonl"))
            files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        except Exception:
            files = []
    with _lock:
        _codex_cache["files"] = files
        _codex_cache["ts"] = now
    return files


def scan_mimo(now_ms: int) -> dict:
    sessions = run_sql(
        MIMO_DB,
        """
        SELECT id, title, time_created,
               (SELECT COUNT(*) FROM message m WHERE m.session_id=s.id) AS msgs,
               (SELECT COUNT(DISTINCT agent_id) FROM message m WHERE m.session_id=s.id) AS agents
        FROM session s WHERE parent_id IS NULL
        ORDER BY time_created DESC LIMIT 12
        """,
    )
    tools = run_sql(
        MIMO_DB,
        """
        SELECT json_extract(p.data,'$.tool') AS tool,
               json_extract(p.data,'$.state.status') AS status,
               COUNT(*) AS cnt
        FROM part p
        WHERE json_extract(p.data,'$.type')='tool'
        GROUP BY 1,2
        """,
    )
    actors = run_sql(
        MIMO_DB,
        """
        SELECT actor_id, agent, status, description, turn_count, last_outcome,
               time_created, time_completed
        FROM actor_registry
        WHERE actor_id != 'main'
        ORDER BY time_created DESC LIMIT 20
        """,
    )
    recent_tools = run_sql(
        MIMO_DB,
        """
        SELECT m.agent_id, json_extract(p.data,'$.tool') AS tool,
               json_extract(p.data,'$.state.status') AS status,
               p.time_created AS ts,
               substr(COALESCE(
                 json_extract(json_extract(p.data,'$.state.input'),'$.description'),
                 json_extract(json_extract(p.data,'$.state.input'),'$.query'),
                 json_extract(json_extract(p.data,'$.state.input'),'$.url'),
                 json_extract(json_extract(p.data,'$.state.input'),'$.file_path'),
                 json_extract(p.data,'$.tool')
               ),1,120) AS label
        FROM part p
        JOIN message m ON m.id = p.message_id
        WHERE json_extract(p.data,'$.type')='tool'
          AND p.time_created > ?
        ORDER BY p.time_created DESC
        LIMIT 80
        """,
        # note: run_sql doesn't bind params — use inline timestamp
    )
    # re-run recent with inlined ts
    cutoff = now_ms - 15 * 60 * 1000
    recent_tools = run_sql(
        MIMO_DB,
        f"""
        SELECT m.agent_id, json_extract(p.data,'$.tool') AS tool,
               json_extract(p.data,'$.state.status') AS status,
               p.time_created AS ts,
               substr(COALESCE(
                 json_extract(json_extract(p.data,'$.state.input'),'$.description'),
                 json_extract(json_extract(p.data,'$.state.input'),'$.query'),
                 json_extract(json_extract(p.data,'$.state.input'),'$.url'),
                 json_extract(json_extract(p.data,'$.state.input'),'$.file_path'),
                 json_extract(p.data,'$.tool')
               ),1,140) AS label
        FROM part p
        JOIN message m ON m.id = p.message_id
        WHERE json_extract(p.data,'$.type')='tool'
          AND p.time_created > {cutoff}
        ORDER BY p.time_created DESC
        LIMIT 80
        """,
    )

    agg: dict[str, dict] = {}
    for r in tools:
        if "_error" in r:
            continue
        t = r.get("tool") or "?"
        d = agg.setdefault(t, {"ok": 0, "err": 0, "run": 0})
        n = int(r.get("cnt") or 0)
        st = r.get("status")
        if st == "completed":
            d["ok"] += n
        elif st == "error":
            d["err"] += n
        else:
            d["run"] += n
    total = sum(v["ok"] + v["err"] + v["run"] for v in agg.values())
    err = sum(v["err"] for v in agg.values())
    ok = sum(v["ok"] for v in agg.values())
    return {
        "db": file_freshness(MIMO_DB),
        "sessions": sessions,
        "tools": agg,
        "actors": actors,
        "recent_tools": [r for r in recent_tools if "_error" not in r],
        # 流程图专用：60 分钟工具 + 活跃 agent（实时性）
        "flow_tools": [
            r
            for r in run_sql(
                MIMO_DB,
                f"""
                SELECT m.agent_id, json_extract(p.data,'$.tool') AS tool,
                       json_extract(p.data,'$.state.status') AS status,
                       p.time_created AS ts,
                       substr(COALESCE(
                         json_extract(json_extract(p.data,'$.state.input'),'$.description'),
                         json_extract(json_extract(p.data,'$.state.input'),'$.query'),
                         json_extract(json_extract(p.data,'$.state.input'),'$.file_path'),
                         json_extract(p.data,'$.tool')
                       ),1,120) AS label
                FROM part p
                JOIN message m ON m.id = p.message_id
                WHERE json_extract(p.data,'$.type')='tool'
                  AND p.time_created > {now_ms - 60*60*1000}
                ORDER BY p.time_created DESC
                LIMIT 250
                """,
            )
            if "_error" not in r
        ],
        "kpi": {
            "sessions": len([s for s in sessions if "_error" not in s]),
            "tools": total,
            "ok": ok,
            "err": err,
            "success_rate": round(100 * ok / total, 1) if total else 0,
            "subagents": len([a for a in actors if "_error" not in a]),
            "recent_15m": len([r for r in recent_tools if "_error" not in r]),
        },
    }


def scan_hermes(now: float) -> dict:
    summary = run_sql(
        HERMES_DB,
        """
        SELECT COUNT(*) AS sessions, SUM(message_count) AS msgs,
               SUM(tool_call_count) AS tools, SUM(input_tokens) AS in_tok,
               SUM(output_tokens) AS out_tok
        FROM sessions
        """,
    )
    recent = run_sql(
        HERMES_DB,
        """
        SELECT id, source, title, model, message_count AS msgs,
               tool_call_count AS tools, input_tokens AS in_tok,
               output_tokens AS out_tok, started_at,
               CASE WHEN ended_at IS NULL THEN 'active' ELSE 'ended' END AS st
        FROM sessions ORDER BY started_at DESC LIMIT 15
        """,
    )
    tools = run_sql(
        HERMES_DB,
        """
        SELECT tool_name, COUNT(*) AS cnt FROM messages
        WHERE tool_name IS NOT NULL AND tool_name != ''
        GROUP BY tool_name ORDER BY cnt DESC LIMIT 20
        """,
    )
    # last 15 min activity via message timestamps (unix seconds)
    cutoff = int(now) - 15 * 60
    recent_msgs = run_sql(
        HERMES_DB,
        f"""
        SELECT session_id, role, tool_name, timestamp
        FROM messages
        WHERE timestamp > {cutoff}
        ORDER BY timestamp DESC LIMIT 50
        """,
    )
    gateway = read_json(GATEWAY, {})
    processes = read_json(CODEX_PROC, [])
    if isinstance(processes, dict):
        processes = [processes]
    jobs_raw = read_json(CRON_JOBS, {})
    jobs = []
    for j in (jobs_raw or {}).get("jobs", []) if isinstance(jobs_raw, dict) else []:
        jobs.append(
            {
                "id": j.get("id"),
                "name": j.get("name"),
                "schedule": (j.get("schedule") or {}).get("display")
                or j.get("schedule_display"),
                "model": j.get("model"),
                "enabled": j.get("enabled"),
                "completed": (j.get("repeat") or {}).get("completed"),
                "last_run_at": j.get("last_run_at"),
                "next_run_at": j.get("next_run_at"),
                "last_status": j.get("last_status"),
                "failure_streak": j.get("failure_streak", 0),
            }
        )
    platforms = gateway.get("platforms") or {}
    return {
        "db": file_freshness(HERMES_DB),
        "summary": summary[0] if summary else {},
        "recent": recent,
        "tools": [t for t in tools if "_error" not in t],
        "recent_msgs": [m for m in recent_msgs if "_error" not in m],
        "gateway": {
            "pid": gateway.get("pid"),
            "state": gateway.get("gateway_state"),
            "version": gateway.get("code_version"),
            "updated_at": gateway.get("updated_at"),
            "platforms": {
                k: {
                    "state": (v or {}).get("state"),
                    "error": (v or {}).get("error_message"),
                    "updated_at": (v or {}).get("updated_at"),
                }
                for k, v in platforms.items()
            },
        },
        "cron_jobs": jobs,
        "processes": processes,
        "kpi": {
            "sessions": (summary[0] or {}).get("sessions") if summary else 0,
            "tools": (summary[0] or {}).get("tools") if summary else 0,
            "in_tok": (summary[0] or {}).get("in_tok") if summary else 0,
            "out_tok": (summary[0] or {}).get("out_tok") if summary else 0,
            "recent_15m_msgs": len(recent_msgs),
            "cron_jobs": len(jobs),
            "cron_failures": sum(1 for j in jobs if j.get("last_status") not in (None, "ok")),
        },
    }


def scan_codex(now: float) -> dict:
    rollouts = list_codex_rollouts()
    rollouts.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    newest = rollouts[0] if rollouts else None
    recent_files = []
    for f in rollouts[:8]:
        recent_files.append(
            {
                "file": f.name,
                "size": f.stat().st_size,
                "mtime": f.stat().st_mtime,
                "age_sec": round(now - f.stat().st_mtime, 1),
            }
        )
    # tool stats from last 10 files only (cheap)
    tool_counts: dict[str, int] = {}
    for f in rollouts[:10]:
        try:
            with f.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if '"function_call"' not in line and '"local_shell_call"' not in line:
                        continue
                    try:
                        o = json.loads(line)
                    except Exception:
                        continue
                    if o.get("type") != "response_item":
                        continue
                    pl = o.get("payload") or {}
                    if pl.get("type") == "function_call":
                        name = pl.get("name") or "function_call"
                        tool_counts[name] = tool_counts.get(name, 0) + 1
                    elif pl.get("type") == "local_shell_call":
                        tool_counts["local_shell"] = tool_counts.get("local_shell", 0) + 1
        except Exception:
            continue
    procs = read_json(CODEX_PROC, [])
    if isinstance(procs, dict):
        procs = [procs]
    active = []
    for p in procs or []:
        if isinstance(p, dict) and p.get("pid"):
            started = p.get("started_at") or 0
            active.append(
                {
                    "pid": p.get("pid"),
                    "cwd": p.get("cwd"),
                    "command": str(p.get("command", ""))[:200],
                    "age_sec": round(now - float(started), 1) if started else None,
                }
            )
    return {
        "dir": file_freshness(CODEX_DIR),
        "rollout_count": len(rollouts),
        "newest_age_sec": round(now - newest.stat().st_mtime, 1) if newest else None,
        "recent_files": recent_files,
        "tool_stats": sorted(tool_counts.items(), key=lambda x: -x[1])[:15],
        "active_processes": active,
        "kpi": {
            "rollouts": len(rollouts),
            "active_execs": len(active),
            "recent_tools": sum(tool_counts.values()),
        },
    }


def scan_ollama() -> dict:
    """本地推理：优先 Hermes llama.cpp，其次 Ollama。"""
    # --- Hermes llama.cpp runtime ---
    runtime = {"exists": False}
    tag = backend = None
    if LLAMA_RUNTIME_ROOT.exists():
        try:
            tags = [d for d in LLAMA_RUNTIME_ROOT.iterdir() if d.is_dir()]
            tags.sort(key=lambda p: p.name, reverse=True)
            for tdir in tags:
                for bdir in ("cuda", "cpu", "vulkan"):
                    root = tdir / bdir
                    if (root / "llama-server.exe").exists():
                        man = {}
                        try:
                            man = json.loads((root / "manifest.json").read_text(encoding="utf-8", errors="replace"))
                        except Exception:
                            pass
                        runtime = {
                            "exists": True,
                            "path": str(root),
                            "tag": tdir.name,
                            "backend": bdir,
                            "server_exe": str(root / "llama-server.exe"),
                            "manifest": man,
                            "verified": (man or {}).get("verified_version"),
                        }
                        tag, backend = tdir.name, bdir
                        break
                if runtime.get("exists"):
                    break
        except Exception as e:
            runtime = {"exists": False, "error": str(e)}

    # process
    llama_procs = []
    for p in list_processes():
        n = (p.get("name") or "").lower()
        if "llama" in n or "ollama" in n:
            llama_procs.append(p)

    # HTTP probe：仅当进程在跑时探测，避免空端口拖慢快照
    api_ok = False
    api_base = None
    api_payload = None
    api_error = None
    if llama_procs:
        for port in (8080, 11434, 8000):
            url = f"http://127.0.0.1:{port}/health"
            ok, data = http_json(url, 0.25)
            if ok:
                api_ok = True
                api_base = f"http://127.0.0.1:{port}"
                api_payload = data
                break
            ok, data = http_json(f"http://127.0.0.1:{port}/v1/models", 0.25)
            if ok:
                api_ok = True
                api_base = f"http://127.0.0.1:{port}"
                api_payload = data
                break

    # Ollama fallback：同样仅进程在时探测
    ok_tags, tags = False, None
    ok_ps, ps = False, None
    if any("ollama" in (p.get("name") or "").lower() for p in llama_procs):
        ok_tags, tags = http_json(OLLAMA_TAGS, 0.25)
        ok_ps, ps = http_json(OLLAMA_PS, 0.25)
    models = []
    if ok_tags and isinstance(tags, dict):
        for m in tags.get("models", []):
            name = m.get("name") or ""
            models.append({
                "name": name,
                "size": m.get("size"),
                "modified_at": m.get("modified_at"),
                "is_llama": "llama" in name.lower(),
            })
    loaded = []
    if ok_ps and isinstance(ps, dict):
        loaded = ps.get("models", [])

    # llama-server /v1/models shape
    if api_ok and isinstance(api_payload, dict) and "data" in api_payload:
        for m in api_payload.get("data") or []:
            name = m.get("id") or m.get("name") or "?"
            models.append({"name": name, "source": "llama-server", "is_llama": True})

    llama_models = [m for m in models if m.get("is_llama")]
    installed = bool(runtime.get("exists"))
    running = bool(llama_procs) or (api_ok and "ollama" not in (api_base or ""))
    engine = "hermes-llamacpp" if installed else ("ollama" if ok_tags else "none")
    # ready = 已安装未启动
    if running:
        status = "running"
    elif installed:
        status = "ready"
    elif ok_tags:
        status = "ollama-only"
    else:
        status = "missing"

    return {
        "engine": engine,
        "stack": "llama",
        "status": status,
        "runtime": runtime,
        "runtime_tag": tag,
        "runtime_backend": backend,
        "processes": llama_procs,
        "api_ok": api_ok or ok_tags,
        "api_base": api_base,
        "api_error": api_error if api_error else (None if (api_ok or ok_tags) else "llama-server/ollama 均未监听"),
        "models": models,
        "loaded": loaded,
        "llama_models": llama_models,
        "llama_loaded": [
            m for m in loaded
            if "llama" in str((m or {}).get("name") or (m or {}).get("model") or "").lower()
        ],
        "kpi": {
            "installed": installed,
            "running": running,
            "procs": len(llama_procs),
            "models": len(models),
            "loaded": len(loaded),
            "llama_models": len(llama_models),
            "api_ok": api_ok or ok_tags,
            "tag": tag,
            "backend": backend,
        },
    }


WORKBUDDY_PATHS = [Path(p) for p in (_FLEET_CFG.get("workbuddy_paths") or [
    r"D:\Agent\WorkBuddy",
    str(Path.home() / "AppData/Local/Programs/WorkBuddy"),
])]
TRAE_PATHS = [Path(p) for p in (_FLEET_CFG.get("trae_paths") or [
    r"D:\Agent\Trae CN",
    r"D:\Agent\TRAE",
    str(Path.home() / "AppData/Roaming/TRAE SOLO CN"),
])]

def _recent_files(root: Path, limit: int = 12, pattern: str = "*") -> list[dict]:
    """浅层最近文件：只扫 2 层，避开 node_modules / app.asar 等深目录。"""
    out: list[dict] = []
    if not root.exists():
        return out
    skip = {
        "node_modules", "app.asar.unpacked", "Cache", "Code Cache", "GPUCache",
        "DawnGraphiteCache", "DawnWebGPUCache", "blob_storage", "extensions",
        ".git", "__pycache__", "locales",
    }
    try:
        now = time.time()
        candidates: list[Path] = []
        try:
            for p in root.iterdir():
                if p.is_file():
                    candidates.append(p)
                elif p.is_dir() and p.name not in skip and not p.name.startswith("."):
                    try:
                        for c in p.iterdir():
                            if c.is_file():
                                candidates.append(c)
                            elif c.is_dir() and c.name not in skip:
                                # 第三层仅列目录内一层文件，不再深入
                                try:
                                    for g in c.iterdir():
                                        if g.is_file():
                                            candidates.append(g)
                                except Exception:
                                    pass
                    except Exception:
                        pass
        except Exception:
            pass
        if pattern != "*":
            candidates = [p for p in candidates if p.match(pattern)]
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for p in candidates[:limit]:
            st = p.stat()
            out.append({
                "name": p.name,
                "path": str(p),
                "size": st.st_size,
                "mtime": st.st_mtime,
                "age_sec": round(now - st.st_mtime, 1),
            })
    except Exception:
        pass
    return out


def _dir_probe(paths: list[Path]) -> list[dict]:
    out = []
    for p in paths:
        if not p.exists():
            continue
        try:
            st = p.stat()
            out.append(
                {
                    "path": str(p),
                    "exists": True,
                    "mtime": st.st_mtime,
                    "age_sec": round(time.time() - st.st_mtime, 1),
                }
            )
        except Exception as e:
            out.append({"path": str(p), "exists": True, "error": str(e)})
    return out


def _read_product_version(path: Path) -> dict | None:
    for cand in (
        path / "resources" / "app" / "product.json",
        path / "resources" / "app.asar.unpacked" / "cli" / "product.json",
        path / "product.json",
    ):
        try:
            if cand.exists() and cand.stat().st_size < 2_000_000:
                data = json.loads(cand.read_text(encoding="utf-8", errors="replace"))
                return {
                    "file": str(cand),
                    "nameShort": data.get("nameShort"),
                    "nameLong": data.get("nameLong"),
                    "appVersion": data.get("appVersion") or data.get("version"),
                    "quality": data.get("quality"),
                    "commit": data.get("commit"),
                    "date": data.get("date"),
                    "packageType": data.get("packageType"),
                }
        except Exception:
            continue
    return None


def scan_workbuddy(procs: list[dict]) -> dict:
    mine = [p for p in procs if p.get("system") == "WorkBuddy"]
    paths = _dir_probe(WORKBUDDY_PATHS)
    version = None
    for p in WORKBUDDY_PATHS:
        if p.exists():
            version = _read_product_version(p)
            if version:
                break
    cpu = sum((p.get("cpu") or 0) for p in mine if isinstance(p.get("cpu"), (int, float)))
    mem = sum((p.get("mem_mb") or 0) for p in mine if isinstance(p.get("mem_mb"), (int, float)))
    recent = []
    for p in WORKBUDDY_PATHS:
        if p.exists():
            recent.extend(_recent_files(p, limit=8))
    recent.sort(key=lambda x: x.get("mtime") or 0, reverse=True)
    return {
        "name": "WorkBuddy",
        "status": "running" if mine else "idle",
        "processes": mine,
        "paths": paths,
        "version": version,
        "recent_files": recent[:12],
        "kpi": {
            "procs": len(mine),
            "cpu": round(cpu, 2),
            "mem_mb": round(mem, 1),
            "paths": len(paths),
            "recent_files": min(len(recent), 12),
        },
    }


def scan_trae(procs: list[dict]) -> dict:
    now = time.time()
    mine = [p for p in procs if p.get("system") == "Trae"]
    paths = _dir_probe(TRAE_PATHS)
    versions = []
    for p in TRAE_PATHS:
        if p.exists():
            v = _read_product_version(p)
            if v:
                versions.append(v)
    cpu = sum((p.get("cpu") or 0) for p in mine if isinstance(p.get("cpu"), (int, float)))
    mem = sum((p.get("mem_mb") or 0) for p in mine if isinstance(p.get("mem_mb"), (int, float)))
    titles = sorted({(p.get("title") or "").strip() for p in mine if (p.get("title") or "").strip()})
    workspaces: list[dict] = []
    ws_root = Path.home() / "AppData/Roaming/TRAE SOLO CN/User/workspaceStorage"
    if ws_root.exists():
        try:
            for d in sorted(ws_root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[:12]:
                if d.is_dir():
                    st = d.stat()
                    workspaces.append({
                        "name": d.name,
                        "path": str(d),
                        "mtime": st.st_mtime,
                        "age_sec": round(now - st.st_mtime, 1),
                    })
        except Exception:
            pass
    recent = _recent_files(Path.home() / "AppData/Roaming/TRAE SOLO CN", limit=10)
    return {
        "name": "Trae",
        "status": "running" if mine else "idle",
        "processes": mine,
        "paths": paths,
        "versions": versions,
        "window_titles": titles,
        "workspaces": workspaces,
        "recent_files": recent,
        "kpi": {
            "procs": len(mine),
            "cpu": round(cpu, 2),
            "mem_mb": round(mem, 1),
            "paths": len(paths),
            "versions": len(versions),
            "workspaces": len(workspaces),
        },
    }


def build_alerts(snap: dict) -> list[dict]:
    alerts: list[dict] = []
    gw = snap.get("hermes", {}).get("gateway", {})
    if gw.get("state") != "running":
        alerts.append(
            {
                "level": "error",
                "system": "Hermes",
                "msg": f"Gateway 状态异常: {gw.get('state')}",
            }
        )
    for name, plat in (gw.get("platforms") or {}).items():
        if plat.get("state") not in ("connected", None) and name != "qqbot":
            alerts.append(
                {
                    "level": "warn",
                    "system": "Hermes",
                    "msg": f"平台 {name}: {plat.get('state')} {plat.get('error') or ''}",
                }
            )
        if name == "qqbot" and plat.get("state") == "disconnected":
            alerts.append(
                {
                    "level": "info",
                    "system": "Hermes",
                    "msg": "QQBot 平台已断开（可能为预期）",
                }
            )
    for j in snap.get("hermes", {}).get("cron_jobs", []):
        if j.get("failure_streak", 0) > 0:
            alerts.append(
                {
                    "level": "error",
                    "system": "Hermes Cron",
                    "msg": f"{j.get('name')} 连续失败 {j.get('failure_streak')}",
                }
            )
        if j.get("last_status") not in (None, "ok"):
            alerts.append(
                {
                    "level": "warn",
                    "system": "Hermes Cron",
                    "msg": f"{j.get('name')} 上次状态 {j.get('last_status')}",
                }
            )
    mimo_err = snap.get("mimo", {}).get("kpi", {}).get("err") or 0
    mimo_tools = snap.get("mimo", {}).get("kpi", {}).get("tools") or 0
    if mimo_tools and mimo_err / max(mimo_tools, 1) > 0.15:
        alerts.append(
            {
                "level": "warn",
                "system": "MiMo",
                "msg": f"工具失败率偏高: {mimo_err}/{mimo_tools}",
            }
        )
    # failed actors
    for a in snap.get("mimo", {}).get("actors", []):
        if a.get("last_outcome") == "failure":
            alerts.append(
                {
                    "level": "warn",
                    "system": "MiMo",
                    "msg": f"子智能体 {a.get('actor_id')} 失败: {a.get('description')}",
                }
            )
    ollama = snap.get("ollama", {})
    st = ollama.get("status") or ("running" if ollama.get("api_ok") else "missing")
    tag = ollama.get("runtime_tag") or "?"
    backend = ollama.get("runtime_backend") or "?"
    if st == "running":
        base = ollama.get("api_base") or "进程在线"
        alerts.append(
            {
                "level": "info",
                "system": "Llama",
                "msg": f"llama.cpp 运行中 · {tag}/{backend} · {base}",
            }
        )
    elif st == "ready":
        alerts.append(
            {
                "level": "warn",
                "system": "Llama",
                "msg": f"Hermes llama.cpp {tag}/{backend} 已就绪未启动（Hermes 里点「开启」，或 local_runtime.enabled=true）",
            }
        )
    else:
        alerts.append(
            {
                "level": "warn",
                "system": "Llama",
                "msg": "未检测到 llama-server / Ollama",
            }
        )
    # token burn 提醒（24h 合计 > 2M 视为偏高，可调）
    tk = snap.get("tokens") or {}
    w24 = (tk.get("windows") or {}).get("24h") or {}
    tot24 = int(w24.get("in") or 0) + int(w24.get("out") or 0)
    if tot24 > 2_000_000:
        alerts.append(
            {
                "level": "warn",
                "system": "Tokens",
                "msg": f"24h token 合计偏高: in={w24.get('in')} out={w24.get('out')} total={tot24}",
            }
        )
    elif tot24 > 0:
        alerts.append(
            {
                "level": "info",
                "system": "Tokens",
                "msg": f"24h token: in={w24.get('in')} out={w24.get('out')} (Hermes {w24.get('hermes_in',0)}/{w24.get('hermes_out',0)} · MiMo {w24.get('mimo_in',0)}/{w24.get('mimo_out',0)})",
            }
        )
    sec = snap.get("security") or {}
    for f in (sec.get("findings") or [])[:12]:
        if f.get("level") in ("error", "warn"):
            alerts.append(
                {
                    "level": f.get("level"),
                    "system": "Security",
                    "msg": f"{f.get('title')}: {f.get('detail')}",
                }
            )
    # stale DBs
    for label, fr in [
        ("MiMo DB", snap.get("mimo", {}).get("db", {})),
        ("Hermes DB", snap.get("hermes", {}).get("db", {})),
    ]:
        if fr.get("exists") and fr.get("age_sec", 0) > 6 * 3600:
            alerts.append(
                {
                    "level": "info",
                    "system": label,
                    "msg": f"超过 6h 无写入（age={fr.get('age_sec')}s）",
                }
            )
    for p in snap.get("codex", {}).get("active_processes", []):
        alerts.append(
            {
                "level": "info",
                "system": "Codex",
                "msg": f"exec 运行中 PID {p.get('pid')}: {str(p.get('command'))[:80]}",
            }
        )
    wb = snap.get("workbuddy") or {}
    if wb.get("status") == "running":
        alerts.append(
            {
                "level": "info",
                "system": "WorkBuddy",
                "msg": f"运行中 · {wb.get('kpi', {}).get('procs', 0)} 进程 · CPU {wb.get('kpi', {}).get('cpu', 0)} · MEM {wb.get('kpi', {}).get('mem_mb', 0)}MB",
            }
        )
    else:
        alerts.append(
            {
                "level": "warn",
                "system": "WorkBuddy",
                "msg": "未检测到 WorkBuddy 进程",
            }
        )
    tr = snap.get("trae") or {}
    if tr.get("status") == "running":
        titles = ", ".join(tr.get("window_titles") or []) or "无标题窗口"
        alerts.append(
            {
                "level": "info",
                "system": "Trae",
                "msg": f"运行中 · {tr.get('kpi', {}).get('procs', 0)} 进程 · CPU {tr.get('kpi', {}).get('cpu', 0)} · {titles}",
            }
        )
    else:
        alerts.append(
            {
                "level": "warn",
                "system": "Trae",
                "msg": "未检测到 Trae 进程",
            }
        )
    return alerts


def health_checks(snap: dict) -> list[dict]:
    checks = []
    gw = snap.get("hermes", {}).get("gateway", {})
    checks.append(
        {
            "name": "Hermes Gateway",
            "ok": gw.get("state") == "running",
            "detail": f"pid={gw.get('pid')} v{gw.get('version')}",
        }
    )
    api = (gw.get("platforms") or {}).get("api_server") or {}
    checks.append(
        {
            "name": "Hermes API",
            "ok": api.get("state") == "connected",
            "detail": str(api.get("state")),
        }
    )
    checks.append(
        {
            "name": "MiMo DB",
            "ok": snap.get("mimo", {}).get("db", {}).get("exists", False),
            "detail": f"age={snap.get('mimo', {}).get('db', {}).get('age_sec')}s",
        }
    )
    checks.append(
        {
            "name": "Hermes DB",
            "ok": snap.get("hermes", {}).get("db", {}).get("exists", False),
            "detail": f"age={snap.get('hermes', {}).get('db', {}).get('age_sec')}s",
        }
    )
    checks.append(
        {
            "name": "Llama 本地推理",
            # running=服务在线；ready=运行时就绪但未启动（预期关闭，不算故障）；
            # 其他状态才视为异常。
            "ok": snap.get("ollama", {}).get("status") in ("running", "ready"),
            "detail": (
                f"status={snap.get('ollama', {}).get('status')} "
                f"tag={snap.get('ollama', {}).get('runtime_tag')} "
                f"backend={snap.get('ollama', {}).get('runtime_backend')}"
                + ("（预期关闭）" if snap.get("ollama", {}).get("status") == "ready" else "")
            ),
        }
    )
    checks.append(
        {
            "name": "Codex 会话目录",
            "ok": (snap.get("codex", {}).get("rollout_count") or 0) > 0,
            "detail": f"rollouts={snap.get('codex', {}).get('rollout_count')}",
        }
    )
    cron_bad = sum(
        1
        for j in snap.get("hermes", {}).get("cron_jobs", [])
        if j.get("last_status") not in (None, "ok")
    )
    checks.append(
        {
            "name": "Hermes Cron",
            "ok": cron_bad == 0,
            "detail": f"jobs={len(snap.get('hermes', {}).get('cron_jobs') or [])} bad={cron_bad}",
        }
    )
    wb = snap.get("workbuddy") or {}
    checks.append(
        {
            "name": "WorkBuddy",
            "ok": wb.get("status") == "running",
            "detail": f"procs={wb.get('kpi', {}).get('procs', 0)}",
        }
    )
    tr = snap.get("trae") or {}
    checks.append(
        {
            "name": "Trae",
            "ok": tr.get("status") == "running",
            "detail": f"procs={tr.get('kpi', {}).get('procs', 0)}",
        }
    )
    tk = snap.get("tokens") or {}
    w = (tk.get("windows") or {}).get("24h") or {}
    tot24 = (w.get("in") or 0) + (w.get("out") or 0)
    checks.append(
        {
            "name": "Token 用量",
            "ok": True,
            "detail": f"24h in={w.get('in', 0)} out={w.get('out', 0)} total={tot24}",
        }
    )
    sec = snap.get("security") or {}
    checks.append(
        {
            "name": "安全风险",
            "ok": (sec.get("errors") or 0) == 0,
            "detail": f"score={sec.get('score')} err={sec.get('errors')} warn={sec.get('warns')}",
        }
    )
    return checks


def scan_tokens() -> dict:
    """跨系统 token 消耗：Hermes session_model_usage + MiMo step-finish。"""
    now = time.time()
    out: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "windows": {},
        "by_model": [],
        "by_source": [],
        "recent_sessions": [],
        "mimo": {},
        "hermes": {},
    }

    # ---- Hermes ----
    hermes_all = run_sql(
        HERMES_DB,
        """
        SELECT COALESCE(NULLIF(model,''),'?') AS model,
               SUM(input_tokens) AS in_tok,
               SUM(output_tokens) AS out_tok,
               SUM(cache_read_tokens) AS cache_r,
               SUM(cache_write_tokens) AS cache_w,
               SUM(reasoning_tokens) AS reason,
               SUM(api_call_count) AS calls,
               ROUND(SUM(estimated_cost_usd), 6) AS cost,
               COUNT(*) AS rows_n
        FROM session_model_usage
        GROUP BY 1
        ORDER BY (SUM(input_tokens)+SUM(output_tokens)) DESC
        LIMIT 25
        """,
    )
    hermes_win = {}
    for label, sec in (("24h", 86400), ("7d", 7 * 86400), ("30d", 30 * 86400), ("all", None)):
        if sec is None:
            r = run_sql(
                HERMES_DB,
                """
                SELECT COALESCE(SUM(input_tokens),0) AS in_tok,
                       COALESCE(SUM(output_tokens),0) AS out_tok,
                       COALESCE(SUM(reasoning_tokens),0) AS reason,
                       COALESCE(SUM(cache_read_tokens),0) AS cache_r,
                       COUNT(*) AS sessions,
                       COALESCE(SUM(estimated_cost_usd),0) AS cost
                FROM sessions
                """,
            )
        else:
            r = run_sql(
                HERMES_DB,
                f"""
                SELECT COALESCE(SUM(input_tokens),0) AS in_tok,
                       COALESCE(SUM(output_tokens),0) AS out_tok,
                       COALESCE(SUM(reasoning_tokens),0) AS reason,
                       COALESCE(SUM(cache_read_tokens),0) AS cache_r,
                       COUNT(*) AS sessions,
                       COALESCE(SUM(estimated_cost_usd),0) AS cost
                FROM sessions
                WHERE started_at > strftime('%s','now') - {sec}
                """,
            )
        row = r[0] if r else {}
        hermes_win[label] = {
            "in": int(row.get("in_tok") or 0),
            "out": int(row.get("out_tok") or 0),
            "reason": int(row.get("reason") or 0),
            "cache_r": int(row.get("cache_r") or 0),
            "sessions": int(row.get("sessions") or 0),
            "cost": float(row.get("cost") or 0),
        }

    hermes_recent = run_sql(
        HERMES_DB,
        """
        SELECT id, title, model, input_tokens, output_tokens, reasoning_tokens,
               estimated_cost_usd, started_at,
               (input_tokens + output_tokens) AS total
        FROM sessions
        ORDER BY started_at DESC LIMIT 15
        """,
    )

    # ---- MiMo step-finish tokens ----
    # 按时间窗汇总（tokens.total 含 cache read，另有 input/output/reasoning）
    def mimo_window(sec: int | None) -> dict:
        cutoff = int(now * 1000) - (sec * 1000 if sec else 10**15)
        rows = run_sql(
            MIMO_DB,
            f"""
            SELECT
              COUNT(*) AS steps,
              COALESCE(SUM(json_extract(data,'$.tokens.input')),0) AS in_tok,
              COALESCE(SUM(json_extract(data,'$.tokens.output')),0) AS out_tok,
              COALESCE(SUM(json_extract(data,'$.tokens.reasoning')),0) AS reason,
              COALESCE(SUM(json_extract(data,'$.tokens.cache.read')),0) AS cache_r,
              COALESCE(SUM(json_extract(data,'$.tokens.total')),0) AS total
            FROM part
            WHERE json_extract(data,'$.type')='step-finish'
              AND time_created > {cutoff}
            """,
        )
        row = rows[0] if rows else {}
        return {
            "steps": int(row.get("steps") or 0),
            "in": int(row.get("in_tok") or 0),
            "out": int(row.get("out_tok") or 0),
            "reason": int(row.get("reason") or 0),
            "cache_r": int(row.get("cache_r") or 0),
            "total": int(row.get("total") or 0),
        }

    mimo_win = {
        "24h": mimo_window(86400),
        "7d": mimo_window(7 * 86400),
        "30d": mimo_window(30 * 86400),
        "all": mimo_window(None),
    }

    # 合并窗口
    for label in ("24h", "7d", "30d", "all"):
        h, m = hermes_win.get(label, {}), mimo_win.get(label, {})
        out["windows"][label] = {
            "in": (h.get("in") or 0) + (m.get("in") or 0),
            "out": (h.get("out") or 0) + (m.get("out") or 0),
            "reason": (h.get("reason") or 0) + (m.get("reason") or 0),
            "cache_r": (h.get("cache_r") or 0) + (m.get("cache_r") or 0),
            "hermes_in": h.get("in") or 0,
            "hermes_out": h.get("out") or 0,
            "mimo_in": m.get("in") or 0,
            "mimo_out": m.get("out") or 0,
            "mimo_steps": m.get("steps") or 0,
            "hermes_sessions": h.get("sessions") or 0,
            "cost": float(h.get("cost") or 0),
        }

    out["by_model"] = [
        {
            "model": r.get("model"),
            "in": int(r.get("in_tok") or 0),
            "out": int(r.get("out_tok") or 0),
            "reason": int(r.get("reason") or 0),
            "cache_r": int(r.get("cache_r") or 0),
            "calls": int(r.get("calls") or 0),
            "cost": float(r.get("cost") or 0),
        }
        for r in hermes_all
        if "_error" not in r
    ]

    out["hourly_24h"] = []
    out["hourly_max"] = 0
    out["token_threshold_daily"] = TOKEN_THRESHOLD_DAILY

    # 多模型时序（堆叠柱 + 总量线，对齐小米 token 面板风格）
    # 24h=小时桶；7d/30d/all=日桶；模型来自 Hermes session_model_usage + MiMo 伪模型
    def build_series(win: str, unit: str) -> dict:
        points: list[dict] = []
        models: set[str] = set()
        if unit == "hour":
            # 近 24 小时，按模型
            rows_h = run_sql(
                HERMES_DB,
                """
                SELECT CAST((strftime('%s','now') - started_at)/3600 AS INTEGER) AS b,
                       COALESCE(NULLIF(model,''),'?') AS model,
                       COALESCE(SUM(input_tokens+output_tokens),0) AS tot
                FROM sessions
                WHERE started_at > strftime('%s','now') - 86400
                GROUP BY 1,2
                """,
            )
            # MiMo 无模型维度，记为 mimo-desktop
            rows_m = run_sql(
                MIMO_DB,
                f"""
                SELECT CAST(({int(now)} - time_created/1000)/3600 AS INTEGER) AS b,
                       COALESCE(SUM(
                         json_extract(data,'$.tokens.input') + json_extract(data,'$.tokens.output')
                       ),0) AS tot
                FROM part
                WHERE json_extract(data,'$.type')='step-finish'
                  AND time_created > {int(now*1000)-86400*1000}
                GROUP BY 1
                """,
            )
            buckets = {i: {} for i in range(24)}
            for r in rows_h + rows_m:
                if "_error" in r:
                    continue
                try:
                    b = int(r.get("b") or 0)
                except Exception:
                    continue
                if not (0 <= b < 24):
                    continue
                m = r.get("model") or "mimo-desktop"
                if "model" not in r:
                    m = "mimo-desktop"
                models.add(m)
                buckets[b][m] = buckets[b].get(m, 0) + int(r.get("tot") or 0)
            for i in range(23, -1, -1):
                md = buckets.get(i) or {}
                points.append({"label": f"-{i}h" if i else "now", "models": md, "total": sum(md.values())})
        else:
            days = 24 if unit == "hour" else (7 if win == "7d" else (30 if win == "30d" else 60))
            if win == "all":
                days = 60  # 图表最多画 60 天，避免过密
            rows_h = run_sql(
                HERMES_DB,
                f"""
                SELECT CAST((strftime('%s','now') - started_at)/86400 AS INTEGER) AS b,
                       COALESCE(NULLIF(model,''),'?') AS model,
                       COALESCE(SUM(input_tokens+output_tokens),0) AS tot
                FROM sessions
                WHERE started_at > strftime('%s','now') - {days*86400}
                GROUP BY 1,2
                """,
            )
            rows_m = run_sql(
                MIMO_DB,
                f"""
                SELECT CAST(({int(now)} - time_created/1000)/86400 AS INTEGER) AS b,
                       COALESCE(SUM(
                         json_extract(data,'$.tokens.input') + json_extract(data,'$.tokens.output')
                       ),0) AS tot
                FROM part
                WHERE json_extract(data,'$.type')='step-finish'
                  AND time_created > {int(now*1000)-days*86400*1000}
                GROUP BY 1
                """,
            )
            buckets = {i: {} for i in range(days)}
            for r in rows_h + rows_m:
                if "_error" in r:
                    continue
                try:
                    b = int(r.get("b") or 0)
                except Exception:
                    continue
                if not (0 <= b < days):
                    continue
                m = r.get("model") or "mimo-desktop"
                if "model" not in r:
                    m = "mimo-desktop"
                models.add(m)
                buckets[b][m] = buckets[b].get(m, 0) + int(r.get("tot") or 0)
            import datetime as _dt
            for i in range(days - 1, -1, -1):
                md = buckets.get(i) or {}
                day = (_dt.datetime.now() - _dt.timedelta(days=i)).strftime("%m-%d")
                points.append({"label": day, "models": md, "total": sum(md.values())})
        # 按总量排序模型图例，截前 8
        model_tot: dict[str, int] = {}
        for p in points:
            for m, v in (p.get("models") or {}).items():
                model_tot[m] = model_tot.get(m, 0) + int(v)
        top_models = [m for m, _ in sorted(model_tot.items(), key=lambda x: -x[1])[:8]]
        return {
            "window": win,
            "unit": unit,
            "points": points,
            "models": top_models,
            "model_totals": {m: model_tot.get(m, 0) for m in top_models},
            "max": max((p.get("total") or 0) for p in points) if points else 0,
        }

    out["series"] = {
        "24h": build_series("24h", "hour"),
        "7d": build_series("7d", "day"),
        "30d": build_series("30d", "day"),
        "all": build_series("all", "day"),
    }
    _s24 = out["series"]["24h"]
    out["hourly_max"] = _s24.get("max") or 0
    out["hourly_24h"] = [
        {"h": pt.get("label"), "in": 0, "out": 0, "total": pt.get("total") or 0}
        for pt in (_s24.get("points") or [])[::-1]
    ]

    out["recent_sessions"] = [
        {
            "id": r.get("id"),
            "title": (r.get("title") or "")[:48],
            "model": r.get("model"),
            "in": int(r.get("input_tokens") or 0),
            "out": int(r.get("output_tokens") or 0),
            "reason": int(r.get("reasoning_tokens") or 0),
            "total": int(r.get("total") or 0),
            "cost": float(r.get("estimated_cost_usd") or 0),
            "started": r.get("started_at"),
        }
        for r in hermes_recent
        if "_error" not in r
    ]
    out["hermes"] = hermes_win
    out["mimo"] = mimo_win
    w24 = out["windows"]["24h"]
    out["kpi"] = {
        "in_24h": w24["in"],
        "out_24h": w24["out"],
        "total_24h": w24["in"] + w24["out"],
        "reason_24h": w24["reason"],
        "cache_24h": w24["cache_r"],
        "in_all": out["windows"]["all"]["in"],
        "out_all": out["windows"]["all"]["out"],
        "models": len(out["by_model"]),
        "top_model": out["by_model"][0]["model"] if out["by_model"] else None,
    }
    return out


def scan_security(snap_partial: dict | None = None) -> dict:
    """安全与风险巡检：沙箱、密钥痕迹、对外监听、失败风暴等。不打印明文密钥。"""
    findings: list[dict] = []

    def add(level: str, title: str, detail: str, action: str = ""):
        findings.append(
            {"level": level, "title": title, "detail": detail, "action": action}
        )

    # 1) Codex 沙箱
    procs = (snap_partial or {}).get("processes") or list_processes()
    for p in procs:
        title = str(p.get("title") or "")
        name = str(p.get("name") or "")
        if "codex" in name.lower() or "codex" in title.lower():
            add(
                "info",
                "Codex 进程在跑",
                f"PID {p.get('pid')} · {name}",
                "确认 sandbox 非 danger-full-access",
            )
    codex_proc = read_json(CODEX_PROC, [])
    if isinstance(codex_proc, dict):
        codex_proc = [codex_proc]
    for p in codex_proc or []:
        cmd = str(p.get("command") or "")
        if "danger-full-access" in cmd:
            add(
                "error",
                "Codex 危险沙箱",
                f"PID {p.get('pid')} 使用 danger-full-access",
                "改为 workspace-write 或更严 sandbox",
            )
        if "--yolo" in cmd or "--full-auto" in cmd:
            add("warn", "Codex 全自动", f"PID {p.get('pid')} 含 yolo/full-auto", "人工复核命令")

    # 2) 配置中的密钥痕迹（只报存在与条数）
    secret_files = [
        Path.home() / ".codex/config.toml",
        Path(r"D:\Agent\.codex\config.toml"),
        Path(r"D:\Agent\config.toml"),
        Path(r"D:\Agent\config.yaml"),
        Path(r"D:\Agent\.env"),
        Path(r"D:\Agent\auth.json"),
        Path(r"D:\Agent\.mcp.json"),
    ]
    secret_pats = (
        "experimental_bearer_token",
        "api_key",
        "sk-",
        "nvapi-",
        "tp-cj",
        "password",
        "secret",
    )
    for f in secret_files:
        if not f.exists():
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        hits = sum(1 for p in secret_pats if p in text.lower() or p in text)
        if hits:
            add(
                "warn",
                "配置含密钥字段",
                f"{f.name} · 命中 {hits} 类敏感字段（不展示内容）",
                "确认文件 ACL 仅本机用户可读；避免提交到 git",
            )

    # 2b) ACL：是否被 Everyone / Authenticated Users 完全控制
    try:
        r = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                (
                    "$paths=@("
                    "\"$env:USERPROFILE\\.codex\\config.toml\","
                    "'D:\\Agent\\.codex\\config.toml',"
                    "'D:\\Agent\\config.toml',"
                    "'D:\\Agent\\config.yaml',"
                    "'D:\\Agent\\.env',"
                    "'D:\\Agent\\auth.json',"
                    "'D:\\Agent\\.mcp.json'"
                    ");"
                    "$out=@(); foreach($p in $paths){ if(Test-Path $p){"
                    "  $acl=Get-Acl $p; $bad=@();"
                    "  foreach($a in $acl.Access){"
                    "    $id=[string]$a.IdentityReference;"
                    "    if($id -match 'Everyone|Authenticated Users|BUILTIN\\\\Users'){"
                    "      if([string]$a.FileSystemRights -match 'FullControl|Modify|Write'){ $bad += $id }"
                    "    }"
                    "  }"
                    "  if($bad.Count){ $out += [pscustomobject]@{file=(Split-Path $p -Leaf); bad=($bad -join ',')} }"
                    "}}; if($out.Count){ $out | ConvertTo-Json -Compress }"
                ),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
        )
        raw = (r.stdout or "").strip()
        if raw:
            acl_data = json.loads(raw)
            if isinstance(acl_data, dict):
                acl_data = [acl_data]
            for item in acl_data:
                add(
                    "error",
                    "密钥文件 ACL 过宽",
                    f"{item.get('file')} 可被 {item.get('bad')} 读写",
                    "icacls 收紧为仅当前用户 + SYSTEM + Administrators",
                )
    except Exception as e:
        add("info", "ACL 检查失败", str(e)[:120])

    # 2c) git 是否跟踪敏感文件
    try:
        r = subprocess.run(
            [
                "git",
                "-C",
                "D:\\Agent",
                "ls-files",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        tracked = [
            line.strip()
            for line in (r.stdout or "").splitlines()
            if any(
                k in line
                for k in (".env", "auth.json", "config.toml", "config.yaml", ".mcp.json")
            )
        ]
        if tracked:
            add(
                "error",
                "敏感文件被 git 跟踪",
                ", ".join(tracked[:6]),
                "git rm --cached 并加入 .gitignore",
            )
        elif r.returncode == 0:
            add("info", "git 未跟踪敏感文件", "D:\\Agent 仓库检查通过")
    except Exception:
        pass

    # 3) 监听面
    try:
        r = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                (
                    "Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | "
                    "Where-Object { $_.LocalAddress -in @('0.0.0.0','::','*') -or $_.LocalPort -in @(8644,9120,8787,11434) } | "
                    "Select-Object LocalAddress,LocalPort,OwningProcess | ConvertTo-Json -Compress"
                ),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
        )
        raw = (r.stdout or "").strip()
        if raw:
            data = json.loads(raw)
            if isinstance(data, dict):
                data = [data]
            wide = [x for x in data if str(x.get("LocalAddress")) in ("0.0.0.0", "::", "*")]
            if wide:
                ports = ", ".join(f"{x.get('LocalAddress')}:{x.get('LocalPort')}" for x in wide[:8])
                add(
                    "warn",
                    "存在对外监听",
                    ports,
                    "若非必要改为 127.0.0.1 / ::1",
                )
            for x in data:
                if x.get("LocalPort") in (8644, 9120):
                    add(
                        "info",
                        "Hermes 服务端口",
                        f"{x.get('LocalAddress')}:{x.get('LocalPort')} pid={x.get('OwningProcess')}",
                        "确认仅本机/内网访问",
                    )
    except Exception as e:
        add("info", "端口扫描失败", str(e)[:120])

    # 4) Hermes gateway 绑定
    gw = read_json(GATEWAY, {})
    plats = gw.get("platforms") or {}
    wh = plats.get("webhook") or {}
    if wh.get("state") == "connected":
        base = str(wh.get("listener_base") or "")
        if "0.0.0.0" in base or base.startswith("http://0.0.0.0"):
            add("error", "Webhook 绑定 0.0.0.0", base, "改为 127.0.0.1")
        else:
            add("info", "Webhook", f"{wh.get('state')} · {base}")

    # 5) 失败风暴
    for j in (snap_partial or {}).get("hermes", {}).get("cron_jobs", []) or []:
        if (j.get("failure_streak") or 0) >= 3:
            add(
                "error",
                "Cron 连续失败",
                f"{j.get('name')} streak={j.get('failure_streak')}",
                "暂停任务并排查日志",
            )

    # 6) 子智能体失败
    for a in (snap_partial or {}).get("mimo", {}).get("actors", []) or []:
        if a.get("last_outcome") == "failure":
            add(
                "warn",
                "子智能体失败",
                f"{a.get('actor_id')} · {a.get('description')}",
                "检查轨迹是否需重试",
            )

    # 7) 本地推理未鉴权 API（若监听）
    # 8) 监管服务自身
    add(
        "info",
        "监管服务只读",
        "agent-fleet 仅读 DB/进程/文件，不改智能体状态",
        "保持只读；勿对公网暴露 8787",
    )

    err_n = sum(1 for f in findings if f["level"] == "error")
    warn_n = sum(1 for f in findings if f["level"] == "warn")
    score = 100 - err_n * 25 - warn_n * 8
    score = max(0, min(100, score))
    return {
        "score": score,
        "level": "critical" if score < 50 else ("warn" if score < 80 else "ok"),
        "errors": err_n,
        "warns": warn_n,
        "findings": findings,
        "checked_at": datetime.now().isoformat(timespec="seconds"),
    }


_api_key_cache: dict[str, str] = {}


def _hermes_api_key() -> str:
    """从 D:\\Agent\\.env 读 API_SERVER_KEY（仅本地使用，绝不对外返回/记录）。"""
    if "key" not in _api_key_cache:
        key = ""
        try:
            if HERMES_ENV.exists():
                text = HERMES_ENV.read_text(encoding="utf-8", errors="replace")
                m = re.search(r"(?m)^\s*API_SERVER_KEY\s*=\s*\"?([^\"#\r\n]+)\"?\s*$", text)
                if m:
                    key = m.group(1).strip()
        except Exception:
            key = ""
        _api_key_cache["key"] = key
    return _api_key_cache["key"]


def scan_hermes_gateway(now: float) -> dict:
    """REST 只读探测 Hermes 网关（127.0.0.1:9120）：会话列表摘要 + 健康。

    仅 GET，不写。API_SERVER_KEY 缺失或网关未启动时返回 _error 并安全降级。
    """
    out: dict[str, Any] = {
        "api_ok": False,
        "sessions": [],
        "session_count": 0,
        "by_source": {},
        "active": 0,
        "error": None,
    }
    key = _hermes_api_key()
    if not key:
        out["error"] = "API_SERVER_KEY 未配置（D:\\Agent\\.env）"
        return out
    try:
        req = urllib.request.Request(
            HERMES_API_BASE + "/api/sessions",
            headers={"Authorization": "Bearer " + key},
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
        sessions = (body or {}).get("data") or []
        out["api_ok"] = True
        out["session_count"] = len(sessions)
        # by_source / active 统计全部会话；渲染列表仅保留最近 50 条
        for s in sessions:
            src = s.get("source") or "?"
            out["by_source"][src] = out["by_source"].get(src, 0) + 1
            if s.get("end_reason") in (None, "") and s.get("ended_at") in (None, ""):
                out["active"] += 1
        out["sessions"] = [
            {
                "id": (s.get("id") or "")[:40],
                "source": s.get("source") or "?",
                "model": s.get("model") or "?",
                "title": (s.get("title") or "")[:60],
                "started_at": s.get("started_at"),
                "ended_at": s.get("ended_at"),
                "end_reason": s.get("end_reason"),
                "message_count": s.get("message_count") or 0,
                "tool_call_count": s.get("tool_call_count") or 0,
            }
            for s in sessions[:50]
        ]
    except urllib.error.HTTPError as e:
        out["error"] = f"HTTP {e.code}"
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def scan_approvals(now: float) -> dict:
    """读取 Hermes 审批策略（config.yaml 的 approvals.*）与近期拦截/审批事件（state.db）。

    只读采集：不调用任何写端点，不修改审批状态。
    """
    out: dict[str, Any] = {
        "mode": None,
        "deny_rules": [],
        "allowlist_rules": [],
        "yolo": None,
        "recent_events": [],
        "config_found": False,
    }
    # 1) 解析 config.yaml 的 approvals 段（最小行解析，避免引入 YAML 依赖）
    if HERMES_CONFIG.exists():
        out["config_found"] = True
        try:
            text = HERMES_CONFIG.read_text(encoding="utf-8", errors="replace")
            in_approvals = False
            for line in text.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if not in_approvals:
                    if stripped == "approvals:":
                        in_approvals = True
                    continue
                # 遇到无缩进的顶层键则退出 approvals 段
                if line and not line[0].isspace():
                    break
                if stripped.startswith("mode:"):
                    out["mode"] = stripped.split(":", 1)[1].strip().strip("'\"")
                elif stripped.startswith("deny:"):
                    rest = stripped.split(":", 1)[1].strip()
                    if rest and rest not in ("[]", "null", "~"):
                        out["deny_rules"].append(rest)
                elif stripped.startswith("allowlist:") or stripped.startswith("allow:"):
                    rest = stripped.split(":", 1)[1].strip()
                    if rest and rest not in ("[]", "null", "~"):
                        out["allowlist_rules"].append(rest)
        except Exception:
            pass
    # 2) 近期拦截/审批事件：messages 表 tool 角色消息的 content JSON 里记录了结果
    # 精确标记，避免把普通工具输出里恰好含 approval/denied 字样的记录误判为审批事件：
    # - 拦截：error 字段含 "BLOCKED"（含 /deny 产生的 BLOCKED 结果）
    # - 批准：approval 字段含 "auto-approved"（allowlist/会话/永久批准的统一印记）
    # GLOB 大小写敏感：只匹配 Hermes 的大写 "BLOCKED" 与小写 "auto-approved" 标记
    rows = run_sql(
        HERMES_DB,
        """
        SELECT session_id, tool_name, content, timestamp
        FROM messages
        WHERE role='tool' AND (
            content GLOB '*BLOCKED*' OR content GLOB '*auto-approved*'
        )
        ORDER BY timestamp DESC LIMIT 40
        """,
    )
    events: list[dict[str, Any]] = []
    for r in rows:
        if "_error" in r:
            continue
        content = r.get("content") or ""
        outcome = None
        detail = ""
        try:
            obj = json.loads(content)
            err = str(obj.get("error") or "")
            approval = str(obj.get("approval") or "")
            # 标记必须落在对应字段，才认定是审批事件；其余全文命中属误报
            if "BLOCKED" in err:
                outcome = "blocked"
                detail = err
            elif "auto-approved" in approval:
                outcome = "approved"
                detail = approval
        except Exception:
            pass
        if outcome is None:
            continue
        events.append(
            {
                "ts": r.get("timestamp"),
                "session": (r.get("session_id") or "")[:24],
                "tool": r.get("tool_name") or "?",
                "outcome": outcome,
                "detail": (detail or "")[:220],
            }
        )
        if len(events) >= 30:
            break
    out["recent_events"] = events
    return out


def scan_approvals_control(now: float) -> dict:
    """Hermes 网关实时待审批队列（只读，approval.pending via WebSocket + 控制管道）。

    写路径（approval.respond）另走 POST /api/approve，需本地令牌 + 二次确认。
    本扫描节流 30s：WebSocket 铸票拨号成本高于 REST，不必随每次快照重建连接。
    无活动会话 / 网关未启动时返回空队列（合法状态，非错误）。
    """
    with _approvals_control_lock:
        cached = _approvals_control_cache
        if cached.get("data") is not None and (now - cached.get("ts", 0.0)) < _APPROVALS_CONTROL_TTL:
            return cached["data"]
    data: dict[str, Any]
    try:
        import hermes_control  # 同目录模块（复刻控制管道 + WebSocket JSON-RPC 客户端）

        data = hermes_control.pending()
    except Exception as e:
        data = {"_error": f"{type(e).__name__}: {e}"}
    out: dict[str, Any] = {
        "items": (data or {}).get("items", []),
        "count": int((data or {}).get("count", 0)),
        "error": (data or {}).get("_error"),
        "checked_at": now,
    }
    with _approvals_control_lock:
        cached["ts"] = now
        cached["data"] = out
    return out


def collect_snapshot() -> dict:
    now = time.time()
    now_ms = int(now * 1000)
    sources: dict[str, Any] = {}
    # 并行跑互不依赖的扫描，显著降低 force 快照耗时；单源失败不拖垮整份快照
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {
            "procs": ex.submit(list_processes, False),
            "mimo": ex.submit(scan_mimo, now_ms),
            "hermes": ex.submit(scan_hermes, now),
            "codex": ex.submit(scan_codex, now),
            "ollama": ex.submit(scan_ollama),
            "tokens": ex.submit(scan_tokens),
            "approvals": ex.submit(scan_approvals, now),
            "gateway": ex.submit(scan_hermes_gateway, now),
            "approvals_control": ex.submit(scan_approvals_control, now),
        }
        results: dict[str, Any] = {}
        for name, fut in futs.items():
            t0 = time.time()
            try:
                data = fut.result()
                # 扫描结果既可能是 dict（大多数源），也可能是 list（list_processes 返回进程列表）。
                # 之前强制 dict 会把进程列表丢弃成 {}，导致 WorkBuddy/Trae/安全/注册表拿不到进程。
                results[name] = data if data is not None else {}
                sources[name] = {
                    "status": "ok",
                    "duration_ms": int((time.time() - t0) * 1000),
                }
            except Exception as e:
                results[name] = {"_error": f"{type(e).__name__}: {e}"}
                sources[name] = {
                    "status": "error",
                    "error": f"{type(e).__name__}: {e}",
                    "duration_ms": int((time.time() - t0) * 1000),
                }
    procs = results["procs"]
    mimo = results["mimo"]
    hermes = results["hermes"]
    codex = results["codex"]
    ollama = results["ollama"]
    tokens = results["tokens"]
    approvals = results["approvals"]
    gateway = results["gateway"]
    approvals_control = results["approvals_control"]
    workbuddy = scan_workbuddy(procs)
    trae = scan_trae(procs)
    agents_registry = scan_agent_registry(procs)
    security = scan_security(
        {"processes": procs, "hermes": hermes, "mimo": mimo, "codex": codex}
    )
    for name, data in (("workbuddy", workbuddy), ("trae", trae), ("security", security)):
        sources[name] = {
            "status": "error" if (data or {}).get("_error") else "ok",
            "duration_ms": 0,
        }
    sources["agents_registry"] = {"status": "ok", "duration_ms": 0}
    snap = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "epoch": now,
        "mimo": mimo,
        "hermes": hermes,
        "codex": codex,
        "ollama": ollama,
        "workbuddy": workbuddy,
        "trae": trae,
        "agents_registry": agents_registry,
        "tokens": tokens,
        "security": security,
        "approvals": approvals,
        "gateway": gateway,
        "approvals_control": approvals_control,
        "processes": procs,
        "proc_history": list(_procs_cache.get("history") or []),
        "custom_adapters": run_adapters(_FLEET_CFG, _DISCOVERED),
        "discovery": describe_discovery(_DISCOVERED, _paths),
        "sources": sources,
    }
    snap["alerts"] = build_alerts(snap)
    snap["health"] = health_checks(snap)
    def _kpi_of(d):
        """从扫描结果（可能为 {"_error": ...} 占位 dict）里安全取 kpi。"""
        if not isinstance(d, dict):
            return {}
        return d.get("kpi") or {}

    tk = _kpi_of(tokens)
    mimo_kpi = _kpi_of(mimo)
    hermes_kpi = _kpi_of(hermes)
    codex_kpi = _kpi_of(codex)
    wb_kpi = _kpi_of(workbuddy)
    tr_kpi = _kpi_of(trae)
    snap["kpi"] = {
        "mimo_tools": mimo_kpi.get("tools", 0),
        "mimo_recent": mimo_kpi.get("recent_15m", 0),
        "hermes_tools": hermes_kpi.get("tools", 0),
        "hermes_recent": hermes_kpi.get("recent_15m_msgs", 0),
        "codex_rollouts": codex_kpi.get("rollouts", 0),
        "codex_active": codex_kpi.get("active_execs", 0),
        "workbuddy_procs": wb_kpi.get("procs", 0),
        "trae_procs": tr_kpi.get("procs", 0),
        "tok_in_24h": tk.get("in_24h", 0),
        "tok_out_24h": tk.get("out_24h", 0),
        "tok_total_24h": tk.get("total_24h", 0),
        "tok_in_all": tk.get("in_all", 0),
        "tok_out_all": tk.get("out_all", 0),
        "sec_score": (security or {}).get("score", 0),
        "sec_errors": (security or {}).get("errors", 0),
        "sec_warns": (security or {}).get("warns", 0),
        "alerts": len(snap["alerts"]),
        "health_ok": sum(1 for c in snap["health"] if c["ok"]),
        "health_total": len(snap["health"]),
    }
    return snap


def _refresh_snapshot_job(gen: int) -> None:
    """后台静默刷新快照：任何异常都不向外抛，只记入 _cache["error"]。

    gen 为刷新代次，用于防止过期 worker 覆盖新一代次的结果。
    """
    try:
        with _refresh_lock:
            snap = collect_snapshot()
        with _lock:
            if _cache.get("generation") != gen:
                return  # 过期代次：丢弃，不得覆盖新快照
            _cache["snapshot"] = snap
            _cache["ts"] = time.time()
            _cache["error"] = None
            _cache["last_done"] = time.time()
            _cache["last_success_at"] = snap.get("generated_at")
    except Exception as e:
        with _lock:
            if _cache.get("generation") == gen:
                _cache["error"] = str(e)
    finally:
        with _lock:
            if _cache.get("generation") == gen:
                _cache["refreshing"] = False


def _start_background_refresh() -> None:
    """分配新的刷新代次并启动后台刷新。调用方必须已持有 _lock。"""
    gen = _cache.get("generation", 0) + 1
    _cache["generation"] = gen
    _cache["refreshing"] = True
    _cache["refresh_started"] = time.time()
    threading.Thread(target=_refresh_snapshot_job, args=(gen,), daemon=True).start()


def get_snapshot(force: bool = False) -> dict:
    # 双检 + stale-while-revalidate：有过期快照时立即返回旧值，
    # 由后台线程静默刷新（至少间隔 SNAP_BG_MIN），请求线程永不阻塞在扫描上。
    with _lock:
        snap = _cache["snapshot"]
        if snap and not force:
            if (time.time() - _cache["ts"]) < SNAP_TTL:
                return snap
            if _cache.get("refreshing"):
                if time.time() - _cache.get("refresh_started", 0) < STALE_REFRESH_LIMIT:
                    return snap
                # 卡死自愈：刷新超过阈值仍无结果，清除标志并记错，允许重新发起
                _cache["refreshing"] = False
                _cache["error"] = (
                    "refresh timed out (started %.0fs ago)"
                    % (time.time() - _cache["refresh_started"])
                )
            # 距上次实际扫描不足最小间隔时继续返回旧值，避免扫描风暴
            if (time.time() - _cache.get("last_done", 0)) < SNAP_BG_MIN:
                return snap
            _start_background_refresh()
            return snap
        # 冷启动（无快照）或 force：走同步扫描
        gen = _cache.get("generation", 0) + 1
        _cache["generation"] = gen
        _cache["refreshing"] = True
        _cache["refresh_started"] = time.time()
    try:
        with _refresh_lock:
            # 等锁期间别人可能已完成扫描：直接用现成快照，避免重复扫描。
            # 冷启动并发时 generation 会被多个等待请求顶高，故不能要求 generation==gen，
            # 只要有快照就复用（force 除外）。
            with _lock:
                if not force and _cache["snapshot"]:
                    _cache["refreshing"] = False
                    return _cache["snapshot"]
            snap = collect_snapshot()
        with _lock:
            # 只要还没快照，本同步扫描结果就是第一份，必须落盘；
            # 否则（已有快照的 force 场景）仍要求代次未变，避免覆盖更新的后台结果。
            if _cache["snapshot"] is None or _cache.get("generation") == gen:
                _cache["snapshot"] = snap
                _cache["ts"] = time.time()
                _cache["error"] = None
                _cache["refreshing"] = False
                _cache["last_done"] = time.time()
                _cache["last_success_at"] = snap.get("generated_at")
            return snap
    except Exception as e:
        with _lock:
            if _cache.get("generation") == gen:
                _cache["refreshing"] = False
                if _cache["snapshot"]:
                    _cache["error"] = str(e)
                    return _cache["snapshot"]
        raise


def _periodic_refresh_loop() -> None:
    """自驱式后台刷新：即使没有任何客户端连接，也保持快照新鲜。

    每 20s 调用一次 get_snapshot(force=False)，由其内部的
    SNAP_TTL / refreshing / SNAP_BG_MIN 逻辑决定是否真正发起扫描，
    因此不会与 SSE / 轮询客户端触发的刷新冲突或形成扫描风暴。
    """
    while True:
        time.sleep(20)
        try:
            get_snapshot(force=False)
        except Exception:
            pass


def collect_session_detail(session_id: str) -> dict:
    """会话钻取：工具调用链 + 消息摘要（Langfuse span 树的轻量版）。"""
    session_id = (session_id or "").strip()
    if not session_id or not all(c.isalnum() or c in "-_." for c in session_id):
        return {"error": "invalid session id"}
    # MiMo
    if session_id.startswith("ses_"):
        tools = run_sql(
            MIMO_DB,
            f"""
            SELECT m.agent_id,
                   json_extract(p.data,'$.tool') AS tool,
                   json_extract(p.data,'$.state.status') AS status,
                   p.time_created AS ts,
                   substr(COALESCE(
                     json_extract(json_extract(p.data,'$.state.input'),'$.description'),
                     json_extract(json_extract(p.data,'$.state.input'),'$.query'),
                     json_extract(json_extract(p.data,'$.state.input'),'$.url'),
                     json_extract(json_extract(p.data,'$.state.input'),'$.file_path'),
                     json_extract(p.data,'$.tool')
                   ),1,180) AS label
            FROM part p
            JOIN message m ON m.id = p.message_id
            WHERE p.session_id = '{session_id}'
              AND json_extract(p.data,'$.type')='tool'
            ORDER BY p.time_created
            LIMIT 400
            """,
        )
        meta = run_sql(
            MIMO_DB,
            f"""
            SELECT id, title, time_created,
                   (SELECT COUNT(*) FROM message m WHERE m.session_id=s.id) AS msgs
            FROM session s WHERE id = '{session_id}'
            """,
        )
        steps = [t for t in tools if "_error" not in t]
        return {
            "kind": "mimo",
            "session_id": session_id,
            "meta": meta[0] if meta else {},
            "tool_calls": steps,
            "count": len(steps),
            "errors": sum(1 for t in steps if t.get("status") == "error"),
            "agents": sorted({t.get("agent_id") for t in steps if t.get("agent_id")}),
        }
    # Hermes
    tools = run_sql(
        HERMES_DB,
        f"""
        SELECT id, role, tool_name, timestamp,
               substr(COALESCE(content,''),1,200) AS preview
        FROM messages
        WHERE session_id = '{session_id}'
        ORDER BY timestamp
        LIMIT 400
        """,
    )
    meta = run_sql(
        HERMES_DB,
        f"""
        SELECT id, title, model, source, message_count, tool_call_count,
               input_tokens, output_tokens, started_at, ended_at
        FROM sessions WHERE id = '{session_id}'
        """,
    )
    steps = [t for t in tools if "_error" not in t]
    return {
        "kind": "hermes",
        "session_id": session_id,
        "meta": meta[0] if meta else {},
        "tool_calls": steps,
        "count": len(steps),
        "errors": 0,
        "agents": ["hermes"],
    }


def scan_activity(win: str = "24h") -> dict:
    """按全局时间窗返回活动流（MiMo 工具 + Hermes 消息）。"""
    sec = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}.get(win)
    now = time.time()
    now_ms = int(now * 1000)
    if sec is None:
        mimo_cutoff = 0
        hermes_cutoff = 0
    else:
        mimo_cutoff = now_ms - sec * 1000
        hermes_cutoff = int(now) - sec
    # MiMo 工具
    mimo = run_sql(
        MIMO_DB,
        f"""
        SELECT m.agent_id, json_extract(p.data,'$.tool') AS tool,
               json_extract(p.data,'$.state.status') AS status,
               p.time_created AS ts,
               substr(COALESCE(
                 json_extract(json_extract(p.data,'$.state.input'),'$.description'),
                 json_extract(json_extract(p.data,'$.state.input'),'$.query'),
                 json_extract(json_extract(p.data,'$.state.input'),'$.url'),
                 json_extract(json_extract(p.data,'$.state.input'),'$.file_path'),
                 json_extract(p.data,'$.tool')
               ),1,140) AS label
        FROM part p
        JOIN message m ON m.id = p.message_id
        WHERE json_extract(p.data,'$.type')='tool'
          AND p.time_created > {mimo_cutoff}
        ORDER BY p.time_created DESC
        LIMIT 200
        """,
    )
    hermes = run_sql(
        HERMES_DB,
        f"""
        SELECT session_id, role, tool_name AS tool, timestamp AS ts
        FROM messages
        WHERE timestamp > {hermes_cutoff}
        ORDER BY timestamp DESC LIMIT 100
        """,
    )
    items = []
    for r in mimo:
        if "_error" in r:
            continue
        items.append(
            {
                "sys": "MiMo",
                "ag": r.get("agent_id"),
                "tool": r.get("tool"),
                "st": r.get("status"),
                "label": r.get("label"),
                "ts": r.get("ts"),
            }
        )
    for r in hermes:
        if "_error" in r:
            continue
        items.append(
            {
                "sys": "Hermes",
                "ag": r.get("role") or "hermes",
                "tool": r.get("tool") or "(msg)",
                "st": "ok",
                "label": str(r.get("session_id") or "")[:24],
                "ts": int((r.get("ts") or 0) * 1000),
            }
        )
    items.sort(key=lambda x: x.get("ts") or 0, reverse=True)
    return {
        "win": win,
        "count": len(items),
        "items": items[:150],
        "errors": sum(1 for i in items if i.get("st") == "error"),
    }


def collect_agent_detail(agent_id: str) -> dict:
    """单个 Agent 深度详情（独立查看窗口用）。"""
    agent_id = (agent_id or "").lower().strip()
    now = time.time()
    now_ms = int(now * 1000)
    base = get_snapshot(force=False)
    common = {
        "agent_id": agent_id,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "epoch": now,
    }

    if agent_id in ("mimo", "xiaomi", "mimo-desktop"):
        # 加长 recent + actor 时间线
        cutoff = now_ms - 30 * 60 * 1000  # 30m 足够详情，降低切换延迟
        recent = run_sql(
            MIMO_DB,
            f"""
            SELECT m.agent_id, json_extract(p.data,'$.tool') AS tool,
                   json_extract(p.data,'$.state.status') AS status,
                   p.time_created AS ts,
                   substr(COALESCE(
                     json_extract(json_extract(p.data,'$.state.input'),'$.description'),
                     json_extract(json_extract(p.data,'$.state.input'),'$.query'),
                     json_extract(json_extract(p.data,'$.state.input'),'$.url'),
                     json_extract(json_extract(p.data,'$.state.input'),'$.file_path'),
                     json_extract(json_extract(p.data,'$.state.input'),'$.pattern'),
                     json_extract(p.data,'$.tool')
                   ),1,160) AS label
            FROM part p
            JOIN message m ON m.id = p.message_id
            WHERE json_extract(p.data,'$.type')='tool'
              AND p.time_created > {cutoff}
            ORDER BY p.time_created DESC
            LIMIT 150
            """,
        )
        sessions = run_sql(
            MIMO_DB,
            """
            SELECT id, title, time_created,
                   (SELECT COUNT(*) FROM message m WHERE m.session_id=s.id) AS msgs,
                   (SELECT COUNT(DISTINCT agent_id) FROM message m WHERE m.session_id=s.id) AS agents
            FROM session s WHERE parent_id IS NULL
            ORDER BY time_created DESC LIMIT 30
            """,
        )
        tasks = run_sql(
            MIMO_DB,
            """
            SELECT id, session_id, status, summary, created_at, last_event_at, ended_at
            FROM task ORDER BY created_at DESC LIMIT 40
            """,
        )
        actors = base.get("mimo", {}).get("actors") or []
        recent_ok = [r for r in recent if "_error" not in r]
        by_agent: dict[str, dict] = {}
        for r in recent_ok:
            a = r.get("agent_id") or "?"
            d = by_agent.setdefault(a, {"n": 0, "err": 0, "tools": {}})
            d["n"] += 1
            if r.get("status") == "error":
                d["err"] += 1
            t = r.get("tool") or "?"
            d["tools"][t] = d["tools"].get(t, 0) + 1
        return {
            **common,
            "kind": "mimo",
            "title": "Xiaomi MiMo Desktop",
            "color": "#5b8cff",
            "status": "running" if recent_ok else "idle",
            "kpi": base.get("mimo", {}).get("kpi"),
            "db": base.get("mimo", {}).get("db"),
            "actors": actors,
            "recent_tools": recent_ok,
            "sessions": [s for s in sessions if "_error" not in s],
            "tasks": [t for t in tasks if "_error" not in t],
            "by_agent": by_agent,
            "tools": base.get("mimo", {}).get("tools"),
            "alerts": [a for a in base.get("alerts", []) if a.get("system") in ("MiMo",)],
        }

    if agent_id in ("hermes", "hermes-agent"):
        sessions = run_sql(
            HERMES_DB,
            """
            SELECT id, source, title, model, message_count AS msgs, tool_call_count AS tools,
                   input_tokens AS in_tok, output_tokens AS out_tok, started_at, ended_at,
                   CASE WHEN ended_at IS NULL THEN 'active' ELSE 'ended' END AS st, cwd
            FROM sessions ORDER BY started_at DESC LIMIT 40
            """,
        )
        by_source = run_sql(
            HERMES_DB,
            """
            SELECT source, COUNT(*) AS sessions, SUM(tool_call_count) AS tools,
                   SUM(message_count) AS msgs, SUM(input_tokens) AS in_tok
            FROM sessions GROUP BY source ORDER BY sessions DESC
            """,
        )
        tools = run_sql(
            HERMES_DB,
            """
            SELECT tool_name, COUNT(*) AS cnt FROM messages
            WHERE tool_name IS NOT NULL AND tool_name != ''
            GROUP BY tool_name ORDER BY cnt DESC LIMIT 40
            """,
        )
        cutoff = int(now) - 60 * 60
        recent_msgs = run_sql(
            HERMES_DB,
            f"""
            SELECT session_id, role, tool_name, timestamp,
                   substr(COALESCE(content,''),1,160) AS preview
            FROM messages WHERE timestamp > {cutoff}
            ORDER BY timestamp DESC LIMIT 200
            """,
        )
        h = base.get("hermes", {})
        gw = h.get("gateway") or {}
        return {
            **common,
            "kind": "hermes",
            "title": "Hermes Agent",
            "color": "#3dd6c6",
            "status": gw.get("state") or "unknown",
            "kpi": h.get("kpi"),
            "db": h.get("db"),
            "summary": h.get("summary"),
            "gateway": h.get("gateway"),
            "cron_jobs": h.get("cron_jobs"),
            "processes": h.get("processes"),
            "sessions": [s for s in sessions if "_error" not in s],
            "by_source": [s for s in by_source if "_error" not in s],
            "tools": [t for t in tools if "_error" not in t],
            "recent_msgs": [m for m in recent_msgs if "_error" not in m],
            "alerts": [a for a in base.get("alerts", []) if "Hermes" in str(a.get("system", ""))],
        }

    if agent_id in ("codex", "codex-cli"):
        rollouts = list_codex_rollouts()
        rollouts.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        files = []
        for f in rollouts[:25]:
            files.append(
                {
                    "file": f.name,
                    "size": f.stat().st_size,
                    "mtime": f.stat().st_mtime,
                    "age_sec": round(now - f.stat().st_mtime, 1),
                    "path": str(f),
                }
            )
        # parse meta of newest 8
        metas = []
        for f in rollouts[:8]:
            meta = {"file": f.name, "size": f.stat().st_size, "age_sec": round(now - f.stat().st_mtime, 1)}
            try:
                with f.open("r", encoding="utf-8", errors="replace") as fh:
                    for i, line in enumerate(fh):
                        if i > 5:
                            break
                        try:
                            o = json.loads(line)
                        except Exception:
                            continue
                        if o.get("type") == "session_meta":
                            p = o.get("payload") or {}
                            meta.update(
                                {
                                    "id": p.get("session_id"),
                                    "cwd": p.get("cwd"),
                                    "originator": p.get("originator"),
                                    "model": p.get("model_provider"),
                                    "ts": p.get("timestamp"),
                                    "git_branch": (p.get("git") or {}).get("branch"),
                                }
                            )
                            break
            except Exception:
                pass
            metas.append(meta)
        c = base.get("codex", {})
        return {
            **common,
            "kind": "codex",
            "title": "Codex CLI",
            "color": "#a78bfa",
            "status": "running" if (c.get("kpi") or {}).get("active_execs") else "idle",
            "kpi": c.get("kpi"),
            "tool_stats": c.get("tool_stats"),
            "active_processes": c.get("active_processes"),
            "recent_files": files,
            "recent_sessions": metas,
            "rollout_count": c.get("rollout_count"),
            "newest_age_sec": c.get("newest_age_sec"),
            "alerts": [a for a in base.get("alerts", []) if a.get("system") == "Codex"],
        }

    if agent_id in ("llama", "ollama", "local"):
        o = base.get("ollama", {})
        models = o.get("models") or []
        return {
            **common,
            "kind": "llama",
            "title": "Llama 本地推理",
            "color": "#f0b429",
            "status": o.get("status") or ("running" if o.get("api_ok") else "down"),
            "kpi": o.get("kpi"),
            "api_ok": o.get("api_ok"),
            "api_error": o.get("api_error"),
            "models": models,
            "loaded": o.get("loaded") or [],
            "llama_models": o.get("llama_models") or [],
            "llama_loaded": o.get("llama_loaded") or [],
            "engine": o.get("engine"),
            "stack": o.get("stack"),
            "alerts": [a for a in base.get("alerts", []) if "Llama" in str(a.get("system", "")) or "Ollama" in str(a.get("system", ""))],
        }

    if agent_id in ("workbuddy", "wb"):
        w = base.get("workbuddy") or {}
        return {
            **common,
            "kind": "workbuddy",
            "title": "WorkBuddy",
            "color": "#fb923c",
            "status": w.get("status"),
            "kpi": w.get("kpi"),
            "processes": w.get("processes"),
            "paths": w.get("paths"),
            "version": w.get("version"),
            "recent_files": w.get("recent_files") or [],
            "alerts": [a for a in base.get("alerts", []) if a.get("system") == "WorkBuddy"],
        }

    if agent_id in ("trae", "trae-solo"):
        t = base.get("trae") or {}
        return {
            **common,
            "kind": "trae",
            "title": "Trae / TRAE SOLO",
            "color": "#34d399",
            "status": t.get("status"),
            "kpi": t.get("kpi"),
            "processes": t.get("processes"),
            "paths": t.get("paths"),
            "versions": t.get("versions"),
            "window_titles": t.get("window_titles"),
            "workspaces": t.get("workspaces") or [],
            "recent_files": t.get("recent_files") or [],
            "alerts": [a for a in base.get("alerts", []) if a.get("system") == "Trae"],
        }

    if agent_id in ("all", "fleet", "overview"):
        return {
            **common,
            "kind": "fleet",
            "title": "舰队总览",
            "snapshot_kpi": base.get("kpi"),
            "health": base.get("health"),
            "alerts": base.get("alerts"),
            "processes": base.get("processes"),
        }

    return {
        **common,
        "error": f"unknown agent: {agent_id}",
        "known": ["mimo", "hermes", "codex", "llama", "workbuddy", "trae", "all"],
    }


_disc_cache: dict[str, Any] = {"ts": 0.0, "data": None}
_DISC_TTL = 30.0


def get_discovery_payload() -> dict:
    now = time.time()
    with _lock:
        if _disc_cache["data"] and now - _disc_cache["ts"] < _DISC_TTL:
            return _disc_cache["data"]
    data = {
        "discovered": describe_discovery(_DISCOVERED, _paths),
        "config_paths": _paths,
        "adapters": run_adapters(_FLEET_CFG, _DISCOVERED),
        "root": str(ROOT),
        "config_file": str(ROOT / "config.json"),
        "cached_at": datetime.now().isoformat(timespec="seconds"),
    }
    with _lock:
        _disc_cache["data"] = data
        _disc_cache["ts"] = now
    return data


_WATCH_FILES = [
    HERMES_DB,
    MIMO_DB,
    GATEWAY,
    CRON_JOBS,
    CODEX_PROC,
]
_rt_state: dict[str, Any] = {"mtimes": {}, "changed_at": 0.0}


def watch_sources() -> dict:
    """监测关键数据文件 mtime，用于实时性判断。"""
    now = time.time()
    with _lock:
        out = {"files": [], "changed": [], "last_change": _rt_state.get("changed_at") or 0}
        for p in _WATCH_FILES:
            try:
                if not Path(p).exists():
                    out["files"].append({"path": str(p), "exists": False})
                    continue
                mt = Path(p).stat().st_mtime
                prev = _rt_state["mtimes"].get(str(p))
                out["files"].append({"path": str(p), "exists": True, "mtime": mt, "age": round(now - mt, 1)})
                if prev is not None and mt != prev:
                    out["changed"].append(str(p))
                    _rt_state["changed_at"] = now
                    out["last_change"] = now
                _rt_state["mtimes"][str(p)] = mt
            except Exception:
                continue
        out["burst"] = bool(out["changed"]) or (now - float(_rt_state.get("changed_at") or 0) < 30)
        return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # quieter
        pass

    def _send(self, code: int, body: bytes, ctype: str, cache: str = "no-store",
              extra_headers: list[tuple[str, str]] | None = None) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            # CORS 收紧：仅反射本机回环来源，挡住任意网页从浏览器读取本机数据。
            origin = (self.headers.get("Origin") or "").strip()
            if _LOOPBACK_ORIGIN_RE.match(origin):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            if extra_headers:
                for k, v in extra_headers:
                    self.send_header(k, v)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802
        try:
            self._do_get()
        except Exception:
            try:
                self._send(
                    500,
                    json.dumps({"error": "internal"}).encode(),
                    "application/json; charset=utf-8",
                )
            except Exception:
                pass

    def _do_get(self) -> None:
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            if not STATIC_HTML.exists():
                self._send(404, b"index.html missing", "text/plain; charset=utf-8")
                return
            # 令牌经 HttpOnly + SameSite=Strict Cookie 下发：JS 读不到、跨站不携带，
            # 同源请求自动附带。相比 meta 标签注入，同机其他回环页面无法跨源读取令牌。
            html = STATIC_HTML.read_text(encoding="utf-8")
            cookie = (
                "fleet_token=" + CONTROL_TOKEN
                + "; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000"
            )
            self._send(
                200, html.encode("utf-8"), "text/html; charset=utf-8",
                extra_headers=[("Set-Cookie", cookie)],
            )
            return
        if path.startswith("/assets/"):
            name = path[len("/assets/"):].lstrip("/")
            f = (ASSETS_DIR / name).resolve()
            try:
                f.relative_to(ASSETS_DIR.resolve())
            except ValueError:
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            ctype = {
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".png": "image/png",
                ".svg": "image/svg+xml",
                ".webp": "image/webp",
                ".gif": "image/gif",
            }.get(f.suffix.lower())
            if ctype and f.is_file():
                self._send(200, f.read_bytes(), ctype, cache="public, max-age=86400")
                return
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        if path == "/favicon.ico":
            svg = (
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                '<circle cx="16" cy="16" r="14" fill="#123252"/>'
                '<path d="M3 13c4-3 8 2 12-1s9 1 14-2" stroke="#3b82f6" stroke-width="2" fill="none"/>'
                '<path d="M5 21c5-2 9 2 13-1s6 0 9-1" stroke="#22d3ee" stroke-width="2" fill="none"/>'
                '<circle cx="16" cy="16" r="13.5" fill="none" stroke="#7dd3fc" stroke-width="1.5"/>'
                "</svg>"
            ).encode("utf-8")
            self._send(200, svg, "image/svg+xml", cache="public, max-age=86400")
            return
        if path == "/api/snapshot":
            force = "force=1" in (self.path or "")
            try:
                if force:
                    list_processes(force=True)
                    list_codex_rollouts(force=True)
                snap = get_snapshot(force=force)
                body = json.dumps(snap, ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except Exception as e:
                self._send(
                    500,
                    json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
            return
        if path == "/api/live":
            # 只回答进程与事件循环活性：不访问数据源、不枚举进程、不等待刷新
            try:
                body = json.dumps(
                    {
                        "ok": True,
                        "pid": os.getpid(),
                        "port": PORT,
                        "server_time": datetime.now().isoformat(timespec="seconds"),
                        "uptime_sec": int(time.time() - _SERVER_STARTED),
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            return
        if path == "/api/ready":
            # 快照就绪与新鲜度：只读缓存，不触发扫描
            try:
                with _lock:
                    snap = _cache.get("snapshot")
                    refreshing = _cache.get("refreshing", False)
                    gen = _cache.get("generation", 0)
                    error = _cache.get("error")
                    last_done = _cache.get("last_done", 0)
                if snap is None:
                    body = json.dumps(
                        {
                            "ready": False,
                            "reason": "no_snapshot",
                            "refreshing": refreshing,
                            "generation": gen,
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                else:
                    age = time.time() - _cache["ts"]
                    degraded = [
                        k
                        for k, v in (snap.get("sources") or {}).items()
                        if v.get("status") != "ok"
                    ]
                    body = json.dumps(
                        {
                            "ready": True,
                            "snapshot_id": gen,
                            "generated_at": snap.get("generated_at"),
                            "age_seconds": round(age, 1),
                            "hard_stale_after": HARD_STALE_AFTER,
                            "stale": age > HARD_STALE_AFTER,
                            "refreshing": refreshing,
                            "refresh_error": error,
                            "last_done_age_seconds": (
                                round(time.time() - last_done, 1) if last_done else None
                            ),
                            "degraded_sources": degraded,
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except Exception as e:
                self._send(
                    500,
                    json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
            return
        if path == "/api/startup":
            # 冷启动初始化阶段：快照是否已建立
            try:
                with _lock:
                    snap = _cache.get("snapshot")
                    refreshing = _cache.get("refreshing", False)
                body = json.dumps(
                    {
                        "initialized": snap is not None,
                        "phase": (
                            "ready"
                            if snap is not None
                            else ("refreshing" if refreshing else "starting")
                        ),
                        "uptime_sec": int(time.time() - _SERVER_STARTED),
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            return
        if path == "/api/health":
            try:
                snap = get_snapshot()
                body = json.dumps(
                    {
                        "ok": snap["kpi"]["health_ok"] == snap["kpi"]["health_total"],
                        "checks": snap["health"],
                        "alerts": snap["alerts"],
                        "generated_at": snap["generated_at"],
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except Exception as e:
                self._send(
                    500,
                    json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
            return
        if path == "/api/pulse":
            # ultra-light liveness only — never block on snapshot scans
            try:
                with _lock:
                    snap = _cache.get("snapshot") or {}
                kpi = snap.get("kpi") or {}
                body = json.dumps(
                    {
                        "ok": True,
                        "t": snap.get("generated_at") or datetime.now().isoformat(timespec="seconds"),
                        "pid": os.getpid(),
                        "port": PORT,
                        "kpi": kpi or None,
                        "alerts": len(snap.get("alerts") or []),
                        "gw": ((snap.get("hermes") or {}).get("gateway") or {}).get("state"),
                        "codex_active": ((snap.get("codex") or {}).get("kpi") or {}).get("active_execs"),
                        "mimo_recent": ((snap.get("mimo") or {}).get("kpi") or {}).get("recent_15m"),
                        "workbuddy": (snap.get("workbuddy") or {}).get("status"),
                        "trae": (snap.get("trae") or {}).get("status"),
                        "cached": bool(snap),
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except Exception as e:
                self._send(
                    500,
                    json.dumps({"error": str(e)}).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
            return
        if path == "/api/discovery":
            try:
                force = "force=1" in (self.path or "")
                if force:
                    _disc_cache["ts"] = 0
                body = json.dumps(get_discovery_payload(), ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)}).encode(), "application/json; charset=utf-8")
            return
        if path == "/api/export-report":
            try:
                snap = get_snapshot(force=False)
                tok = snap.get("tokens") or {}
                sec = snap.get("security") or {}
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                task_dir = ROOT / "reports"
                task_dir.mkdir(exist_ok=True)
                fp = task_dir / f"fleet-report_{ts}.md"
                w24 = (tok.get("windows") or {}).get("24h") or {}
                w7 = (tok.get("windows") or {}).get("7d") or {}
                wall = (tok.get("windows") or {}).get("all") or {}
                alerts = snap.get("alerts") or []
                cron = (snap.get("hermes") or {}).get("cron_jobs") or []
                lines = [
                    "# Agent 舰队周报",
                    "",
                    f"- 生成：{snap.get('generated_at')}",
                    f"- 来源：agent-fleet / http://127.0.0.1:{PORT}",
                    "",
                    "## Token 消耗",
                    f"- 24h：in {w24.get('in',0)} / out {w24.get('out',0)} / cost ${float(w24.get('cost') or 0):.4f}",
                    f"- 7d：in {w7.get('in',0)} / out {w7.get('out',0)} / cost ${float(w7.get('cost') or 0):.4f}",
                    f"- 累计：in {wall.get('in',0)} / out {wall.get('out',0)} / cost ${float(wall.get('cost') or 0):.4f}",
                    "",
                    "## 安全",
                    f"- 分数：{sec.get('score')}（error {sec.get('errors')} / warn {sec.get('warns')}）",
                ]
                for fnd in (sec.get("findings") or [])[:15]:
                    if fnd.get("level") in ("error", "warn"):
                        lines.append(f"- [{fnd.get('level')}] {fnd.get('title')}: {fnd.get('detail')}")
                lines += ["", "## Hermes Cron"]
                for j in cron:
                    lines.append(f"- {j.get('name')}: {j.get('last_status')} streak={j.get('failure_streak')} done={j.get('completed')}")
                lines += ["", "## 告警摘要"]
                if not alerts:
                    lines.append("- （无）")
                for a in alerts[:25]:
                    lines.append(f"- [{a.get('level')}] {a.get('system')}: {a.get('msg')}")
                lines += ["", "## 舰队状态"]
                for card in [
                    ("MiMo", (snap.get("mimo") or {}).get("kpi")),
                    ("Hermes", (snap.get("hermes") or {}).get("kpi")),
                    ("Codex", (snap.get("codex") or {}).get("kpi")),
                    ("Llama", (snap.get("ollama") or {}).get("status")),
                    ("WorkBuddy", (snap.get("workbuddy") or {}).get("status")),
                    ("Trae", (snap.get("trae") or {}).get("status")),
                ]:
                    lines.append(f"- {card[0]}: {card[1]}")
                fp.write_text("\n".join(lines), encoding="utf-8")
                self._send(
                    200,
                    json.dumps({"ok": True, "path": str(fp)}, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)}).encode("utf-8"), "application/json; charset=utf-8")
            return
        if path == "/api/export-task":
            # 生成可交给 Agent 的任务单文件，并返回路径
            try:
                snap = get_snapshot(force=False)
                alerts = snap.get("alerts") or []
                sec = snap.get("security") or {}
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                task_dir = ROOT / "tasks"
                task_dir.mkdir(exist_ok=True)
                fp = task_dir / f"agent-task_{ts}.md"
                lines = [
                    "# Agent 运维任务单",
                    "",
                    f"- 生成：{snap.get('generated_at')}",
                    f"- 安全分：{sec.get('score')}（err {sec.get('errors')} / warn {sec.get('warns')}）",
                    "",
                    "## 执行说明",
                    "1. 按 severity 处理：error → warn → info",
                    "2. 每条输出：根因 / 动作 / 结果",
                    "3. 改配置前先说明风险",
                    "",
                    "## 任务清单",
                ]
                for i, a in enumerate(alerts, 1):
                    lines += [
                        f"### {i}. [{a.get('level')}] {a.get('system')}",
                        f"- {a.get('msg')}",
                        "- [ ] 排查",
                        "- [ ] 修复",
                        "- [ ] 验证",
                        "",
                    ]
                lines += ["## 安全发现"]
                for fnd in (sec.get("findings") or []):
                    if fnd.get("level") in ("error", "warn"):
                        lines.append(f"- [{fnd.get('level')}] {fnd.get('title')}: {fnd.get('detail')} → {fnd.get('action')}")
                fp.write_text("\n".join(lines), encoding="utf-8")
                body = json.dumps(
                    {"ok": True, "path": str(fp), "alerts": len(alerts)},
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            except Exception as e:
                self._send(
                    500,
                    json.dumps({"error": str(e)}).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
            return
        if path.startswith("/api/agent/"):
            agent_id = path[len("/api/agent/") :].strip().lower()
            # 详情切换禁止 force 全库重扫（会造成 UI 卡顿）；只用缓存快照
            try:
                detail = collect_agent_detail(agent_id)
                body = json.dumps(detail, ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except Exception as e:
                self._send(
                    500,
                    json.dumps({"error": str(e)}).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
            return
        if path == "/api/activity":
            q = self.path.split("?", 1)[-1] if "?" in self.path else ""
            win = "24h"
            for part in q.split("&"):
                if part.startswith("win="):
                    win = part.split("=", 1)[-1] or "24h"
            try:
                act = scan_activity(win)
                self._send(
                    200,
                    json.dumps(act, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
            except Exception as e:
                self._send(
                    500,
                    json.dumps({"error": str(e)}).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
            return
        if path.startswith("/api/session/"):
            sid = path[len("/api/session/") :].strip()
            try:
                detail = collect_session_detail(sid)
                body = json.dumps(detail, ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            except Exception as e:
                self._send(
                    500,
                    json.dumps({"error": str(e)}).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
            return
        if path == "/api/rt":
            try:
                w = watch_sources()
                snap = get_snapshot(force=False)
                body = json.dumps(
                    {
                        "watch": w,
                        "kpi": snap.get("kpi"),
                        "generated_at": snap.get("generated_at"),
                        "mode": "sse+adaptive-poll",
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)}).encode(), "application/json; charset=utf-8")
            return
        if path == "/api/stream":
            # 自适应 SSE：数据文件变更时 1s 推一次，否则 3–5s
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "keep-alive")
                origin = (self.headers.get("Origin") or "").strip()
                if _LOOPBACK_ORIGIN_RE.match(origin):
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Vary", "Origin")
                self.end_headers()
                deadline = time.time() + 900
                while time.time() < deadline:
                    w = watch_sources()
                    snap = get_snapshot(force=False)
                    kpi = snap.get("kpi") or {}
                    payload = {
                        "t": snap.get("generated_at"),
                        "kpi": kpi,
                        "alerts": len(snap.get("alerts") or []),
                        "gw": (snap.get("hermes") or {}).get("gateway", {}).get("state"),
                        "codex_active": (snap.get("codex") or {}).get("kpi", {}).get("active_execs"),
                        "mimo_recent": (snap.get("mimo") or {}).get("kpi", {}).get("recent_15m"),
                        "workbuddy": (snap.get("workbuddy") or {}).get("status"),
                        "trae": (snap.get("trae") or {}).get("status"),
                        "watch_burst": w.get("burst"),
                        "watch_changed": w.get("changed"),
                        "rt": True,
                    }
                    body = "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
                    self.wfile.write(body.encode("utf-8"))
                    self.wfile.flush()
                    time.sleep(1 if w.get("burst") else 4)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except Exception:
                pass
            return
        if path.startswith("/api/"):
            body = json.dumps({"error": "not found", "path": path}, ensure_ascii=False).encode("utf-8")
            self._send(404, body, "application/json; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_OPTIONS(self) -> None:  # noqa: N802
        # 写端点跨源预检：仅反射回环 Origin；非回环预检不返回 CORS 头，浏览器即阻止跨源写。
        origin = (self.headers.get("Origin") or "").strip()
        if _LOOPBACK_ORIGIN_RE.match(origin):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Fleet-Token")
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Vary", "Origin")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._send(403, b"forbidden", "text/plain; charset=utf-8")

    def do_POST(self) -> None:  # noqa: N802
        try:
            self._do_post()
        except Exception:
            try:
                self._send(
                    500,
                    json.dumps({"error": "internal"}).encode(),
                    "application/json; charset=utf-8",
                )
            except Exception:
                pass

    def _do_post(self) -> None:
        path = self.path.split("?", 1)[0]
        if path != "/api/approve":
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        # 三重防护：令牌 + 回环 Origin + 危险操作二次确认
        origin = (self.headers.get("Origin") or "").strip()
        if origin and not _LOOPBACK_ORIGIN_RE.match(origin):
            self._send(403, b"forbidden", "text/plain; charset=utf-8")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if not 0 < length <= 8192:
            self._send(400, b"bad request", "text/plain; charset=utf-8")
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self._send(400, b"invalid json", "text/plain; charset=utf-8")
            return
        if not isinstance(body, dict):
            self._send(400, b"invalid json", "text/plain; charset=utf-8")
            return
        # 令牌：优先 Cookie（HttpOnly+SameSite=Strict，同源自动携带），
        # 其次头部 X-Fleet-Token / body.token（curl 与测试兼容）。三者均不返回。
        token = ""
        cookie = self.headers.get("Cookie") or ""
        m = re.search(r"(?:^|;\s*)fleet_token=([^;]+)", cookie)
        if m:
            token = m.group(1).strip()
        if not token:
            token = (self.headers.get("X-Fleet-Token") or "").strip() or str(body.get("token") or "")
        if not token or not secrets.compare_digest(token, CONTROL_TOKEN):
            self._send(403, json.dumps({"error": "unauthorized"}, ensure_ascii=False).encode(),
                       "application/json; charset=utf-8")
            return
        choice = str(body.get("choice") or "")
        session_id = str(body.get("session_id") or "").strip()
        request_id = str(body.get("request_id") or "").strip() or None
        if not session_id:
            self._send(400, json.dumps({"error": "session_id required"}, ensure_ascii=False).encode(),
                       "application/json; charset=utf-8")
            return
        if choice not in ("once", "session", "always", "deny"):
            self._send(400, json.dumps({"error": "invalid choice"}, ensure_ascii=False).encode(),
                       "application/json; charset=utf-8")
            return
        # 二次确认：批准方向（once/session/always）须带 confirm="approve"；deny 为安全方向，仅令牌即可
        if choice != "deny" and str(body.get("confirm") or "") != "approve":
            self._send(
                409,
                json.dumps({"error": "二次确认未通过，请重试"}, ensure_ascii=False).encode(),
                "application/json; charset=utf-8",
            )
            return
        try:
            import hermes_control

            result = hermes_control.respond(session_id, choice, request_id)
        except Exception as e:
            self._send(
                500,
                json.dumps({"error": f"{type(e).__name__}: {e}"}, ensure_ascii=False).encode(),
                "application/json; charset=utf-8",
            )
            return
        if isinstance(result, dict) and result.get("_error"):
            self._send(
                502,
                json.dumps({"error": result["_error"], "ok": False}, ensure_ascii=False).encode(),
                "application/json; charset=utf-8",
            )
            return
        # 写成功后失效待审批队列缓存：下一份快照（前端会 force 刷新）立即重扫，
        # 避免刚批准/拒绝的项在 30s 节流窗口内仍显示为待审批。
        with _approvals_control_lock:
            _approvals_control_cache["ts"] = 0.0
            _approvals_control_cache["data"] = None
        self._send(
            200,
            json.dumps({"ok": True, "choice": choice, **({"result": result} if result else {})},
                       ensure_ascii=False).encode(),
            "application/json; charset=utf-8",
        )


class FleetHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def handle_error(self, request, client_address):  # noqa: A003
        # 浏览器刷新/超时会触发 10053/10054，不是服务错误；静默吞掉预期的
        # 连接类异常，其余仍走默认打印。注意必须挂在 SERVER 类上——框架从
        # process_request_thread 调 self.handle_error，Handler 的同名方法是死代码。
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError)):
            return
        try:
            super().handle_error(request, client_address)
        except Exception:
            pass


# 仅允许本机回环来源（任意端口）作为 CORS 反射目标。
_LOOPBACK_ORIGIN_RE = re.compile(r"^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$", re.I)


class DualStackV6Server(FleetHTTPServer):
    """IPv6 监听并允许双栈，使 http://localhost 与 http://[::1] 均可达。"""

    address_family = socket.AF_INET6
    # Windows 上 SO_REUSEADDR 会让多实例同时绑同一端口，禁止复用
    allow_reuse_address = False

    def server_bind(self) -> None:
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except OSError:
            pass
        super().server_bind()


def _pulse_alive(timeout: float = 1.2) -> bool:
    """探测是否已有实例在提供 /api/pulse。"""
    for host in ("127.0.0.1", "localhost", "[::1]"):
        try:
            url = f"http://{host}:{PORT}/api/pulse"
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            continue
    return False


def _init_forensics() -> None:
    """崩溃取证：stdout/stderr 落盘 + faulthandler（原生崩溃时倾倒各线程 Python 栈）."""
    try:
        sys.stdout = open(ROOT / "server.out.log", "a", encoding="utf-8", buffering=1)
        sys.stderr = open(ROOT / "server.err.log", "a", encoding="utf-8", buffering=1)
    except OSError:
        pass
    try:
        faulthandler.enable(file=sys.stderr, all_threads=True)
    except Exception:
        pass

    def _hook(exc_type, exc, tb):
        traceback.print_exception(exc_type, exc, tb, file=sys.stderr)

    sys.excepthook = _hook
    threading.excepthook = lambda args: _hook(args.exc_type, args.exc_value, args.exc_traceback)


def main() -> None:
    _init_forensics()
    if _pulse_alive():
        print(f"Agent Fleet already online on :{PORT}, exiting to keep single instance")
        raise SystemExit(0)

    print(f"Agent Fleet Monitor  http://127.0.0.1:{PORT}")
    print(f"                   or http://localhost:{PORT}")
    print(f"  snapshot: http://127.0.0.1:{PORT}/api/snapshot")
    print(f"  health:   http://127.0.0.1:{PORT}/api/health")

    # 先绑定监听、再同步预热首份快照：让 /api/live 立即可达（约 1–2s），
    # /api/ready 在预热完成前如实返回 ready=false（no_snapshot），而不是整段不可达。
    # 端口已被本实例独占（allow_reuse_address=False），预热期间不会有第二个实例抢占。
    servers: list[ThreadingHTTPServer] = []
    # IPv4 loopback
    try:
        s4 = FleetHTTPServer((HOST, PORT), Handler)
        s4.allow_reuse_address = False
        servers.append(s4)
        threading.Thread(target=s4.serve_forever, daemon=True).start()
        print(f"  listening {HOST}:{PORT}")
    except Exception as e:
        print("  IPv4 bind failed:", e)

    # IPv6 dual-stack（可选，localhost/::1）
    try:
        s6 = DualStackV6Server((HOST_V6, PORT), Handler)
        servers.append(s6)
        threading.Thread(target=s6.serve_forever, daemon=True).start()
        print(f"  listening [{HOST_V6}]:{PORT}")
    except Exception as e:
        print("  IPv6 bind skipped:", e)

    if not servers:
        raise SystemExit("no listener bound")

    try:
        get_snapshot(force=True)
        print("  warmup snapshot ok")
    except Exception as e:
        print("  warmup failed:", e)

    # 自驱刷新：无客户端时也保持快照新鲜，避免「活但陈旧」的假死状态。
    # 必须在预热完成后再启动：预热期间它每 20s 会把 generation 往上顶，
    # 使预热扫描结果因「代次不匹配」被丢弃，导致永远 no_snapshot。
    threading.Thread(target=_periodic_refresh_loop, daemon=True).start()

    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print("\nstopped")
        for s in servers:
            try:
                s.shutdown()
            except Exception:
                pass


if __name__ == "__main__":
    main()
