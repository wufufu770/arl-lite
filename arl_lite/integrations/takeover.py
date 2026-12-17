"""arl_lite.integrations.takeover

子域名接管检测 — 纯 stdlib,只做安全核对(一次 CNAME 查询 + 一次普通 GET)。

判定链(两层证据,缺一不可):
  1. CNAME 指向已知"可认领"服务的边缘域(指纹表为厂商公开文档化的 NX 页特征)
  2. 访问该域名拿到厂商"不存在/未认领"页面内容签名

只有两层同时命中才报"疑似接管"——单看 CNAME 或单看 404 都是误报工厂。
不命中/网络失败都如实进 3 态,绝不猜。

CNAME 查询单发单收(_lookup_concurrent 只带 CNAME 类型,不做 7 类型全家桶)。
"""
from __future__ import annotations

import logging
import urllib.error
import urllib.request

from .dns_lookup import RTYPE_CNAME, _lookup_concurrent

log = logging.getLogger("arl_lite.integrations.takeover")

UA = "Mozilla/5.0 (compatible; arl-lite takeover-check)"

# 厂商"资源不存在"页签名(公开文档/can-i-take-over-xyz 社区清单的主流子集,
# 每条都要求 body 特征串,CNAME 后缀只做初筛)
TAKEOVER_FINGERPRINTS: list[dict] = [
    {"service": "GitHub Pages", "suffixes": ("github.io",),
     "marker": "There isn't a GitHub Pages site here."},
    {"service": "Heroku", "suffixes": ("herokuapp.com", "herokudns.com"),
     "marker": "No such app"},
    {"service": "AWS S3",
     "suffixes": ("s3.amazonaws.com", "s3-website", "amazonaws.com"),
     "marker": "The specified bucket does not exist"},
    {"service": "Azure", "suffixes": ("azurewebsites.net", "cloudapp.azure.com",
                                      "azurestaticsites.net"),
     "marker": "404 Web Site not found"},
    {"service": "CloudFront", "suffixes": ("cloudfront.net",),
     "marker": "ERROR: The request could not be satisfied"},
    {"service": "Fastly", "suffixes": ("fastly.net", "fastlylb.net"),
     "marker": "Fastly error: unknown domain"},
    {"service": "Shopify", "suffixes": ("myshopify.com",),
     "marker": "Sorry, this shop is currently unavailable"},
    {"service": "Zendesk", "suffixes": ("zendesk.com",),
     "marker": "Help Center Closed"},
    {"service": "Surge.sh", "suffixes": ("surge.sh",),
     "marker": "project not found"},
    {"service": "Bitbucket", "suffixes": ("bitbucket.io",),
     "marker": "Repository not found"},
    {"service": "GitLab Pages", "suffixes": ("gitlab.io",),
     "marker": "The page you're looking for could not be found"},
    {"service": "Pantheon", "suffixes": ("pantheonsite.io",),
     "marker": "The gods are wise, but no site has been built here."},
    {"service": "Tumblr", "suffixes": ("tumblr.com",),
     "marker": "There's nothing here."},
    {"service": "WordPress.com", "suffixes": ("wordpress.com",),
     "marker": "Do you want to register"},
]


def match_fingerprint(cname: str) -> dict | None:
    """CNAME 指向的服务指纹。未匹配返回 None"""
    cname = (cname or "").rstrip(".").lower()
    for fp in TAKEOVER_FINGERPRINTS:
        for suffix in fp["suffixes"]:
            if cname.endswith("." + suffix.lower()) or cname == suffix.lower():
                return fp
    return None


def resolve_cname(name: str, server: str = "8.8.8.8",
                  timeout: float = 5.0) -> tuple[str | None, str, str]:
    """单类型查 CNAME。返回 (cname, error, error_type)

    (None, "", "") = 查通了但没有 CNAME 记录(合法的"不是候选")
    (None, err, t) = 查询本身失败(超时/网络),该域本轮不可判定
    """
    try:
        records_by_type, errors = _lookup_concurrent(
            server, name, timeout, [(RTYPE_CNAME, "CNAME")])
    except Exception as e:
        return None, f"{type(e).__name__}: {e}", "network"
    recs = records_by_type.get("CNAME") or []
    if recs:
        cname = recs[0].value.rstrip(".")
        if cname:
            return cname, "", ""
    if errors and not recs:
        # 全部超时类失败才算查询失败;NXDOMAIN 之类的空响应不算
        if all("timeout" in e.lower() or "no response" in e.lower() for e in errors):
            return None, "; ".join(errors), "network"
    return None, "", ""


def _fetch_page(url: str, timeout: float) -> tuple[int, str, str]:
    """安全 GET。返回 (status, body, error);http 失败(非 HTTPError)再试 https"""
    def _get(u: str):
        req = urllib.request.Request(u, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(256 * 1024).decode("utf-8", errors="ignore")
    try:
        return (*_get(url), "")
    except urllib.error.HTTPError as e:
        try:
            body = e.read(256 * 1024).decode("utf-8", errors="ignore")
        except Exception:
            body = ""
        return e.code, body, ""
    except Exception as e:
        if url.startswith("http://"):
            try:
                return (*_get("https://" + url[len("http://"):]), "")
            except Exception:
                pass
        return 0, "", f"{type(e).__name__}: {e}"


def check_takeover(domain: str, cname: str, timeout: float = 8.0,
                   fetch=None) -> tuple[dict | None, str, str]:
    """对单个 domain+cname 做接管核对。

    返回 (result, error, error_type):
      result = {"domain", "cname", "service", "status", "marker",
                "evidence", "verdict": "vulnerable"}
      (None, "", "")       = 不满足接管条件(指纹不匹配或内容不符)
      (None, err, errtype) = 无法判定(网络失败),如实上报
    """
    fp = match_fingerprint(cname)
    if fp is None:
        return None, "", ""
    do_fetch = fetch or _fetch_page
    status, body, err = do_fetch(f"http://{domain}/", timeout)
    if err:
        return None, err, "network"
    marker = fp["marker"]
    if marker in body:
        i = body.find(marker)
        return {
            "domain": domain,
            "cname": cname,
            "service": fp["service"],
            "status": status,
            "marker": marker,
            "evidence": body[max(0, i - 40):i + len(marker) + 40],
            "verdict": "vulnerable",
        }, "", ""
    return None, "", ""
