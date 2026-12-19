"""arl_lite.integrations.crtsh

crt.sh 证书透明度查询(纯 HTTP API,无外部工具依赖)。

crt.sh 是 Comodo 的证书透明度日志搜索引擎,免费、无需 token、能查任意域名的所有历史证书。
- API: https://crt.sh/?q=%.example.com&output=json
- 返回:JSON 数组,每条是证书记录(name_value 字段含域名)
- 限制:偶尔超时,响应可能很大

纪律:
- 用标准库 urllib(避免 httpx 依赖,纯零外部依赖也能跑)
- 超时 60s(证书站慢)
- 异常分级(超时/网络/JSON 解析)
- 子域提取:*.example.com / example.com 都保留
"""
from __future__ import annotations

import asyncio

import json
import urllib.request
import urllib.error
import urllib.parse
import logging
from typing import AsyncIterator

log = logging.getLogger("arl_lite.integrations.crtsh")

CRTSH_URL = "https://crt.sh/"
DEFAULT_TIMEOUT = 60

# 瞬态错误退避重试(v0.7.12 实测:单轮 17 次 404/502,crt.sh 负载波动大,
# 同一查询几秒后重试通常即成功;v0.7.13 实测 2 次重试仍有 20/45 失败 →
# 加深到 3 次 2/4/8s);重试耗尽后按原错误类型抛出,语义不变。
# 注意:crt.sh 是免费公共服务,高峰期失败属外部依赖限制,这里只把
# "抖动可自愈"的窗口拉满,不做无限重试拖垮整轮耗时
CRTSH_RETRIES = 3
_RETRY_BACKOFF = (2.0, 4.0, 8.0)
_RETRYABLE_STATUS = {404, 429, 500, 502, 503, 504}


def _backoff(attempt: int) -> float:
    return _RETRY_BACKOFF[min(attempt, len(_RETRY_BACKOFF) - 1)]


async def query_crtsh(domain: str, timeout: int = DEFAULT_TIMEOUT) -> AsyncIterator[str]:
    """异步查询 crt.sh 证书透明度日志

    Yields:
        子域字符串(已经过去 *. 前缀和转小写)
    """
    q = f"%.{domain}"
    url = f"{CRTSH_URL}?q={urllib.parse.quote(q)}&output=json"

    def _do_request():
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "arl-lite/0.1 (+https://github.com/arl-lite)"},
        )
        return urllib.request.urlopen(req, timeout=timeout)

    loop = asyncio.get_running_loop()
    resp = None
    for attempt in range(CRTSH_RETRIES + 1):
        try:
            resp = await loop.run_in_executor(None, _do_request)
            break
        except urllib.error.HTTPError as e:
            # HTTPError 是 URLError 子类,必须先接:只对瞬态状态码重试
            if e.code in _RETRYABLE_STATUS and attempt < CRTSH_RETRIES:
                await asyncio.sleep(_backoff(attempt))
                continue
            raise
        except urllib.error.URLError as e:
            is_timeout = "timeout" in str(e).lower() or "timed out" in str(e).lower()
            if is_timeout and attempt < CRTSH_RETRIES:
                await asyncio.sleep(_backoff(attempt))
                continue
            if is_timeout:
                raise TimeoutError(f"crt.sh timeout after {timeout}s") from e
            raise
    assert resp is not None  # 循环要么 break 要么 raise,走不到这里

    try:
        data = await loop.run_in_executor(None, resp.read)
    finally:
        resp.close()

    try:
        records = json.loads(data)
    except json.JSONDecodeError as e:
        raise ValueError(f"crt.sh returned invalid JSON: {e}")

    if not isinstance(records, list):
        raise ValueError(f"crt.sh returned non-list: {type(records).__name__}")

    seen = set()
    for rec in records:
        # 非 dict 条目(crt.sh 偶发异常响应/代理注入)跳过而不是炸整批
        if not isinstance(rec, dict):
            continue
        name_value = rec.get("name_value") or ""
        if not isinstance(name_value, str):
            name_value = str(name_value)
        # name_value 可能含多行(多个域名)
        for line in name_value.splitlines():
            sub = line.strip().lower()
            # 过滤:必须以 .example.com 结尾 / 排除通配符裸域外的奇怪字符
            if not sub or not sub.endswith("." + domain) and sub != domain:
                continue
            if "@" in sub:  # 邮箱
                continue
            if sub.startswith("*"):  # 跳过泛域(保留 origin)
                continue
            if sub in seen:
                continue
            seen.add(sub)
            yield sub


async def collect_subdomains(
    domain: str,
    timeout: int = DEFAULT_TIMEOUT,
) -> tuple[list[str], str | None, str | None]:
    """便利函数:一次性返回所有子域 + 错误信息(三态)

    Returns:
        (subs, error, error_type)
    """
    subs: list[str] = []
    try:
        async for sub in query_crtsh(domain, timeout=timeout):
            subs.append(sub)
        return subs, None, None
    except TimeoutError as e:
        return [], str(e), "timeout"
    except urllib.error.URLError as e:
        return [], f"URLError: {e}", "network"
    except json.JSONDecodeError as e:
        return [], f"JSON parse error: {e}", "parse"
    except Exception as e:
        return [], f"{type(e).__name__}: {e}", "unknown"

