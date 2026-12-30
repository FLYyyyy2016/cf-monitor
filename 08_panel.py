#!/usr/bin/env python3
"""08 把优选 IP 列表写回 EdgeTunnel 云端面板（/admin/ADD.txt），让订阅源真更新。

面板地址与管理员密码不写进仓库，放在 ~/.config/cf-monitor/edgetunnel.env（600），
也可用 PANEL_ENV 指定文件或用 PANEL_URL / PANEL_PASSWORD 环境变量覆盖：
  PANEL_URL=https://your-edgetunnel.pages.dev
  PANEL_PASSWORD=...
本脚本自动 source 该文件；也可用环境变量 PANEL_URL / PANEL_PASSWORD 覆盖。

流程：POST /login 拿 auth cookie → GET /admin/ADD.txt（旧值，备份到 work/）
     → POST /admin/ADD.txt（新值）→ 再 GET 回读校验 → 拉一次 /sub?token=..&clash 校验节点名

用法:
  ./08_panel.py                      # 默认用 work/ADD-12.txt，改完校验
  ./08_panel.py --add work/ADD.txt
  ./08_panel.py --dry                # 只看将写入什么，不动面板
"""
from __future__ import annotations

import argparse
import difflib
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

import common as C

ENV_FILE = os.path.expanduser(
    os.environ.get("PANEL_ENV") or "~/.config/cf-monitor/edgetunnel.env"
)


def load_creds() -> tuple[str, str]:
    url, pwd = os.environ.get("PANEL_URL"), os.environ.get("PANEL_PASSWORD")
    if (not url or not pwd) and os.path.exists(ENV_FILE):
        for line in open(ENV_FILE, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip("'\"")
            if k == "PANEL_URL" and not url:
                url = v
            if k == "PANEL_PASSWORD" and not pwd:
                pwd = v
    if not url or not pwd:
        sys.exit(f"[!] 缺 PANEL_URL / PANEL_PASSWORD（放 {ENV_FILE} 或环境变量）")
    return url.rstrip("/"), pwd


class Panel:
    def __init__(self, base: str, pwd: str, timeout: int = 25):
        self.base = base
        self.pwd = pwd
        self.timeout = timeout
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar),
            urllib.request.HTTPSHandler(),
        )
        self.op.addheaders = [("User-Agent", "Mozilla/5.0 cf-ip-opt/08")]

    def _req(self, method: str, path: str, data: bytes | None = None,
             ctype: str | None = None) -> tuple[int, str]:
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if ctype:
            req.add_header("Content-Type", ctype)
        try:
            with self.op.open(req, timeout=self.timeout) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")

    def login(self) -> None:
        body = urllib.parse.urlencode({"password": self.pwd}).encode()
        code, out = self._req("POST", "/login", body, "application/x-www-form-urlencoded")
        ok = False
        try:
            ok = bool(json.loads(out).get("success"))
        except Exception:
            pass
        if not ok or not any(c.name == "auth" for c in self.jar):
            sys.exit(f"[!] 面板登录失败 (http={code}): {out[:200]}")
        C.cprint(f"[+] 面板登录成功: {self.base}")

    def get_add(self) -> str:
        code, out = self._req("GET", "/admin/ADD.txt?_t=%d" % int(time.time() * 1000))
        if code != 200:
            sys.exit(f"[!] 读 ADD.txt 失败 (http={code})")
        return out

    def post_add(self, content: str) -> str:
        code, out = self._req("POST", "/admin/ADD.txt", content.encode("utf-8"),
                              "text/plain;charset=utf-8")
        if code != 200:
            sys.exit(f"[!] 写 ADD.txt 失败 (http={code}): {out[:200]}")
        return out

    def sub_token(self) -> str | None:
        code, out = self._req("GET", "/admin/config.json?_t=%d" % int(time.time() * 1000))
        if code != 200:
            return None
        try:
            return (json.loads(out).get("优选订阅生成") or {}).get("TOKEN")
        except Exception:
            return None

    def verify_sub(self, token: str, expect_ips: list[str]) -> bool:
        url = f"{self.base}/sub?token={token}&clash"
        req = urllib.request.Request(url, headers={"User-Agent": "clash-verge/v2.1.0"})
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                txt = r.read().decode("utf-8", "replace")
        except Exception as e:
            C.cprint(f"[!] 拉订阅源校验失败: {e}")
            return False
        names = re.findall(r"^\s*-\s*\{?name:\s*([^,}\n]+)", txt, re.M)
        hit = [ip for ip in expect_ips if ip in txt]
        C.cprint(f"[+] 订阅源返回 {len(txt)} 字节 / {len(names)} 个节点；命中新 IP {len(hit)}/{len(expect_ips)}")
        for n in names[:6]:
            C.cprint("    " + n.strip())
        return len(hit) >= max(1, len(expect_ips) // 2)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--add", default=os.path.join(C.WORK, "ADD-12.txt"),
                    help="要写入面板的优选列表文件（默认 work/ADD-12.txt）")
    ap.add_argument("--dry", action="store_true", help="只看 diff，不写面板")
    args = ap.parse_args()

    new = open(args.add, encoding="utf-8").read().strip() + "\n"
    ips = [l.split(":")[0] for l in new.splitlines() if l and not l.startswith("#")]

    base, pwd = load_creds()
    p = Panel(base, pwd)
    p.login()
    old = p.get_add()

    C.cprint(f"[*] 面板当前 {len(old.splitlines())} 行 -> 新 {len(new.splitlines())} 行（来自 {args.add}）")
    for d in difflib.unified_diff(old.splitlines(), new.splitlines(),
                                  "panel(旧)", "new(新)", lineterm="", n=0):
        if d.startswith(("---", "+++", "@@")):
            continue
        C.cprint("    " + d)

    if args.dry:
        C.cprint("[i] --dry，未写面板。")
        return

    os.makedirs(C.WORK, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S")
    bak = os.path.join(C.WORK, f"panel-ADD.bak.{ts}.txt")
    open(bak, "w", encoding="utf-8").write(old)
    C.cprint(f"[+] 旧列表已备份 -> {bak}")

    C.cprint("[*] POST /admin/ADD.txt ...")
    C.cprint("    响应: " + p.post_add(new)[:200])

    after = p.get_add()
    ok = after.strip() == new.strip()
    C.cprint(f"[{'✓' if ok else '✗'}] 回读校验: 面板 ADD.txt {'与新列表一致' if ok else '不一致！'}")
    if not ok:
        sys.exit(1)

    if ips:
        tok = p.sub_token()
        if tok:
            p.verify_sub(tok, ips)
    C.cprint("[+] 完成：本地 Clash Verge 点一下该订阅卡片立即生效（自动更新间隔 180 分钟）。")


if __name__ == "__main__":
    main()
