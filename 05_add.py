#!/usr/bin/env python3
"""05 生成优选列表 ADD.txt（可直接粘到 EdgeTunnel 后台「优选 IP 列表」）。

标签格式: {ip}:443#风控{pct}%-{出口国}-{速度}M
排序: 风控% 升序 → 速度 降序。最后附一行「备用-直连域名」。
输出: work/ADD.txt、work/pick.txt（当前最推荐的单个 IP）
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import common as C


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(C.WORK, "ADD.txt"), help="输出文件")
    ap.add_argument("--top", type=int, default=0, help="只保留排序前 N 条（0=全部）")
    ap.add_argument("--zero-only", action="store_true", help="只保留风控 0%% 的 IP")
    ap.add_argument("--min-speed", type=float, default=0.1,
                    help="最低速度 MB/s（默认 0.1，0=不限；挡掉测速失败/0.0M 的）")
    ap.add_argument("--grades", default="A,B",
                    help="只保留这些 03 等级（默认 A,B；空=全部）")
    ap.add_argument("--min-avail", type=int, default=80,
                    help="最低新连接可用率%%（来自 03 的 availrate；默认 80，0=不限）")
    ap.add_argument("--with-backup", action="store_true",
                    help="末尾附「备用-直连域名」（默认加，--top/--zero-only 下不自动加）")
    args = ap.parse_args()

    mpath = os.path.join(C.WORK, "measurements.json")
    rpath = os.path.join(C.WORK, "risk_final.json")
    if not os.path.exists(mpath):
        sys.exit("[!] 缺 work/measurements.json，先跑 03_measure.py")
    meas = {r["ip"]: r for r in json.load(open(mpath, encoding="utf-8"))}
    risk = {}
    if os.path.exists(rpath):
        for row in json.load(open(rpath, encoding="utf-8")):
            risk[row[0]] = row[3]

    pool = json.load(open(os.path.join(C.WORK, "pool.json"), encoding="utf-8"))
    domains = [
        p.get("server")
        for p in (C.parse_profile(pool["profile_file"]).get("proxies") or [])
        if p.get("type") == "vless" and not str(p.get("server", "")).replace(".", "").isdigit()
    ]

    items = []
    want_g = {g.strip().upper() for g in args.grades.split(",") if g.strip()}
    for ip, m in meas.items():
        if m.get("exitcc") == "DEAD":
            continue   # 出口都测不出的不要
        if want_g and m.get("g", "").upper() not in want_g:
            continue
        if m.get("speed", 0) < args.min_speed:
            continue   # 测速失败/0.0M 的不要
        pct = risk.get(ip, round(m["hkrate"]))
        items.append(
            {
                "ip": ip,
                "pct": pct,
                "cc": m["exitcc"],
                "speed": m["speed"],
                "g": m["g"],
                "availrate": m.get("availrate", 100),
                "avail": m.get("avail", "-"),
                "label": f"风控{pct}%-{m['exitcc']}-{m['speed']}M",
            }
        )

    if args.min_avail > 0:
        kept = [x for x in items if x["availrate"] >= args.min_avail]
        dropped = [x for x in items if x["availrate"] < args.min_avail]
        if dropped:
            C.cprint(f"[i] 因可用率 < {args.min_avail}% 剔除 {len(dropped)} 个: "
                     + ", ".join(f"{x['ip']}({x['avail']})" for x in dropped[:10]))
        items = kept

    order = {"A": 0, "B": 1, "C": 2, "D": 3}
    items.sort(key=lambda x: (x["pct"], -x["availrate"], order.get(x["g"], 9), -x["speed"]))

    if args.zero_only:
        items = [x for x in items if x["pct"] == 0]
    if args.top > 0:
        items = items[: args.top]

    lines = [f"{x['ip']}:443#{x['label']}" for x in items]
    if args.with_backup or not (args.zero_only or args.top):
        for d in domains:
            if d:
                lines.append(f"{d}:443#备用-直连域名")

    out = args.out
    open(out, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    if lines:
        open(os.path.join(C.WORK, "pick.txt"), "w", encoding="utf-8").write(lines[0] + "\n")

    C.cprint(f"[+] 写入 {out}（{len(lines)} 行）")
    C.cprint("--- 前 8 条 ---")
    for l in lines[:8]:
        C.cprint("  " + l)
    C.cprint(f"[+] 最推荐: {lines[0]}")
    C.cprint("[i] 粘到 EdgeTunnel 后台优选 IP 列表后，订阅 180s 自动更新；")
    C.cprint("    想立刻生效可跑 ./06_apply.py --write 直接改本地 profile。")


if __name__ == "__main__":
    main()
