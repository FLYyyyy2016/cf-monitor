#!/usr/bin/env python3
"""02 存活快筛：给候选池里每个 IP 起临时 mixed 端口，少量请求判定「活的」再送去完整测量。

为什么需要：67 个候选里常常一半以上已经失效，03/04 全量跑既慢又白刷 google 请求。
快筛每个 IP 发 1 次 cloudflare trace + samples 次（默认 3）新开连接的 google generate_204，
只有成功率 >= min-ok（默认 2/3）才进存活池 —— 单次成功不算活，避免 TCP 时通时断的 IP 混进来。
并发 8 跑完 67 个大约 1~2 分钟。

用法:
  ./02_screen.py                    # 筛 work/pool.json -> work/pool-alive.json + work/screen.json
  ./02_screen.py --conc 12 --timeout 10
  ./02_screen.py --in work/pool.json --out work/pool-alive.json
  ./02_screen.py --no-google        # 只做 trace（更轻量：出口 OK 就算活）
  ./02_screen.py --keep-trace-only  # 把「trace 通但 google 不通」的也算活（默认只留双通）

输出:
  work/screen.json      {ip: {status, cc, ms, g204}}   status: ok / trace-only / dead
  work/pool-alive.json  结构同 pool.json，candidates 只剩活着的
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time

import common as C

GOOGLE_204 = "https://www.google.com/generate_204"


async def screen_one(ip: str, port: int, timeout: float, retries: int,
                     check_google: bool, samples: int = 3, min_ok: int = 2) -> dict:
    cc, ms = "DEAD", -1.0
    for attempt in range(retries + 1):
        t = timeout if attempt == 0 else timeout + 4
        cc, ms = await asyncio.to_thread(C.exit_loc, port, t)
        if cc != "DEAD":
            break
    status = "dead"
    g204 = None
    n_ok = 0
    if cc != "DEAD":
        if check_google:
            av = await asyncio.to_thread(
                C.avail_probe, port, samples, timeout, GOOGLE_204)
            n_ok = av["ok"]
            g204 = f"{n_ok}/{samples}"
            status = "ok" if n_ok >= min_ok else "flaky"
        else:
            status = "ok"
        if status == "dead":
            status = "trace-only"
    return {"ip": ip, "status": status, "cc": cc, "ms": round(ms), "g204": g204}


async def run(args, tpl, ips, ports) -> list[dict]:
    sem = asyncio.Semaphore(args.conc)
    done = 0
    rows = []
    t0 = time.time()

    async def worker(ip: str):
        nonlocal done
        async with sem:
            r = await screen_one(ip, ports[ip], args.timeout, args.retries,
                                 not args.no_google, args.samples, args.min_ok)
        done += 1
        rows.append(r)
        C.cprint(f"  [{done}/{len(ips)}] {ip:<16} {r['status']:<10} 出口={r['cc']:<3} "
                 f"{r['ms']}ms g204={r['g204']}  ({time.time()-t0:.0f}s)")
        return r

    await asyncio.gather(*[worker(ip) for ip in ips])
    return rows


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="infile", default=os.path.join(C.WORK, "pool.json"))
    ap.add_argument("--out", default=os.path.join(C.WORK, "pool-alive.json"))
    ap.add_argument("--json", dest="jsonout", default=os.path.join(C.WORK, "screen.json"))
    ap.add_argument("--conc", type=int, default=8, help="并发探测数")
    ap.add_argument("--timeout", type=float, default=10.0, help="单次探测超时(秒)")
    ap.add_argument("--retries", type=int, default=1, help="trace 失败后重试次数")
    ap.add_argument("--samples", type=int, default=3, help="每 IP google204 新连接采样次数")
    ap.add_argument("--min-ok", type=int, default=None,
                    help="通过所需成功数（默认 ceil(samples*2/3)，3->2, 5->4）")
    ap.add_argument("--no-google", action="store_true", help="只做 trace，不测 google 204")
    ap.add_argument("--keep-trace-only", action="store_true",
                    help="trace 通但 google 不通的也保留进存活池")
    ap.add_argument("--ips", nargs="*", help="只筛这些 IP")
    args = ap.parse_args()
    if args.min_ok is None:
        args.min_ok = max(1, (args.samples * 2 + 2) // 3)

    pool = json.load(open(args.infile, encoding="utf-8"))
    tpl = pool["template"]
    cands = pool["candidates"]
    if args.ips:
        cands = [c for c in cands if c["ip"] in set(args.ips)]
    ips = [c["ip"] for c in cands]
    if not ips:
        raise SystemExit("[!] 候选池为空，先跑 01_pool.py")

    C.cprint(f"[*] 存活快筛 {len(ips)} 个 IP（并发 {args.conc}，超时 {args.timeout}s，"
             f"{'trace only' if args.no_google else 'trace + google204'}）")
    with C.temp_mihomo(tpl, ips) as ports:
        rows = asyncio.run(run(args, tpl, ips, ports))

    by_ip = {r["ip"]: r for r in rows}
    json.dump(by_ip, open(args.jsonout, "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)

    ok = [r for r in rows if r["status"] == "ok"]
    trace_only = [r for r in rows if r["status"] == "trace-only"]
    flaky = [r for r in rows if r["status"] == "flaky"]
    dead = [r for r in rows if r["status"] == "dead"]
    keep = {"ok"} | ({"trace-only"} if args.keep_trace_only else set())
    alive_ips = {r["ip"] for r in rows if r["status"] in keep}

    out = dict(pool)
    out["candidates"] = [c for c in pool["candidates"] if c["ip"] in alive_ips]
    out["screened_from"] = args.infile
    json.dump(out, open(args.out, "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)

    C.cprint(f"\n[+] 快筛结果: ok={len(ok)}  flaky={len(flaky)}  trace-only={len(trace_only)}  dead={len(dead)}")
    if flaky:
        C.cprint(f"    flaky(采样成功率不够): "
                 + ", ".join(f"{r['ip']}({r['g204']})" for r in flaky))
    if dead:
        C.cprint(f"    dead: {', '.join(r['ip'] for r in dead[:20])}"
                 + (" ..." if len(dead) > 20 else ""))
    if trace_only:
        C.cprint(f"    trace-only: {', '.join(r['ip'] for r in trace_only[:20])}"
                 + (" ..." if len(trace_only) > 20 else ""))
    C.cprint(f"[+] 写入 {args.jsonout}")
    C.cprint(f"[+] 存活池 {len(alive_ips)} 个 -> {args.out}")
    if alive_ips:
        C.cprint("[i] 下一步: ./03_measure.py --in work/pool-alive.json")


if __name__ == "__main__":
    main()
