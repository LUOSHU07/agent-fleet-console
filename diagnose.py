# -*- coding: utf-8 -*-
"""Agent Fleet 状态诊断 CLI：一次性采集快照并输出摘要，不启动 HTTP 服务。

用法：
  python diagnose.py            # 人类可读摘要
  python diagnose.py --json     # 机器可读 JSON（供 agent / 脚本消费）
  python diagnose.py --full     # 附带全部告警、健康项与安全检查项

退出码：0 = 无 error 级告警/安全错误；1 = 存在 error；2 = 快照采集失败。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def build_summary(snap: dict) -> dict:
    health = snap.get("health") or []
    alerts = snap.get("alerts") or []
    sec = snap.get("security") or {}
    errors = [a for a in alerts if a.get("level") == "error"]
    warns = [a for a in alerts if a.get("level") == "warn"]
    tokens = (snap.get("tokens") or {}).get("kpi") or {}
    return {
        "generated_at": snap.get("generated_at"),
        "health": {
            "ok": sum(1 for c in health if c.get("ok")),
            "total": len(health),
            "failed": [c.get("name") for c in health if not c.get("ok")],
        },
        "alerts": {
            "errors": len(errors),
            "warns": len(warns),
            "top": [
                f"[{a.get('level')}] {a.get('system')}: {a.get('msg')}"
                for a in (errors + warns)[:10]
            ],
        },
        "security": {
            "score": sec.get("score"),
            "level": sec.get("level"),
            "errors": sec.get("errors"),
            "warns": sec.get("warns"),
        },
        "tokens_24h": {
            "in": tokens.get("in_24h"),
            "out": tokens.get("out_24h"),
            "total": tokens.get("total_24h"),
            "top_model": tokens.get("top_model"),
        },
        "processes": len(snap.get("processes") or []),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agent Fleet 一次性状态诊断")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.add_argument("--full", action="store_true", help="附带全部告警/健康/安全项")
    args = parser.parse_args(argv)
    try:
        import server_v3 as sv

        snap = sv.collect_snapshot()
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False))
        return 2

    summary = build_summary(snap)
    bad = summary["alerts"]["errors"] > 0 or (summary["security"].get("errors") or 0) > 0
    if args.json:
        out: dict = {"ok": not bad, "summary": summary}
        if args.full:
            out["alerts"] = snap.get("alerts")
            out["health"] = snap.get("health")
            out["security_findings"] = (snap.get("security") or {}).get("findings")
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        h = summary["health"]
        print(f"Agent Fleet 诊断 @ {summary['generated_at']}")
        print(f"  健康项: {h['ok']}/{h['total']}" + (f" 未通过: {', '.join(h['failed'])}" if h["failed"] else ""))
        print(f"  告警: error={summary['alerts']['errors']} warn={summary['alerts']['warns']}")
        for line in summary["alerts"]["top"]:
            print(f"    - {line}")
        s = summary["security"]
        print(f"  安全: score={s['score']} level={s['level']} errors={s['errors']} warns={s['warns']}")
        t = summary["tokens_24h"]
        print(f"  Token 24h: in={t['in']} out={t['out']} total={t['total']}")
        print(f"  进程数: {summary['processes']}")
        if args.full:
            for f in (snap.get("security") or {}).get("findings") or []:
                print(f"    [{f.get('level')}] {f.get('title')}: {f.get('detail')}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
