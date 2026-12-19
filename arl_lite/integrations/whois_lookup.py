"""arl_lite.integrations.whois_lookup

WHOIS 查询 — 纯 stdlib socket。

协议:port 43,发 "<domain>\r\n",读响应。
"""
from __future__ import annotations

import logging
import re
import socket
import threading
import time
from typing import Optional

log = logging.getLogger("arl_lite.integrations.whois_lookup")

# 全局节流(v0.7.13 实测:45 资产并发 whois,注册局按来源 IP 限速,
# 40/45 撞限速页/无数据)。注册局普遍容忍 ~1 QPS/来源,查询间隔
# 下限 1.2s;测试可置 0 关闭
_THROTTLE_LOCK = threading.Lock()
_LAST_QUERY_TS = 0.0
_MIN_QUERY_INTERVAL = 1.2

# 公共 WHOIS server
WHOIS_SERVERS = {
    "com": "whois.verisign-grs.com",
    "net": "whois.verisign-grs.com",
    "org": "whois.pir.org",
    "io": "whois.nic.io",
    "dev": "whois.nic.google",
    "app": "whois.nic.google",
    "cn": "whois.cnnic.cn",
    "com.cn": "whois.cnnic.cn",
    "net.cn": "whois.cnnic.cn",
    "org.cn": "whois.cnnic.cn",
    "edu.cn": "whois.cnnic.cn",
    "ai": "whois.nic.ai",
    "co": "whois.nic.co",
    "me": "whois.nic.me",
    "info": "whois.afilias.net",
    "biz": "whois.biz",
    "us": "whois.nic.us",
    "uk": "whois.nic.uk",
    "de": "whois.denic.de",
    "ru": "whois.tcinet.ru",
    "jp": "whois.jprs.jp",
    "fr": "whois.nic.fr",
    "tv": "whois.nic.tv",
    "cc": "whois.nic.cc",
    "xyz": "whois.nic.xyz",
}


def whois_server_for(domain: str) -> str:
    """根据 TLD 选 WHOIS server"""
    parts = domain.lower().strip(".").split(".")
    if len(parts) < 2:
        return "whois.iana.org"
    tld = parts[-1]
    # 二级 TLD(如 com.cn)
    if len(parts) >= 3 and f"{parts[-2]}.{parts[-1]}" in WHOIS_SERVERS:
        return WHOIS_SERVERS[f"{parts[-2]}.{parts[-1]}"]
    return WHOIS_SERVERS.get(tld, "whois.iana.org")


def _parse_whois_response(text) -> dict:
    """解析 WHOIS 文本为结构化字段

    防御性:非 str 输入(None / int / bytes)返回空结果,不抛异常。
    """
    if not isinstance(text, str):
        log.warning(f"_parse_whois_response: non-str input ({type(text).__name__})")
        return {
            "domain": None, "registrar": None, "creation_date": None,
            "expiration_date": None, "updated_date": None, "status": [],
            "name_servers": [], "registrant": None, "emails": [],
            "raw_length": 0,
        }
    result = {
        "domain": None,
        "registrar": None,
        "creation_date": None,
        "expiration_date": None,
        "updated_date": None,
        "status": [],
        "name_servers": [],
        "registrant": None,
        "emails": [],
        "raw_length": len(text),
    }
    # 通用 pattern
    patterns = {
        "domain": r"Domain Name:\s*(\S+)",
        "registrar": r"Registrar:\s*(.+)",
        "creation_date": r"Creation Date:\s*(.+)",
        "expiration_date": r"(?:Registry Expiry Date|Expires On|Expiration Date):\s*(.+)",
        "updated_date": r"Updated Date:\s*(.+)",
        "registrant": r"Registrant (?:Name|Organization):\s*(.+)",
    }
    for field_name, pattern in patterns.items():
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            result[field_name] = m.group(1).strip()

    # Status
    for m in re.finditer(r"Domain Status:\s*(\S+)", text, re.IGNORECASE):
        s = m.group(1).rstrip(".")
        if s and s not in result["status"]:
            result["status"].append(s)

    # Name servers
    for m in re.finditer(r"Name Server:\s*(\S+)", text, re.IGNORECASE):
        ns = m.group(1).lower().rstrip(".")
        if ns not in result["name_servers"]:
            result["name_servers"].append(ns)

    # Emails
    for m in re.finditer(r"[\w.+-]+@[\w-]+\.[\w.-]+", text):
        email = m.group(0)
        # 过滤 WHOIS 自身的 abuse/contact
        if "abuse" in email or "contact" in email or "whois" in email:
            continue
        if email not in result["emails"]:
            result["emails"].append(email)

    return result


# referral 链上限:initial + 2 次跟进(IANA → 注册局 → 注册商 最深 3 跳)
_MAX_WHOIS_HOPS = 3

# 限速页特征(Verisign/注册局限速文案)
_RATE_LIMIT_RE = re.compile(
    r"rate limit|too many requests|quota exceeded|maximum allowed|try again later",
    re.IGNORECASE,
)

# referral 指针:IANA 用 "refer:",注册局/注册商用 "Whois Server:" /
# "Registrar WHOIS Server:"
_REFERRAL_RE = re.compile(
    r"(?:refer|registrar whois server|whois server|whois_server)\s*[:：]\s*"
    r"([a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9]))+)",
    re.IGNORECASE,
)


