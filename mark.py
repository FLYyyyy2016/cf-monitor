#!/usr/bin/env python3
"""人工反馈闭环：遇到真实风控/好用/断连时一条命令回标到 work/monitor.db。

用法:
  ./mark.py bad <ip> --reason gemini|antigravity|dead [--hours 24] [--note "..."]
  ./mark.py good <ip> [--note "..."]
  ./mark.py pin <ip> [--note "..."]
  ./mark.py clear <ip>
  ./mark.py list
"""
from __future__ import annotations

import argparse
import time

import common as C
import monitor_db as DB


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    pb = sub.add_parser("bad")
    pb.add_argument("ip")
    pb.add_argument("--reason", choices=["gemini", "antigravity", "dead"], default="gemini")
    pb.add_argument("--hours", type=float, default=24.0, help="持续小时数（0=永久）")
    pb.add_argument("--note", default="")

    pg = sub.add_parser("good")
    pg.add_argument("ip")
    pg.add_argument("--note", default="")

    pp = sub.add_parser("pin")
    pp.add_argument("ip")
    pp.add_argument("--note", default="")

    pc = sub.add_parser("clear")
    pc.add_argument("ip")

    sub.add_parser("list")
    args = ap.parse_args()

    con = DB.connect()
    if args.cmd == "bad":
        tag = f"bad_{args.reason}"
        DB.set_manual(con, args.ip, tag, args.note, args.hours)
        con.commit()
        C.cprint(f"[+] 已标记 {args.ip} -> {tag}（有效期 {args.hours}h） {args.note}")
    elif args.cmd == "good":
        DB.set_manual(con, args.ip, "good", args.note, 0)
        con.commit()
        C.cprint(f"[+] 已标记 {args.ip} -> good {args.note}")
    elif args.cmd == "pin":
        DB.set_manual(con, args.ip, "pinned", args.note, 0)
        con.commit()
        C.cprint(f"[+] 已固定 {args.ip} -> pinned（不自动进 cooldown） {args.note}")
    elif args.cmd == "clear":
        DB.set_manual(con, args.ip, "", "cleared", 0)
        con.commit()
        C.cprint(f"[+] 已清除 {args.ip} 的人工标记")
    elif args.cmd == "list":
        rows = con.execute(
            "SELECT ip, tier, manual_tag, manual_until, manual_note, last_loc, last_colo "
            "FROM ips WHERE manual_tag != '' ORDER BY updated_at DESC"
        ).fetchall()
        if not rows:
            C.cprint("[i] 当前无人工标记。")
            return
        now = time.time()
        for r in rows:
            exp = "永久" if not r["manual_until"] else (
                f"剩 {(r['manual_until']-now)/3600:.1f}h" if r["manual_until"] > now else "已过期"
            )
            C.cprint(f"  {r['ip']:<16} {r['manual_tag']:<16} {exp:<10} "
                     f"tier={r['tier']:<6} {r['last_loc']}/{r['last_colo']}  {r['manual_note']}")


if __name__ == "__main__":
    main()
