#!/usr/bin/env python3
"""04 突发风控测试：模拟真人突然大量请求，检测 Google 送中（sorry/429）概率。

每轮: 10 并发 google 搜索 + 6 并发 gemini + 6 并发 google 首页 = 22，默认 2 轮 = 44。
输出:
  work/risk.json       逐 IP 明细 [{ip: {search:[], gemini:[], home:[]}}]
  work/risk_final.json [[ip, "总RISK/44", "搜索RISK/20", pct], ...]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

import common as C


async def burst(port: int, rounds: int) -> dict:
    out = {"search": [], "gemini": [], "home": []}
    for r in range(rounds):
        s = await asyncio.gather(
            *[C._acurl(port, C.GOOGLE_SEARCH.format(q=f"r{r}q{i}")) for i in range(10)]
        )
        out["search"] += [C.classify(x[0]) for x in s]
        g = await asyncio.gather(*[C._acurl(port, C.GEMINI) for _ in range(6)])
        out["gemini"] += [C.classify(x[0]) for x in g]
        h = await asyncio.gather(*[C._acurl(port, C.GOOGLE_HOME) for _ in range(6)])
        out["home"] += [C.classify(x[0]) for x in h]
        await asyncio.sleep(0.5)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ips", nargs="*")
    ap.add_argument("--rounds", type=int, default=2, help="轮数（每轮 22 个请求）")
    ap.add_argument("--in", dest="infile", default=os.path.join(C.WORK, "pool.json"))
    ap.add_argument("--only-grades", default="",
                    help="只测 work/measurements.json 里这些等级（如 A,B；空=全部）")
    args = ap.parse_args()

    pool = json.load(open(args.infile, encoding="utf-8"))
    tpl = pool["template"]
    ips = args.ips or [c["ip"] for c in pool["candidates"]]
    if args.only_grades:
        want = {g.strip().upper() for g in args.only_grades.split(",") if g.strip()}
        mfile = os.path.join(C.WORK, "measurements.json")
        if os.path.exists(mfile):
            keep = {r["ip"] for r in json.load(open(mfile, encoding="utf-8"))
                    if r.get("g", "").upper() in want}
            before = len(ips)
            ips = [ip for ip in ips if ip in keep]
            C.cprint(f"[i] 只测等级 {sorted(want)}: {before} -> {len(ips)} 个")
    if not ips:
        sys.exit("[!] 候选池为空，先跑 01_pool.py")

    detail, rows = {}, []
    C.cprint(f"[*] 突发风控 {len(ips)} 个 IP，每个 {args.rounds} 轮（每轮 10 搜索+6 gemini+6 首页）")
    with C.temp_mihomo(tpl, ips) as ports:
        for i, ip in enumerate(ips, 1):
            d = asyncio.run(burst(ports[ip], args.rounds))
            detail[ip] = d
            all_v = d["search"] + d["gemini"] + d["home"]
            risk = all_v.count("RISK")
            srisk = d["search"].count("RISK")
            pct = round(risk * 100.0 / max(len(all_v), 1))
            rows.append([ip, f"{risk}/{len(all_v)}", f"{srisk}/{len(d['search'])}", pct])
            C.cprint(f"  [{i}/{len(ips)}] {ip:<16} RISK {risk}/{len(all_v)} ({pct}%)  搜索 {srisk}/{len(d['search'])}")

    rows.sort(key=lambda r: (r[3], r[0]))
    json.dump(detail, open(os.path.join(C.WORK, "risk.json"), "w", encoding="utf-8"), ensure_ascii=False)
    json.dump(rows, open(os.path.join(C.WORK, "risk_final.json"), "w", encoding="utf-8"), ensure_ascii=False)
    C.cprint("\n  IP                风控     搜索      百分比")
    for r in rows:
        C.cprint(f"  {r[0]:<16} {r[1]:<8} {r[2]:<9} {r[3]}%")
    C.cprint(f"[+] 写入 work/risk.json, work/risk_final.json")


if __name__ == "__main__":
    main()
