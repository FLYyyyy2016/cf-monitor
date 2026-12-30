#!/usr/bin/env python3
"""01 建立候选池：从 Clash Verge 的 CF(edgetunnel) 订阅提取 vless 模板 + 候选 IP。

用法:
  ./01_pool.py                 # 用订阅里现有 IP
  ./01_pool.py --extra ips.txt # 额外追加 IP（每行一个 IP，可带 :port#标签，自动取 IP 部分）
  ./01_pool.py --profile <uid>
输出: work/pool.json   结构 {template, source, candidates:[{ip,name}]}
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

import common as C


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", help="profile uid（默认自动找 edgetunnel/pages.dev）")
    ap.add_argument("--extra", help="额外 IP 列表文件")
    args = ap.parse_args()

    if args.profile:
        uid = args.profile
        path = os.path.join(C.VERGE_PROFILES, uid + ".yaml")
    else:
        uid, path = C.cf_profile_uid()
    prof = C.parse_profile(path)
    tpl, cands = C.split_candidates(prof)

    seen = {c["ip"] for c in cands}
    if args.extra:
        for line in open(args.extra, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            ip = line.split("#")[0].split(":")[0]
            if re.match(r"^[0-9.]+$", ip) and ip not in seen:
                cands.append({"ip": ip, "name": line})
                seen.add(ip)

    out = {
        "profile_uid": uid,
        "profile_file": path,
        "template": tpl,
        "candidates": cands,
        "selected_now": C.cf_profile_selected(uid),
    }
    os.makedirs(C.WORK, exist_ok=True)
    dst = os.path.join(C.WORK, "pool.json")
    json.dump(out, open(dst, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"[+] 订阅 {uid}  ({os.path.basename(path)})")
    print(f"[+] vless 模板: sni={tpl['servername']} host={tpl['host']} port={tpl['port']}")
    print(f"[+] 候选 IP 共 {len(cands)} 个 -> {dst}")
    print(f"[+] 当前选中的节点: {out['selected_now']}")


if __name__ == "__main__":
    main()
