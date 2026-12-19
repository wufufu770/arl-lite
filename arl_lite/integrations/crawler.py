"""arl_lite.integrations.crawler

同站爬虫 — 纯 stdlib (urllib + html.parser),从页面里挖三个资产面:
  1. 同站链接      → 新 URL(site 候选,BFS 有限爬取)
  2. JS 里的路径   → 同站接口候选(并入爬取队列)
  3. 文本里的子域  → *.目标域 候选(domain 候选)

设计纪律:
- 预算硬顶:max_pages 默认 30、每页 512KB、每页链接 200 条,爬完即停
- 去重键 (scheme, host, path):query 变体(?id=1..1000)不会撑爆队列
- 3 态:每页失败进 errors,不中断整体;全部失败才整体失败
- 只认 http/https;urllib 自带重定向校验,非 http(s) 跳转会被拒
"""
from __future__ import annotations

import logging
import re
import ssl
import urllib.error
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

log = logging.getLogger("arl_lite.integrations.crawler")

UA = "Mozilla/5.0 (compatible; arl-lite crawler)"

# 每页最多提取的链接(超大页面截断,防单页撑爆预算)
_MAX_LINKS_PER_PAGE = 200
# JS 里路径字符串的最大提取数(单文件)
_MAX_JS_PATHS = 100

# JS/文本里提取子域:严谨起见只认目标域的子域,泛抓全网域会拖进
# cdn.google.com 这类噪声。模式由调用方按目标域拼。
# 右边界 (?!\.[a-zA-Z0-9_]):"not.example.com.evil.net" 这类"域尾巴"不误收,
# 句尾标点(空格/EOL)不影响命中。
_SUB_RE = r"(?:[a-zA-Z0-9_-]{1,63}\.)+%s(?!\.[a-zA-Z0-9_])"
# JS 字符串里的路径:/开头,含常见 URL 字符,不收尾引号
_JS_PATH_RE = re.compile(r"""["'](/(?:[A-Za-z0-9_\-./]{2,80}))["']""")


class _LinkParser(HTMLParser):
    """提取 href/src/action + <title> 文本 + 密码表单标记"""

    # (tag, attr) → 链接属性
    _LINK_ATTRS = {
        ("a", "href"), ("link", "href"), ("area", "href"),
        ("script", "src"), ("img", "src"), ("iframe", "src"), ("source", "src"),
        ("form", "action"),
    }

    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self._base = base_url
        self._base_href: str | None = None
        self.links: set[str] = set()
        self.title = ""
        self._in_title = False
        self.has_password_input = False

    def handle_starttag(self, tag, attrs):
        if tag == "base":
            for k, v in attrs:
                if k == "href" and v:
                    self._base_href = v
            return
        if tag == "title":
            self._in_title = True
            return
        if tag == "input":
            for k, v in attrs:
                if k == "type" and (v or "").lower() == "password":
                    self.has_password_input = True
            return
        for k, v in attrs:
            if (tag, k) in self._LINK_ATTRS and v:
                base = self._base_href or self._base
                self.links.add(urljoin(base, v))
                if len(self.links) >= _MAX_LINKS_PER_PAGE:
                    return

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title and not self.title:
            self.title = data.strip()[:200]


def _clean_url(u: str, host: str) -> tuple[str, tuple[str, str]] | None:
    """清洗并校验同站 URL。返回 (规范化 url, 去重键) 或 None

    拒绝:非 http(s)、跨站(host 不同)、带 userinfo、mailto/js 伪协议
    去重键丢掉 query/fragment,防 ?id=N 变体刷队列
    """
    try:
        p = urlsplit(u)
    except ValueError:
        return None
    if p.scheme not in ("http", "https"):
        return None
    if not p.hostname:
        return None
    if p.username or p.password:
        return None
    if p.hostname != host:
        return None
    path = p.path or "/"
    return (
        f"{p.scheme}://{p.netloc}{path}{'?' + p.query if p.query else ''}",
        (p.scheme, p.hostname, path.rstrip("/") or "/"),
    )


