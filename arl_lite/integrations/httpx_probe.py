"""arl_lite.integrations.httpx_probe

轻量 HTTP 探活(纯 urllib,无 httpx 依赖):
- 给定 host:port 列表,探测 http/https 响应
- 提取:status / title / server / content_length / content_type / tech hints
- 并发 + 超时控制

纪律:
- 失败 = 三态记录(不吞错)
- 标题提取:正则 <title>(.+?)</title>
- 指纹线索:Server header + X-Powered-By + body 中的关键词
"""
from __future__ import annotations

import asyncio
import logging
import re
import urllib.request
import urllib.error
import ssl
from concurrent.futures import ThreadPoolExecutor
from typing import AsyncIterator
from .portscan import COMMON_PORTS

log = logging.getLogger("arl_lite.integrations.httpx_probe")

DEFAULT_TIMEOUT = 10
DEFAULT_CONCURRENCY = 50
# 规范 scheme 的宽限期(秒):超时未决即并行发出兜底 scheme
# (v0.7.13;串行链实测单资产 80-160s,整轮 +21%)
_FALLBACK_GRACE = 4.0
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) arl-lite/0.2"

TITLE_RE = re.compile(r"<title[^>]*>([^<]+)</title>", re.IGNORECASE | re.DOTALL)
META_DESC_RE = re.compile(r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']+)["\']', re.IGNORECASE)


def _ssl_context(verify: bool = True) -> ssl.SSLContext:
    """SSL 上下文:默认校验证书;自签内网场景降级为不校验(调用方需打标)"""
    ctx = ssl.create_default_context()
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _legacy_ssl_context() -> ssl.SSLContext:
    """老 TLS 资产上下文(v0.7.13 实测 5 个 TLS version error:设备只开
    TLS1.0/1.1 或旧套件)。放宽版本下限 + SECLEVEL=0,不校验证书——
    能探到存活与指纹,信道未验证,调用方按 tls_verified=False 打标"""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        ctx.minimum_version = ssl.TLSVersion.TLSv1
        ctx.set_ciphers("DEFAULT@SECLEVEL=0")
    except (ssl.SSLError, ValueError, OSError):
        pass  # 老版本 Python/OpenSSL 不支持时退默认(比不做这次重试强)
    return ctx


def _do_request(url: str, timeout: int) -> dict:
    """同步 HTTP 请求(给 thread pool 跑)"""
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "*/*",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        if url.startswith("https://"):
            # 先按正常方式校验证书,失败(自签/过期)再降级重试并打标,
            # 避免 MITM 伪造 title/Server 污染指纹与关联分析。
            # 注意 urllib 对证书错误抛的是 URLError(包裹 reason),不是
            # 裸 SSLCertVerificationError——只接后者会让降级成死代码。
            # v0.7.13:TLS 版本/协议错误(老设备只开 TLS1.0/1.1)用放宽
            # 上下文重试一次,同样打标
            try:
                resp_ctx = _ssl_context(verify=True)
                resp = urllib.request.urlopen(req, timeout=timeout, context=resp_ctx)
                tls_verified: bool | None = True
            except (ssl.SSLCertVerificationError, urllib.error.URLError, ssl.SSLError) as e:
                reason = getattr(e, "reason", e)
                cert_err = (isinstance(e, ssl.SSLCertVerificationError)
                            or isinstance(reason, ssl.SSLCertVerificationError))
                tls_err = isinstance(e, ssl.SSLError) or isinstance(reason, ssl.SSLError)
                if cert_err:
                    resp = urllib.request.urlopen(req, timeout=timeout, context=_ssl_context(verify=False))
                    tls_verified = False
                elif tls_err:
                    resp = urllib.request.urlopen(req, timeout=timeout, context=_legacy_ssl_context())
                    tls_verified = False
                else:
                    raise  # 非证书/TLS 类网络错,交给外层统一处理
        else:
            resp = urllib.request.urlopen(req, timeout=timeout, context=None)
            tls_verified = None
        with resp:
            body = resp.read(200 * 1024)  # 最多读 200KB(标题和元信息够了)
            return {
                "url": url,
                "tls_verified": tls_verified,
                "status": resp.status,
                "server": resp.headers.get("Server", ""),
                "content_type": resp.headers.get("Content-Type", ""),
                "content_length": len(body),
                "x_powered_by": resp.headers.get("X-Powered-By", ""),
                "body": body.decode("utf-8", errors="ignore"),
            }
    except urllib.error.HTTPError as e:
        # 4xx/5xx 也算响应(401/403 也能拿到 server header)
        try:
            body = e.read(200 * 1024)
        except Exception:
            body = b""
        # HTTPError 也需要 close
        try:
            e.close()
        except Exception:
            pass
        return {
            "url": url,
            "tls_verified": None,  # HTTPError 无法确定,不声称为已验证
            "status": e.code,
            "server": e.headers.get("Server", "") if e.headers else "",
            "content_type": e.headers.get("Content-Type", "") if e.headers else "",
            "content_length": len(body),
            "x_powered_by": e.headers.get("X-Powered-By", "") if e.headers else "",
            "body": body.decode("utf-8", errors="ignore"),
            "error": None,  # HTTP 错误不算网络错(状态码也算探活)
        }
    except urllib.error.URLError as e:
        return {"url": url, "status": 0, "server": "", "error": f"URLError: {e}"}
    except Exception as e:
        return {"url": url, "status": 0, "server": "", "error": f"{type(e).__name__}: {e}"}


