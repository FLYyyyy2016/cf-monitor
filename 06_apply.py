#!/usr/bin/env python3
"""06 把 work/ADD.txt 的新标签写回 Clash Verge 的 CF 订阅 profile（本地补丁）。

默认 **dry-run**，只打印会改什么；加 --write 才落盘（会先备份 .bak.<时间戳>）。
只改：proxy name（按 server IP 对应）、proxy-groups 里的成员名、profiles.yaml 的 selected。
不动规则、不动其他订阅。写完在 Clash Verge 里点一下该配置卡片让它重载。

用法:
  ./06_apply.py            # 看 diff
  ./06_apply.py --write    # 真正写
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import sys
import time

import yaml

import common as C

PROXY_LINE = re.compile(r"^(\s*-\s*\{name:\s*)([^,]+)(,\s*server:\s*([0-9.]+).*)$")
GROUP_ITEM = re.compile(r"^(\s*-\s*)(.+?)\s*$")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--add", default=os.path.join(C.WORK, "ADD.txt"))
    ap.add_argument("--profile", help="profile uid")
    args = ap.parse_args()

    if not os.path.exists(args.add):
        sys.exit("[!] 缺 work/ADD.txt，先跑 05_add.py")
    labels = {}
    for line in open(args.add, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        host, _, tag = line.partition("#")
        ip = host.split(":")[0]
        labels[ip] = tag

    uid = args.profile or C.cf_profile_uid()[0]
    path = os.path.join(C.VERGE_PROFILES, uid + ".yaml")
    orig = open(path, encoding="utf-8").read()
    lines = orig.splitlines()

    # 1) proxies 区块改名（按 IP 映射），并记录 old -> new
    rename, used = {}, {}
    n_proxy = 0
    for i, ln in enumerate(lines):
        m = PROXY_LINE.match(ln)
        if not m:
            continue
        old, ip = m.group(2).strip(), m.group(4)
        new = labels.get(ip)
        if not new:
            continue
        if new in used:
            used[new] += 1
            new = f"{new} {used[new]}"
        else:
            used[new] = 1
        if old != new:
            rename[old] = new
            lines[i] = f"{m.group(1)}{new}{m.group(3)}"
            n_proxy += 1

    # 2) 组内成员名跟着改
    n_group = 0
    for i, ln in enumerate(lines):
        m = GROUP_ITEM.match(ln)
        if not m:
            continue
        nm = m.group(2).strip().strip("'\"")
        if nm in rename:
            lines[i] = f"{m.group(1)}{rename[nm]}"
            n_group += 1

    new_text = "\n".join(lines) + "\n"
    changed = new_text != orig

    # 3) profiles.yaml 的 selected 同步
    sel_changes = {}
    pdoc = yaml.safe_load(open(C.VERGE_PROFILES_YAML, encoding="utf-8"))
    for item in pdoc.get("items", []):
        if item.get("uid") != uid:
            continue
        for sel in item.get("selected") or []:
            if sel.get("now") in rename:
                sel_changes[sel["now"]] = rename[sel["now"]]
                sel["now"] = rename[sel["now"]]

    print(f"[*] profile={uid} {os.path.basename(path)}")
    print(f"[*] proxies 改名 {n_proxy} 处 / 组内成员改名 {n_group} 处")
    for o, n in list(rename.items())[:10]:
        print(f"    {o}  ->  {n}")
    if len(rename) > 10:
        print(f"    ... 共 {len(rename)} 条")
    if sel_changes:
        print(f"[*] selected 同步: {sel_changes}")

    if not changed and not sel_changes:
        print("[=] 无变化")
        return

    diff = list(difflib.unified_diff(
        orig.splitlines(), new_text.splitlines(), lineterm="", n=0
    ))
    pruned = 0
    shown = 0
    for d in diff:
        if d.startswith(("---", "+++", "@@")):
            continue
        if shown >= 20:
            break
        print("   ", d)
        shown += 1
        pruned += 1
    if len(diff) > shown:
        print(f"    ... diff 共 {len([d for d in diff if d.startswith(('+','-')) and not d.startswith(('+++','---'))])} 行")

    if not args.write:
        print("\n[i] dry-run。确认无误加 --write 落盘（会先备份）。")
        return

    ts = time.strftime("%Y%m%d-%H%M%S")
    shutil.copy2(path, f"{path}.bak.{ts}")
    shutil.copy2(C.VERGE_PROFILES_YAML, f"{C.VERGE_PROFILES_YAML}.bak.{ts}")
    if changed:
        open(path, "w", encoding="utf-8").write(new_text)
    if sel_changes:
        with open(C.VERGE_PROFILES_YAML, "w", encoding="utf-8") as f:
            yaml.safe_dump(pdoc, f, allow_unicode=True, sort_keys=False)
    print(f"[+] 已写入；备份: {path}.bak.{ts}")
    print("[i] 去 Clash Verge 里点一下该订阅卡片重载（或重启核心）生效。")


if __name__ == "__main__":
    main()
