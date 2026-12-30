#!/usr/bin/env python3
"""03 采集测量：给每个候选 IP 起一个临时 mixed 端口，测出口国 / 送中率 / 丢包 / 速度，并分级。

分级规则：
  D : 出口香港 / 新连接可用率 < 40%（TCP 都时通时断，直接废）
  A : 送中率 0% 且 dead == 0 且 可用率 >= 80%
  B : 送中率 <= 25% 且 dead <= 1 且 可用率 >= 60%
  C : 其余

可用率 availrate = 新开连接单发 gstatic generate_204（5s 超时）成功数/采样数，
和 Clash Verge 界面「测速」同口径 —— 之前只测 1 次导致 1/4 成功的 IP 混进优选。

输出 work/measurements.json（字段与旧文件一致）:
  ip, exitcc, exitcnt, hk, hkn, hkrate, ci, dead, ng, speed(MB/s), g
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time

import common as C

def grade(cc: str, hkrate: float, dead: int, availrate: float = 100.0) -> str:
    if cc in ("HK", "DEAD") or availrate < 40:
        return "D"   # 出口测不出（trace 全失败）也算废：说明连 CF 侧都不稳
    if hkrate == 0 and dead == 0 and availrate >= 80:
        return "A"
    if hkrate <= 25 and dead <= 1 and availrate >= 60:
        return "B"
    return "C"


async def measure_one(ip: str, port: int, ng: int, ntrace: int,
                      trace_conc: int = 6, avail_n: int = 6,
                      avail_timeout: float = 5.0, speed_rounds: int = 1,
                      avail_gap: float = 1.0) -> dict:
    # 1) 新连接可用率先跑（模拟 Clash Verge 单次测速：新连接、5s 超时、间隔 avail_gap 秒），
    #    0 次成功直接判 D，后面重活全跳过（省时间也少刷请求）
    av = await asyncio.to_thread(C.avail_probe, port, avail_n, avail_timeout,
                                 C.GSTATIC_204, avail_gap)
    availrate = av["rate"]

    # 2) 出口国
    sem = asyncio.Semaphore(max(1, trace_conc))
    n_tr = ntrace if availrate >= 40 else 1

    async def one_trace():
        async with sem:
            return await asyncio.to_thread(C.exit_loc, port, 10)

    tres = await asyncio.gather(*[one_trace() for _ in range(n_tr)])
    lat = [ms for _, ms in tres if _ != "DEAD"]
    locs = [cc for cc, _ in tres if cc != "DEAD"]
    exitcc = max(set(locs), key=locs.count) if locs else "DEAD"

    # 3) 送中率（可用率太低就不测了）
    hk = dead = 0
    n_g = 0
    hkrate = 0.0
    if availrate >= 40 and exitcc != "DEAD":
        n_g = ng
        res = await asyncio.gather(
            *[C._acurl(port, C.GOOGLE_SEARCH.format(q=f"t{i}")) for i in range(ng)]
        )
        verdicts = [C.classify(r[0]) for r in res]
        hk = verdicts.count("RISK")
        dead = sum(1 for v in verdicts if v == "TIMEOUT" or (v.isdigit() and v.startswith(("4", "5"))))
        hkrate = round(hk * 100.0 / ng, 2)

    # 4) 速度（可用率不够就不测速）
    sps = []
    if availrate >= 60 and exitcc != "DEAD":
        for _ in range(max(1, speed_rounds)):
            v = await asyncio.to_thread(C.speed_mbps, port, C.SPEED_URLS[0], 12, 1)
            if v:
                sps.append(v)
        sps.sort()
    sp = sps[len(sps) // 2] if sps else 0.0

    ci = f"[{int(min(lat))}-{int(max(lat))}]" if lat else "[-1]"
    return {
        "ip": ip,
        "exitcc": exitcc,
        "exitcnt": f"{len(locs)}/{n_tr}",
        "hk": hk,
        "hkn": n_g or ng,
        "hkrate": hkrate,
        "ci": ci,
        "dead": dead,
        "ng": n_g or ng,
        "speed": sp,
        "avail": f"{av['ok']}/{av['n']}",
        "availrate": availrate,
        "avail_ms": av["p50"],
        "g": grade(exitcc, hkrate, dead, availrate),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ips", nargs="*", help="只测这些 IP（默认 pool.json 全部）")
    ap.add_argument("--ng", type=int, default=10, help="送中测试请求数")
    ap.add_argument("--ntrace", type=int, default=6, help="出口探测次数")
    ap.add_argument("--trace-conc", type=int, default=6, help="出口 trace 并发数")
    ap.add_argument("--avail-n", type=int, default=6, help="新连接可用率采样次数（模拟界面测速）")
    ap.add_argument("--avail-gap", type=float, default=1.0, help="可用率采样间隔秒")
    ap.add_argument("--avail-timeout", type=float, default=5.0, help="可用率单次超时(秒)")
    ap.add_argument("--speed-rounds", type=int, default=1, help="测速轮数（取中位）")
    ap.add_argument("--in", dest="infile", default=os.path.join(C.WORK, "pool.json"))
    ap.add_argument("--out", default=os.path.join(C.WORK, "measurements.json"))
    args = ap.parse_args()

    pool = json.load(open(args.infile, encoding="utf-8"))
    tpl = pool["template"]
    ips = args.ips or [c["ip"] for c in pool["candidates"]]
    if not ips:
        sys.exit("[!] 候选池为空，先跑 01_pool.py")

    C.cprint(f"[*] 开始测量 {len(ips)} 个 IP（每 IP {args.ng} 次 google + {args.ntrace} 次 trace + 测速）")
    rows = []
    t0 = time.time()
    with C.temp_mihomo(tpl, ips) as ports:
        for i, ip in enumerate(ips, 1):
            row = asyncio.run(measure_one(ip, ports[ip], args.ng, args.ntrace,
                                          args.trace_conc, args.avail_n,
                                          args.avail_timeout, args.speed_rounds,
                                          args.avail_gap))
            rows.append(row)
            C.cprint(
                f"  [{i}/{len(ips)}] {ip:<16} {row['g']} 出口={row['exitcc']:<2} "
                f"送中={row['hk']}/{row['hkn']}({row['hkrate']}%) dead={row['dead']} "
                f"可用={row['avail']}({row['availrate']}%) 速度={row['speed']}MB/s "
                f"延迟{row['ci']}  ({time.time()-t0:.0f}s)"
            )

    # 排序：等级 A→D，同等级按 送中率↑、速度↓、延迟↑
    order = {"A": 0, "B": 1, "C": 2, "D": 3}
    rows.sort(key=lambda r: (order.get(r["g"], 9), r["hkrate"], -r["speed"]))
    json.dump(rows, open(args.out, "w", encoding="utf-8"), ensure_ascii=False)
    C.cprint(f"[+] 写入 {args.out}")

    # 人读汇总
    C.cprint("\n   等级  IP                出口  送中率   失败  可用率    速度MB/s  延迟ms")
    for r in rows:
        C.cprint(f"   {r['g']}    {r['ip']:<16} {r['exitcc']:<4} {r['hkrate']:>6}% {r['dead']:>5} "
                 f"{r.get('avail','-'):>6}({r.get('availrate',0):>3}%) {r['speed']:>8}  {r['ci']}")
    a = [r for r in rows if r["g"] == "A"]
    C.cprint(f"\n[+] 合计 {len(rows)} 个；A级 {len(a)} 个；最优: {rows[0]['ip'] if rows else '-'}")


if __name__ == "__main__":
    main()
