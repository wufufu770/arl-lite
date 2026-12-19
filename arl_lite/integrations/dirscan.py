"""arl_lite.integrations.dirscan

并发目录扫描 — 纯 stdlib (asyncio + urllib)。

设计:
- 并发 asyncio.Semaphore 控制
- 启发式过滤:status_code + content_length + body fingerprint
- catch-all 基线:先探测 2 个随机不存在路径,响应指纹(status + body hash)
  与基线一致的路径 = 模板页噪声(v0.7.12:实测 catch-all 站点曾凭
  "非 404 即 interesting" 一次产出 237 条 exposed_path 误报)
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Iterable
from urllib.parse import urljoin

log = logging.getLogger("arl_lite.integrations.dirscan")

# 启发式:body 短(< 100 字符)且 status != 200 → 跳过
# 启发式:404 模板(看 body hash 集中度)→ 标 interested=False
# 启发式:catch-all 基线(随机不存在路径的响应指纹)→ 标 catch_all=True


@dataclass
class PathResult:
    path: str
    url: str
    status: int
    length: int
    title: str = ""
    body_hash: str = ""
    body_norm_hash: str = ""
    interesting: bool = False
    error: str = ""

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "url": self.url,
            "status": self.status,
            "length": self.length,
            "title": self.title,
            "body_hash": self.body_hash,
            "body_norm_hash": self.body_norm_hash,
            "interesting": self.interesting,
            "error": self.error,
        }


# WAF/模板页常见 nonce:时间戳/毫秒数(≥3 连续数字)、请求 ID/hex 令牌
# (≥8 位十六进制)。归一化后同一模板页两次请求的 hash 得以对上
# (v0.7.13 实测:阿里云 WAF 405 页含动态字段,裸 hash 匹配不上)
_NONCE_RE = re.compile(rb"[0-9]{3,}|[0-9a-fA-F]{8,}")


def _normalize_body(body: bytes) -> bytes:
    return _NONCE_RE.sub(b"#", body)


async def _probe(url: str, timeout: int) -> PathResult:
    """探测一个 URL"""
    path = url.split("//", 1)[-1].split("/", 1)[-1] if "//" in url else url
    if not path:
        path = "/"
    loop = asyncio.get_running_loop()

    def do_request():
        ctx = ssl.create_default_context()
        req = urllib.request.Request(url, method="GET",
                                     headers={"User-Agent": "arl-lite/0.5"})
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                body = resp.read(64 * 1024)  # 限制 64KB,目录扫描不需要全文
                return {
                    "status": resp.status,
                    "length": len(body),
                    "body": body,
                    "headers": dict(resp.headers),
                }
        except urllib.error.HTTPError as e:
            # 4xx/5xx 也要返回(发现 401/403 也算 interesting)
            try:
                body = e.read(64 * 1024)
            except Exception:
                body = b""
            return {
                "status": e.code,
                "length": len(body),
                "body": body,
                "headers": {},
            }
        except (urllib.error.URLError, TimeoutError) as e:
            return {"error": f"{type(e).__name__}: {e}"}

    try:
        result = await loop.run_in_executor(None, do_request)
    except Exception as e:
        return PathResult(path=path, url=url, status=0, length=0,
                          error=f"{type(e).__name__}: {e}")

    if "error" in result:
        return PathResult(path=path, url=url, status=0, length=0,
                          error=result["error"])

    body = result.get("body", b"")
    body_hash = hashlib.md5(body).hexdigest()[:16]
    body_norm_hash = hashlib.md5(_normalize_body(body)).hexdigest()[:16]
    status = result["status"]
    length = result["length"]
    title = ""
    # 提取 title
    try:
        text = body.decode("utf-8", errors="replace")
        if "<title>" in text.lower():
            i = text.lower().find("<title>")
            j = text.lower().find("</title>", i)
            if j > i:
                title = text[i + 7:j].strip()[:200]
    except Exception:
        pass

    # 启发式:interesting?
    interesting = _is_interesting(status, path, length, body_hash)

    return PathResult(
        path=path, url=url, status=status, length=length,
        title=title, body_hash=body_hash, body_norm_hash=body_norm_hash,
        interesting=interesting,
    )


def _is_interesting(status: int, path: str, length: int, body_hash: str) -> bool:
    """启发式:哪些 path 算 interesting"""
    # 2xx 永远 interesting
    if 200 <= status < 300:
        return True
    # 3xx 重定向
    if 300 <= status < 400:
        return True
    # 401/403 算 interesting(可能存在但要认证;catch-all/模板由基线过滤)
    if status in (401, 403):
        return True
    # 405 不算(v0.7.13 实测:阿里云 WAF 对任意路径统一回 405 页,
    # GET 探测的 405 是方法级/WAF 噪声,不是路径存在证据)
    if status == 405:
        return False
    # 500 算(可能存在但 server error)
    if status in (500, 502, 503):
        return False  # 通常是 service 挂了
    return False


def matches_baseline(result: dict, baselines: list[dict]) -> bool:
    """catch-all 判定(纯函数):结果与"随机不存在路径"的响应指纹一致 = 模板页。

    三级匹配(v0.7.13 强化,实测 WAF 动态页曾漏过单级裸 hash):
    1. 精确:status + 裸 body hash 与任一基线一致(catch-all 固定模板页);
    2. 归一化精确:status + nonce 归一化 hash 一致 + 长度近似(±10%/32B)
       (WAF 页内嵌时间戳/请求 ID,归一化后模板可对上);
    3. 近似模板组:≥2 条同 status 基线互不相同时,该 status + 长度近似
       即视为模板(服务端每次生成全新动态内容,hash 永不重复)。
    基线探测全失败时 baselines 为空 → 返回 False(fail open,保持旧行为)。
    """
    if not baselines:
        return False
    r_status = result.get("status")
    r_hash = result.get("body_hash") or ""
    r_nhash = result.get("body_norm_hash") or ""
    r_len = result.get("length", 0)
    for b in baselines:
        if b.get("status") == r_status and r_hash and r_hash == (b.get("body_hash") or ""):
            return True
    for b in baselines:
        if (b.get("status") == r_status and r_nhash
                and r_nhash == (b.get("body_norm_hash") or "")):
            base_len = b.get("length", 0)
            if base_len > 0 and abs(r_len - base_len) <= max(32, int(base_len * 0.10)):
                return True
    by_status: dict = {}
    for b in baselines:
        by_status.setdefault(b.get("status"), []).append(b)
    for status, group in by_status.items():
        if status == r_status and len(group) >= 2 and r_hash:
            hashes = {g.get("body_hash") or "" for g in group}
            base_len = group[0].get("length", 0)
            if len(hashes) > 1 and base_len > 0 and abs(r_len - base_len) <= max(32, int(base_len * 0.10)):
                return True
    return False


async def scan_paths(
    base_url: str,
    paths: Iterable[str],
    timeout: int = 10,
    concurrency: int = 30,
) -> list[dict]:
    """扫描一组 paths

    Args:
        base_url: 基础 URL(以 / 结尾)
        paths: 路径列表(不含 base)
        timeout: 单次请求超时(秒)
        concurrency: 并发数

    Returns:
        results list(每条 dict)
    """
    if not base_url.endswith("/"):
        base_url = base_url + "/"
    paths = list(paths)
    sem = asyncio.Semaphore(concurrency)

    async def probe_one(p: str) -> PathResult:
        async with sem:
            url = urljoin(base_url, p.lstrip("/"))
            return await _probe(url, timeout)

    start = time.time()
    # 基线探测与 wordlist 并发跑(3 个额外请求,不增加时延;
    # 3 条容忍单条失败/WAF 抖动,近似模板组判定需要 ≥2 条同 status)
    baseline_tasks = [probe_one(f"arl-baseline-{secrets.token_hex(8)}")
                      for _ in range(3)]
    tasks = baseline_tasks + [probe_one(p) for p in paths]
    raw_all = await asyncio.gather(*tasks, return_exceptions=True)
    raw_results = raw_all[len(baseline_tasks):]

    results: list[PathResult] = []
    for p, r in zip(paths, raw_results):
        if isinstance(r, Exception):
            results.append(PathResult(path=p, url=urljoin(base_url, p), status=0, length=0,
                                     error=f"{type(r).__name__}: {r}"))
        else:
            results.append(r)

    baselines: list[dict] = []
    for r in raw_all[:len(baseline_tasks)]:
        if isinstance(r, Exception) or r.error or not r.status:
            continue
        baselines.append({"status": r.status, "length": r.length,
                          "body_hash": r.body_hash,
                          "body_norm_hash": r.body_norm_hash})

    out = [r.to_dict() for r in results]
    # catch-all 标注(不过滤——过滤策略在模块层);基线不可用 = 全部 False
    for d in out:
        d["catch_all"] = matches_baseline(d, baselines)

    elapsed = time.time() - start
    log.debug(f"dirscan: {len(paths)} paths in {elapsed:.1f}s, "
              f"{sum(1 for r in results if r.interesting)} interesting, "
              f"{sum(1 for d in out if d['catch_all'])} catch-all")
    return out
