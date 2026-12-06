# -*- coding: utf-8 -*-
"""通用 Agent 数据适配层：把不同来源统一成 fleet 快照字段。

新机器/新 Agent 栈时：
1. 在 config.json 的 adapters 里声明 kind 与路径
2. 或注册自定义 adapter 函数

内置 kind:
- mimo   : SQLite mimocode.db（session/message/part/actor_registry）
- hermes : SQLite Hermes state.db（sessions/messages/session_model_usage）
- generic_sqlite : 用户自定义 SQL（见 config adapters[].queries）
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Callable


def _conn(ro_path: str) -> sqlite3.Connection | None:
    p = Path(ro_path)
    if not p.exists():
        return None
    try:
        c = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=8, check_same_thread=False)
        c.row_factory = sqlite3.Row
        return c
    except Exception:
        return None


def _query(db: str, sql: str, limit: int = 200) -> list[dict]:
    c = _conn(db)
    if not c:
        return []
    try:
        rows = c.execute(sql).fetchmany(limit)
        return [dict(r) for r in rows]
    except Exception:
        return []
    finally:
        try:
            c.close()
        except Exception:
            pass


def adapter_generic_sqlite(path: str, **cfg: Any) -> dict:
    """通用 SQLite：config 里给 sessions_sql / tools_sql 即可。"""
    sessions_sql = cfg.get(
        "sessions_sql",
        "SELECT id, title, time_created FROM session ORDER BY time_created DESC LIMIT 20",
    )
    tools_sql = cfg.get(
        "tools_sql",
        "SELECT COUNT(*) AS tools FROM part WHERE json_extract(data,'$.type')='tool'",
    )
    sessions = _query(path, sessions_sql)
    tools = _query(path, tools_sql)
    tool_n = 0
    if tools:
        tool_n = int(tools[0].get("tools") or tools[0].get("cnt") or 0)
    return {
        "kind": "generic_sqlite",
        "path": path,
        "status": "running" if sessions else "idle",
        "kpi": {"sessions": len(sessions), "tools": tool_n},
        "sessions": sessions[:15],
        "sessions_sql": sessions_sql,
    }


def adapter_process_watch(name_pattern: str = "python", **cfg: Any) -> dict:
    """进程型 Agent：只看进程是否在跑。"""
    import re
    import subprocess

    try:
        r = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"Get-Process | Where-Object {{ $_.ProcessName -match '{name_pattern}' }} | "
                "Select-Object Id,ProcessName,CPU,WorkingSet64 | ConvertTo-Json -Compress",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
        )
        raw = (r.stdout or "").strip()
        data = json.loads(raw) if raw else []
        if isinstance(data, dict):
            data = [data]
        mem = sum((p.get("WorkingSet64") or 0) for p in data) / 1024 / 1024
        return {
            "kind": "process",
            "pattern": name_pattern,
            "status": "running" if data else "idle",
            "kpi": {"procs": len(data), "mem_mb": round(mem, 1)},
            "processes": data[:20],
        }
    except Exception as e:
        return {"kind": "process", "status": "unknown", "error": str(e), "kpi": {}}


ADAPTERS: dict[str, Callable[..., dict]] = {
    "generic_sqlite": adapter_generic_sqlite,
    "process": adapter_process_watch,
}


def run_adapters(cfg: dict[str, Any], discovered: dict[str, str]) -> dict[str, dict]:
    """执行 config.adapters 列表，返回 name -> result."""
    out: dict[str, dict] = {}
    for item in cfg.get("adapters") or []:
        name = item.get("name") or item.get("kind") or "adapter"
        kind = item.get("kind") or "generic_sqlite"
        path = item.get("path") or discovered.get(item.get("path_key") or "")
        fn = ADAPTERS.get(kind)
        if not fn:
            out[name] = {"kind": kind, "status": "unknown", "error": f"unknown adapter kind {kind}"}
            continue
        kwargs = {k: v for k, v in item.items() if k not in ("name", "kind", "path", "path_key")}
        try:
            if kind == "generic_sqlite":
                out[name] = fn(path or "", **kwargs)
            else:
                out[name] = fn(**kwargs)
            out[name]["name"] = name
        except Exception as e:
            out[name] = {"name": name, "kind": kind, "status": "error", "error": str(e)}
    return out


def describe_discovery(discovered: dict[str, str], cfg_paths: dict[str, Any]) -> list[dict]:
    rows = []
    for key, val in discovered.items():
        p = Path(val)
        rows.append(
            {
                "key": key,
                "path": val,
                "exists": p.exists(),
                "from_config": bool(cfg_paths.get(key)),
                "size": p.stat().st_size if p.exists() and p.is_file() else None,
            }
        )
    return rows
