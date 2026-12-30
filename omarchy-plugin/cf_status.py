#!/usr/bin/env python3
"""Read-only JSON snapshot + safe manual tag helper for the cf-monitor Omarchy plugin.

Reuses monitor_db.py scoring logic directly from ~/cf-monitor
(override with CF_MONITOR_DIR env var or --dir).
"""
from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any

DEFAULT_PROJECT_DIR = os.path.expanduser(os.environ.get("CF_MONITOR_DIR", "~/cf-monitor"))
MAX_IPS = 400
MAX_RELEASES = 20
MAX_EVENTS = 30
MAX_STR = 80
TIER_ORDER = {"active": 0, "warm": 1, "cold": 2, "cooldown": 3}
MARK_ACTIONS = {
    "pin": ("pinned", 0.0),
    "good": ("good", 0.0),
    "bad_gemini": ("bad_gemini", 48.0),
    "bad_antigravity": ("bad_antigravity", 48.0),
    "bad_dead": ("bad_dead", 24.0),
    "clear": ("", 0.0),
}
CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
LINE_IP_RE = re.compile(r"^([0-9a-fA-F:.]+):\d+#(.*)$")


def clean_str(val: Any, max_len: int = MAX_STR) -> str:
    if val is None:
        return ""
    s = CTRL_RE.sub(" ", str(val)).strip()
    return s[:max_len]