def _throttle() -> None:
    """全局最小查询间隔(跨线程);_MIN_QUERY_INTERVAL <= 0 时直通"""
    global _LAST_QUERY_TS
    if _MIN_QUERY_INTERVAL <= 0:
        return
    with _THROTTLE_LOCK:
        wait = _MIN_QUERY_INTERVAL - (time.monotonic() - _LAST_QUERY_TS)
        if wait > 0:
            time.sleep(wait)
        _LAST_QUERY_TS = time.monotonic()


def _query_one(domain: str, server: str, timeout: int,
               should_stop=lambda: False) -> tuple[str, str]:
    """对单个 WHOIS server 发起查询,返回 (response_text, error)"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((server, 43))
        sock.sendall(f"{domain}\r\n".encode("utf-8"))
        chunks = []
        while True:
            if should_stop():
                raise InterruptedError("WHOIS stopped")
            try:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
            except socket.timeout:
                break
        response = b"".join(chunks).decode("utf-8", errors="replace")
        return response, ""
    except (socket.timeout, socket.gaierror, ConnectionRefusedError, OSError) as e:
        log.warning(f"whois query failed for {domain}@{server}: {e}")
        return "", f"{type(e).__name__}: {e}"
    finally:
        sock.close()


def _usable(parsed: dict) -> bool:
    """这跳响应是否已给出可用注册信息(够出 finding)"""
    return bool(parsed.get("registrar") or parsed.get("creation_date")
                or parsed.get("expiration_date"))


def _referral_server(response: str) -> Optional[str]:
    """从响应提取 referral server 指针;无则 None"""
    m = _REFERRAL_RE.search(response)
    if not m:
        return None
    host = m.group(1).lower().rstrip(".")
    return host or None


def _merge_parsed(old: dict, new: dict) -> dict:
    """合并 referral 链上各跳的解析结果:新跳字段优先,旧跳补缺。

    典型:注册商 whois(新)给出 registrar/到期,注册局(旧)给出 NS/status。
    """
    out = dict(new)
    for k in ("domain", "registrar", "creation_date", "expiration_date",
              "updated_date", "registrant"):
        if not out.get(k) and old.get(k):
            out[k] = old[k]
    for k in ("status", "name_servers", "emails"):
        if not out.get(k) and old.get(k):
            out[k] = old[k]
    return out


def whois_query(domain: str, server: Optional[str] = None, timeout: int = 10, should_stop=lambda: False) -> dict:
    """查询域名的 WHOIS 信息(带 referral 链跟进 + 限速重试)

    v0.7.12 实测:TLD 不在 WHOIS_SERVERS 表时落到 whois.iana.org,
    IANA 只回 referral 提示(refer: whois.nic.xxx),此前不跟进导致
    解析全空 → 40 次 "no usable whois data"。现在:
    - referral 链:响应无 registrar/日期且含 refer/Whois Server 指针时
      跟进下一跳(IANA → 注册局 → 注册商,最深 3 跳);
    - 限速重试:响应像限速页时退避 2s 同 server 重试一次;
    - 字段合并:新跳字段优先,旧跳(注册局)字段补缺(NS/status)。

    Args:
        domain: 域名(例 example.com)
        server: 强制 server(默认根据 TLD 自动选)
        timeout: 超时秒
        should_stop: 协作停机探针

    Returns:
        dict(结构化字段 + raw + tried_servers)
    """
    # 防御:空 / 非 str / 含 null byte 域名直接拒(必须在 whois_server_for
    # 之前——它会调 domain.lower(),检查排在后面就形同虚设)
    if not isinstance(domain, str):
        return {"domain": None, "server": None, "_error": f"domain must be str (got {type(domain).__name__})"}
    domain = domain.strip().lower()
    if not domain:
        return {"domain": domain, "server": None, "_error": "empty domain"}
    if "\x00" in domain:
        return {"domain": domain, "server": None, "_error": "domain contains null byte"}
    if len(domain) > 253:
        return {"domain": domain, "server": None, "_error": f"domain too long ({len(domain)} > 253)"}

    if server is None:
        server = whois_server_for(domain)

    current = server
    seen: set[str] = set()
    tried: list[str] = []
    merged: dict | None = None
    response = ""

    for _hop in range(_MAX_WHOIS_HOPS):
        if current.lower() in seen:
            break
        seen.add(current.lower())
        tried.append(current)

        limit_retries = 0
        while True:
            if should_stop():
                return {"domain": domain, "server": current,
                        "tried_servers": tried, "_error": "WHOIS stopped"}
            _throttle()  # 注册局按来源 IP 限速,45 资产并发会整批撞页
            response, err = _query_one(domain, current, timeout, should_stop)
            if err:
                return {"domain": domain, "server": current,
                        "tried_servers": tried, "_error": err}
            if not response.strip():
                return {"domain": domain, "server": current,
                        "tried_servers": tried, "_error": "empty response"}
            if _RATE_LIMIT_RE.search(response) and limit_retries < 2:
                # 限速页:退避 2s/4s 同 server 重试(跨资产并发查询时常见)
                limit_retries += 1
                time.sleep(2.0 * limit_retries)
                continue
            break

        this = _parse_whois_response(response)
        this["server"] = current
        merged = this if merged is None else _merge_parsed(merged, this)
        merged["raw_length"] = len(response)

        if _usable(this):
            break
        referral = _referral_server(response)
        if not referral or referral.lower() in seen:
            break
        log.debug(f"whois referral {domain}: {current} -> {referral}")
        current = referral

    merged["tried_servers"] = tried
    merged["_rate_limited"] = bool(_RATE_LIMIT_RE.search(response)) and not _usable(merged)
    merged["raw"] = response[:2000]  # 截断
    return merged
