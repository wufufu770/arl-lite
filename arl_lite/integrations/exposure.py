"""arl_lite.integrations.exposure

敏感路径暴露探测 — 纯 stdlib,验证驱动(与 dirscan 的盲扫互补)。

每条检查都绑定一个内容签名验证器:响应体不含签名 = 不算暴露。
SPA 全回退(任何路径都返回同一份前端 HTML)、自定义 404 文案、
"200 但其实是登录页"这类纯状态码扫描的误报源在这里被签名挡死。

只读 GET,不做利用;验证器全部是纯函数(可单测,零网络)。
"""
from __future__ import annotations

import logging
import re
import ssl
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

log = logging.getLogger("arl_lite.integrations.exposure")

UA = "Mozilla/5.0 (compatible; arl-lite exposure-check)"


# =========================
# 内容签名验证器(纯函数)
# =========================

def _v_git_head(status: int, body: bytes, headers: dict) -> bool:
    return body.lstrip().startswith(b"ref: refs/")


def _v_git_config(status: int, body: bytes, headers: dict) -> bool:
    return b"[core]" in body and b"repositoryformatversion" in body


def _v_env(status: int, body: bytes, headers: dict) -> bool:
    """KEY=VALUE 行(至少 1 条大写键),且不是 HTML 页"""
    head = body[:4096]
    if b"<html" in head.lower() or b"<!doctype" in head.lower():
        return False
    try:
        text = head.decode("utf-8", errors="ignore")
    except Exception:
        return False
    return bool(re.search(r"^[A-Z][A-Z0-9_]{1,}\s*=", text, re.MULTILINE))


def _v_actuator(status: int, body: bytes, headers: dict) -> bool:
    return b"_links" in body and b"self" in body


def _v_actuator_env(status: int, body: bytes, headers: dict) -> bool:
    return b"propertySources" in body or b"activeProfiles" in body


def _v_swagger(status: int, body: bytes, headers: dict) -> bool:
    head = body[:2048].lstrip()
    return head.startswith(b"{") and (b'"swagger"' in body or b'"openapi"' in body)


def _v_phpinfo(status: int, body: bytes, headers: dict) -> bool:
    return b"phpinfo()" in body and b"PHP Version" in body


def _v_druid(status: int, body: bytes, headers: dict) -> bool:
    return b"druid" in body.lower() and (b"Stat Index" in body or b"stat.html" in body.lower())


def _v_tomcat_manager(status: int, body: bytes, headers: dict) -> bool:
    low = body.lower()
    return b"tomcat" in low and (b"manager" in low or b"/manager/html" in low)


def _v_ds_store(status: int, body: bytes, headers: dict) -> bool:
    return body.startswith(b"\x00Bud1")


def _v_sqlite(status: int, body: bytes, headers: dict) -> bool:
    return body.startswith(b"SQLite format 3\x00")


def _v_server_status(status: int, body: bytes, headers: dict) -> bool:
    return b"Apache Server Status" in body


def _v_prom_metrics(status: int, body: bytes, headers: dict) -> bool:
    return b"# HELP " in body or b"# TYPE " in body


def _v_graphql_get(status: int, body: bytes, headers: dict) -> bool:
    return b"GET query missing" in body


def _v_go_expvar(status: int, body: bytes, headers: dict) -> bool:
    return b"memstats" in body and b"cmdline" in body


# =========================
# 检查表:路径 + 验证器 + 定级
# =========================

@dataclass(frozen=True)
class ExposureCheck:
    path: str
    title: str
    severity: str
    confidence: int
    verify: object  # (status, body, headers) -> bool


