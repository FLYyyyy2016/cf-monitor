#!/usr/bin/env python3
"""100% 匿名多层探测原语（零账号、零 Cookie Jar、保护主账号风控）。

移植与融合自源码实查：
  * sinspired/CloudflareBestIP:
      - GetGoogleCountry (policies.google.com/terms, 禁用 Cookie Jar)
      - CheckGemini (/sorry/ 与地区封锁解耦 + 功能 flag edHLke/XgpeRd)
      - CheckX (测真实 x.com 首页，区分 IPv6 拒绝与 challenge)
      - non-CF exit IP 多源轮询降级
  * beck-8/subs-check:
      - CheckGemini 兼容正则
      - CheckYoutube (youtube.com/premium?hl=en, 送中检测 + 5 条降级正则)
      - CheckIPRisk (scamalytics.com 匿名欺诈分)
"""
from __future__ import annotations

import html
import json
import re
import time
import urllib.parse
from typing import Any

import requests

# ---------------------------------------------------------------- 常量与映射

UA_CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

ALPHA3_TO_ALPHA2 = {
    "USA": "US", "CAN": "CA", "MEX": "MX", "GBR": "GB", "IRL": "IE",
    "FRA": "FR", "DEU": "DE", "ESP": "ES", "ITA": "IT", "NLD": "NL",
    "BEL": "BE", "CHE": "CH", "AUT": "AT", "SWE": "SE", "NOR": "NO",
    "DNK": "DK", "FIN": "FI", "POL": "PL", "PRT": "PT", "CZE": "CZ",
    "GRC": "GR", "BGR": "BG", "CYP": "CY", "EST": "EE", "HRV": "HR",
    "HUN": "HU", "LVA": "LV", "LTU": "LT", "LUX": "LU", "MLT": "MT",
    "ROU": "RO", "SVK": "SK", "SVN": "SI", "ISL": "IS", "LIE": "LI",
    "JPN": "JP", "KOR": "KR", "SGP": "SG", "HKG": "HK", "MAC": "MO",
    "CHN": "CN", "TWN": "TW", "AUS": "AU", "NZL": "NZ", "IND": "IN",
    "IDN": "ID", "MYS": "MY", "THA": "TH", "VNM": "VN", "PHL": "PH",
    "BRA": "BR", "ARG": "AR", "CHL": "CL", "COL": "CO", "ZAF": "ZA",
    "TUR": "TR", "ARE": "AE", "SAU": "SA", "ISR": "IL", "UKR": "UA",
    "RUS": "RU", "BLR": "BY", "CUB": "CU", "IRN": "IR", "PRK": "KP",
    "SYR": "SY", "EGY": "EG",
}

GEMINI_BLOCKED_ALPHA3 = {
    "CHN", "RUS", "BLR", "CUB", "IRN", "PRK", "SYR", "HKG", "MAC",
}

BLOCKED_ALPHA2 = {"CN", "HK", "MO", "RU", "BY", "CU", "IR", "KP", "SY"}

GOOGLE_COUNTRY_NAMES = {
    "united states": "US", "united kingdom": "GB", "united arab emirates": "AE",
    "south korea": "KR", "north korea": "KP", "czech republic": "CZ", "czechia": "CZ",
    "hong kong": "HK", "macau": "MO", "taiwan": "TW", "new zealand": "NZ",
    "saudi arabia": "SA", "south africa": "ZA", "costa rica": "CR",
    "dominican republic": "DO", "russia": "RU", "belarus": "BY", "china": "CN",
    "cuba": "CU", "iran": "IR", "syria": "SY", "japan": "JP", "singapore": "SG",
    "canada": "CA", "australia": "AU", "germany": "DE", "france": "FR",
    "netherlands": "NL", "india": "IN", "brazil": "BR", "mexico": "MX",
    "ireland": "IE", "italy": "IT", "spain": "ES", "switzerland": "CH",
    "sweden": "SE", "norway": "NO", "denmark": "DK", "finland": "FI",
    "poland": "PL", "portugal": "PT", "austria": "AT", "belgium": "BE",
    "thailand": "TH", "malaysia": "MY", "indonesia": "ID", "philippines": "PH",
    "vietnam": "VN", "turkey": "TR", "israel": "IL", "ukraine": "UA",
    "egypt": "EG", "argentina": "AR", "chile": "CL", "colombia": "CO",
    "peru": "PE", "greece": "GR", "romania": "RO", "hungary": "HU",
    "bulgaria": "BG", "croatia": "HR", "slovakia": "SK", "slovenia": "SI",
    "estonia": "EE", "latvia": "LV", "lithuania": "LT", "luxembourg": "LU",
}