def _extract_title(html: str) -> str:
    m = TITLE_RE.search(html)
    if m:
        title = m.group(1).strip()
        if len(title) > 200:
            title = title[:200] + "..."
        return title
    return ""


def _extract_tech(hint: dict) -> str:
    """从 server/x-powered-by/body 提取技术栈 hints"""
    techs = []
    server = hint.get("server", "").lower()
    if server:
        # nginx/apache/iis/tomcat 等
        for kw in ["nginx", "apache", "iis", "tomcat", "weblogic", "jboss",
                   "caddy", "cloudflare", "openresty", "tengine", "lighttpd"]:
            if kw in server:
                techs.append(kw)

    xpb = hint.get("x_powered_by", "").lower()
    if xpb:
        for kw in ["php", "asp.net", "express", "django", "flask", "spring", "rails"]:
            if kw in xpb:
                techs.append(kw)

    body = hint.get("body", "").lower()
    body_hints = {
        "wordpress": ["wp-content", "wp-includes"],
        "joomla": ["joomla"],
        "drupal": ["drupal", "sites/default"],
        "phpbb": ["phpbb"],
        "discuz": ["discuz"],
        "typecho": ["typecho"],
        "vue.js": ["vue.js", "vue.min.js"],
        "react": ["react", "reactdom"],
        "jquery": ["jquery"],
        "vue": ["vue.js"],
        "bootstrap": ["bootstrap.min.css"],
        "tomcat": ["apache tomcat"],
        "weblogic": ["weblogic"],
        "jboss": ["jboss"],
        "nexus": ["nexus repository"],
        "jenkins": ["jenkins"],
        "grafana": ["grafana"],
        "kibana": ["kibana"],
        "elasticsearch": ["elasticsearch"],
        "solr": ["apache solr"],
        "spring boot": ["whitelabel error page"],
    }
    for tech, patterns in body_hints.items():
        for pat in patterns:
            if pat in body:
                techs.append(tech)
                break

    return ",".join(sorted(set(techs))) if techs else ""


# 端口规范 scheme:443/8443 → https 先试,其余 → http 先试
# (此前 5984 被映射成 https 优先,CouchDB 实际是纯 HTTP,一并修正)
_HTTPS_PORTS = {443, 8443}


def _port_scheme_chain(port: int, schemes: list[str]) -> list[str]:
    """端口 → scheme 尝试顺序:规范 scheme 优先。

    v0.7.12 实测:此前每端口同时发 http+https 两个请求,非 TLS 服务上的
    https 探测必吃满超时(单资产最慢 81s,25 次超时大多是这种放大)。
    现在规范 scheme 成功 = 每端口单请求;只有网络级失败才兜底另一 scheme。
    """
    allowed = [s for s in ("http", "https") if s in schemes]
    preferred = "https" if port in _HTTPS_PORTS else "http"
    if preferred not in allowed:
        return allowed  # 调用方只要另一 scheme 时,按调用方语义
    return [preferred] + [s for s in allowed if s != preferred]


def _build_targets(host: str, ports: list[int], schemes: list[str]) -> list[tuple[str, int, list[str]]]:
    """生成 (host, port, scheme 尝试链) 列表

    规则:只扫"看起来像 web" 的端口(80/443/8080/8443 等);
    每端口一条链,规范 scheme 在前。
    """
    web_ports = {80, 443, 8080, 8443, 8000, 8008, 8888, 9000, 9090, 7001, 5601, 9200, 9300, 5984}
    targets = []
    seen: set[tuple[str, int]] = set()
    for p in ports:
        if p not in web_ports and p not in COMMON_PORTS:
            continue
        chain = _port_scheme_chain(p, schemes)
        if not chain or (host, p) in seen:
            continue
        seen.add((host, p))
        targets.append((host, p, chain))
    return targets


