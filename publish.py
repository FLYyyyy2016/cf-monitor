#!/usr/bin/env python3
"""双组发布器：从 work/monitor.db 挑选日常组（WEB）+ AI 组（Gemini/反重力），支持回滚。

特性：
  * 地区优先：JP > SG > US（延迟更优 + Google Pro 账号归属 JP）
  * 跨 /24 多样性：每组最多允许 --max-per-24（默认 2）个同网段 IP，防一封全挂
  * 双组允许重叠：同时满足两边的黄金节点标为 ALL-，其余分别为 AI- / WEB-
    （配合 Clash Verge 的节点正则 filter 可自动拆成「日常/流媒体组」和「AI/风控组」）
  * 默认 dry-run；--push 才调用 08_panel.py 写回 EdgeTunnel 面板并写入 releases 快照表
  * --rollback [id] 一键回滚到历史发布快照

用法:
  ./publish.py                    # dry-run，看将生成的双组列表与 diff
  ./publish.py --push             # 生成 work/ADD-monitor.txt 并写回云端面板
  ./publish.py --ai-n 8 --web-n 8 --max-per-24 2
  ./publish.py --history          # 看发布历史
  ./publish.py --rollback         # 回滚到上一次发布前的内容
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

import common as C
import monitor_db as DB

OUT_FILE = os.path.join(C.WORK, "ADD-monitor.txt")


def pick_diverse(cands: list[dict], count: int, max_per_24: int,
                 prefer_regions: tuple[str, ...] = ()) -> list[dict]:
    """按综合分挑选（地区偏好已柔和内置于评分中，不再硬性卡死 JP/SG/US），强制分散在多个 /24 网段。"""
    def rrank(cc: str) -> int:
        if not prefer_regions:
            return 0
        return prefer_regions.index(cc) if cc in prefer_regions else len(prefer_regions)

    # 先严选：JP > SG > US 优先，每段限 max_per_24
    picked: list[dict] = []
    seen_ip: set[str] = set()
    s24_cnt: dict[str, int] = {}

    for strict in (True, False):
        if len(picked) >= count:
            break
        pool = list(cands)
        pool.sort(key=lambda x: (
            rrank(x["eff_cc"]) if strict else 0,
            -x["_sort_score"],
        ))
        for x in pool:
            if len(picked) >= count:
                break
            if x["ip"] in seen_ip:
                continue
            s = x["subnet24"]
            if strict and s24_cnt.get(s, 0) >= max_per_24:
                continue
            picked.append(x)
            seen_ip.add(x["ip"])
            s24_cnt[s] = s24_cnt.get(s, 0) + 1
    return picked


def make_label(prefix: str, x: dict) -> str:
    cc = x["eff_cc"] or "XX"
    colo = x["last_colo"] or ""
    av = x["avail"]
    sp = f"{x['last_speed_mbs']:.1f}M" if (x.get("last_speed_mbs") or 0) >= 0.1 else f"{x['p50'] or 0}ms"
    if colo:
        return f"{prefix}-{cc}-{colo}-{av}%-{sp}"
    return f"{prefix}-{cc}-{av}%-{sp}"


def build_lines(rows: list[dict], ai_n: int, web_n: int, max_per_24: int,
                ai_strict_jp_sg_us: bool = False) -> tuple[list[str], dict]:
    ai_cands = [dict(r, _sort_score=r["ai_score"]) for r in rows if r["ai_ok"]]
    if ai_strict_jp_sg_us:
        ai_cands = [r for r in ai_cands if r["eff_cc"] in ("JP", "SG", "US")]
    web_cands = [dict(r, _sort_score=r["web_score"]) for r in rows if r["web_ok"]]

    ai_pick = pick_diverse(ai_cands, ai_n, max_per_24)
    web_pick = pick_diverse(web_cands, web_n, max_per_24)

    ai_set = {x["ip"] for x in ai_pick}
    web_set = {x["ip"] for x in web_pick}
    by_ip = {r["ip"]: r for r in rows}

    # 顺序：ALL（双优黄金）→ AI（仅 AI 优）→ WEB（仅日常优）
    ordered_ips: list[tuple[str, str]] = []
    for x in ai_pick:
        if x["ip"] in web_set:
            ordered_ips.append((x["ip"], "ALL"))
    for x in ai_pick:
        if x["ip"] not in web_set:
            ordered_ips.append((x["ip"], "AI"))
    for x in web_pick:
        if x["ip"] not in ai_set:
            ordered_ips.append((x["ip"], "WEB"))

    lines = []
    for ip, pfx in ordered_ips:
        lines.append(f"{ip}:443#{make_label(pfx, by_ip[ip])}")

    meta = {
        "ai_count": len(ai_pick),
        "web_count": len(web_pick),
        "overlap": len(ai_set & web_set),
        "total": len(lines),
        "subnets": len({by_ip[ip]["subnet24"] for ip, _ in ordered_ips}),
        "regions": dict(sorted(
            ((cc, sum(1 for ip, _ in ordered_ips if (by_ip[ip]["eff_cc"] or "?") == cc))
             for cc in {by_ip[ip]["eff_cc"] or "?" for ip, _ in ordered_ips}),
            key=lambda kv: -kv[1],
        )),
    }
    return lines, meta


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ai-n", type=int, default=8, help="AI/Gemini/反重力 组目标数量")
    ap.add_argument("--web-n", type=int, default=8, help="日常/YouTube/X 组目标数量")
    ap.add_argument("--max-per-24", type=int, default=2, help="单 /24 网段最大入选数")
    ap.add_argument("--ai-strict", action="store_true", help="AI 组只允许 JP/SG/US")
    ap.add_argument("--window", type=float, default=48.0, help="评分统计窗口(小时)")
    ap.add_argument("--out", default=OUT_FILE)
    ap.add_argument("--push", action="store_true", help="调用 08_panel.py 真正写入云端面板")
    ap.add_argument("--auto", action="store_true",
                    help="后台安全自动发布模式（启用冷启动/最小间隔/diff去重/紧急兜底护栏）")
    ap.add_argument("--min-ai", type=int, default=5, help="--auto 最低 AI 合格数")
    ap.add_argument("--min-web", type=int, default=5, help="--auto 最低 WEB 合格数")
    ap.add_argument("--min-samples", type=int, default=2, help="--auto 候选 IP 最低 L0 样本数")
    ap.add_argument("--min-interval-h", type=float, default=6.0, help="--auto 常规最小发布间隔(小时)")
    ap.add_argument("--emergency-below", type=int, default=4,
                    help="--auto 上次发布名单健康数低于该值时忽略冷却立即发布")
    ap.add_argument("--history", action="store_true")
    ap.add_argument("--rollback", nargs="?", const=-1, type=int, metavar="RELEASE_ID")
    args = ap.parse_args()

    con = DB.connect()
    if args.history:
        rs = con.execute("SELECT id, ts, target, summary FROM releases ORDER BY id DESC LIMIT 15").fetchall()
        for r in rs:
            t = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["ts"]))
            C.cprint(f"  #{r['id']:<4} {t}  {r['target']:<6}  {r['summary']}")
        return

    if args.rollback is not None:
        if args.rollback > 0:
            row = con.execute("SELECT * FROM releases WHERE id=?", (args.rollback,)).fetchone()
        else:
            row = con.execute("SELECT * FROM releases WHERE target='panel' ORDER BY id DESC LIMIT 1").fetchone()
        if not row or not row["prev_content"]:
            sys.exit("[!] 找不到可回滚的历史快照。")
        tmp = os.path.join(C.WORK, "ADD-rollback.txt")
        open(tmp, "w", encoding="utf-8").write(row["prev_content"])
        C.cprint(f"[*] 准备回滚发布 #{row['id']} 的前值 -> {tmp}")
        C.cprint(row["prev_content"])
        if args.push:
            subprocess.check_call([sys.executable, os.path.join(C.HERE, "08_panel.py"), "--add", tmp])
        else:
            C.cprint("[i] dry-run；加 --push 真正回滚到面板。")
        return

    rows = DB.compute_scores(con, window_h=args.window)
    if args.auto:
        # 只认积累了足够 L0 样本的节点，避免冷启动乱写
        mature = [r for r in rows if r["n_l0"] >= args.min_samples]
        rows_for_pick = mature
    else:
        rows_for_pick = rows

    lines, meta = build_lines(rows_for_pick, args.ai_n, args.web_n, args.max_per_24, args.ai_strict)
    if not lines:
        msg = "[i] 暂无合格节点，跳过发布。" if args.auto else "[!] 暂无合格节点，先跑 ./monitor.py scan --quick"
        if args.auto:
            C.cprint(msg)
            return
        sys.exit(msg)

    content = "\n".join(lines) + "\n"
    new_ips = {l.split(":", 1)[0] for l in lines}

    if args.auto:
        # 1) 最低数量护栏
        if meta["ai_count"] < args.min_ai or meta["web_count"] < args.min_web:
            C.cprint(f"[i] [auto] 跳过：成熟样本不足 AI={meta['ai_count']}(需>={args.min_ai}) "
                     f"WEB={meta['web_count']}(需>={args.min_web})")
            return
        # 2) 检查距上次发布间隔 & 上次发布名单的当前健康数
        last = con.execute(
            "SELECT ts, content FROM releases WHERE target='panel' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if last:
            old_ips = {l.split(":", 1)[0] for l in (last["content"] or "").splitlines() if l.strip()}
            if new_ips == old_ips:
                C.cprint("[i] [auto] 跳过：候选 IP 集合与上次发布完全一致。")
                return
            by_ip = {r["ip"]: r for r in rows}
            live_healthy = sum(1 for ip in old_ips if by_ip.get(ip, {}).get("web_ok"))
            age_h = (time.time() - last["ts"]) / 3600.0
            emergency = live_healthy < args.emergency_below
            if age_h < args.min_interval_h and not emergency:
                C.cprint(f"[i] [auto] 跳过：距上次发布仅 {age_h:.1f}h (<{args.min_interval_h}h)，"
                         f"线上健康={live_healthy}/{len(old_ips)}")
                return
            if emergency:
                C.cprint(f"[!] [auto] 触发紧急发布：上次名单健康数 {live_healthy}/{len(old_ips)} < {args.emergency_below}")

    os.makedirs(C.WORK, exist_ok=True)
    open(args.out, "w", encoding="utf-8").write(content)

    C.cprint(f"[+] 生成 {args.out}（共 {meta['total']} 行：AI={meta['ai_count']} WEB={meta['web_count']} 重叠ALL={meta['overlap']}，覆盖 {meta['subnets']} 个 /24 网段，地区={meta['regions']}）")
    for l in lines:
        C.cprint("  " + l)

    C.cprint("\n[i] Clash Verge 建议分组正则（在同一份订阅里自动拆分）:")
    C.cprint('    日常/YouTube/X 组 (url-test/fallback):  filter: "^(ALL|WEB)-"')
    C.cprint('    AI/Gemini/反重力 组 (select/高阈值fallback，固定 JP 优先): filter: "^(ALL|AI)-"')

    if not args.push:
        C.cprint("\n[i] dry-run，未写面板。确认无误加 --push 推送。")
        return

    # 记录发布前快照以便回滚
    prev = ""
    if os.path.exists(args.out + ".prev"):
        prev = open(args.out + ".prev", encoding="utf-8").read()
    # 调 08_panel.py 前先从面板拉一次旧值作为最可靠的 prev
    panel_script = os.path.join(C.HERE, "08_panel.py")
    subprocess.check_call([sys.executable, panel_script, "--add", args.out])
    # 找最新生成的 panel-ADD.bak.*.txt 作为 prev_content
    baks = sorted(
        f for f in os.listdir(C.WORK) if f.startswith("panel-ADD.bak.") and f.endswith(".txt")
    )
    if baks:
        prev = open(os.path.join(C.WORK, baks[-1]), encoding="utf-8").read()
    summary = f"total={meta['total']} AI={meta['ai_count']} WEB={meta['web_count']} reg={meta['regions']}"
    con.execute(
        "INSERT INTO releases (ts, target, content, prev_content, summary) VALUES (?, 'panel', ?, ?, ?)",
        (time.time(), content, prev, summary),
    )
    con.commit()
    C.cprint(f"[+] 已记录发布快照到 releases 表（{summary}）")


if __name__ == "__main__":
    main()
