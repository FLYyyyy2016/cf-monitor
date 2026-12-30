#!/usr/bin/env python3
"""CF 优选 IP 分层心跳监控器（路线 A：100% 匿名 + ECH/DNS 一致 + SQLite 时序）。

子命令:
  ./monitor.py status                          # 查看池状态、Top 日常/AI 节点（JP>SG>US）与错误分布
  ./monitor.py scan --quick [--conc 8]         # 快速首轮：乱序 L0 全扫 → 存活跑 L1 → JP/SG/US 优先跑 L2
  ./monitor.py scan --l2-limit 30              # 仅对指定数量候选补跑一轮低烈度 L1+L2
  ./monitor.py daemon                          # 低烈度常驻监控（冷/温/热/冷却分层心跳）

安全约定:
  * 只读 Clash Verge 配置，使用独立临时 mihomo 实例（独立高位端口 23500+），不碰 7897。
  * 所有 L0/L1/L2 探测 100% 匿名（无账号、无 Cookie Jar），避免触发主账号风控。
  * L2（Google 政策页地区 + Gemini 匿名页）严格单发限速，绝不并发轰炸。
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import contextlib
import os
import random
import signal
import sqlite3
import subprocess
import sys
import time
from typing import Any

import common as C
import monitor_db as DB
import probes as P

# ---------------------------------------------------------------- mihomo 批实例

_STOP = False


def _on_signal(signum, frame):
    global _STOP
    _STOP = True


@contextlib.contextmanager
def mihomo_batch(tpl: dict, ips: list[str]):
    """为一批 IP 起一个独立临时 mihomo 实例（复用 common.gen_test_config，含 ECH+DNS）。"""
    if not ips:
        yield {}
        return
    workdir = C.ensure_work()
    # 防止端口上限过大，一次最多 120 个
    base = C._free_base(len(ips), base=23500)
    ports = [base + i for i in range(len(ips))]
    cfg = os.path.join(workdir, "monitor_mihomo.yaml")
    logpath = os.path.join(workdir, "monitor_mihomo.log")
    with open(cfg, "w", encoding="utf-8") as f:
        f.write(C.gen_test_config(tpl, ips, ports))
    logf = open(logpath, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [C.MIHOMO, "-d", workdir, "-f", cfg], stdout=logf, stderr=subprocess.STDOUT
    )
    try:
        # 只等第一个和最后一个端口就绪，加快大批量启动
        for p in (ports[0], ports[-1]):
            if not C.wait_port(p, timeout=12.0):
                raise RuntimeError(f"临时 mihomo 端口 {p} 未就绪，见 {logpath}")
        yield {ip: p for ip, p in zip(ips, ports)}
    finally:
        proc.terminate()
        with contextlib.suppress(Exception):
            proc.wait(timeout=3)
        if proc.poll() is None:
            proc.kill()
        logf.close()


def load_template() -> dict:
    _, prof_path = C.cf_profile_uid()
    prof = C.parse_profile(prof_path)
    tpl, _ = C.split_candidates(prof)
    return tpl


# ---------------------------------------------------------------- 单 IP 探测动作


def run_l0_one(ip: str, port: int, timeout: float = 5.0) -> dict[str, Any]:
    r = P.probe_l0(port, timeout=timeout)
    return {"ip": ip, **r}


def run_l1_one(ip: str, port: int) -> dict[str, Any]:
    tr = P.probe_cf_trace(port, timeout=8.0)
    if not tr["ok"]:
        return {"ip": ip, "trace": tr, "yt": None, "x": None}
    yt = P.probe_youtube(port, timeout=10.0)
    xp = P.probe_x(port, timeout=10.0)
    return {"ip": ip, "trace": tr, "yt": yt, "x": xp}


def run_l2_one(ip: str, port: int, with_exit_ip: bool = False,
               with_risk: bool = False) -> dict[str, Any]:
    gcc = P.probe_google_country(port, timeout=10.0)
    time.sleep(random.uniform(0.4, 1.0))  # 避免同一出口瞬时连发
    gem = P.probe_gemini(port, timeout=12.0)
    ex = None
    risk = None
    if with_exit_ip:
        ex = P.probe_exit_ip(port, timeout=6.0)
        if with_risk and ex["ok"] and ex["ip"]:
            risk = P.probe_scamalytics(port, ex["ip"], timeout=10.0)
    return {"ip": ip, "gcc": gcc, "gem": gem, "exit": ex, "risk": risk}


def save_l1(con, res: dict[str, Any]) -> None:
    ip = res["ip"]
    now = time.time()
    tr, yt, xp = res["trace"], res["yt"], res["x"]
    DB.record_sample(con, ip, "L1", "trace", tr["ok"], tr["ms"],
                     region=tr.get("loc", ""), colo=tr.get("colo", ""),
                     status=tr.get("status", ""), detail=tr.get("detail", ""), ts=now)
    con.execute(
        "UPDATE ips SET last_l1_at=?, last_loc=COALESCE(NULLIF(?,''),last_loc), "
        "last_colo=COALESCE(NULLIF(?,''),last_colo), updated_at=? WHERE ip=?",
        (now, tr.get("loc", ""), tr.get("colo", ""), now, ip),
    )
    if yt is not None:
        DB.record_sample(con, ip, "L1", "youtube", yt["ok"], yt["ms"],
                         region=yt.get("region", ""), status=yt.get("status", ""),
                         detail=yt.get("detail", ""), ts=now)
        con.execute(
            "UPDATE ips SET last_yt_cc=COALESCE(NULLIF(?,''),last_yt_cc), "
            "last_yt_status=? WHERE ip=?",
            (yt.get("region", ""), yt.get("status", ""), ip),
        )
    if xp is not None:
        DB.record_sample(con, ip, "L1", "x", xp["ok"], xp["ms"],
                         status=xp.get("status", ""), detail=xp.get("detail", ""), ts=now)
        con.execute("UPDATE ips SET last_x_status=? WHERE ip=?", (xp.get("status", ""), ip))


def save_l2(con, res: dict[str, Any]) -> None:
    ip = res["ip"]
    now = time.time()
    gcc, gem, ex, risk = res["gcc"], res["gem"], res["exit"], res["risk"]
    DB.record_sample(con, ip, "L2", "google_cc", gcc["ok"], gcc["ms"],
                     region=gcc.get("region", ""), status=gcc.get("status", ""),
                     detail=gcc.get("detail", ""), ts=now)
    DB.record_sample(con, ip, "L2", "gemini", gem["ok"], gem["ms"],
                     region=gem.get("region", ""), status=gem.get("status", ""),
                     detail=gem.get("detail", ""), ts=now)
    con.execute(
        "UPDATE ips SET last_l2_at=?, last_google_cc=COALESCE(NULLIF(?,''),last_google_cc), "
        "last_gemini_status=?, last_gemini_cc=COALESCE(NULLIF(?,''),last_gemini_cc), "
        "updated_at=? WHERE ip=?",
        (now, gcc.get("region", ""), gem.get("status", ""), gem.get("region", ""), now, ip),
    )
    if ex is not None:
        DB.record_sample(con, ip, "L2", "exit_ip", ex["ok"], ex["ms"],
                         region=ex.get("region", ""), status=ex.get("status", ""),
                         detail=ex.get("ip", ""), ts=now)
        if ex.get("ip"):
            con.execute("UPDATE ips SET last_exit_ip=? WHERE ip=?", (ex["ip"], ip))
    if risk is not None and risk.get("score") is not None:
        DB.record_sample(con, ip, "L2", "risk", risk["score"] < 75, risk.get("ms"),
                         status=str(risk["score"]), ts=now)
        con.execute("UPDATE ips SET last_risk_score=? WHERE ip=?", (risk["score"], ip))


# ---------------------------------------------------------------- 批处理命令


def _chunked(seq: list[str], size: int):
    for i in range(0, len(seq), size):
        yield seq[i: i + size]


def cmd_scan(args) -> None:
    con = DB.connect()
    tpl = load_template()
    C.cprint(f"[*] 模板: sni={tpl['servername']}  ech={bool((tpl.get('ech') or {}).get('enable'))}  fp={tpl['client_fingerprint']}")

    if args.quick:
        # 1) 全量乱序 L0 海选（只跳过手动 bad_dead）
        rows = con.execute("SELECT ip, hint_region FROM ips WHERE manual_tag!='bad_dead'").fetchall()
        ips = [r["ip"] for r in rows]
        hint_map = {r["ip"]: r["hint_region"] for r in rows}
        random.shuffle(ips)
        C.cprint(f"[*] [1/4] L0 海选 {len(ips)} 个 IP（并发 {args.conc}，单次 5s 超时，乱序）...")
        t0 = time.time()
        alive: list[tuple[str, int]] = []
        done = 0
        for chunk in _chunked(ips, 80):
            if _STOP:
                break
            with mihomo_batch(tpl, chunk) as ports:
                with cf.ThreadPoolExecutor(max_workers=args.conc) as ex:
                    futs = {ex.submit(run_l0_one, ip, ports[ip], 5.0): ip for ip in chunk}
                    for fut in cf.as_completed(futs):
                        r = fut.result()
                        done += 1
                        DB.record_sample(con, r["ip"], "L0", "g204", r["ok"], r["ms"],
                                         status=r["status"], detail=r.get("detail", ""))
                        DB.update_tier_l0(con, r["ip"], r["ok"], r["ms"])
                        if r["ok"]:
                            alive.append((r["ip"], r["ms"]))
                        if done % 40 == 0 or done == len(ips):
                            C.cprint(f"    L0 进度 {done}/{len(ips)}  存活={len(alive)}  ({time.time()-t0:.0f}s)")
            con.commit()

        # 2) 对存活的再跑 1 次 L0（确认不是碰巧通 1 次）+ 按延迟排序挑 L1 候选
        alive_ips = [ip for ip, _ in alive]
        random.shuffle(alive_ips)
        C.cprint(f"[*] [2/4] L0 二次确认 {len(alive_ips)} 个存活 IP（间隔随机，过滤瞬时抖动）...")
        alive2: list[tuple[str, int]] = []
        for chunk in _chunked(alive_ips, 80):
            if _STOP:
                break
            with mihomo_batch(tpl, chunk) as ports:
                with cf.ThreadPoolExecutor(max_workers=min(args.conc, 6)) as ex:
                    futs = {ex.submit(run_l0_one, ip, ports[ip], 5.0): ip for ip in chunk}
                    for fut in cf.as_completed(futs):
                        r = fut.result()
                        DB.record_sample(con, r["ip"], "L0", "g204", r["ok"], r["ms"],
                                         status=r["status"], detail=r.get("detail", ""))
                        DB.update_tier_l0(con, r["ip"], r["ok"], r["ms"])
                        if r["ok"]:
                            alive2.append((r["ip"], r["ms"]))
            con.commit()
        C.cprint(f"    二次确认通过: {len(alive2)}/{len(alive_ips)}")

        # 3) 对二次存活的跑 L1（优先 JP/SG/US 提示的 + 延迟最低的，上限 --l1-limit）
        def prio_key(item):
            ip, ms = item
            h = hint_map.get(ip, "")
            hp = {"JP": 0, "SG": 1, "US": 2}.get(h, 3)
            return (hp, ms)

        alive2.sort(key=prio_key)
        l1_ips = [ip for ip, _ in alive2[: args.l1_limit]]
        C.cprint(f"[*] [3/4] L1 画像+YouTube+X 探测 {len(l1_ips)} 个（并发 {min(args.conc, 4)}）...")
        t1 = time.time()
        l1_ok: list[str] = []
        for chunk in _chunked(l1_ips, 60):
            if _STOP:
                break
            with mihomo_batch(tpl, chunk) as ports:
                with cf.ThreadPoolExecutor(max_workers=min(args.conc, 4)) as ex:
                    futs = {ex.submit(run_l1_one, ip, ports[ip]): ip for ip in chunk}
                    for i, fut in enumerate(cf.as_completed(futs), 1):
                        res = fut.result()
                        save_l1(con, res)
                        tr, yt, xp = res["trace"], res["yt"], res["x"]
                        if tr["ok"]:
                            l1_ok.append(res["ip"])
                        if i % 10 == 0 or i == len(chunk):
                            C.cprint(f"    L1 {i}/{len(chunk)}  {res['ip']:<16} "
                                     f"loc={tr.get('loc','-'):<2} colo={tr.get('colo','-'):<3} "
                                     f"yt={(yt or {}).get('region') or (yt or {}).get('status','-'):<8} "
                                     f"x={(xp or {}).get('status','-')}  ({time.time()-t1:.0f}s)")
            con.commit()

        # 4) 对 L1 通过的，按 JP > SG > US 优先选 --l2-limit 个做 L2 匿名风控检测（串行+抖动，防投毒）
        scored_cc = {}
        for r in con.execute("SELECT ip, last_loc, last_yt_cc, last_ms FROM ips WHERE ip IN (%s)" %
                             ",".join("?" * len(l1_ok)), l1_ok) if l1_ok else []:
            cc = r["last_yt_cc"] or r["last_loc"] or ""
            scored_cc[r["ip"]] = ({"JP": 0, "SG": 1, "US": 2}.get(cc, 3 if cc not in DB.BLOCKED_REGIONS else 9),
                                  r["last_ms"] or 9999)
        l2_ips = [ip for ip in l1_ok if scored_cc.get(ip, (9, 9999))[0] < 9]
        l2_ips.sort(key=lambda ip: scored_cc.get(ip, (9, 9999)))
        l2_ips = l2_ips[: args.l2_limit]

        C.cprint(f"[*] [4/4] L2 匿名地区/Gemini 检测 {len(l2_ips)} 个（串行单发 + 随机间隔，零账号风险）...")
        t2 = time.time()
        for chunk in _chunked(l2_ips, 60):
            if _STOP:
                break
            with mihomo_batch(tpl, chunk) as ports:
                for i, ip in enumerate(chunk, 1):
                    if _STOP:
                        break
                    res = run_l2_one(ip, ports[ip], with_exit_ip=args.with_risk)
                    save_l2(con, res)
                    con.commit()
                    gcc, gem = res["gcc"], res["gem"]
                    C.cprint(f"    L2 [{i}/{len(chunk)}] {ip:<16} "
                             f"google={gcc.get('region') or gcc.get('status','-'):<8} "
                             f"gemini={gem.get('status','-')}/{gem.get('region','')} "
                             f"({time.time()-t2:.0f}s)")
                    time.sleep(random.uniform(0.3, 0.8))

        # 5) 顺手对前 --speed-limit 个 Gemini normal/google ok 的测 1 次速
        if args.speed_limit > 0 and not _STOP:
            sc = DB.compute_scores(con)
            sc = [x for x in sc if x["n_l0"] >= 1 and x["avail"] >= 80 and x["eff_cc"] not in DB.BLOCKED_REGIONS]
            sc.sort(key=lambda x: (-int(x["ai_ok"]), -x["web_score"]))
            sp_ips = [x["ip"] for x in sc[: args.speed_limit]]
            if sp_ips:
                C.cprint(f"[*] [补充] 单次下载测速 {len(sp_ips)} 个优胜节点...")
                with mihomo_batch(tpl, sp_ips) as ports:
                    for i, ip in enumerate(sp_ips, 1):
                        if _STOP:
                            break
                        v = C.speed_mbps(ports[ip], C.SPEED_URLS[0], timeout=12, retries=1) or 0.0
                        now = time.time()
                        DB.record_sample(con, ip, "SPEED", "speed", v > 0.05, status=f"{v:.2f}M", ts=now)
                        con.execute("UPDATE ips SET last_speed_at=?, last_speed_mbs=? WHERE ip=?", (now, v, ip))
                        con.commit()
                        C.cprint(f"    SPEED [{i}/{len(sp_ips)}] {ip:<16} {v:.2f} MB/s")
        C.cprint("[+] 快速首轮扫描完成！运行 ./monitor.py status 查看结果。")
        return

    # 非 --quick：按到期 / 指定数量跑 L1+L2
    rows = con.execute(
        "SELECT ip FROM ips WHERE tier IN ('active','warm') AND manual_tag!='bad_dead' "
        "ORDER BY last_l2_at ASC LIMIT ?", (args.l2_limit,)
    ).fetchall()
    ips = [r["ip"] for r in rows]
    if not ips:
        C.cprint("[i] 没有 warm/active 候选，先跑 ./monitor.py scan --quick")
        return
    C.cprint(f"[*] 增量 L1+L2 探测 {len(ips)} 个 warm/active 节点...")
    with mihomo_batch(tpl, ips) as ports:
        for i, ip in enumerate(ips, 1):
            if _STOP:
                break
            r0 = run_l0_one(ip, ports[ip])
            DB.record_sample(con, ip, "L0", "g204", r0["ok"], r0["ms"], status=r0["status"])
            DB.update_tier_l0(con, ip, r0["ok"], r0["ms"])
            if r0["ok"]:
                r1 = run_l1_one(ip, ports[ip])
                save_l1(con, r1)
                if r1["trace"]["ok"]:
                    r2 = run_l2_one(ip, ports[ip], with_exit_ip=args.with_risk)
                    save_l2(con, r2)
                    C.cprint(f"  [{i}/{len(ips)}] {ip:<16} loc={r1['trace']['loc']} "
                             f"colo={r1['trace']['colo']} google={r2['gcc'].get('region','-')} "
                             f"gemini={r2['gem']['status']}/{r2['gem'].get('region','')}")
            con.commit()
            time.sleep(random.uniform(0.5, 1.5))


def cmd_daemon(args) -> None:
    """低烈度常驻分层心跳守护进程。"""
    con = DB.connect()
    tpl = load_template()
    C.cprint(f"[*] 启动低烈度常驻监控（cycle={args.cycle}s，按 Ctrl-C/SIGTERM 优雅退出）")
    last_prune = 0.0
    while not _STOP:
        now = time.time()
        try:
            # 冷却到期恢复到 cold
            con.execute("UPDATE ips SET tier='cold', cooldown_until=0, consec_fail=0 "
                        "WHERE tier='cooldown' AND cooldown_until > 0 AND cooldown_until <= ?", (now,))
            con.commit()

            # 按池选到期任务（每轮极少量，低烈度！）
            due_l0: list[str] = []
            for tier, gap, cap in (("active", 300, 12), ("warm", 720, 10), ("cold", 2700, 15)):
                rs = con.execute(
                    "SELECT ip FROM ips WHERE tier=? AND last_l0_at <= ? AND manual_tag!='bad_dead' "
                    "ORDER BY last_l0_at ASC LIMIT ?", (tier, now - gap, cap),
                ).fetchall()
                due_l0.extend(r["ip"] for r in rs)
            random.shuffle(due_l0)

            due_l1 = [r["ip"] for r in con.execute(
                "SELECT ip FROM ips WHERE tier IN ('active','warm') AND "
                "last_l1_at <= ? AND manual_tag!='bad_dead' "
                "ORDER BY CASE tier WHEN 'active' THEN 0 ELSE 1 END, last_l1_at ASC LIMIT 4",
                (now - 900,),
            ).fetchall()]

            # L2 严格每轮最多 2 个，优先 active，间隔 90 分钟/IP
            due_l2 = [r["ip"] for r in con.execute(
                "SELECT ip FROM ips WHERE tier IN ('active','warm') AND "
                "last_l2_at <= ? AND manual_tag NOT IN ('bad_dead','bad_gemini','bad_antigravity') "
                "ORDER BY CASE tier WHEN 'active' THEN 0 ELSE 1 END, last_l2_at ASC LIMIT 2",
                (now - 5400,),
            ).fetchall()]

            # 低频补测速：每轮最多 1 个 active 节点（24h 刷新一次），让 WEB 排序有真实带宽
            due_speed = [r["ip"] for r in con.execute(
                "SELECT ip FROM ips WHERE tier='active' AND last_speed_at <= ? "
                "AND manual_tag!='bad_dead' "
                "ORDER BY last_speed_at ASC LIMIT 1",
                (now - 86400,),
            ).fetchall()]
        except sqlite3.OperationalError as e:
            C.cprint(f"[!] DB 暂锁，跳过本轮等待重试: {e}")
            con.rollback()
            time.sleep(5.0)
            continue

        batch = list(dict.fromkeys(due_l0 + due_l1 + due_l2 + due_speed))
        if batch:
            try:
                with mihomo_batch(tpl, batch) as ports:
                    # L0
                    if due_l0:
                        with cf.ThreadPoolExecutor(max_workers=4) as ex:
                            for fut in cf.as_completed([ex.submit(run_l0_one, ip, ports[ip]) for ip in due_l0]):
                                r = fut.result()
                                DB.record_sample(con, r["ip"], "L0", "g204", r["ok"], r["ms"],
                                                 status=r["status"], detail=r.get("detail", ""))
                                DB.update_tier_l0(con, r["ip"], r["ok"], r["ms"])
                        con.commit()
                    # L1
                    for ip in due_l1:
                        if _STOP:
                            break
                        r1 = run_l1_one(ip, ports[ip])
                        save_l1(con, r1)
                        con.commit()
                        time.sleep(random.uniform(0.3, 0.8))
                    # L2（串行单发，已停用无区分度的 Scamalytics 欺诈分查询）
                    for ip in due_l2:
                        if _STOP:
                            break
                        r2 = run_l2_one(ip, ports[ip], with_exit_ip=True, with_risk=False)
                        save_l2(con, r2)
                        con.commit()
                        time.sleep(random.uniform(1.0, 2.5))
                    # 低频补测速（每轮最多 1 个 active，24h 一次）
                    for ip in due_speed:
                        if _STOP:
                            break
                        v = C.speed_mbps(ports[ip], C.SPEED_URLS[0], timeout=12, retries=1) or 0.0
                        t_sp = time.time()
                        DB.record_sample(con, ip, "SPEED", "speed", v > 0.05, status=f"{v:.2f}M", ts=t_sp)
                        con.execute("UPDATE ips SET last_speed_at=?, last_speed_mbs=? WHERE ip=?", (t_sp, v, ip))
                        con.commit()
                    C.cprint(f"[{time.strftime('%H:%M:%S')}] 心跳 L0={len(due_l0)} L1={len(due_l1)} L2={len(due_l2)} SP={len(due_speed)}")
            except Exception as e:
                C.cprint(f"[!] 本轮异常: {e}")

        if now - last_prune > 6 * 3600:
            n = DB.prune_old_samples(con, keep_days=14)
            con.commit()
            if n:
                C.cprint(f"[i] 清理 14 天前旧样本 {n} 条")
            last_prune = now

        # 分段 sleep 以便响应 SIGTERM
        end = time.time() + args.cycle + random.uniform(-5, 10)
        while not _STOP and time.time() < end:
            time.sleep(1.0)
    C.cprint("[+] 守护进程已优雅退出。")


def cmd_status(args) -> None:
    con = DB.connect()
    rows = DB.compute_scores(con, window_h=args.window)
    tiers: dict[str, int] = {}
    for r in rows:
        tiers[r["tier"]] = tiers.get(r["tier"], 0) + 1
    s_tot = con.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
    C.cprint(f"=== CF 监控库 {DB.DB_PATH} ===")
    C.cprint(f"总 IP: {len(rows)}  |  样本数: {s_tot}  |  池分布: {tiers}")

    # 最近 24h 错误分布
    since = time.time() - 24 * 3600
    errs = con.execute(
        "SELECT probe, status, COUNT(*) c FROM samples WHERE ts>=? AND ok=0 "
        "GROUP BY probe, status ORDER BY c DESC LIMIT 10", (since,)
    ).fetchall()
    if errs:
        C.cprint("最近24h失败Top: " + ", ".join(f"{r['probe']}:{r['status']}({r['c']})" for r in errs))

    def fmt(r):
        pk = f"{r['peak_avail']}%" if r["peak_avail"] is not None else "-"
        yt = f"{r['yt_rate']}%" if r["yt_rate"] is not None else "-"
        xr = f"{r['x_rate']}%" if r["x_rate"] is not None else "-"
        sp = f"{r['last_speed_mbs']:.2f}M" if r["last_speed_mbs"] else "-"
        gem = f"{r['last_gemini_status'] or '-'}/{r['last_gemini_cc'] or ''}"
        mt = f" [{r['eff_manual']}]" if r["eff_manual"] else ""
        return (f"  {r['ip']:<16} {r['tier']:<6} {r['eff_cc'] or '?':<2} "
                f"colo={r['last_colo'] or '-':<3}(d{r['colo_drift']}) "
                f"av={r['avail']:>3}% pk={pk:<4} p50={str(r['p50'] or '-'):<4}ms "
                f"yt={yt:<4} x={xr:<4} gem={gem:<14} sp={sp:<6} "
                f"W={r['web_score']:>4} A={r['ai_score']:>4}{mt}")

    web = sorted([r for r in rows if r["web_ok"]], key=lambda x: -x["web_score"])
    C.cprint(f"\n--- 日常/YouTube/X 候选（合格 {len(web)} 个，按 JP>SG>US 综合分）---")
    for r in web[: args.top]:
        C.cprint(fmt(r))

    ai = sorted([r for r in rows if r["ai_ok"]], key=lambda x: -x["ai_score"])
    C.cprint(f"\n--- AI/Gemini/反重力 候选（合格 {len(ai)} 个，按 JP>SG>US 综合分）---")
    for r in ai[: args.top]:
        C.cprint(fmt(r))

    if not ai:
        soft = sorted([r for r in rows if r["n_gem"] > 0 or r["last_google_cc"]],
                      key=lambda x: -x["ai_score"])
        if soft:
            C.cprint("\n--- 已有 L2 样本但暂未达 ai_ok 的参考 ---")
            for r in soft[:8]:
                C.cprint(fmt(r))


def main() -> None:
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("status")
    ps.add_argument("--top", type=int, default=15)
    ps.add_argument("--window", type=float, default=48.0)

    pc = sub.add_parser("scan")
    pc.add_argument("--quick", action="store_true", help="快速首轮全量 L0 + 优胜 L1/L2")
    pc.add_argument("--conc", type=int, default=8)
    pc.add_argument("--l1-limit", type=int, default=60)
    pc.add_argument("--l2-limit", type=int, default=35)
    pc.add_argument("--speed-limit", type=int, default=15)
    pc.add_argument("--with-risk", action="store_true", help="L2 顺带查非 CF 出口 IP 与 Scamalytics 欺诈分")

    pd = sub.add_parser("daemon")
    pd.add_argument("--cycle", type=int, default=60, help="调度周期秒（默认 60s）")

    args = ap.parse_args()
    if args.cmd == "status":
        cmd_status(args)
    elif args.cmd == "scan":
        cmd_scan(args)
    elif args.cmd == "daemon":
        cmd_daemon(args)


if __name__ == "__main__":
    main()