def _check_unit(unit: str) -> str:
    try:
        res = subprocess.run(
            ["systemctl", "--user", "is-active", unit],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        out = clean_str(res.stdout or res.stderr, 24)
        return out or "unknown"
    except Exception:
        return "unknown"


def _open_readonly(db_path: str) -> sqlite3.Connection:
    uri = f"file:{db_path}?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error:
        con = sqlite3.connect(db_path, timeout=5.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=5000")
    return con


def _parse_release_ips(text: str) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = LINE_IP_RE.match(line)
        if m:
            items.append({"ip": clean_str(m.group(1), 45), "label": clean_str(m.group(2), 48)})
        else:
            ip_part = line.split(":", 1)[0].split("#", 1)[0].strip()
            if ip_part:
                items.append({"ip": clean_str(ip_part, 45), "label": clean_str(line, 48)})
    return items


def _serialize_ip(row: dict[str, Any], published_map: dict[str, str] | None = None) -> dict[str, Any]:
    ip = clean_str(row.get("ip"), 45)
    node_label = clean_str(published_map.get(ip, ""), 48) if published_map else ""
    return {
        "ip": ip,
        "node_label": node_label,
        "in_release": bool(node_label),
        "subnet24": clean_str(row.get("subnet24"), 20),
        "tier": clean_str(row.get("tier") or "cold", 12),
        "cc": clean_str(row.get("eff_cc"), 8),
        "colo": clean_str(row.get("last_colo"), 12),
        "colo_drift": int(row.get("colo_drift") or 0),
        "avail": int(row.get("avail") or 0),
        "peak_avail": None if row.get("peak_avail") is None else int(row["peak_avail"]),
        "n_l0": int(row.get("n_l0") or 0),
        "p50": None if row.get("p50") is None else int(row["p50"]),
        "speed": round(float(row.get("last_speed_mbs") or 0.0), 2),
        "yt_rate": None if row.get("yt_rate") is None else int(row["yt_rate"]),
        "x_rate": None if row.get("x_rate") is None else int(row["x_rate"]),
        "yt_status": clean_str(row.get("last_yt_status"), 24),
        "gem_status": clean_str(row.get("last_gemini_status"), 24),
        "gem_cc": clean_str(row.get("last_gemini_cc"), 8),
        "google_cc": clean_str(row.get("last_google_cc"), 8),
        "web_score": round(float(row.get("web_score") or 0.0), 1),
        "ai_score": round(float(row.get("ai_score") or 0.0), 1),
        "web_ok": bool(row.get("web_ok")),
        "ai_ok": bool(row.get("ai_ok")),
        "manual_tag": clean_str(row.get("eff_manual"), 24),
        "manual_note": clean_str(row.get("manual_note"), 64),
        "consec_ok": int(row.get("consec_ok") or 0),
        "consec_fail": int(row.get("consec_fail") or 0),
        "last_l0_at": float(row.get("last_l0_at") or 0.0),
        "last_l1_at": float(row.get("last_l1_at") or 0.0),
        "last_l2_at": float(row.get("last_l2_at") or 0.0),
        "source": clean_str(row.get("source"), 40),
    }


def _build_snapshot(project_dir: str) -> dict[str, Any]:
    now = time.time()
    db_path = os.path.join(project_dir, "work", "monitor.db")
    if project_dir not in sys.path:
        sys.path.insert(0, project_dir)

    monitor_state = _check_unit("cf-monitor.service")
    publish_timer_state = _check_unit("cf-publish.timer")
    seed_timer_state = _check_unit("cf-seed.timer")

    if not os.path.exists(db_path):
        return {
            "ok": False,
            "error": f"Database not found: {db_path}",
            "generated_at": now,
            "service": {
                "monitor": monitor_state,
                "active": monitor_state == "active",
                "publish_timer": publish_timer_state,
                "seed_timer": seed_timer_state,
            },
        }

    import monitor_db as DB  # type: ignore

    con = _open_readonly(db_path)
    try:
        rows = DB.compute_scores(con, window_h=48.0)
        total_ips = len(rows)
        total_samples = int(con.execute("SELECT COUNT(*) FROM samples").fetchone()[0] or 0)
        last_sample_row = con.execute("SELECT MAX(ts) FROM samples").fetchone()
        last_sample_at = float(last_sample_row[0] or 0.0) if last_sample_row else 0.0

        tiers = {"active": 0, "warm": 0, "cold": 0, "cooldown": 0}
        web_ok_rows = []
        ai_ok_rows = []
        for r in rows:
            t = r.get("tier") or "cold"
            tiers[t] = tiers.get(t, 0) + 1
            if r.get("web_ok"):
                web_ok_rows.append(r)
            if r.get("ai_ok"):
                ai_ok_rows.append(r)

        web_ok_rows.sort(key=lambda x: (-x["web_score"], -(x["avail"] or 0), x["p50"] or 9999))
        ai_ok_rows.sort(key=lambda x: (-x["ai_score"], -x["web_score"], x["p50"] or 9999))

        # 24h overall & peak availability
        since_24 = now - 24 * 3600
        agg = con.execute(
            "SELECT COUNT(*) AS total, SUM(CASE WHEN ok=1 THEN 1 ELSE 0 END) AS ok_cnt, "
            "SUM(CASE WHEN is_peak=1 THEN 1 ELSE 0 END) AS pk_total, "
            "SUM(CASE WHEN is_peak=1 AND ok=1 THEN 1 ELSE 0 END) AS pk_ok "
            "FROM samples WHERE probe='g204' AND ts >= ?",
            (since_24,),
        ).fetchone()
        g_total = int(agg["total"] or 0)
        g_ok = int(agg["ok_cnt"] or 0)
        pk_total = int(agg["pk_total"] or 0)
        pk_ok = int(agg["pk_ok"] or 0)
        avail_24h = round(100.0 * g_ok / g_total) if g_total > 0 else None
        peak_avail_24h = round(100.0 * pk_ok / pk_total) if pk_total > 0 else None

        # Active-pool 24h availability (reflects actual healthy candidate pool quality)
        act_agg = con.execute(
            "SELECT COUNT(*) AS total, SUM(CASE WHEN s.ok=1 THEN 1 ELSE 0 END) AS ok_cnt "
            "FROM samples s JOIN ips i ON i.ip = s.ip "
            "WHERE s.probe='g204' AND i.tier='active' AND s.ts >= ?",
            (since_24,),
        ).fetchone()
        act_total = int(act_agg["total"] or 0)
        act_ok = int(act_agg["ok_cnt"] or 0)
        active_avail_24h = round(100.0 * act_ok / act_total) if act_total > 0 else None

        # 24 hourly buckets (oldest -> newest)
        now_hour = int(now // 3600) * 3600
        start_bucket = now_hour - 23 * 3600
        buckets: dict[int, list[int]] = {start_bucket + i * 3600: [0, 0] for i in range(24)}
        for r in con.execute(
            "SELECT CAST(ts / 3600 AS INTEGER) * 3600 AS bh, "
            "COUNT(*) AS total, SUM(CASE WHEN ok=1 THEN 1 ELSE 0 END) AS ok_cnt "
            "FROM samples WHERE probe='g204' AND ts >= ? GROUP BY bh",
            (start_bucket,),
        ):
            bh = int(r["bh"])
            if bh in buckets:
                buckets[bh] = [int(r["total"] or 0), int(r["ok_cnt"] or 0)]

        # Also check active-tier hourly buckets for trend chart clarity
        active_buckets: dict[int, list[int]] = {start_bucket + i * 3600: [0, 0] for i in range(24)}
        for r in con.execute(
            "SELECT CAST(s.ts / 3600 AS INTEGER) * 3600 AS bh, "
            "COUNT(*) AS total, SUM(CASE WHEN s.ok=1 THEN 1 ELSE 0 END) AS ok_cnt "
            "FROM samples s JOIN ips i ON i.ip = s.ip "
            "WHERE s.probe='g204' AND i.tier='active' AND s.ts >= ? GROUP BY bh",
            (start_bucket,),
        ):
            bh = int(r["bh"])
            if bh in active_buckets:
                active_buckets[bh] = [int(r["total"] or 0), int(r["ok_cnt"] or 0)]

        trend_24h = []
        for bh in sorted(buckets.keys()):
            tot, ok_c = buckets[bh]
            a_tot, a_ok = active_buckets[bh]
            local_h = dt.datetime.fromtimestamp(bh).strftime("%H")
            trend_24h.append({
                "ts": bh,
                "hour": local_h,
                "total": tot,
                "ok": ok_c,
                "rate": round(100.0 * ok_c / tot) if tot > 0 else None,
                "active_total": a_tot,
                "active_rate": round(100.0 * a_ok / a_tot) if a_tot > 0 else None,
            })

        # Top 24h failure causes (disambiguate google_cc:ok with blocked region)
        fail_counts: dict[str, tuple[str, str, int]] = {}
        for r in con.execute(
            "SELECT probe, status, region, COUNT(*) AS c "
            "FROM samples WHERE ok=0 AND ts >= ? "
            "GROUP BY probe, status, region ORDER BY c DESC LIMIT 60",
            (since_24,),
        ):
            probe = clean_str(r["probe"], 16)
            status = clean_str(r["status"], 24)
            region = clean_str(r["region"], 8)
            cnt = int(r["c"] or 0)
            label_status = region if (probe == "google_cc" and status == "ok" and region) else (status or "fail")
            key = f"{probe}:{label_status}"
            if key in fail_counts:
                p0, s0, c0 = fail_counts[key]
                fail_counts[key] = (p0, s0, c0 + cnt)
            else:
                fail_counts[key] = (probe, label_status, cnt)
        failures_24h = [
            {"key": k, "probe": p, "status": s, "count": c}
            for k, (p, s, c) in sorted(fail_counts.items(), key=lambda kv: -kv[1][2])[:8]
        ]

        # Releases history
        releases_out = []
        published_map: dict[str, str] = {}
        for idx, r in enumerate(con.execute(
            "SELECT id, ts, target, content, prev_content, summary "
            "FROM releases ORDER BY id DESC LIMIT ?",
            (MAX_RELEASES,),
        )):
            cur_items = _parse_release_ips(r["content"] or "")
            if idx == 0:
                for it in cur_items:
                    if it["ip"] and it["label"]:
                        published_map[it["ip"]] = it["label"]
            prev_items = _parse_release_ips(r["prev_content"] or "")
            cur_set = {x["ip"] for x in cur_items}
            prev_set = {x["ip"] for x in prev_items}
            added = sorted(cur_set - prev_set) if prev_set else []
            removed = sorted(prev_set - cur_set) if prev_set else []
            ts_val = float(r["ts"] or 0.0)
            releases_out.append({
                "id": int(r["id"]),
                "ts": ts_val,
                "time": dt.datetime.fromtimestamp(ts_val).strftime("%m-%d %H:%M"),
                "target": clean_str(r["target"], 16),
                "summary": clean_str(r["summary"], 100),
                "count": len(cur_items),
                "added": added[:12],
                "removed": removed[:12],
                "added_count": len(added),
                "removed_count": len(removed),
                "preview": cur_items[:16],
            })

        # Full IP list ordered by usefulness: pinned first, then live release, then active, warm, cold, cooldown
        sorted_all = sorted(
            rows,
            key=lambda x: (
                0 if x.get("eff_manual") == "pinned" else 1,
                0 if (x.get("ip") or "") in published_map else 1,
                TIER_ORDER.get(x.get("tier") or "cold", 9),
                -float(x.get("ai_score") or 0.0),
                -float(x.get("web_score") or 0.0),
                x.get("ip") or "",
            ),
        )
        ips_out = [_serialize_ip(r, published_map) for r in sorted_all[:MAX_IPS]]

        # Recent interesting events (manual feedback + L2 checks + non-ok L1/L0)
        events_out = []
        for r in con.execute(
            "SELECT ts, ip, level, probe, ok, ms, region, colo, status, detail "
            "FROM samples WHERE level IN ('FEEDBACK', 'L2') OR ok=0 "
            "ORDER BY id DESC LIMIT ?",
            (MAX_EVENTS,),
        ):
            ts_val = float(r["ts"] or 0.0)
            events_out.append({
                "ts": ts_val,
                "time": dt.datetime.fromtimestamp(ts_val).strftime("%H:%M:%S"),
                "ip": clean_str(r["ip"], 45),
                "level": clean_str(r["level"], 12),
                "probe": clean_str(r["probe"], 16),
                "ok": bool(r["ok"]),
                "ms": None if r["ms"] is None else int(r["ms"]),
                "region": clean_str(r["region"], 8),
                "colo": clean_str(r["colo"], 12),
                "status": clean_str(r["status"], 28),
                "detail": clean_str(r["detail"], 60),
            })

        best_ai = _serialize_ip(ai_ok_rows[0], published_map) if ai_ok_rows else None
        best_web = _serialize_ip(web_ok_rows[0], published_map) if web_ok_rows else None

        # Keep manual marks list quick to display
        manual_count = sum(1 for r in rows if r.get("eff_manual"))

        return {
            "ok": True,
            "generated_at": now,
            "service": {
                "monitor": monitor_state,
                "active": monitor_state == "active",
                "publish_timer": publish_timer_state,
                "seed_timer": seed_timer_state,
                "last_sample_at": last_sample_at,
                "last_sample_age_s": max(0, int(now - last_sample_at)) if last_sample_at > 0 else None,
            },
            "summary": {
                "total_ips": total_ips,
                "total_samples": total_samples,
                "tiers": tiers,
                "web_ok": len(web_ok_rows),
                "ai_ok": len(ai_ok_rows),
                "live_count": len(published_map),
                "manual_count": manual_count,
                "avail_24h": avail_24h,
                "active_avail_24h": active_avail_24h,
                "peak_avail_24h": peak_avail_24h,
                "best_ai": best_ai,
                "best_web": best_web,
                "latest_release_id": releases_out[0]["id"] if releases_out else None,
                "latest_release_time": releases_out[0]["time"] if releases_out else "",
                "latest_release_summary": releases_out[0]["summary"] if releases_out else "",
            },
            "trend_24h": trend_24h,
            "failures_24h": failures_24h,
            "top_ai": [_serialize_ip(r, published_map) for r in ai_ok_rows[:5]],
            "top_web": [_serialize_ip(r, published_map) for r in web_ok_rows[:5]],
            "ips": ips_out,
            "releases": releases_out,
            "recent_events": events_out,
        }
    finally:
        con.close()


def _run_mark(project_dir: str, ip: str, action: str, hours: float | None, note: str) -> dict[str, Any]:
    try:
        parsed_ip = str(ipaddress.ip_address(ip.strip()))
    except ValueError:
        return {"ok": False, "error": f"Invalid IP: {clean_str(ip, 45)}"}

    if action not in MARK_ACTIONS:
        return {"ok": False, "error": f"Unsupported action: {clean_str(action, 24)}"}

    tag, default_hours = MARK_ACTIONS[action]
    eff_hours = default_hours if hours is None else max(0.0, min(720.0, float(hours)))
    eff_note = clean_str(note, 64)

    if project_dir not in sys.path:
        sys.path.insert(0, project_dir)
    import monitor_db as DB  # type: ignore

    con = DB.connect(os.path.join(project_dir, "work", "monitor.db"))
    try:
        DB.set_manual(con, parsed_ip, tag, eff_note, eff_hours)
        con.commit()
        return {"ok": True, "ip": parsed_ip, "action": action, "tag": tag, "hours": eff_hours}
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=DEFAULT_PROJECT_DIR)
    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("snapshot")

    pm = sub.add_parser("mark")
    pm.add_argument("--ip", required=True)
    pm.add_argument("--action", required=True, choices=sorted(MARK_ACTIONS.keys()))
    pm.add_argument("--hours", type=float, default=None)
    pm.add_argument("--note", default="omarchy-bar")

    args = ap.parse_args()
    cmd = args.cmd or "snapshot"

    try:
        if cmd == "mark":
            payload = _run_mark(args.dir, args.ip, args.action, args.hours, args.note)
        else:
            payload = _build_snapshot(args.dir)
    except Exception as exc:
        payload = {"ok": False, "error": clean_str(exc, 160)}

    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
