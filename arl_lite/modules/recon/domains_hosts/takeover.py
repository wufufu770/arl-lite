"""arl_lite.modules.recon.domains_hosts.takeover

子域名接管检测模块:对 workspace 域名资产逐个核对"CNAME 指向可认领服务 +
厂商 NX 页签名"双证据,命中报高危 finding。

- 候选来自 domains 表(+ 入口 target),上限 max_candidates
- CNAME 解析并发(信号量),每域单类型单查询
- 只发普通 GET,不做任何攻击性操作;不命中/不可判定都如实留痕
"""
from __future__ import annotations

import asyncio
import logging
import time

from ....core.base_module import BaseModule, ModuleResult
from ....integrations.takeover import check_takeover, resolve_cname

log = logging.getLogger("arl_lite.modules.takeover")


class TakeoverModule(BaseModule):
    name = "takeover"
    category = "recon/domains-hosts"
    description = "子域名接管检测(CNAME 服务指纹 + NX 页签名双证据,仅安全 GET)"
    input_type = "domain"
    output_type = "finding"
    required_tools = []
    author = "arl-lite"
    version = "0.1.0"

    async def run(self, target: str, **kwargs) -> ModuleResult:
        start = time.time()
        server = kwargs.get("dns_server", "8.8.8.8")
        timeout = int(kwargs.get("timeout", 5))
        max_candidates = int(kwargs.get("max_candidates", 300))
        concurrency = int(kwargs.get("concurrency", 20))

        # 候选:workspace 域名表 + 入口 target,去重截断
        candidates: list[str] = []
        t = target.strip().lower().rstrip(".")
        if t:
            candidates.append(t)
        try:
            # query 默认 limit=50,这里必须显式放宽,否则大资产漏检
            for row in self.storage.query("domains", limit=10000):
                d = str(row["domain"] or "").lower().rstrip(".")
                if d and d not in candidates:
                    candidates.append(d)
        except Exception as e:
            log.warning(f"enumerate domains failed: {e}")
        candidates = candidates[:max_candidates]
        if not candidates:
            return ModuleResult(
                success=False, target=target, found=0,
                duration_seconds=time.time() - start,
                sources=[self.make_source_result(
                    data=[], source=self.name, start_time=start,
                    error="no domain candidates", error_type="parse",
                )],
                errors=["no domain candidates"],
            )

        sem = asyncio.Semaphore(concurrency)

        async def _resolve(d: str):
            async with sem:
                return d, await asyncio.to_thread(resolve_cname, d, server, timeout)

        cname_map: dict[str, str] = {}
        dns_errors: dict[str, str] = {}
        for d, (cname, err, _et) in await asyncio.gather(
                *(_resolve(d) for d in candidates)):
            if cname:
                cname_map[d] = cname
            elif err:
                dns_errors[d] = err

        vulnerable: list[dict] = []
        inconclusive: list[str] = []
        if cname_map:
            async def _check(d: str, cname: str):
                async with sem:
                    return d, cname, await asyncio.to_thread(
                        check_takeover, d, cname, timeout)

            for d, cname, (res, err, _et) in await asyncio.gather(
                    *(_check(d, c) for d, c in cname_map.items())):
                if res is not None:
                    vulnerable.append(res)
                elif err:
                    inconclusive.append(f"{d} (cname={cname}): {err}")

        for res in vulnerable:
            self.storage.add_finding(
                task_id=self.task_id, target=res["domain"],
                finding_type="subdomain_takeover",
                title=f"疑似子域名接管({res['service']})",
                description=(f"CNAME → {res['cname']};页面含签名 {res['marker']!r}"
                             f"(HTTP {res['status']})"),
                target_type="domain", severity="high",
                source=self.name, confidence=85,
            )

        sr = self.make_source_result(
            data=vulnerable, source=self.name, start_time=start,
            error=None,
        )
        return ModuleResult(
            success=True, target=target, found=len(vulnerable),
            duration_seconds=time.time() - start,
            sources=[sr], errors=[f"inconclusive: {e}" for e in inconclusive],
            metadata={
                "candidates": len(candidates),
                "cname_matched": cname_map,
                "dns_errors": dns_errors,
                "inconclusive": inconclusive,
                "vulnerable": vulnerable,
            },
        )