RE_POLICIES_CC = re.compile(r'"Vcenbf"\s*:\s*"([A-Z]{2})"')
RE_POLICIES_A3 = re.compile(r'\d,\d,200,"([A-Z]{3})"')
RE_HTML_TAGS = re.compile(r"<[^>]+>")

RE_GEMINI_LIST = [
    re.compile(r'\[1,null,null,\d+,\d+,\\?"([A-Z]{3})\\?"'),
    re.compile(r',2,1,200,"([A-Z]{3})"'),
]
RE_GEMINI_EDHLKE = re.compile(r'\[45700351,null,(true|false),null,null,null,\\?"edHLke\\?"\]')
RE_GEMINI_XGPERD = re.compile(r'\[45631641,null,(true|false),null,null,null,\\?"XgpeRd\\?"\]')

RE_YOUTUBE_LIST = [
    re.compile(r'"INNERTUBE_CONTEXT_GL"\s*:\s*"([^"]+)"'),
    re.compile(r'id=["\']country-code["\'][^>]*>\s*([A-Za-z]{2,3})\s*<'),
    re.compile(r'"GL"\s*:\s*"([A-Za-z]{2})"'),
    re.compile(r'"countryCode"\s*:\s*"([A-Za-z]{2})"'),
    re.compile(r'"country_code"\s*:\s*"([A-Za-z]{2})"'),
]

NON_CF_IP_ENDPOINTS = [
    ("ident.me", "https://ident.me/json"),
    ("tnedi.me", "https://tnedi.me/json"),
    ("seeip", "https://api.seeip.org/geoip"),
    ("checkip.info", "https://checkip.info/json"),
    ("aws", "https://checkip.amazonaws.com/"),
]

_rr_idx = 0


def _proxies(port: int) -> dict[str, str]:
    p = f"http://127.0.0.1:{port}"
    return {"http": p, "https": p}


def _classify_err(exc: Exception) -> str:
    msg = str(exc).lower()
    if "timed out" in msg or "timeout" in msg:
        return "timeout"
    if "alpn" in msg:
        return "alpn"
    if "ssl" in msg or "tls" in msg or "certificate" in msg:
        return "tls"
    if "eof" in msg or "connection reset" in msg or "remote disconnected" in msg:
        return "reset"
    if "proxy" in msg or "refused" in msg:
        return "proxy"
    return type(exc).__name__.lower()


def _anon_get(port: int, url: str, timeout: float = 10.0,
              headers: dict[str, str] | None = None,
              max_bytes: int = 1 << 20,
              stop_on_sorry: bool = False,
              allowed_hosts: set[str] | None = None,
              max_redirects: int = 5) -> tuple[requests.Response | None, str, str, int]:
    """完全无状态的 HTTP GET：不带 Cookie Jar、trust_env=False、手动跟重定向。

    返回 (resp, body_text, flag, elapsed_ms)
      flag: "" | "sorry" | "redirect_outside" | "too_many_redirects"
    """
    hdrs = {
        "User-Agent": UA_CHROME,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Connection": "close",
    }
    if headers:
        hdrs.update(headers)

    t0 = time.time()
    cur = url
    px = _proxies(port)
    for hop in range(max_redirects + 1):
        with requests.get(
            cur,
            proxies=px,
            headers=hdrs,
            timeout=timeout,
            allow_redirects=False,
            stream=True,
        ) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location") or ""
                nxt = urllib.parse.urljoin(cur, loc)
                if stop_on_sorry and "/sorry/" in nxt:
                    return resp, "", "sorry", int((time.time() - t0) * 1000)
                if allowed_hosts:
                    host = (urllib.parse.urlparse(nxt).hostname or "").lower()
                    if host not in allowed_hosts:
                        return resp, nxt, "redirect_outside", int((time.time() - t0) * 1000)
                if hop >= max_redirects:
                    return resp, nxt, "too_many_redirects", int((time.time() - t0) * 1000)
                cur = nxt
                continue
            chunks = []
            got = 0
            for c in resp.iter_content(chunk_size=16384):
                chunks.append(c)
                got += len(c)
                if got >= max_bytes:
                    break
            body = b"".join(chunks).decode("utf-8", "replace")
            return resp, body, "", int((time.time() - t0) * 1000)
    return None, "", "too_many_redirects", int((time.time() - t0) * 1000)