def extract_subdomains(text: str, target_domain: str) -> set[str]:
    """从任意文本(HTML/JS)提取 target_domain 的子域候选

    只收 *.target_domain(target_domain 本身不收——那是入口,不是发现)
    """
    pat = re.compile(_SUB_RE % re.escape(target_domain), re.IGNORECASE)
    out: set[str] = set()
    for m in pat.finditer(text):
        host = m.group(0).lower()
        if len(host) > 253:
            continue
        out.add(host)
    return out


@dataclass
class PageRecord:
    url: str
    status: int
    title: str = ""
    login_form: bool = False


@dataclass
class CrawlResult:
    pages: list[PageRecord] = field(default_factory=list)
    subdomains: list[str] = field(default_factory=list)
    login_pages: list[str] = field(default_factory=list)
    js_paths: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    pages_fetched: int = 0
    pages_failed: int = 0
    robots_rules: int = 0  # 生效的 robots.txt Disallow 条数(0 = 无 robots/解析失败)
    tls_insecure_pages: int = 0  # 自签证书降级抓取成功的页数(内容未验证信道)

    @property
    def ok(self) -> bool:
        return self.pages_fetched > 0


def _parse_robots(text: str, ua: str = "arl-lite") -> list[str]:
    """解析 robots.txt,返回对本 UA 生效的 Disallow 前缀列表

    规则:取 User-agent 完全匹配 ua(小写)或 "*" 的组;两组合并
    (保守策略:任一组禁止即禁止)。其余指令(Allow/Crawl-delay)忽略。
    """
    disallow: list[str] = []
    current_agents: set[str] = set()
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip().lower()
        val = val.strip()
        if key == "user-agent":
            current_agents = {val.lower()} if val else set()
        elif key == "disallow" and val and (
                "*" in current_agents or ua.lower() in current_agents):
            disallow.append(val)
    return disallow


def _disallowed(path_qs: str, disallow: list[str]) -> bool:
    for prefix in disallow:
        if path_qs.startswith(prefix):
            return True
    return False


def _fetch_robots(base: str, timeout: int) -> list[str]:
    """取 robots.txt;404/网络失败 = 无规则(爬取继续,不因 robots 挂掉)"""
    _, body, err, _ = _fetch(f"{base}/robots.txt", timeout, 64 * 1024)
    if err or not body:
        return []
    return _parse_robots(body.decode("utf-8", errors="ignore"))


def _fetch(url: str, timeout: int, max_body: int) -> tuple[int, bytes, str, bool]:
    """抓一页。返回 (status, body, error, tls_insecure)

    HTTPError 也带回 status/body;自签/过期证书(CERTIFICATE_VERIFY_FAILED)
    降级为不校验重试一次,tls_insecure=True 打标(v0.7.12 实测:全站自签的
    资产此前直接整体爬不动,是仅有的 2 个 exit 1 之一)。
    """
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(max_body), "", False
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read(max_body), "", False
        except Exception:
            return e.code, b"", "", False
    except (urllib.error.URLError, ssl.SSLError) as e:
        # urllib 把证书错误包进 URLError(reason),裸 SSLError 也要接
        reason = getattr(e, "reason", e)
        if not (isinstance(reason, ssl.SSLCertVerificationError)
                or isinstance(e, ssl.SSLCertVerificationError)):
            return 0, b"", f"{type(e).__name__}: {e}", False
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return resp.status, resp.read(max_body), "", True
        except urllib.error.HTTPError as e2:
            try:
                return e2.code, e2.read(max_body), "", True
            except Exception:
                return e2.code, b"", "", True
        except Exception as e2:
            return 0, b"", f"{type(e2).__name__}: {e2}", False
    except Exception as e:
        return 0, b"", f"{type(e).__name__}: {e}", False


