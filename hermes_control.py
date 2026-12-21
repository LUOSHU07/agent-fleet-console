# -*- coding: utf-8 -*-
"""Hermes 网关审批控制客户端（复刻 CLI 附加协议：控制管道 + WebSocket + JSON-RPC）。

只做两件事：
1. pending()   —— 读待审批队列（approval.pending，只读安全）
2. respond()   —— 批准/拒绝（approval.respond，写操作，需本地令牌 + 二次确认）

协议链路（本机 Hermes = `hermes_cli.main gateway run`）：
  identify（控制管道，公开）→ instance_id/profile_id/api_origin
  session-ticket（控制管道，需同用户 SID）→ 单次票据（30s TTL）
  WebSocket ws://<api_origin>/api/ws（子协议 hermes-gateway-v1 + hermes-gateway-ticket.<ticket>）
  JSON-RPC 2.0 {jsonrpc,id,method,params}

安全约束：票据与 API_SERVER_KEY 绝不落日志、绝不进快照、绝不返回前端。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

_HOME = Path(os.environ.get("HERMES_HOME", "D:/Agent"))
_GATEWAY_PROTOCOL = "hermes-gateway-v1"
_TICKET_PREFIX = "hermes-gateway-ticket."
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

# Windows 命名管道创建参数
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_FILE_FLAG_OVERLAPPED = 0x40000000
_SQOS = 0x00100000 | 0x00010000  # SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION

_identify_cache: dict[str, Any] = {"ts": 0.0, "result": None}
_identify_lock = threading.Lock()
# identify 结果进程内缓存上限：超过则重新 identify。网关重启会更换 instance_id/api_origin，
# 旧缓存会导致 session-ticket 报 "stale runtime instance"；_mint_ticket 里另有失败重试兜底。
_IDENTIFY_TTL = 120.0


def _pipe_name(home: Path) -> str:
    """控制管道路径（Windows 命名管道；POSIX 由 platform_probe 返回占位路径）。"""
    try:
        import platform_probe

        return platform_probe.gateway_pipe_path(home)
    except Exception:
        h = hashlib.sha256(os.path.normcase(os.path.abspath(home)).encode("utf-8")).hexdigest()[:16]
        return rf"\\.\pipe\hermes-gateway-{h}"


def _pipe_exchange(verb: str, params: dict[str, Any] | None = None, timeout: float = 5.0) -> dict[str, Any]:
    """控制管道一问一答（一个 JSON 行进、一个 JSON 行出）。失败返回 {"_error": ...}，绝不抛异常。"""
    try:
        import platform_probe

        if not platform_probe.pipe_transport_supported():
            return {"_error": "Hermes gateway 控制管道（命名管道）仅支持 Windows，当前平台不可用"}
    except Exception:
        pass
    try:
        import _winapi
    except ImportError as e:
        return {"_error": f"_winapi unavailable: {e}"}
    request = json.dumps(
        {"protocol": 1, "id": 1, "verb": verb, **({"params": params} if params else {})}
    ).encode() + b"\n"
    try:
        handle = _winapi.CreateFile(
            _pipe_name(_HOME), _GENERIC_READ | _GENERIC_WRITE, 0, 0, _OPEN_EXISTING,
            _FILE_FLAG_OVERLAPPED | _SQOS, 0,
        )
    except OSError as e:
        return {"_error": f"pipe open failed: {e}"}
    try:
        ov, _ = _winapi.WriteFile(handle, request, True)
        _winapi.WaitForSingleObject(ov.event, int(timeout * 1000))
        sent, err = ov.GetOverlappedResult(False)
        if err or sent != len(request):
            return {"_error": f"pipe write failed err={err}"}
        data = bytearray()
        deadline = time.monotonic() + timeout
        while b"\n" not in data:
            ov, _ = _winapi.ReadFile(handle, 4096, True)
            remain = max(1, int((deadline - time.monotonic()) * 1000))
            _winapi.WaitForSingleObject(ov.event, remain)
            n, err = ov.GetOverlappedResult(False)
            if err or n == 0:
                break
            data.extend(ov.getbuffer()[:n])
        return json.loads(bytes(data).decode("utf-8", "replace").split("\n", 1)[0])
    except Exception as e:
        return {"_error": f"{type(e).__name__}: {e}"}
    finally:
        try:
            _winapi.CloseHandle(handle)
        except Exception:
            pass


def _identify(refresh: bool = False) -> dict[str, Any]:
    """identify 控制动词：instance_id / profile_id / api_origin。结果缓存（进程内，带 TTL）。"""
    with _identify_lock:
        now = time.time()
        cached = _identify_cache.get("result")
        if not refresh and cached and (now - _identify_cache.get("ts", 0.0)) < _IDENTIFY_TTL:
            return cached
        resp = _pipe_exchange("identify")
        if resp.get("ok") is not True or not isinstance(resp.get("result"), dict):
            _identify_cache["ts"] = 0.0
            _identify_cache["result"] = None
            return {"_error": resp.get("error") or "identify failed"}
        result = resp["result"]
        profiles = result.get("served_profiles") or []
        if not profiles or not isinstance(profiles[0], dict):
            _identify_cache["ts"] = 0.0
            _identify_cache["result"] = None
            return {"_error": "no served_profiles"}
        result["_profile_id"] = profiles[0].get("profile_id") or str(_HOME)
        _identify_cache["ts"] = now
        _identify_cache["result"] = result
        return result


def _mint_ticket() -> dict[str, Any]:
    """为一次 WebSocket 拨号铸造单次票据（30s TTL）。返回 {"ticket": ...} 或 {"_error": ...}。

    网关重启后 instance_id 会变化，进程内缓存的旧 identify 铸票会报 "stale runtime
    instance"。此时强制刷新 identify 并重试一次，避免控制台在网关重启后永久失效。
    """
    ident = _identify()
    if "_error" in ident:
        return ident
    resp = _pipe_exchange(
        "session-ticket",
        {"profile_id": ident["_profile_id"], "instance_id": ident["instance_id"], "purpose": "interactive"},
    )
    if resp.get("ok") is True and isinstance(resp.get("result"), dict) and resp["result"].get("ticket"):
        return {"ticket": resp["result"]["ticket"]}
    first_error = resp.get("error") or "session-ticket failed"
    # 铸票失败（大概率是网关重启致 instance_id 陈旧）→ 刷新 identify 重试一次
    ident2 = _identify(refresh=True)
    if "_error" in ident2:
        return {"_error": first_error}
    resp2 = _pipe_exchange(
        "session-ticket",
        {"profile_id": ident2["_profile_id"], "instance_id": ident2["instance_id"], "purpose": "interactive"},
    )
    if resp2.get("ok") is True and isinstance(resp2.get("result"), dict) and resp2["result"].get("ticket"):
        return {"ticket": resp2["result"]["ticket"]}
    return {"_error": resp2.get("error") or first_error}


def _ws_connect(url: str, ticket: str, timeout: float = 8.0):
    """最小 WebSocket 客户端（stdlib）：握手 + 帧编解码。返回 socket。"""
    p = urlparse(url)
    host, port = p.hostname, p.port or 80
    path = (p.path or "/") + (("?" + p.query) if p.query else "")
    sock = socket.create_connection((host, port), timeout=timeout)
    key = base64.b64encode(os.urandom(16)).decode()
    req = (
        f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
        f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
        f"Sec-WebSocket-Protocol: {_GATEWAY_PROTOCOL}, {_TICKET_PREFIX}{ticket}\r\n\r\n"
    ).encode()
    sock.sendall(req)
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:  # 对端在握手完成前关闭：不进入死循环
            raise RuntimeError("ws handshake closed by peer")
        buf += chunk
    head = buf.split(b"\r\n\r\n", 1)[0].decode("utf-8", "replace")
    accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
    if " 101 " not in head and not head.startswith("HTTP/1.1 101"):
        raise RuntimeError(f"ws handshake failed: {head.splitlines()[0] if head else '?'}")
    if f"Sec-WebSocket-Accept: {accept}" not in head:
        raise RuntimeError("ws handshake accept mismatch")
    sock.settimeout(timeout)
    return sock


def _ws_send_text(sock: socket.socket, text: str) -> None:
    payload = text.encode("utf-8")
    mask = os.urandom(4)
    n = len(payload)
    header = bytearray([0x81])
    if n < 126:
        header.append(0x80 | n)
    elif n < 65536:
        header.append(0x80 | 126)
        header += struct.pack(">H", n)
    else:
        header.append(0x80 | 127)
        header += struct.pack(">Q", n)
    header += mask
    sock.sendall(bytes(header) + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))


def _ws_recv_frame(sock: socket.socket):
    hdr = sock.recv(2)
    if len(hdr) < 2:
        return None, b""
    opcode = hdr[0] & 0x0F
    n = hdr[1] & 0x7F
    if n == 126:
        n = struct.unpack(">H", sock.recv(2))[0]
    elif n == 127:
        n = struct.unpack(">Q", sock.recv(8))[0]
    payload = b""
    while len(payload) < n:
        chunk = sock.recv(n - len(payload))
        if not chunk:
            break
        payload += chunk
    return opcode, payload


def _ws_rpc(method: str, params: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
    """一次 WebSocket JSON-RPC：铸票 → 拨号 → 请求 → 关闭。失败返回 {"_error": ...}。"""
    ticket_resp = _mint_ticket()
    if "_error" in ticket_resp:
        return ticket_resp
    ident = _identify()
    if "_error" in ident:
        return ident
    api_origin = ident.get("api_origin")
    if not isinstance(api_origin, str) or not api_origin.startswith("http"):
        return {"_error": f"invalid api_origin: {api_origin!r}"}
    url = api_origin.replace("http:", "ws:") + "/api/ws"
    sock = None
    try:
        sock = _ws_connect(url, ticket_resp["ticket"], timeout=timeout)
        _ws_send_text(sock, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}))
        while True:
            opcode, payload = _ws_recv_frame(sock)
            if opcode is None:
                # 对端关闭连接（EOF）：无更多帧可读
                return {"_error": "ws closed before response"}
            if opcode != 1 or not payload:
                continue
            try:
                msg = json.loads(payload.decode("utf-8", "replace"))
            except Exception:
                continue
            if msg.get("id") == 1 or "result" in msg or "error" in msg:
                return msg
    except Exception as e:
        return {"_error": f"{type(e).__name__}: {e}"}
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
    return {"_error": "no rpc response"}


def pending() -> dict[str, Any]:
    """读待审批队列：遍历活动会话的 approval.pending。返回 {"items": [...], "count": N} 或 {"_error": ...}。

    只读：不写任何状态。当前无活动会话时返回空列表（合法状态，不是错误）。
    """
    resp = _ws_rpc("session.active_list", {})
    if "_error" in resp:
        return resp
    result = resp.get("result") or {}
    sessions = result.get("sessions") or result.get("active") or []
    items: list[dict[str, Any]] = []
    for s in sessions if isinstance(sessions, list) else []:
        sid = s.get("id") or s.get("session_id") or ""
        if not sid:
            continue
        pr = _ws_rpc("approval.pending", {"session_id": sid})
        if "_error" in pr:
            continue
        approvals = (pr.get("result") or {}).get("approvals") or []
        for a in approvals if isinstance(approvals, list) else []:
            command = (a.get("command") or "").strip()
            description = (a.get("description") or "").strip()
            items.append(
                {
                    "session_id": sid,
                    "session_title": s.get("title") or "",
                    "session_status": s.get("status") or "",
                    "model": s.get("model") or "",
                    "request_id": a.get("request_id") or "",
                    "command": command[:300],
                    "description": (description or command)[:300],
                    "tool_name": a.get("tool_name") or "",
                    "pattern_key": a.get("pattern_key") or "",
                    "choices": a.get("choices") or ["once", "session", "always", "deny"],
                }
            )
    return {"items": items, "count": len(items)}


def respond(session_id: str, choice: str, request_id: str | None = None) -> dict[str, Any]:
    """批准/拒绝：approval.respond {session_id, choice, request_id}。choice ∈ once|session|always|deny。"""
    if choice not in ("once", "session", "always", "deny"):
        return {"_error": f"invalid choice: {choice!r}"}
    params: dict[str, Any] = {"session_id": session_id, "choice": choice}
    if request_id:
        params["request_id"] = request_id
    resp = _ws_rpc("approval.respond", params)
    if "_error" in resp:
        return resp
    if resp.get("error"):
        return {"_error": json.dumps(resp["error"], ensure_ascii=False)[:200]}
    return {"ok": True, "resolved": (resp.get("result") or {}).get("resolved")}