# ---------------------------------------------------------------- L0 / L1


def probe_l0(port: int, timeout: float = 5.0) -> dict[str, Any]:
    """L0 物理+协议层：新连接 gstatic generate_204（0 风控）。"""
    t0 = time.time()
    try:
        with requests.get(
            "http://www.gstatic.com/generate_204",
            proxies=_proxies(port),
            headers={"Connection": "close", "User-Agent": UA_CHROME},
            timeout=timeout,
            allow_redirects=False,
        ) as r:
            ms = int((time.time() - t0) * 1000)
            ok = r.status_code in (200, 204, 302)
            return {"ok": ok, "ms": ms, "status": str(r.status_code), "detail": ""}
    except Exception as e:
        return {"ok": False, "ms": int((time.time() - t0) * 1000),
                "status": _classify_err(e), "detail": str(e)[:120]}


def probe_cf_trace(port: int, timeout: float = 8.0) -> dict[str, Any]:
    """L1 CF 边缘画像：记录 loc + colo（机房）+ ip。"""
    t0 = time.time()
    try:
        resp, body, _, ms = _anon_get(
            port, "https://www.cloudflare.com/cdn-cgi/trace",
            timeout=timeout, max_bytes=16384,
        )
        if not resp or resp.status_code != 200:
            return {"ok": False, "ms": ms, "loc": "", "colo": "", "ip": "",
                    "status": f"http_{resp.status_code if resp else 0}"}
        kv = dict(line.split("=", 1) for line in body.splitlines() if "=" in line)
        return {
            "ok": bool(kv.get("loc")),
            "ms": ms,
            "loc": kv.get("loc", ""),
            "colo": kv.get("colo", ""),
            "ip": kv.get("ip", ""),
            "status": "ok",
        }
    except Exception as e:
        return {"ok": False, "ms": int((time.time() - t0) * 1000),
                "loc": "", "colo": "", "ip": "", "status": _classify_err(e),
                "detail": str(e)[:120]}


def probe_youtube(port: int, timeout: float = 10.0) -> dict[str, Any]:
    """L1 YouTube 解锁与送中检测（移植 beck-8/subs-check CheckYoutube）。"""
    t0 = time.time()
    try:
        resp, body, flag, ms = _anon_get(
            port, "https://www.youtube.com/premium?hl=en",
            timeout=timeout,
            headers={"Accept-Language": "zh-CN,zh;q=0.9"},
            max_bytes=2 << 20,
            stop_on_sorry=True,
        )
        if flag == "sorry":
            return {"ok": False, "ms": ms, "region": "", "status": "sorry"}
        if not resp or resp.status_code < 200 or resp.status_code >= 300:
            return {"ok": False, "ms": ms, "region": "",
                    "status": f"http_{resp.status_code if resp else 0}"}
        if "www.google.cn" in body:
            return {"ok": False, "ms": ms, "region": "CN", "status": "cn_redirect"}
        low = body.lower()
        if ("premium is not available in your country" in low
                or "premium is not available in your region" in low):
            return {"ok": False, "ms": ms, "region": "", "status": "unavailable"}
        unlocked = ("youtube premium" in low or "ad-free" in low
                    or '"browseid":"spunlimited"' in low
                    or "premium" in low and '"innertube_context_gl"' in low)
        region = ""
        for rx in RE_YOUTUBE_LIST:
            m = rx.search(body)
            if m:
                region = m.group(1).upper()
                break
        if region and region in BLOCKED_ALPHA2:
            return {"ok": False, "ms": ms, "region": region, "status": "blocked_region"}
        if unlocked and region:
            return {"ok": True, "ms": ms, "region": region, "status": "unlocked"}
        if unlocked:
            return {"ok": True, "ms": ms, "region": region, "status": "ok_noregion"}
        return {"ok": False, "ms": ms, "region": region, "status": "unknown"}
    except Exception as e:
        return {"ok": False, "ms": int((time.time() - t0) * 1000),
                "region": "", "status": _classify_err(e), "detail": str(e)[:120]}


