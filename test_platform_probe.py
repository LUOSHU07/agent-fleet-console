# -*- coding: utf-8 -*-
"""platform_probe 跨平台探测适配层单测（不依赖真实浏览器/Agent）。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import platform_probe as pp


def test_parse_ps_output_filters_and_normalizes():
    text = (
        "  123  1.5 20480 Mon Dec 21 10:00:00 2026 python server_v3.py\n"
        "  456  0.0  1024 Mon Dec 21 09:00:00 2026 bash -lc echo hi\n"
        "garbage line\n"
    )
    rows = pp._parse_ps_output(text, "python|node")
    assert len(rows) == 1, rows
    r = rows[0]
    assert r["Id"] == 123 and r["ProcessName"] == "python"
    assert r["CPU"] == 1.5 and r["WorkingSet64"] == 20480 * 1024
    assert "2026" in r["StartTime"]


def test_parse_ss_output():
    text = (
        'LISTEN 0 4096 127.0.0.1:8787 0.0.0.0:* users:(("python3",pid=1234,fd=3))\n'
        'LISTEN 0 128 [::]:9120 [::]:* users:(("node",pid=99,fd=7))\n'
    )
    rows = pp._parse_ss_output(text)
    assert rows[0] == {"LocalAddress": "127.0.0.1", "LocalPort": 8787, "OwningProcess": 1234}, rows
    assert rows[1]["LocalAddress"] == "::" and rows[1]["LocalPort"] == 9120, rows


def test_parse_lsof_output():
    text = "p4242\ncpython3\nn127.0.0.1:8787\nn*:9120\n"
    rows = pp._parse_lsof_output(text)
    assert rows == [
        {"LocalAddress": "127.0.0.1", "LocalPort": 8787, "OwningProcess": 4242},
        {"LocalAddress": "*", "LocalPort": 9120, "OwningProcess": 4242},
    ], rows


def test_gateway_pipe_path_is_stable_and_platform_aware():
    p1 = pp.gateway_pipe_path(Path("D:/Agent"))
    p2 = pp.gateway_pipe_path(Path("D:/Agent"))
    assert p1 == p2 and "hermes-gateway-" in p1
    if os.name == "nt":
        assert p1.startswith("\\\\.\\pipe\\"), p1
    assert pp.pipe_transport_supported() == pp.is_windows()


def test_file_acl_issues_posix_mode(monkeypatch=None):
    # 在 POSIX 分支下验证权限过宽判定；Windows 上仅验证不抛异常
    with tempfile.TemporaryDirectory() as td:
        f = Path(td) / "secret.env"
        f.write_text("api_key=x", encoding="utf-8")
        res = pp.file_acl_issues([f])
        assert isinstance(res, list)
        if os.name != "nt":
            os.chmod(f, 0o600)
            assert pp.file_acl_issues([f]) == []
            os.chmod(f, 0o644)
            assert any(i["file"] == "secret.env" for i in pp.file_acl_issues([f]))


def test_live_probes_return_lists():
    procs = pp.list_processes_raw("python", timeout=20)
    assert isinstance(procs, list)
    ports = pp.list_listening_ports(timeout=6)
    assert isinstance(ports, list)


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"[ OK ] {t.__name__}")
        except AssertionError as e:
            print(f"[FAIL] {t.__name__}: {e}")
            failed += 1
        except Exception as e:  # noqa: BLE001
            print(f"[ERR ] {t.__name__}: {type(e).__name__}: {e}")
            failed += 1
    print(f"\n{len(tests) - failed} 通过 / {len(tests)} 项")
    sys.exit(1 if failed else 0)
