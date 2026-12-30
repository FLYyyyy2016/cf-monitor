#!/usr/bin/env python3
"""07 只读体检：当前在用的节点 + CF 订阅选中的节点，是否挂了 / 劣化。

安全约定（重要）：
  * 默认 **轻量模式**：只用 mihomo API 延迟 + cloudflare trace + 1 个 google 204。
  * 突发风控（10 并发搜索 + 6 并发 gemini）默认关闭，必须显式 --risk 才做。
  * 任何探测前都会 **先打印将要发的请求并询问确认**（除非加 --yes 明确允许）。
  * 不修改任何配置；CF 节点用临时 mihomo 实例单独端口测（不碰 Clash Verge）。

用法:
  ./07_check.py               # 交互确认后做轻量体检
  ./07_check.py --risk        # 交互确认后加做突发风控
  ./07_check.py --yes         # 跳过确认（明确允许时用）
  ./07_check.py --no-cf       # 只测当前 live 节点
  ./07_check.py --cf-only     # 只测 CF 选中节点
  ./07_check.py --dry         # 只打印计划，不发任何请求
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys

import common as C


def plan_lines(with_risk: bool, with_speed: bool) -> list[str]:
    lines = [
        "1) mihomo API 延迟测试（1 个请求）",
        "2) cloudflare.com/cdn-cgi/trace 取出口国（连发 2 次：预热 + 正式）",
        "3) www.google.com/generate_204（1 个请求）",
    ]
    if with_risk:
        lines.append("4) 【风控突发】10 并发 google 搜索 + 6 并发 gemini.google.com（16 个请求）")
    if with_speed:
        lines.append("5) 下载测速 1 次（约 1-5MB）")
    return lines


def confirm(what: str, lines: list[str], assume_yes: bool, dry: bool) -> bool:
    print(f"\n[*] 即将探测：{what}")
    for l in lines:
        print("    " + l)
    if dry:
        print("    [dry] 只打印计划，不发请求。")
        return False
    if assume_yes:
        return True
    try:
        ans = input("    确认发这些请求？[y/N] ").strip().lower()
    except EOFError:
        ans = "n"
    return ans in ("y", "yes")


async def burst16(port: int) -> tuple[int, int]:
    s = await asyncio.gather(
        *[C._acurl(port, C.GOOGLE_SEARCH.format(q=f"chk{i}")) for i in range(10)]
    )
    g = await asyncio.gather(*[C._acurl(port, C.GEMINI) for _ in range(6)])
    sv = [C.classify(x[0]) for x in s]
    gv = [C.classify(x[0]) for x in g]
    return sv.count("RISK"), gv.count("RISK")


def probe(port: int, with_risk: bool, with_speed: bool) -> dict:
    C.exit_loc(port, timeout=12)          # 预热：首次连接慢，丢弃第一次结果
    loc, ms = C.exit_loc(port, timeout=12)
    out204 = C.curl(
        ["-x", f"http://127.0.0.1:{port}", "-o", "/dev/null",
         "-w", "%{http_code} %{time_total}", "https://www.google.com/generate_204"],
        12,
    )[1].strip()
    d = {
        "exit": loc,
        "latency_ms": round(ms),
        "google204": out204.split()[0] if out204 else "000",
        "ttfb_s": out204.split()[1] if len(out204.split()) > 1 else "?",
        "search_risk": None,
        "gemini_risk": None,
        "speed_mbs": None,
    }
    if with_risk:
        r_search, r_gem = asyncio.run(burst16(port))
        d["search_risk"] = f"{r_search}/10"
        d["gemini_risk"] = f"{r_gem}/6"
    if with_speed:
        d["speed_mbs"] = C.speed_mbps(port, timeout=20)

    # 判定
    if loc == "DEAD" or d["google204"] != "204":
        d["verdict"] = "挂了 ❌"
    elif (with_risk and (d["search_risk"] != "0/10" or d["gemini_risk"] != "0/6")) \
            or (d["speed_mbs"] is not None and d["speed_mbs"] < 0.3) or ms > 4000:
        d["verdict"] = "劣化 ⚠️"
    else:
        d["verdict"] = "健康 ✅"
    return d


def show(title: str, info: dict, d: dict) -> None:
    print(f"\n=== {title} ===")
    for k, v in info.items():
        print(f"  {k}: {v}")
    print(f"  出口={d['exit']}  延迟={d['latency_ms']}ms  google204={d['google204']}({d['ttfb_s']}s)")
    extra = []
    if d["search_risk"] is not None:
        extra.append(f"风控: 搜索 {d['search_risk']} gemini {d['gemini_risk']}")
    if d["speed_mbs"] is not None:
        extra.append(f"测速={d['speed_mbs']}MB/s")
    if extra:
        print("  " + "   ".join(extra))
    print(f"  ==> {d['verdict']}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-cf", action="store_true")
    ap.add_argument("--cf-only", action="store_true")
    ap.add_argument("--selector", default="GLOBAL")
    ap.add_argument("--risk", action="store_true", help="加做 10 搜索 + 6 gemini 突发风控（有封控风险，需确认）")
    ap.add_argument("--speed", action="store_true", help="加做 1 次下载测速（约 1-5MB）")
    ap.add_argument("--yes", action="store_true", help="跳过交互确认")
    ap.add_argument("--dry", action="store_true", help="只打印计划，不发请求")
    args = ap.parse_args()

    uid = C.live_profile_uid()
    port = C.live_mixed_port()
    lines = plan_lines(args.risk, args.speed)

    # ---------- live 节点 ----------
    if not args.cf_only:
        now, _ = C.live_selector_now(args.selector)
        pname = C.live_profile_name(uid) if uid else "?"
        if not confirm(f"当前在用节点（订阅 {pname} / 节点 {now or '未知'}，经 127.0.0.1:{port}）",
                       lines, args.yes, args.dry):
            print("  [skip] 未确认，跳过。")
        else:
            info = {"生效订阅": f"{pname} ({uid})", "当前节点": now or "未知", "本机端口": port}
            if now:
                dl = C.selector_delay(now)
                info["API延迟"] = f"{dl}ms" if dl else "超时/失败"
            d = probe(port, args.risk, args.speed)
            show("当前在用节点（live）", info, d)

    # ---------- CF 订阅选中节点 ----------
    if not args.no_cf:
        cid, cpath = C.cf_profile_uid()
        sel = C.cf_profile_selected(cid)
        prof = C.parse_profile(cpath)
        tpl, cands = C.split_candidates(prof)
        target = next((c["ip"] for c in cands if c["name"] == sel), None)
        info = {
            "CF 订阅": f"{os.path.basename(cpath)} ({cid})",
            "选中节点": sel or "未知",
            "对应 IP": target or "找不到（可能被改名/降级）",
        }
        if not target:
            print("\n=== CF 订阅选中节点 ===")
            for k, v in info.items():
                print(f"  {k}: {v}")
            print("  ==> 无法探测（订阅里没有这个节点） ❌")
        elif not confirm(f"CF 选中节点（临时 mihomo 实例，独立端口，不碰 {port}）",
                         lines, args.yes, args.dry):
            print("  [skip] 未确认，跳过。")
        else:
            with C.temp_mihomo(tpl, [target]) as ports:
                d = probe(ports[target], args.risk, args.speed)
            show("CF 订阅选中节点（临时实例探测）", info, d)


if __name__ == "__main__":
    main()