def probe_x(port: int, timeout: float = 10.0) -> dict[str, Any]:
    """L1 X.com 真实首页检测（移植 sinspired/CloudflareBestIP CheckX）。"""
    t0 = time.time()
    try:
        resp, body, flag, ms = _anon_get(
            port, "https://x.com/",
            timeout=timeout,
            allowed_hosts={"x.com", "www.x.com"},
            max_bytes=256 << 10,
        )
        if flag == "redirect_outside":
            return {"ok": False, "ms": ms, "status": "redirect_outside", "detail": body[:100]}
        if not resp:
            return {"ok": False, "ms": ms, "status": "empty"}
        code = resp.status_code
        low = body.lower()
        stripped = body.strip()
        if stripped.lower() == "ipv6":
            return {"ok": False, "ms": ms, "status": "ipv6_refused"}
        if code in (408, 429) or code >= 500:
            return {"ok": False, "ms": ms, "status": f"http_{code}"}
        if code == 403 or "just a moment" in low or "cf-challenge" in low:
            # challenge 表示能连上 X 但出口信誉受限
            return {"ok": False, "ms": ms, "status": "challenge"}
        if 200 <= code < 300:
            return {"ok": True, "ms": ms, "status": "ok"}
        return {"ok": False, "ms": ms, "status": f"http_{code}"}
    except Exception as e:
        return {"ok": False, "ms": int((time.time() - t0) * 1000),
                "status": _classify_err(e), "detail": str(e)[:120]}


# ---------------------------------------------------------------- L2 匿名风控与地区


def probe_google_country(port: int, timeout: float = 10.0) -> dict[str, Any]:
    """L2 Google 官方认定国家（移植 sinspired/CloudflareBestIP GetGoogleCountry）。

    打 policies.google.com/terms，无 Cookie Jar、不搜词，极低风控。
    """
    t0 = time.time()
    try:
        resp, body, flag, ms = _anon_get(
            port, "https://policies.google.com/terms?hl=en-US",
            timeout=timeout, max_bytes=512 << 10, stop_on_sorry=True,
        )
        if flag == "sorry":
            return {"ok": False, "ms": ms, "region": "", "status": "sorry"}
        if not resp or resp.status_code < 200 or resp.status_code >= 300:
            return {"ok": False, "ms": ms, "region": "",
                    "status": f"http_{resp.status_code if resp else 0}"}
        m = RE_POLICIES_CC.search(body)
        if m:
            cc = m.group(1)
            return {"ok": cc not in BLOCKED_ALPHA2, "ms": ms, "region": cc, "status": "ok"}
        m = RE_POLICIES_A3.search(body)
        if m and m.group(1) in ALPHA3_TO_ALPHA2:
            cc = ALPHA3_TO_ALPHA2[m.group(1)]
            return {"ok": cc not in BLOCKED_ALPHA2, "ms": ms, "region": cc, "status": "ok"}
        plain = html.unescape(RE_HTML_TAGS.sub(" ", body)).lower()
        idx = plain.find("country version:")
        if idx >= 0:
            val = plain[idx + len("country version:"):].lstrip(" \t\r\n:：")
            best_n, best_cc = "", ""
            for name, code in GOOGLE_COUNTRY_NAMES.items():
                if val.startswith(name) and len(name) > len(best_n):
                    end = len(name)
                    if end >= len(val) or not val[end].isalpha():
                        best_n, best_cc = name, code
            if best_cc:
                return {"ok": best_cc not in BLOCKED_ALPHA2, "ms": ms,
                        "region": best_cc, "status": "ok"}
        return {"ok": False, "ms": ms, "region": "", "status": "no_marker"}
    except Exception as e:
        return {"ok": False, "ms": int((time.time() - t0) * 1000),
                "region": "", "status": _classify_err(e), "detail": str(e)[:120]}