EXPOSURE_CHECKS: list[ExposureCheck] = [
    ExposureCheck("/.git/HEAD", "Git 仓库暴露(.git/HEAD)", "high", 95, _v_git_head),
    ExposureCheck("/.git/config", "Git 配置暴露(.git/config)", "high", 95, _v_git_config),
    ExposureCheck("/.env", "环境变量文件暴露(.env)", "high", 90, _v_env),
    ExposureCheck("/.DS_Store", ".DS_Store 泄露(目录结构)", "low", 90, _v_ds_store),
    ExposureCheck("/.svn/wc.db", "SVN 元数据泄露(.svn/wc.db)", "medium", 90, _v_sqlite),
    ExposureCheck("/phpinfo.php", "phpinfo 暴露(敏感配置全量泄露)", "high", 95, _v_phpinfo),
    ExposureCheck("/druid/index.html", "Druid 监控台暴露", "high", 90, _v_druid),
    ExposureCheck("/actuator", "Spring Boot Actuator 暴露", "high", 90, _v_actuator),
    ExposureCheck("/actuator/env", "Actuator env 暴露(配置/密钥)", "high", 95, _v_actuator_env),
    ExposureCheck("/swagger.json", "Swagger API 文档暴露", "medium", 85, _v_swagger),
    ExposureCheck("/openapi.json", "OpenAPI 文档暴露", "medium", 85, _v_swagger),
    ExposureCheck("/server-status", "Apache server-status 暴露(请求/IP 泄露)", "medium", 90, _v_server_status),
    ExposureCheck("/metrics", "Prometheus metrics 暴露", "medium", 85, _v_prom_metrics),
    ExposureCheck("/graphql", "GraphQL 端点暴露(内省面)", "medium", 80, _v_graphql_get),
    ExposureCheck("/debug/vars", "Go expvar 暴露(内存/命令行)", "medium", 90, _v_go_expvar),
    ExposureCheck("/manager/html", "Tomcat Manager 暴露(可部署)", "high", 90, _v_tomcat_manager),
]


# =========================
# 抓取 + 探测
# =========================

def _fetch_raw(url: str, timeout: float) -> tuple[int, bytes, dict, str, bool | None]:
    """抓取一个响应;自签/过期证书降级为不校验重试一次。

    v0.7.12 实测:www.jlcsmt.com 全站自签,exposure 曾整体失败
    (CERTIFICATE_VERIFY_FAILED,exit 1 之一)。降级时 tls_verified=False,
    调用方据此降低置信度——内容是真响应,但信道未验证,不声称为已验证。
    返回 (status, body, headers, err, tls_verified):
    True=证书校验通过,False=降级不校验,None=非 https/不适用。
    """
    req = urllib.request.Request(url, headers={"User-Agent": UA})

    def _read(resp) -> tuple[int, bytes, dict]:
        return resp.status, resp.read(256 * 1024), dict(resp.headers.items())

    def _read_err(e) -> tuple[int, bytes, dict]:
        try:
            return e.code, e.read(256 * 1024), dict(e.headers.items() if e.headers else {})
        except Exception:
            return e.code, b"", {}

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return (*_read(resp), "", True)
    except urllib.error.HTTPError as e:
        return (*_read_err(e), "", None)
    except (urllib.error.URLError, ssl.SSLError) as e:
        # urllib 把证书错误包进 URLError(reason),裸 SSLError 也要接
        reason = getattr(e, "reason", e)
        if not (isinstance(reason, ssl.SSLCertVerificationError)
                or isinstance(e, ssl.SSLCertVerificationError)):
            return 0, b"", {}, f"{type(e).__name__}: {e}", None
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return (*_read(resp), "", False)
        except urllib.error.HTTPError as e2:
            return (*_read_err(e2), "", False)
        except Exception as e2:
            return 0, b"", {}, f"{type(e2).__name__}: {e2}", None
    except Exception as e:
        return 0, b"", {}, f"{type(e).__name__}: {e}", None


def probe_exposure(base_url: str, *, timeout: float = 8.0,
                   checks: list[ExposureCheck] | None = None,
                   workers: int = 6,
                   fetch=None) -> tuple[list[dict], list[str]]:
    """并发探测敏感路径,签名验证后才算暴露。

    返回 (hits, errors):hits = 每条 {url, path, title, severity, confidence,
    status, evidence};errors = 网络级失败逐条留痕。
    """
    use_checks = checks if checks is not None else EXPOSURE_CHECKS
    base = base_url.rstrip("/")
    do_fetch = fetch or _fetch_raw

    def _one(check: ExposureCheck) -> tuple[ExposureCheck, dict | None, str]:
        url = f"{base}{check.path}"
        status, body, headers, err, *rest = do_fetch(url, timeout)
        # 注入的测试 fetch 可能仍是旧 4 元组签名 → tls_verified 缺省 None
        tls_ok = rest[0] if rest else None
        if err:
            return check, None, f"{check.path}: {err}"
        if check.verify(status, body, headers or {}):
            snippet = body[:160].decode("utf-8", errors="replace")
            return check, {
                "url": url, "path": check.path, "title": check.title,
                "severity": check.severity, "confidence": check.confidence,
                "status": status, "tls_verified": tls_ok,
                "evidence": snippet.strip(),
            }, ""
        return check, None, ""

    hits: list[dict] = []
    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for check, hit, err in pool.map(_one, use_checks):
            if hit is not None:
                hits.append(hit)
            elif err:
                errors.append(err)
    return hits, errors