async def probe(
    host: str,
    ports: list[int] | None = None,
    schemes: list[str] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    concurrency: int = DEFAULT_CONCURRENCY,
    include_errors: bool = False,
) -> AsyncIterator[dict]:
    """HTTP 探活

    Args:
        host: 目标 host(IP 或域名)
        ports: 已知开放端口列表(从 portscan 来的)
        schemes: ["http", "https"] 默认两个都试(端口规范 scheme 优先,
            网络级失败才兜底另一 scheme,见 _port_scheme_chain)

    Yields:
        {url, host, port, scheme, status, title, server, tech, content_length}
    """
    schemes = schemes or ["http", "https"]
    ports = ports or [80, 443, 8080, 8443]
    # 入口硬化:只接受裸 host(IP/域名),拒绝内嵌 scheme/userinfo/空白/
    # 路径的"目标串"——把可探测面收窄到 http(s)://host:port,杜绝对内网
    # file:/unix:/自定义 scheme 的任何间接构造(SSRF 面按产品语义收敛)
    host = str(host).strip()
    if (not host or "://" in host or "@" in host or "/" in host
            or any(c.isspace() for c in host)):
        raise ValueError(f"httpx_probe: invalid target host: {host!r}")
    targets = _build_targets(host, ports, schemes)
    if not targets:
        log.debug(f"httpx_probe: no web-like ports for {host}")
        return

    loop = asyncio.get_running_loop()

    # urllib(带 TLS 校验降级逻辑)保留在线程里,但等待必须发生在事件循环侧:
    # run_in_executor 返回 asyncio future,as_completed 逐个 await 时真正让出;
    # 旧写法 concurrent.futures.as_completed 的 __next__ 阻塞 loop,
    # 后面 wrap_future 拿到的已是完成态,"让出"从未发生(实测冻结 2s+)。
    # 池不放 with 块里:__exit__ = shutdown(wait=True),生成器被 GC 关闭时
    # 又会阻塞 loop;改为 finally 里 wait=False + cancel_futures
    # (生成器被取消/关闭时同样走这里,PR#10 的取消语义即由这条 finally 落地)。
    pool = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="httpx")

    async def _attempt(scheme: str, h: str, p: int, t: float | None = None) -> dict:
        """单 scheme 探测;网络错(无响应)返回带 error 的行"""
        url = f"{scheme}://{h}:{p}"
        r = await loop.run_in_executor(pool, _do_request, url, t or timeout)
        if r.get("error") and not r.get("status"):
            # 错误行也带 host/port/scheme:模块层要按端口记 UNKNOWN 观测,
            # 不该再从 url 反解(v0.7.15)
            return {"url": url, "error": r["error"], "status": 0,
                    "host": h, "port": p, "scheme": scheme}
        # HTTP 错(4xx/5xx)也算"站点存活",保留
        body = r.get("body", "")
        return {
            "url": url,
            "tls_verified": r.get("tls_verified"),
            "host": h,
            "port": p,
            "scheme": scheme,
            "status": r.get("status", 0),
            "title": _extract_title(body) if body else "",
            "server": r.get("server", ""),
            "tech": _extract_tech(r),
            "content_length": r.get("content_length", 0),
            "content_type": r.get("content_type", ""),
        }

    # 宽限竞速(v0.7.13):规范 scheme 先发;超宽限期未决或已快速失败,
    # 其余 scheme 才并行发出。规范 scheme 命中仍 = 单请求。
    # v0.7.14 黑洞尾部裁剪(三轮实测第 3 条:8443 无响应仍 15.1s):
    # 宽限期到期才补发的请求,预算用 max(timeout/2, timeout - grace)——
    # 真实 web 服务远快于此必应答,黑洞端口则谁也等不来响应;链路墙钟
    # 收敛回 ≈ 单次 timeout(10s),不再是 grace + timeout(14~15s)
    async def _one_chain(h: str, p: int, chain: list[str]) -> dict | None:
        first = asyncio.ensure_future(_attempt(chain[0], h, p))
        done, pending = await asyncio.wait([first], timeout=_FALLBACK_GRACE)
        last_err: dict | None = None
        grace_expired = not done
        if done:
            r = first.result()
            if not r.get("error"):
                return r
            # 快速失败(TLS RST/refused 等):记下,立即并行兜底
            last_err = r
        fb_timeout = (max(timeout / 2.0, timeout - _FALLBACK_GRACE)
                      if grace_expired else timeout)
        tasks = [asyncio.ensure_future(_attempt(s, h, p, fb_timeout))
                 for s in chain[1:]]
        all_pending = list(pending) + tasks
        winner = None
        for aw in asyncio.as_completed(all_pending):
            r = await aw
            if not r.get("error"):
                winner = r
                break
            last_err = r
        # 全败/分出胜负后:未决任务取消(线程无法强杀,由超时自灭,不再等待)
        for t in all_pending:
            if not t.done():
                t.cancel()
        if winner is not None:
            return winner
        # 全 scheme 网络错才按 include_errors 透传——传输层观测不完整
        # ≠ 有效阴性,不静默丢弃(ARL-01)
        return last_err if include_errors else None

    try:
        for aw in asyncio.as_completed(
                [_one_chain(h, p, chain) for h, p, chain in targets]):
            row = await aw
            if row is not None:
                yield row
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
