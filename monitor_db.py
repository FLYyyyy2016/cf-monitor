#!/usr/bin/env python3
"""SQLite 时序库与评分/分层状态机（work/monitor.db）。

核心设计：
  * 冷/温/热/冷却 四态 + 迟滞（防单次波动反复抖动）
  * 时间衰减可用率（半衰期 12h）+ 晚高峰可用率（19:30–23:30 CST）
  * colo 漂移统计（24h 内出现过几个不同 CF 机房）
  * 双指标评分 + 地区优先级 JP > SG > US（用户延迟最优且 Google 账号归属 JP）
  * releases 表保存每次推送面板的快照，支持一键回滚
"""
from __future__ import annotations

import datetime as dt
import math
import os
import sqlite3
import time
from typing import Any

import common as C

DB_PATH = os.path.join(C.WORK, "monitor.db")

# 地区权重（放开限制：所有非封禁区都能上榜，仅保留温和的延迟/账号偏好）
REGION_WEIGHT = {
    "JP": 1.00,
    "SG": 0.95,
    "TW": 0.92,
    "KR": 0.92,
    "US": 0.90,
    "GB": 0.85,
    "DE": 0.85,
    "NL": 0.85,
    "FR": 0.85,
    "CA": 0.85,
    "AU": 0.85,
}
BLOCKED_REGIONS = {"CN", "HK", "MO", "RU", "BY", "CU", "IR", "KP", "SY"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS ips (
  ip TEXT PRIMARY KEY,
  subnet24 TEXT,
  source TEXT DEFAULT '',
  hint_region TEXT DEFAULT '',
  tier TEXT DEFAULT 'cold',
  consec_ok INTEGER DEFAULT 0,
  consec_fail INTEGER DEFAULT 0,
  cooldown_until REAL DEFAULT 0,
  last_l0_at REAL DEFAULT 0,
  last_l1_at REAL DEFAULT 0,
  last_l2_at REAL DEFAULT 0,
  last_speed_at REAL DEFAULT 0,
  last_loc TEXT DEFAULT '',
  last_colo TEXT DEFAULT '',
  last_google_cc TEXT DEFAULT '',
  last_gemini_status TEXT DEFAULT '',
  last_gemini_cc TEXT DEFAULT '',
  last_yt_cc TEXT DEFAULT '',
  last_yt_status TEXT DEFAULT '',
  last_x_status TEXT DEFAULT '',
  last_exit_ip TEXT DEFAULT '',
  last_risk_score INTEGER,
  last_speed_mbs REAL DEFAULT 0,
  last_ms INTEGER,
  manual_tag TEXT DEFAULT '',
  manual_note TEXT DEFAULT '',
  manual_until REAL DEFAULT 0,
  created_at REAL,
  updated_at REAL
);

CREATE TABLE IF NOT EXISTS samples (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  ip TEXT NOT NULL,
  level TEXT NOT NULL,
  probe TEXT NOT NULL,
  ok INTEGER NOT NULL,
  ms INTEGER,
  is_peak INTEGER NOT NULL DEFAULT 0,
  region TEXT DEFAULT '',
  colo TEXT DEFAULT '',
  status TEXT DEFAULT '',
  detail TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_samples_ip_ts ON samples(ip, ts);
CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts);

CREATE TABLE IF NOT EXISTS releases (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  target TEXT NOT NULL,
  content TEXT NOT NULL,
  prev_content TEXT DEFAULT '',
  summary TEXT DEFAULT ''
);
"""


def is_peak_cst(ts: float | None = None) -> int:
    """北京时间 19:30–23:30 视为晚高峰。"""
    t = ts if ts is not None else time.time()
    cst = dt.datetime.fromtimestamp(t, tz=dt.timezone(dt.timedelta(hours=8)))
    mins = cst.hour * 60 + cst.minute
    return 1 if (19 * 60 + 30) <= mins <= (23 * 60 + 30) else 0


def subnet24(ip: str) -> str:
    parts = ip.split(".")
    return ".".join(parts[:3]) if len(parts) == 4 else ip


def connect(path: str = DB_PATH) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path, timeout=30.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=30000")
    con.executescript(SCHEMA)
    return con


def upsert_ip(con: sqlite3.Connection, ip: str, source: str = "",
              hint_region: str = "", tier: str = "cold") -> bool:
    """插入新 IP；若已存在仅补充缺失的 source/hint_region。返回是否新增。"""
    now = time.time()
    row = con.execute("SELECT ip, source, hint_region FROM ips WHERE ip=?", (ip,)).fetchone()
    if row:
        if (not row["hint_region"] and hint_region) or (source and source not in (row["source"] or "")):
            new_src = row["source"] or ""
            if source and source not in new_src.split(","):
                new_src = ",".join(x for x in (new_src, source) if x)
            con.execute(
                "UPDATE ips SET source=?, hint_region=COALESCE(NULLIF(hint_region,''),?), updated_at=? WHERE ip=?",
                (new_src, hint_region, now, ip),
            )
        return False
    con.execute(
        "INSERT INTO ips (ip, subnet24, source, hint_region, tier, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (ip, subnet24(ip), source, hint_region, tier, now, now),
    )
    return True


def record_sample(con: sqlite3.Connection, ip: str, level: str, probe: str,
                  ok: bool, ms: int | None = None, region: str = "",
                  colo: str = "", status: str = "", detail: str = "",
                  ts: float | None = None) -> None:
    t = ts if ts is not None else time.time()
    con.execute(
        "INSERT INTO samples (ts, ip, level, probe, ok, ms, is_peak, region, colo, status, detail) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (t, ip, level, probe, 1 if ok else 0, ms, is_peak_cst(t),
         region or "", colo or "", status or "", (detail or "")[:200]),
    )


def update_tier_l0(con: sqlite3.Connection, ip: str, ok: bool, ms: int | None,
                   now: float | None = None) -> str:
    """根据 L0 结果更新迟滞状态机：cold -> warm -> active，连续失败进 cooldown。"""
    t = now if now is not None else time.time()
    row = con.execute(
        "SELECT tier, consec_ok, consec_fail, manual_tag, manual_until, "
        "last_google_cc, last_gemini_status FROM ips WHERE ip=?",
        (ip,),
    ).fetchone()
    if not row:
        return "cold"
    tier = row["tier"]
    cok = (row["consec_ok"] or 0) + 1 if ok else 0
    cfail = 0 if ok else (row["consec_fail"] or 0) + 1
    cd_until = 0.0

    # 手动标记 pinned 的不自动打入 cooldown，仅记录计数
    pinned = row["manual_tag"] == "pinned" and (row["manual_until"] == 0 or row["manual_until"] > t)
    bad_region = (row["last_google_cc"] or "") in BLOCKED_REGIONS
    gem_blocked = (row["last_gemini_status"] or "") == "blocked"

    if ok:
        if tier == "cooldown":
            tier = "cold"
        elif tier == "cold" and cok >= 2:
            tier = "warm"
        elif tier == "warm" and cok >= 6 and (pinned or (not bad_region and not gem_blocked)):
            tier = "active"
        elif tier == "active" and not pinned and (bad_region or gem_blocked):
            # 已知送中/Gemini 封锁的节点平滑降回 warm，把 active 预算留给好节点
            tier = "warm"
    else:
        if not pinned:
            if tier == "active" and cfail >= 3:
                tier = "warm"
            elif tier == "warm" and cfail >= 3:
                tier = "cooldown"
                cd_until = t + 3 * 3600
            elif tier == "cold" and cfail >= 2:
                tier = "cooldown"
                cd_until = t + 6 * 3600

    con.execute(
        "UPDATE ips SET tier=?, consec_ok=?, consec_fail=?, cooldown_until=?, "
        "last_l0_at=?, last_ms=COALESCE(?, last_ms), updated_at=? WHERE ip=?",
        (tier, cok, cfail, cd_until, t, ms if ok else None, t, ip),
    )
    return tier


def set_manual(con: sqlite3.Connection, ip: str, tag: str, note: str = "",
               hours: float = 0) -> None:
    """手动反馈闭环：bad_gemini / bad_antigravity / bad_dead / good / pinned / ''(清除)。"""
    now = time.time()
    upsert_ip(con, ip, source="manual")
    until = (now + hours * 3600) if hours > 0 else 0
    tier_sql = ""
    params: list[Any] = [tag, note, until, now]
    if tag == "bad_dead":
        tier_sql = ", tier='cooldown', cooldown_until=?"
        params.append(now + (hours or 24) * 3600)
    elif tag == "pinned":
        tier_sql = ", tier='active', cooldown_until=0"
    elif tag == "good":
        tier_sql = ", tier='warm', cooldown_until=0"
    params.append(ip)
    con.execute(
        f"UPDATE ips SET manual_tag=?, manual_note=?, manual_until=?, updated_at=?{tier_sql} WHERE ip=?",
        params,
    )
    record_sample(con, ip, "FEEDBACK", "manual", ok=tag in ("good", "pinned", ""),
                  status=tag or "clear", detail=note, ts=now)


def prune_old_samples(con: sqlite3.Connection, keep_days: int = 14) -> int:
    cutoff = time.time() - keep_days * 86400
    cur = con.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
    return cur.rowcount


# ---------------------------------------------------------------- 评分与统计


def _ewma_rate(rows: list[sqlite3.Row], now: float, half_life_h: float = 12.0) -> tuple[float | None, int]:
    """时间衰减成功率（0..1）与样本数。"""
    if not rows:
        return None, 0
    lam = math.log(2) / (half_life_h * 3600.0)
    w_sum = 0.0
    ok_sum = 0.0
    for r in rows:
        w = math.exp(-lam * max(0.0, now - r["ts"]))
        w_sum += w
        if r["ok"]:
            ok_sum += w
    return (ok_sum / w_sum if w_sum > 0 else None), len(rows)


def compute_scores(con: sqlite3.Connection, window_h: float = 48.0) -> list[dict[str, Any]]:
    """计算全部 IP 的滑动窗口指标 + 双分（web_score / ai_score）。"""
    now = time.time()
    since = now - window_h * 3600
    since_24 = now - 24 * 3600

    ips = {r["ip"]: dict(r) for r in con.execute("SELECT * FROM ips")}
    by_ip: dict[str, dict[str, list[sqlite3.Row]]] = {}
    for r in con.execute(
        "SELECT ts, ip, probe, ok, ms, is_peak, region, colo, status FROM samples WHERE ts >= ?",
        (since,),
    ):
        by_ip.setdefault(r["ip"], {}).setdefault(r["probe"], []).append(r)

    out: list[dict[str, Any]] = []
    for ip, info in ips.items():
        ps = by_ip.get(ip, {})
        l0 = ps.get("g204", [])
        avail, n_l0 = _ewma_rate(l0, now, half_life_h=12.0)
        peak_rows = [r for r in l0 if r["is_peak"] == 1]
        peak_avail, n_peak = _ewma_rate(peak_rows, now, half_life_h=24.0)

        ms_ok = sorted(r["ms"] for r in l0 if r["ok"] and r["ms"])
        p50 = ms_ok[len(ms_ok) // 2] if ms_ok else None
        p95 = ms_ok[min(len(ms_ok) - 1, int(len(ms_ok) * 0.95))] if ms_ok else None

        # colo 漂移（24h 内不同机房数）
        colos = {r["colo"] for r in ps.get("trace", []) if r["ts"] >= since_24 and r["colo"]}
        colo_drift = len(colos)

        yt_rows = ps.get("youtube", [])
        yt_rate, n_yt = _ewma_rate(yt_rows, now, half_life_h=24.0)
        x_rows = ps.get("x", [])
        x_rate, n_x = _ewma_rate(x_rows, now, half_life_h=24.0)
        gcc_rows = ps.get("google_cc", [])
        gcc_rate, n_gcc = _ewma_rate(gcc_rows, now, half_life_h=24.0)
        gem_rows = ps.get("gemini", [])
        n_gem = len(gem_rows)
        gem_normal = sum(1 for r in gem_rows if r["status"] == "normal")
        gem_blocked = sum(1 for r in gem_rows if r["status"] == "blocked")
        gem_bot = sum(1 for r in gem_rows if r["status"] == "bot_detected")
        gem_suspect = sum(1 for r in gem_rows if r["status"] == "suspect")

        # 决定有效地区：优先 Google 官方认定 → Gemini → YouTube → CF trace → hint
        eff_cc = (
            info["last_google_cc"]
            or info["last_gemini_cc"]
            or info["last_yt_cc"]
            or info["last_loc"]
            or ""
        ).upper()
        reg_w = REGION_WEIGHT.get(eff_cc, 0.80 if eff_cc and eff_cc not in BLOCKED_REGIONS else 0.0)
        is_blocked_reg = eff_cc in BLOCKED_REGIONS

        # 人工标签是否有效
        mtag = info["manual_tag"] or ""
        if info["manual_until"] and info["manual_until"] < now:
            mtag = ""
        yt_cn = (info.get("last_yt_status") or "") in ("cn_redirect", "blocked_region")

        # ---- 日常/流媒体分 (0..100)
        if avail is None or n_l0 == 0 or mtag == "bad_dead":
            web_score = 0.0
        else:
            eff_peak = peak_avail if peak_avail is not None else avail
            lat_score = max(0.0, min(1.0, (2500.0 - (p50 or 2500)) / 2200.0))
            sp_score = min(1.0, (info["last_speed_mbs"] or 0.0) / 2.0)
            media_ok = (
                (yt_rate if yt_rate is not None else 0.5) * 0.6
                + (x_rate if x_rate is not None else 0.5) * 0.4
            )
            web_score = 100.0 * (
                0.35 * avail
                + 0.22 * eff_peak
                + 0.15 * lat_score
                + 0.13 * media_ok
                + 0.10 * reg_w
                + 0.05 * sp_score
            )
            if mtag == "good":
                web_score = min(100.0, web_score + 5.0)
            elif mtag == "pinned":
                web_score = min(100.0, web_score + 8.0)

        # ---- AI / Gemini / 反重力分 (0..100)
        if (avail is None or is_blocked_reg
                or yt_cn
                or (gem_blocked > 0 and gem_normal == 0)
                or mtag in ("bad_dead", "bad_gemini", "bad_antigravity")):
            ai_score = 0.0
        else:
            # Gemini 状态得分（bot_detected 解耦：扣分但不当永久封锁）
            if n_gem > 0:
                gem_score = max(
                    0.0,
                    (gem_normal * 1.0 + gem_suspect * 0.55 + gem_bot * 0.45) / n_gem,
                )
                if gem_blocked > 0 and gem_normal == 0:
                    gem_score = 0.0
            else:
                gem_score = 0.35 if (gcc_rate or 0) > 0 else 0.15

            g_score = gcc_rate if gcc_rate is not None else 0.3
            colo_stab = 1.0 if colo_drift <= 1 else (0.7 if colo_drift == 2 else 0.35)
            risk_sc = info["last_risk_score"]
            ip_clean = 0.8 if risk_sc is None else max(0.0, min(1.0, (100 - risk_sc) / 100.0))

            ai_score = 100.0 * (
                0.30 * gem_score
                + 0.20 * g_score
                + 0.20 * avail
                + 0.18 * reg_w
                + 0.07 * colo_stab
                + 0.05 * ip_clean
            )
            if mtag == "pinned":
                ai_score = min(100.0, ai_score + 8.0)

        # 判断是否具备“合格资格”
        web_ok = (
            mtag != "bad_dead"
            and (avail or 0) >= 0.70
            and n_l0 >= 1
            and not is_blocked_reg
        )
        ai_ok = (
            web_ok
            and not yt_cn
            and mtag not in ("bad_gemini", "bad_antigravity")
            and (info["last_gemini_status"] == "normal" or gem_normal > 0)
            and (gem_blocked == 0 or gem_normal > gem_blocked)
            and (not info["last_google_cc"] or info["last_google_cc"] not in BLOCKED_REGIONS)
        )

        out.append({
            **info,
            "eff_cc": eff_cc,
            "avail": round((avail or 0) * 100),
            "peak_avail": round(peak_avail * 100) if peak_avail is not None else None,
            "n_l0": n_l0,
            "n_peak": n_peak,
            "p50": p50,
            "p95": p95,
            "colo_drift": colo_drift,
            "yt_rate": round(yt_rate * 100) if yt_rate is not None else None,
            "n_yt": n_yt,
            "x_rate": round(x_rate * 100) if x_rate is not None else None,
            "n_x": n_x,
            "gcc_rate": round(gcc_rate * 100) if gcc_rate is not None else None,
            "n_gcc": n_gcc,
            "n_gem": n_gem,
            "gem_normal": gem_normal,
            "gem_bot": gem_bot,
            "gem_blocked": gem_blocked,
            "web_score": round(web_score, 1),
            "ai_score": round(ai_score, 1),
            "web_ok": web_ok,
            "ai_ok": ai_ok,
            "eff_manual": mtag,
        })
    return out
