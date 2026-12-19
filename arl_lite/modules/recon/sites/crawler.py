"""arl_lite.modules.recon.sites.crawler

同站爬虫模块:从入口 URL 有限爬取,挖出三块资产:
  - 新 URL(site 候选,含 title/status)
  - 页面/JS 里出现的 *.目标域 子域(domain 候选)
  - 含密码表单的页面(finding: 登录页,给 no_https_for_login 关联规则喂料)

纯 stdlib,预算硬顶(max_pages=30),事件循环不冻结(同步引擎入 to_thread)。
"""
from __future__ import annotations

import asyncio
import logging
import time
from urllib.parse import urlsplit

from ....core.base_module import BaseModule, ModuleResult
from ....integrations.crawler import crawl

log = logging.getLogger("arl_lite.modules.crawler")


class CrawlerModule(BaseModule):
    name = "crawler"
    category = "recon/sites"
    description = "同站爬虫(预算爬取新 URL + JS 接口路径 + 子域提取 + 登录页发现)"
    input_type = "url"
    output_type = "site"
    required_tools = []
    author = "arl-lite"
    version = "0.1.0"

    async def run(self, target: str, **kwargs) -> ModuleResult:
        start = time.time()
        url = target if target.startswith(("http://", "https://")) else f"http://{target}"
        max_pages = int(kwargs.get("max_pages", 30))
        timeout = int(kwargs.get("timeout", 10))
        concurrency = int(kwargs.get("concurrency", 4))
        # 资源档位:edge 档爬取预算收紧(页面内存 × 页数是爬虫的主要占用)
        profile = kwargs.get("profile")
        if profile is not None:
            max_pages = min(max_pages, int(profile.crawler_max_pages))
            concurrency = max(1, min(concurrency, int(profile.crawler_concurrency)))

        # 子域提取范围:入口 host,或 TaskRunner 显式传 target_domain(范围域)
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            host = ""
        if not host:
            return ModuleResult(
                success=False, target=target, found=0,
                duration_seconds=time.time() - start,
                sources=[self.make_source_result(
                    data=[], source=self.name, start_time=start,
                    error=f"cannot parse host from {url!r}", error_type="parse",
                )],
                errors=[f"cannot parse host from {url!r}"],
            )
        scope = kwargs.get("target_domain") or host

        res = await asyncio.to_thread(
            crawl, url, target_domain=scope,
            max_pages=max_pages, timeout=timeout,
            should_stop=self.should_stop,
            concurrency=concurrency,
        )

        # 入库:200 页面 → sites;子域 → domains;登录页 → findings。
        # JS 接口候选探测到 404 的不落 site(噪声),但路径仍留在 metadata 里
        for page in res.pages:
            if page.status != 200:
                continue
            try:
                sp = urlsplit(page.url)
                scheme = sp.scheme
                port = sp.port or (443 if scheme == "https" else 80)
            except ValueError:
                scheme, port = "http", 80
            self.storage.add_site(
                task_id=self.task_id, url=page.url, host=host, ip=None,
                port=port, scheme=scheme, title=page.title,
                status_code=page.status, module=self.name, confidence=60,
            )
        for sub in res.subdomains:
            self.storage.add_domain(
                task_id=self.task_id, domain=sub, source=self.name, confidence=60,
            )
        for login_url in res.login_pages:
            self.storage.add_finding(
                task_id=self.task_id, target=login_url,
                finding_type="crawler_login",
                title="登录页(含密码表单)",
                description=f"crawler 发现密码表单: {login_url}",
                target_type="site", severity="medium",
                source=self.name, confidence=90,
            )

        sr = self.make_source_result(
            data=[p.url for p in res.pages], source=self.name, start_time=start,
            error=None if res.ok else (res.errors[0] if res.errors else "no page fetched"),
            error_type=None if res.ok else "network",
        )

        return ModuleResult(
            success=res.ok, target=target, found=len(res.pages),
            duration_seconds=time.time() - start,
            sources=[sr],
            errors=list(res.errors),
            metadata={
                "pages_fetched": res.pages_fetched,
                "pages_failed": res.pages_failed,
                "tls_insecure_pages": res.tls_insecure_pages,
                "subdomains": res.subdomains,
                "js_paths": res.js_paths,
                "login_pages": res.login_pages,
                "max_pages": max_pages,
            },
        )
