"""arl_lite.core.scope

扫描范围白名单——工具侧的授权边界,不只靠 workspace 命名与日志。

背景(v0.7.16 四轮实测 P2):传什么目标就扫什么,误传目标不会被拦截。
设了 scope(--scope / ARL_SCOPE)后,出界目标在任务创建前被拒,
任务记 FAILED 留审计。

匹配语义(诚实声明):
  - 域名:精确或子域后缀(target.example.com ∈ example.com;反例
    evilexample.com ∉ example.com)。不做 DNS/WHOIS 归属判断——
    scope 是授权声明,不是资产发现
  - IP:精确匹配(IPv4/IPv6)
  - CIDR:包含匹配(如 10.0.0.0/8)
  - 域名目标只对域名条目匹配,IP 目标只对 IP/CIDR 条目匹配,互不串
"""
from __future__ import annotations

import ipaddress
from urllib.parse import urlparse

Entry = tuple[str, str]  # ("domain"|"ip"|"cidr", 规范化值)


def _target_host(target: str) -> str:
    """取目标的 host 部分(URL/域名/host:port 都归一到裸 host)"""
    t = (target or "").strip()
    if "://" in t:
        t = urlparse(t).hostname or ""
    elif "/" in t:
        t = t.split("/", 1)[0]
    # host:port(IPv6 裸地址带冒号,先试直解析;带方括号的拆出来)
    if t.startswith("[") and "]" in t:
        t = t[1:t.index("]")]
    elif t.count(":") == 1:  # host:port(单个冒号;v6 多冒号不拆)
        t = t.rsplit(":", 1)[0]
    return (t or "").strip().lower().rstrip(".")


def parse_scope(spec: str) -> list[Entry]:
    """逗号分隔的 scope 声明 → 条目列表(IP/CIDR/域名自动识别)"""
    entries: list[Entry] = []
    for raw in (spec or "").split(","):
        raw = raw.strip()
        if not raw:
            continue
        if "/" in raw:
            entries.append(("cidr", raw))
            continue
        try:
            ipaddress.ip_address(raw.strip("[]"))
            entries.append(("ip", raw.strip("[]")))
            continue
        except ValueError:
            pass
        entries.append(("domain", raw.lower().lstrip(".").rstrip(".")))
    return entries


def check_scope(target: str, spec: str) -> tuple[bool, str]:
    """目标是否在 scope 内。

    Returns:
        (在界, 说明);说明为匹配到的条目或未匹配原因
    """
    entries = parse_scope(spec)
    if not entries:
        return False, "scope 声明为空(解析后无有效条目)"
    host = _target_host(target)
    if not host:
        return False, f"无法从目标提取 host: {target!r}"

    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        addr = None

    if addr is not None:
        for kind, val in entries:
            if kind == "ip":
                try:
                    if ipaddress.ip_address(val) == addr:
                        return True, f"IP 精确匹配 {val}"
                except ValueError:
                    continue
            elif kind == "cidr":
                try:
                    if addr in ipaddress.ip_network(val, strict=False):
                        return True, f"IP ∈ CIDR {val}"
                except ValueError:
                    continue
        return False, f"IP {host} 不在 scope({spec})内"

    # 域名目标:只对域名条目做后缀匹配(IP/CIDR 条目不拦域名)
    for kind, val in entries:
        if kind != "domain":
            continue
        if host == val or host.endswith("." + val):
            return True, f"域名后缀匹配 {val}"
    return False, f"域名 {host} 不在 scope({spec})内"
