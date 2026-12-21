# -*- coding: utf-8 -*-
"""跨平台系统探测适配层：把进程 / ACL / 监听端口 / 命名管道的平台差异收在这里。

上层（server_v3.py、adapters.py、hermes_control.py）只调用本模块的稳定接口：
- Windows：PowerShell CIM / Get-Acl / Get-NetTCPConnection / 命名管道；
- POSIX（Linux/macOS）：ps / stat / ss 或 lsof；
- 探测失败抛出 RuntimeError 或返回空列表，由上层按原有降级语义处理，不打印密钥。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

IS_WINDOWS = os.name == "nt"

# 与 server_v3.list_processes 保持同一套默认匹配词
DEFAULT_PROCESS_PATTERN = (
    "node|python|ollama|Xiaomi MiMo|Codex|ChatGPT|WorkBuddy|Trae|TRAE|llama|claude|"
    "gemini|cursor|aider|opencode|windsurf|cline|goose|copilot|devin|crush|scix|folia"
)

_ADDR_PORT_RE = re.compile(
    r"^(?:\[(?P<v6>[0-9a-fA-F:]+)\]|(?P<v4>[^\s:]*)):(?P<port>\d+)$"
)
_SS_LOCAL_RE = re.compile(
    r"^(?:\[(?P<v6>[0-9a-fA-F:]+)\]|(?P<v4>[^\s:]*)):(?P<port>\d+)$"
)


def is_windows() -> bool:
    return IS_WINDOWS


def platform_info() -> dict:
    return {"windows": IS_WINDOWS, "os_name": os.name, "path_sep": os.sep}


def _run(cmd: list[str], timeout: float = 15.0) -> tuple[int, str, str]:
    """执行子进程并返回 (退出码, stdout, stderr)；异常也折叠成 (1, '', 错误)。"""
    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return r.returncode, r.stdout or "", r.stderr or ""
    except Exception as e:  # noqa: BLE001
        return 1, "", str(e)


# ---------------- 进程 ----------------

def _to_float(s: str, default: float = 0.0) -> float:
    try:
        return float(s)
    except (TypeError, ValueError):
        return default


def _parse_ps_output(text: str, pattern: str) -> list[dict]:
    """解析 `ps -eo pid=,pcpu=,rss=,lstart=,args=` 输出为统一进程字典。"""
    pat = re.compile(pattern, re.IGNORECASE)
    rows: list[dict] = []
    for line in text.splitlines():
        parts = line.strip().split(None, 8)
        if len(parts) < 9:
            continue
        pid, pcpu, rss, dow, mon, day, clock, year, args = parts
        if not pid.isdigit() or not pat.search(args):
            continue
        exe = os.path.basename(args.split(None, 1)[0]) if args else ""
        rows.append(
            {
                "Id": int(pid),
                "ProcessName": exe,
                "CPU": _to_float(pcpu),
                "WorkingSet64": int(rss) * 1024 if rss.isdigit() else 0,
                "StartTime": f"{dow} {mon} {day} {clock} {year}",
                "CommandLine": args,
            }
        )
    return rows


def list_processes_raw(
    pattern: str = DEFAULT_PROCESS_PATTERN, timeout: float = 20.0
) -> list[dict]:
    """返回统一字段的进程列表（Id/ProcessName/CPU/WorkingSet64/StartTime/CommandLine）。

    Windows 用 Get-CimInstance Win32_Process；POSIX 用 ps。失败抛 RuntimeError。
    """
    if IS_WINDOWS:
        safe = pattern.replace("'", "''")
        ps = (
            "$ErrorActionPreference='SilentlyContinue';"
            "Get-CimInstance Win32_Process | Where-Object { "
            f"$_.Name -match '{safe}' "
            "} | ForEach-Object {"
            "  [pscustomobject]@{"
            "    Id=$_.ProcessId; ProcessName=$_.Name; MainWindowTitle='';"
            "    CPU=[math]::Round((($_.UserModeTime+$_.KernelModeTime)/1e7),2);"
            "    WorkingSet64=$_.WorkingSetSize; StartTime=$_.CreationDate;"
            "    CommandLine=$_.CommandLine"
            "  }"
            "} | ConvertTo-Json -Depth 3 -Compress"
        )
        code, out, err = _run(["powershell", "-NoProfile", "-Command", ps], timeout)
        if code != 0 and not out.strip():
            raise RuntimeError(err.strip() or f"powershell exit {code}")
        raw = out.strip()
        if not raw:
            return []
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        return data

    last_err = ""
    for args in (
        ["ps", "-eo", "pid=,pcpu=,rss=,lstart=,args="],
        ["ps", "-axo", "pid=,pcpu=,rss=,lstart=,args="],
    ):
        code, out, err = _run(args, timeout)
        if code == 0:
            return _parse_ps_output(out, pattern)
        last_err = err.strip() or f"ps exit {code}"
    raise RuntimeError(last_err or "ps failed")


def scan_process_watch(name_pattern: str = "python", timeout: float = 8.0) -> list[dict]:
    """按进程名/命令行正则筛选进程（供 adapters.adapter_process_watch 使用）。"""
    return list_processes_raw(name_pattern or DEFAULT_PROCESS_PATTERN, timeout=timeout)


# ---------------- 文件 ACL ----------------

def file_acl_issues(paths: list[str | Path], timeout: float = 8.0) -> list[dict]:
    """检查敏感文件权限是否过宽，返回 [{"file": 文件名, "bad": 原因}]。

    Windows：Everyone / Authenticated Users / BUILTIN\\Users 具写权限；
    POSIX：同组或其他用户有任何权限（mode & 0o077）。
    """
    if IS_WINDOWS:
        quoted = ",".join("'" + str(p).replace("'", "''") + "'" for p in paths)
        if not quoted:
            return []
        ps = (
            "$paths=@(" + quoted + ");"
            "$out=@(); foreach($p in $paths){ if(Test-Path -LiteralPath $p){"
            "  $acl=Get-Acl -LiteralPath $p; $bad=@();"
            "  foreach($a in $acl.Access){"
            "    $id=[string]$a.IdentityReference;"
            "    if($id -match 'Everyone|Authenticated Users|BUILTIN\\\\Users'){"
            "      if([string]$a.FileSystemRights -match 'FullControl|Modify|Write'){ $bad += $id }"
            "    }"
            "  }"
            "  if($bad.Count){ $out += [pscustomobject]@{file=(Split-Path $p -Leaf); bad=($bad -join ',')} }"
            "}}; if($out.Count){ $out | ConvertTo-Json -Compress }"
        )
        code, out, _ = _run(["powershell", "-NoProfile", "-Command", ps], timeout)
        raw = out.strip()
        if not raw:
            return []
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        return data

    issues: list[dict] = []
    for raw_path in paths:
        p = Path(raw_path)
        if not p.exists():
            continue
        try:
            mode = p.stat().st_mode & 0o777
        except OSError:
            continue
        if mode & 0o077:
            issues.append(
                {"file": p.name, "bad": f"mode {mode:o}（同组/其他用户可访问）"}
            )
    return issues


# ---------------- 监听端口 ----------------

def _parse_ss_output(text: str) -> list[dict]:
    """解析 `ss -ltnpH` 输出：State Recv-Q Send-Q Local:Port Peer:Port Process。"""
    rows: list[dict] = []
    for line in text.splitlines():
        toks = line.split()
        if len(toks) < 5:
            continue
        # ss 无表头时仍以状态词开头；兼容个别版本首列是 Netid
        local_idx = 3 if toks[0] in ("LISTEN", "LISTENING") else 2
        if local_idx >= len(toks):
            continue
        m = _SS_LOCAL_RE.match(toks[local_idx])
        if not m:
            continue
        m_pid = re.search(r"pid=(\d+)", line)
        rows.append(
            {
                "LocalAddress": m.group("v6") or m.group("v4") or "*",
                "LocalPort": int(m.group("port")),
                "OwningProcess": int(m_pid.group(1)) if m_pid else None,
            }
        )
    return rows


def _parse_lsof_output(text: str) -> list[dict]:
    """解析 `lsof -nP -iTCP -sTCP:LISTEN -F pcn` 输出。"""
    rows: list[dict] = []
    pid: int | None = None
    for line in text.splitlines():
        if line.startswith("p"):
            pid = int(line[1:]) if line[1:].isdigit() else None
        elif line.startswith("n"):
            m = _ADDR_PORT_RE.match(line[1:].strip())
            if m:
                rows.append(
                    {
                        "LocalAddress": m.group("v6") or m.group("v4") or "*",
                        "LocalPort": int(m.group("port")),
                        "OwningProcess": pid,
                    }
                )
    return rows


def list_listening_ports(timeout: float = 6.0) -> list[dict]:
    """返回 [{LocalAddress, LocalPort, OwningProcess}]，不区分平台。"""
    if IS_WINDOWS:
        ps = (
            "Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | "
            "Where-Object { $_.LocalAddress -in @('0.0.0.0','::','*') -or "
            "$_.LocalPort -in @(8644,9120,8787,11434) } | "
            "Select-Object LocalAddress,LocalPort,OwningProcess | ConvertTo-Json -Compress"
        )
        code, out, _ = _run(["powershell", "-NoProfile", "-Command", ps], timeout)
        raw = out.strip()
        if not raw:
            return []
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        return data

    code, out, _ = _run(["ss", "-ltnpH"], timeout)
    if code == 0:
        return _parse_ss_output(out)
    code, out, _ = _run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-F", "pcn"], timeout)
    if code == 0:
        return _parse_lsof_output(out)
    return []


# ---------------- Hermes 网关控制管道 ----------------

def gateway_pipe_path(home: str | Path) -> str:
    """Hermes 网关控制管道路径（Windows 命名管道；POSIX 仅占位，不可用）。"""
    h = hashlib.sha256(
        os.path.normcase(os.path.abspath(str(home))).encode("utf-8")
    ).hexdigest()[:16]
    if IS_WINDOWS:
        return rf"\\.\pipe\hermes-gateway-{h}"
    return f"/tmp/hermes-gateway-{h}.sock"


def pipe_transport_supported() -> bool:
    return IS_WINDOWS
