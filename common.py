#!/usr/bin/env python3
"""CF 优选 IP 工具链公共库。

只做读取 Clash Verge 配置 + 起临时 mihomo 实例探测，不修改 Clash Verge 任何文件
（除非显式调用 06_apply.py --write）。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time

import yaml

HOME = os.path.expanduser("~")
HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(HERE, "work")
VERGE_DIR = os.path.join(
    HOME, ".local/share/io.github.clash-verge-rev.clash-verge-rev"
)
VERGE_PROFILES = os.path.join(VERGE_DIR, "profiles")
VERGE_PROFILES_YAML = os.path.join(VERGE_DIR, "profiles.yaml")
VERGE_CONFIG = os.path.join(VERGE_DIR, "config.yaml")
VERGE_SOCKET = "/run/clash-verge-service/users/1000/verge-mihomo.sock"

MIHOMO = shutil.which("mihomo") or "/usr/bin/mihomo"
CURL = shutil.which("curl") or "/usr/bin/curl"


def ensure_work() -> str:
    os.makedirs(WORK, exist_ok=True)
    return WORK


def have_yaml() -> bool:
    return yaml is not None


# ---------------------------------------------------------------- 订阅定位


def cf_profile_uid(url_key: str = "pages.dev", name_key: str = "edgetunnel") -> tuple[str, str]:
    """在 profiles.yaml 里定位 CF/edgetunnel 订阅。

    返回 (uid, 文件绝对路径)。
    """
    doc = yaml.safe_load(open(VERGE_PROFILES_YAML, encoding="utf-8"))
    for item in doc.get("items", []):
        if item.get("type") != "remote":
            continue
        url = item.get("url") or ""
        name = (item.get("name") or "").lower()
        if url_key in url or name_key in name.lower():
            return item["uid"], os.path.join(VERGE_PROFILES, item["file"])
    raise SystemExit(
        f"[!] 在 {VERGE_PROFILES_YAML} 里找不到 CF 订阅（url 含 {url_key} / 名含 {name_key}）"
    )


def cf_profile_selected(uid: str) -> str | None:
    doc = yaml.safe_load(open(VERGE_PROFILES_YAML, encoding="utf-8"))
    for item in doc.get("items", []):
        if item.get("uid") == uid:
            for sel in item.get("selected") or []:
                if sel.get("name") in ("GLOBAL", "PROXY", "Proxy"):
                    return sel.get("now")
    return None


def live_profile_uid() -> str | None:
    doc = yaml.safe_load(open(VERGE_PROFILES_YAML, encoding="utf-8"))
    return doc.get("current")


def live_profile_name(uid: str) -> str | None:
    doc = yaml.safe_load(open(VERGE_PROFILES_YAML, encoding="utf-8"))
    for item in doc.get("items", []):
        if item.get("uid") == uid:
            return item.get("name") or uid
    return None


def live_mixed_port() -> int:
    """Clash Verge 正在监听的本机 mixed 端口（通常 7897）。"""
    try:
        txt = open(VERGE_CONFIG, encoding="utf-8").read()
        m = re.search(r"^mixed-port:\s*(\d+)", txt, re.M)
        if m:
            return int(m.group(1))
    except OSError:
        pass
    return 7897


# ---------------------------------------------------------------- 订阅解析


def parse_profile(path: str) -> dict:
    """读取订阅 yaml（大文件，safe_load 约 1s）。"""
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def vless_template(proxy: dict) -> dict:
    """提取 vless+ws+tls 连接模板（uuid / sni / host / path / fp）。"""
    ws = proxy.get("ws-opts") or {}
    ech = proxy.get("ech-opts") or {}
    return {
        "type": proxy.get("type"),
        "uuid": proxy.get("uuid"),
        "port": int(proxy.get("port", 443)),
        "tls": bool(proxy.get("tls", True)),
        "servername": proxy.get("servername") or proxy.get("sni"),
        "host": (ws.get("headers") or {}).get("Host") or proxy.get("servername"),
        "path": ws.get("path", "/"),
        "client_fingerprint": proxy.get("client-fingerprint", "chrome"),
        "skip_cert_verify": bool(proxy.get("skip-cert-verify", False)),
        "alpn": proxy.get("alpn") or None,
        "udp": bool(proxy.get("udp", False)),
        # 关键：真实订阅节点带 ECH，探测不带上就会把「ECH 下必然失败」的 IP 误判成好节点
        "ech": ({"enable": True,
                 "query_server_name": ech.get("query-server-name") or ech.get("query_server_name")}
                if ech.get("enable") else None),
    }


def split_candidates(profile: dict) -> tuple[dict, list[dict]]:
    """从订阅返回 (模板, 候选列表)。候选 = 每个不同 server IP 一条。"""
    cands = []
    tpl = None
    for p in profile.get("proxies") or []:
        if p.get("type") != "vless":
            continue
        ip = p.get("server")
        if not ip or not re.match(r"^[0-9.]+$", str(ip)):
            continue  # 跳过「备用-直连域名」这类
        if tpl is None:
            tpl = vless_template(p)
        cands.append({"ip": ip, "name": p.get("name"), "server_name": p.get("servername")})
    if tpl is None:
        raise SystemExit("[!] 订阅里没有 vless+ws 节点，无法提取模板")
    return tpl, cands


# ---------------------------------------------------------------- 临时 mihomo


def _free_base(n: int = 90, base: int = 23000) -> int:
    """找一个有 n 个连续空闲端口的起点。"""
    for b in range(base, base + 500):
        ok = True
        socks = []
        for i in range(n):
            s = socket.socket()
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(("127.0.0.1", b + i))
                socks.append(s)
            except OSError:
                ok = False
                break
        for s in socks:
            s.close()
        if ok:
            return b
    raise SystemExit("[!] 找不到连续空闲端口")


def gen_test_config(tpl: dict, ips: list[str], ports: list[int], extra_listeners: bool = True) -> str:
    """生成临时探测用 mihomo 配置文本：每个 IP 一个 mixed 端口。

    注意：必须与真实订阅节点一致 —— 带 ech-opts 时 DNS 也要开（ECH 需要查 HTTPS RR），
    否则会把「真实配置下 ECH 握手失败」的 IP 误判成可用（2026-12-29 实测 ES/NL 两 IP 4/4 失败）。
    """
    ech = tpl.get("ech") or {}
    L = ["allow-lan: false", "log-level: warning"]
    if ech.get("enable"):
        qsn = ech.get("query_server_name")
        L += [
            "dns:",
            "  enable: true",
            "  default-nameserver: [223.5.5.5, 119.29.29.29]",
            "  nameserver: [https://dns.alidns.com/dns-query]",
        ]
        pol = [d for d in {tpl.get("servername"), qsn} if d]
        if pol:
            L.append("  nameserver-policy:")
            for d in pol:
                L.append(f"    {d}: https://dns.alidns.com/dns-query")
    else:
        L += ["dns:", "  enable: false"]
    L.append("listeners:")
    for i, (ip, port) in enumerate(zip(ips, ports)):
        L += [f"- name: in{i}", f"  port: {port}", f"  proxy: {ip}", "  type: mixed"]
    L.append("proxies:")
    for ip in ips:
        L += [
            f"- name: {ip}",
            f"  type: vless",
            f"  server: {ip}",
            f"  port: {tpl['port']}",
            f"  uuid: {tpl['uuid']}",
            f"  tls: {str(tpl['tls']).lower()}",
            "  udp: false",
            f"  client-fingerprint: {tpl['client_fingerprint']}",
            f"  servername: {tpl['servername']}",
            "  network: ws",
            "  ws-opts:",
            "    headers:",
            f"      Host: {tpl['host']}",
            f"    path: {tpl['path']}",
        ]
        if tpl.get("alpn"):
            L.append("  alpn:")
            for a in tpl["alpn"]:
                L.append(f"    - {a}")
        if tpl.get("skip_cert_verify"):
            L.append("  skip-cert-verify: true")
        if ech.get("enable"):
            L.append("  ech-opts:")
            L.append("    enable: true")
            if ech.get("query_server_name"):
                L.append(f"    query-server-name: {ech['query_server_name']}")
    L += ["rules:", "- MATCH,DIRECT", ""]
    return "\n".join(L)


def wait_port(port: int, timeout: float = 8.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        with socket.socket() as s:
            s.settimeout(0.4)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.15)
    return False


@contextlib.contextmanager
def temp_mihomo(tpl: dict, ips: list[str], keep_log: str | None = None):
    """起一个临时 mihomo 实例（独立 -d 目录，不碰 Clash Verge），yield {ip: port}。"""
    workdir = ensure_work()
    base = _free_base(max(len(ips), 1))
    ports = [base + i for i in range(len(ips))]
    cfg = os.path.join(workdir, "test.yaml")
    with open(cfg, "w", encoding="utf-8") as f:
        f.write(gen_test_config(tpl, ips, ports))
    logpath = keep_log or os.path.join(workdir, "test.log")
    logf = open(logpath, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [MIHOMO, "-d", workdir, "-f", cfg], stdout=logf, stderr=subprocess.STDOUT
    )
    try:
        for p in ports:
            if not wait_port(p):
                raise SystemExit(f"[!] 临时 mihomo 端口 {p} 未起来，看 {logpath}")
        json.dump(
            {ip: port for ip, port in zip(ips, ports)},
            open(os.path.join(workdir, "ports.json"), "w"),
            indent=1,
        )
        yield {ip: port for ip, port in zip(ips, ports)}
    finally:
        proc.terminate()
        with contextlib.suppress(Exception):
            proc.wait(timeout=3)
        if proc.poll() is None:
            proc.kill()
        logf.close()


# ---------------------------------------------------------------- 探测原语


def curl(argv: list[str], timeout: float = 30.0) -> tuple[int, str]:
    p = subprocess.run(
        [CURL, "-s", "-m", str(int(timeout))] + argv,
        capture_output=True,
        text=True,
        errors="replace",
    )
    return p.returncode, p.stdout


def exit_loc(port: int, timeout: float = 12.0) -> tuple[str, float]:
    """经代理取 cloudflare trace 的 loc（出口国家），返回 (loc, 耗时ms)。"""
    t0 = time.time()
    rc, out = curl(["-x", f"http://127.0.0.1:{port}", "https://www.cloudflare.com/cdn-cgi/trace"], timeout)
    dt = (time.time() - t0) * 1000
    if rc != 0:
        return "DEAD", dt
    m = re.search(r"^loc=(\S+)", out, re.M)
    return (m.group(1) if m else "??"), dt


GOOGLE_SEARCH = "https://www.google.com/search?q={q}&num=10"
GOOGLE_HOME = "https://www.google.com/"
GEMINI = "https://gemini.google.com/"


def classify(curl_out: str) -> str:
    """把 curl -w '%{http_code} %{redirect_url}' 的输出判成 OK / RISK / TIMEOUT / 状态码。"""
    out = (curl_out or "").strip()
    if not out:
        return "TIMEOUT"
    code = out.split()[0]
    red = out.split(" ", 1)[1] if " " in out else ""
    if "sorry" in red or code == "429":
        return "RISK"
    if code in ("200", "204", "302"):
        return "OK"
    if code == "000":
        return "TIMEOUT"
    return code


async def _acurl(port: int, url: str, timeout: float = 20.0) -> tuple[str, float]:
    t0 = time.time()
    proc = await asyncio.create_subprocess_exec(
        CURL, "-s", "-m", str(int(timeout)),
        "-x", f"http://127.0.0.1:{port}", "-o", "/dev/null",
        "-w", "%{http_code} %{redirect_url}", url,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    return out.decode(errors="replace"), (time.time() - t0) * 1000


SPEED_URLS = [
    "https://cachefly.cachefly.net/5mb.test",
    "https://cachefly.cachefly.net/1mb.test",
    "https://proof.ovh.net/files/1Mb.dat",
]


def speed_mbps(port: int, url: str | None = None, timeout: float = 25.0,
               retries: int = 2) -> float | None:
    """下载测速，返回 MB/s；全部尝试失败返回 None。只认 HTTP 200。"""
    urls = [url] if url else SPEED_URLS
    for _ in range(retries):
        for u in urls:
            rc, out = curl(
                ["-x", f"http://127.0.0.1:{port}", "-o", "/dev/null",
                 "-w", "%{http_code} %{speed_download}", u],
                timeout,
            )
            parts = out.strip().split()
            if rc == 0 and len(parts) == 2 and parts[0] == "200":
                try:
                    v = round(float(parts[1]) / 1_000_000, 2)
                    if v > 0.01:
                        return v
                except ValueError:
                    pass
    return None


def live_selector_now(selector: str = "GLOBAL") -> tuple[str | None, str | None]:
    """只读查询 Clash Verge 正在生效的节点（走 unix socket）。"""
    if not os.path.exists(VERGE_SOCKET):
        return None, None
    p = subprocess.run(
        [CURL, "-s", "-m", "5", "--unix-socket", VERGE_SOCKET,
         f"http://localhost/proxies/{selector}"],
        capture_output=True, text=True,
    )
    if p.returncode != 0 or not p.stdout.strip():
        return None, None
    try:
        return json.loads(p.stdout).get("now"), json.loads(p.stdout).get("type")
    except json.JSONDecodeError:
        return None, None


def selector_delay(name: str, timeout_ms: int = 8000) -> int | None:
    import urllib.parse

    q = urllib.parse.quote(name, safe="")
    p = subprocess.run(
        [CURL, "-s", "-m", str(timeout_ms // 1000 + 6), "--unix-socket", VERGE_SOCKET,
         f"http://localhost/proxies/{q}/delay?timeout={timeout_ms}"
         "&url=http://www.gstatic.com/generate_204"],
        capture_output=True, text=True,
    )
    try:
        return json.loads(p.stdout).get("delay")
    except Exception:
        return None


def cprint(*a, **kw):
    print(*a, **kw, flush=True)


GSTATIC_204 = "http://www.gstatic.com/generate_204"


def avail_probe(port: int, n: int = 5, timeout: float = 5.0,
                url: str = GSTATIC_204, gap: float = 0.0) -> dict:
    """新开连接可用性采样（每次都是新的 curl 进程/新 TCP+TLS，等价 Clash Verge 单次测速）。

    返回 {ok, n, rate(0-100), ms:[成功样本 ms...], p50}
    """
    ok = 0
    ms_list: list[int] = []
    for k in range(n):
        if k and gap:
            time.sleep(gap)
        rc, out = curl(
            ["-x", f"http://127.0.0.1:{port}", "-o", "/dev/null",
             "-w", "%{http_code} %{time_total}", url],
            timeout,
        )
        parts = (out or "").strip().split()
        if rc == 0 and parts and parts[0] in ("200", "204", "302"):
            ok += 1
            try:
                ms_list.append(int(float(parts[1]) * 1000))
            except (ValueError, IndexError):
                pass
    ms_list.sort()
    p50 = ms_list[len(ms_list) // 2] if ms_list else None
    return {"ok": ok, "n": n, "rate": round(ok * 100.0 / max(n, 1)),
            "ms": ms_list, "p50": p50}
