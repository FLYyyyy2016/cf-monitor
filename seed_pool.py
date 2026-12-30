#!/usr/bin/env python3
"""导入并扩充冷池 IP 到 work/monitor.db（支持本地文件、/tmp/ref-repos 或 GitHub raw）。

来源优先级：
  1. 当前订阅/面板正在用的节点（默认进 warm）
  2. candidates/extra-ips.txt（67 个历史候选）
  3. free-nodes/bestcf 的 JP/SG/US 优选、entryip/50、cfyes/ipv4
  4. free-nodes/bestcf CIDR/low-blocking.txt & low-latency.txt 按 /24 分散随机抽样

只取 IPv4 且端口为 443（或无端口标注）的 Cloudflare 入口 IP，避免混入非 443 反代 IP。

用法:
  ./seed_pool.py                   # 默认导入本地 extra + bestcf（优先读 /tmp/ref-repos，缺则走 raw URL）
  ./seed_pool.py --cidr-sample 80  # 从 CIDR 额外抽样 80 个分散 /24 的冷池 IP
  ./seed_pool.py --extra my.txt
"""
from __future__ import annotations

import argparse
import ipaddress
import os
import random
import re
import urllib.request

import common as C
import monitor_db as DB

LOCAL_BESTCF = "/tmp/ref-repos/free-nodes_bestcf"
RAW_BESTCF = "https://raw.githubusercontent.com/free-nodes/bestcf/main"

BESTCF_LISTS = [
    ("gslege/JP.txt", "bestcf-jp", "JP"),
    ("gslege/SG.txt", "bestcf-sg", "SG"),
    ("gslege/US.txt", "bestcf-us", "US"),
    ("entryip/50.txt", "entryip", ""),
    ("cfyes/ipv4.txt", "cfyes", ""),
    ("wetest/ipv4.txt", "wetest", ""),
    ("vps789/ipv4.txt", "vps789", ""),
]
BESTCF_CIDRS = [
    ("CIDR/low-blocking.txt", "cidr-lowblock"),
    ("CIDR/low-latency.txt", "cidr-lowlat"),
]

IPV4_RE = re.compile(r"^(\d{1,3}(?:\.\d{1,3}){3})(?::(\d+))?(?:#(.*))?$")


def fetch_text(rel: str) -> str:
    local = os.path.join(LOCAL_BESTCF, rel)
    if os.path.exists(local):
        return open(local, encoding="utf-8", errors="replace").read()
    url = f"{RAW_BESTCF}/{rel}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "cf-monitor-seed/1.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.read().decode("utf-8", "replace")
    except Exception:
        return ""


def parse_ip_lines(text: str) -> list[tuple[str, str]]:
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = IPV4_RE.match(line)
        if not m:
            continue
        ip, port, tag = m.group(1), m.group(2), m.group(3) or ""
        if port and port != "443":
            continue  # 跳过非 443 反代 IP
        try:
            addr = ipaddress.IPv4Address(ip)
            if addr.is_private or addr.is_loopback or addr.is_multicast:
                continue
        except ValueError:
            continue
        out.append((ip, tag))
    return out


def sample_cidrs(cidrs: list[tuple[str, str]], total: int,
                 existing_subnets: set[str]) -> list[tuple[str, str]]:
    """按 /24 分散随机抽样，尽量不和已有网段扎堆。"""
    if total <= 0:
        return []
    blocks: list[tuple[ipaddress.IPv4Network, str]] = []
    for cidr_s, src in cidrs:
        try:
            net = ipaddress.IPv4Network(cidr_s, strict=False)
            blocks.append((net, src))
        except ValueError:
            pass
    if not blocks:
        return []
    rng = random.Random()
    picked: list[tuple[str, str]] = []
    seen_s24 = set(existing_subnets)
    tries = 0
    while len(picked) < total and tries < total * 20:
        tries += 1
        net, src = rng.choice(blocks)
        if net.num_addresses <= 4:
            continue
        offset = rng.randint(1, net.num_addresses - 2)
        ip = str(net.network_address + offset)
        s24 = DB.subnet24(ip)
        if s24 in seen_s24 and tries < total * 10:
            continue
        seen_s24.add(s24)
        picked.append((ip, src))
    return picked


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--extra", default=os.path.join(C.HERE, "candidates", "extra-ips.txt"))
    ap.add_argument("--cidr-sample", type=int, default=80, help="从 low-blocking/low-latency CIDR 抽样数")
    ap.add_argument("--no-bestcf", action="store_true")
    args = ap.parse_args()

    con = DB.connect()
    added_by: dict[str, int] = {}

    def add(ip: str, src: str, hint: str = "", tier: str = "cold"):
        if DB.upsert_ip(con, ip, src, hint, tier):
            added_by[src] = added_by.get(src, 0) + 1

    # 1) 当前订阅里已在用的节点 → 直接放 warm（最快复核）
    try:
        _, prof_path = C.cf_profile_uid()
        prof = C.parse_profile(prof_path)
        _, cands = C.split_candidates(prof)
        for c in cands:
            nm = c.get("name") or ""
            hint = ""
            for cc in ("JP", "SG", "US", "GB", "DE", "NL", "FR", "TW", "KR"):
                if f"-{cc}-" in nm:
                    hint = cc
                    break
            add(c["ip"], "current-sub", hint, tier="warm")
    except SystemExit:
        pass

    # 2) 本地 extra-ips.txt
    if args.extra and os.path.exists(args.extra):
        for ip, _ in parse_ip_lines(open(args.extra, encoding="utf-8").read()):
            add(ip, "extra")

    # 3) free-nodes/bestcf
    if not args.no_bestcf:
        for rel, src, hint in BESTCF_LISTS:
            txt = fetch_text(rel)
            if not txt:
                continue
            for ip, tag in parse_ip_lines(txt):
                h = hint
                if not h:
                    for cc in ("JP", "SG", "US"):
                        if f" {cc}" in tag or f"|{cc}" in tag:
                            h = cc
                            break
                add(ip, src, h)

        # 4) CIDR 按 /24 分散抽样
        if args.cidr_sample > 0:
            cidrs = []
            for rel, src in BESTCF_CIDRS:
                txt = fetch_text(rel)
                for line in txt.splitlines():
                    line = line.strip()
                    if line and not line.startswith("#") and "/" in line:
                        cidrs.append((line, src))
            existing_s24 = {r["subnet24"] for r in con.execute("SELECT DISTINCT subnet24 FROM ips")}
            for ip, src in sample_cidrs(cidrs, args.cidr_sample, existing_s24):
                add(ip, src)

    con.commit()
    total = con.execute("SELECT COUNT(*) FROM ips").fetchone()[0]
    s24_n = con.execute("SELECT COUNT(DISTINCT subnet24) FROM ips").fetchone()[0]
    tiers = dict(con.execute("SELECT tier, COUNT(*) FROM ips GROUP BY tier").fetchall())
    C.cprint(f"[+] 冷池导入完成 -> {DB.DB_PATH}")
    C.cprint(f"    新增明细: {added_by}")
    C.cprint(f"    总 IP: {total}  |  独立 /24 网段: {s24_n}  |  池分布: {tiers}")


if __name__ == "__main__":
    main()