def crawl(start_url: str, *, target_domain: str | None = None,
          max_pages: int = 30, timeout: int = 10,
          max_body: int = 512 * 1024, max_depth: int = 3,
          should_stop=None, concurrency: int = 4) -> CrawlResult:
    """BFS 爬取同站资产(层级并行;模块层用 to_thread 包成异步)

    Args:
        start_url: 入口 URL(必须 http/https)
        target_domain: 子域提取的范围域;None = 取入口 host 去端口
        should_stop: 返回 True 时立即收敛(模块级优雅停机)
        concurrency: 每批并行抓取数(层级 BFS:同批并发、批间保序,
            结果序与串行版一致;1 = 退回串行)。对单一目标站默认 4,
            30 页 × 300ms RTT 从 ~9s 降到 ~2.5s
    """
    res = CrawlResult()
    try:
        p = urlsplit(start_url)
    except ValueError as e:
        res.errors.append(f"bad start url: {e}")
        return res
    if p.scheme not in ("http", "https") or not p.hostname:
        res.errors.append(f"start url must be http(s) with host: {start_url!r}")
        return res

    host = p.hostname
    domain = target_domain or host
    entry_key = (p.scheme, host, (p.path or "/").rstrip("/") or "/")

    # robots.txt:同站礼貌纪律(入口 URL 是用户指定的,不受此限)
    base = f"{p.scheme}://{p.netloc}"
    robots_disallow = _fetch_robots(base, timeout)
    res.robots_rules = len(robots_disallow)

    queue: deque[tuple[str, int]] = deque()
    queue.append((f"{p.scheme}://{p.netloc}{p.path or '/'}", 0))
    seen: set[tuple[str, str, str]] = {entry_key}
    workers = max(1, min(int(concurrency), max_pages))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while queue and res.pages_fetched < max_pages:
            if should_stop is not None and should_stop():
                res.errors.append("stopped by request")
                break
            # 一批 = 预算内连续出队的 ≤workers 个候选;批内并行抓、
            # 按出队顺序处理(结果序与串行版一致)
            batch: list[tuple[str, int]] = []
            while (queue and len(batch) < workers
                   and res.pages_fetched + len(batch) < max_pages):
                batch.append(queue.popleft())
            if not batch:
                break
            fetches = list(pool.map(
                lambda u: _fetch(u, timeout, max_body),
                (u for u, _ in batch),
            ))
            for (url, depth), (status, body, err, tls_insecure) in zip(batch, fetches):
                if err:
                    res.pages_failed += 1
                    if len(res.errors) < 20:  # 错误留痕有顶,防刷屏
                        res.errors.append(f"{url}: {err}")
                    continue
                res.pages_fetched += 1
                if tls_insecure:
                    res.tls_insecure_pages += 1
                text = body.decode("utf-8", errors="ignore")

                parser = _LinkParser(url)
                try:
                    parser.feed(text)
                except Exception as e:  # 畸形 HTML:页面本身算成功,链接照收
                    if len(res.errors) < 20:
                        res.errors.append(f"{url}: html parse: {e}")
                login = parser.has_password_input
                res.pages.append(PageRecord(url=url, status=status,
                                            title=parser.title,
                                            login_form=login))
                if login:
                    res.login_pages.append(url)

                # 子域提取:HTML 文本 + JS 文本都做
                subs = extract_subdomains(text, domain)
                for s in sorted(subs):
                    if s not in res.subdomains:
                        res.subdomains.append(s)

                # 同站链接 + JS 路径进队列
                if depth < max_depth:
                    candidates = list(parser.links)
                    # 文本像 HTML 但引用了 .js → JS 里的接口路径也是候选
                    for m in _JS_PATH_RE.finditer(text):
                        if len(candidates) >= _MAX_LINKS_PER_PAGE + _MAX_JS_PATHS:
                            break
                        path = m.group(1)
                        if path not in res.js_paths and len(res.js_paths) < _MAX_JS_PATHS:
                            res.js_paths.append(path)
                        candidates.append(urljoin(url, path))
                    for cand in candidates:
                        cleaned = _clean_url(cand, host)
                        if cleaned is None:
                            continue
                        norm, key = cleaned
                        if key in seen:
                            continue
                        # robots.txt Disallow 前缀(对 path(+query) 判定)
                        if _disallowed(norm[len(base):] or "/", robots_disallow):
                            continue
                        seen.add(key)
                        queue.append((norm, depth + 1))

    return res