def probe_gemini(port: int, timeout: float = 12.0) -> dict[str, Any]:
    """L2 Gemini 匿名地区与可用性（融合 CloudflareBestIP + subs-check）。

    status:
      normal       : 地区支持（非封禁表）
      suspect      : 命中封禁表但 edHLke & XgpeRd 双 true，需复核
      blocked      : 明确地区不支持（CHN/HKG/MAC/...）
      bot_detected : 触发 /sorry/ 人机验证 —— 与地区封锁解耦！
      unknown      : 页面返回 200 但没拿到地区标记
      http_XXX / timeout / tls ... : 网络/协议错误
    """
    t0 = time.time()
    try:
        resp, body, flag, ms = _anon_get(
            port, "https://gemini.google.com/",
            timeout=timeout, max_bytes=1 << 20, stop_on_sorry=True,
        )
        if flag == "sorry":
            return {"ok": False, "ms": ms, "region": "", "status": "bot_detected"}
        if not resp:
            return {"ok": False, "ms": ms, "region": "", "status": "empty"}
        if resp.status_code != 200:
            return {"ok": False, "ms": ms, "region": "", "status": f"http_{resp.status_code}"}
        a3 = ""
        for rx in RE_GEMINI_LIST:
            m = rx.search(body)
            if m:
                a3 = m.group(1)
                break
        if not a3:
            return {"ok": False, "ms": ms, "region": "", "status": "unknown"}
        cc = ALPHA3_TO_ALPHA2.get(a3, a3)
        if a3 not in GEMINI_BLOCKED_ALPHA3:
            return {"ok": True, "ms": ms, "region": cc, "status": "normal"}
        f1 = RE_GEMINI_EDHLKE.search(body)
        f2 = RE_GEMINI_XGPERD.search(body)
        if f1 and f1.group(1) == "true" and f2 and f2.group(1) == "true":
            return {"ok": False, "ms": ms, "region": cc, "status": "suspect"}
        return {"ok": False, "ms": ms, "region": cc, "status": "blocked"}
    except Exception as e:
        return {"ok": False, "ms": int((time.time() - t0) * 1000),
                "region": "", "status": _classify_err(e), "detail": str(e)[:120]}


def probe_exit_ip(port: int, timeout: float = 6.0) -> dict[str, Any]:
    """非 CF 出口 IP 查询（轮询多源 + 429 自动降级）。"""
    global _rr_idx
    start = _rr_idx % len(NON_CF_IP_ENDPOINTS)
    _rr_idx += 1
    t0 = time.time()
    for off in range(len(NON_CF_IP_ENDPOINTS)):
        name, url = NON_CF_IP_ENDPOINTS[(start + off) % len(NON_CF_IP_ENDPOINTS)]
        try:
            resp, body, _, ms = _anon_get(port, url, timeout=timeout, max_bytes=16384)
            if not resp or resp.status_code != 200:
                continue
            txt = body.strip()
            ip = cc = ""
            if txt.startswith("{"):
                j = json.loads(txt)
                ip = str(j.get("ip") or j.get("query") or "")
                cc = str(j.get("country") or j.get("country_code") or "")
            else:
                ip = txt.splitlines()[0].strip()
            if re.match(r"^[0-9a-fA-F.:]+$", ip):
                return {"ok": True, "ms": ms, "ip": ip, "region": cc.upper()[:2],
                        "status": name}
        except Exception:
            continue
    return {"ok": False, "ms": int((time.time() - t0) * 1000),
            "ip": "", "region": "", "status": "all_failed"}


def probe_scamalytics(port: int, exit_ip: str, timeout: float = 10.0) -> dict[str, Any]:
    """匿名查 scamalytics.com 拿 IP 欺诈分（0-100，越低越干净）。"""
    if not exit_ip or ":" in exit_ip:
        return {"ok": False, "score": None, "status": "skip"}
    t0 = time.time()
    try:
        resp, body, _, ms = _anon_get(
            port, f"https://scamalytics.com/ip/{exit_ip}",
            timeout=timeout, max_bytes=256 << 10,
        )
        if not resp or resp.status_code != 200:
            return {"ok": False, "ms": ms, "score": None,
                    "status": f"http_{resp.status_code if resp else 0}"}
        m = re.search(r'"score"\s*:\s*"?(\d{1,3})"?', body)
        if m:
            return {"ok": True, "ms": ms, "score": int(m.group(1)), "status": "ok"}
        return {"ok": False, "ms": ms, "score": None, "status": "no_score"}
    except Exception as e:
        return {"ok": False, "ms": int((time.time() - t0) * 1000),
                "score": None, "status": _classify_err(e)}
