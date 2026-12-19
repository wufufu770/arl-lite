"""arl_lite.modules.recon.dirs.exposure

敏感路径暴露探测模块:16 条高置信检查,每条都要内容签名验证。
与 dirscan(盲扫+启发式)互补;本模块零状态码误报。

纯 stdlib,线程池并发探测,整体入 to_thread 不冻结事件循环。
"""
from __future__ import annotations

import asyncio
import logging
import time

from ....core.base_module import BaseModule, ModuleResult
from ....integrations.exposure import probe_exposure

log = logging.getLogger("arl_lite.modules.exposure")


class ExposureModule(BaseModule):
    name = "exposure"
    category = "recon/dirs"
    description = "敏感路径暴露探测(16 条检查 × 内容签名验证,零状态码误报)"
    input_type = "url"
    output_type = "finding"
    required_tools = []
    author = "arl-lite"
    version = "0.1.0"

    async def run(self, target: str, **kwargs) -> ModuleResult:
        start = time.time()
        url = target if target.startswith(("http://", "https://")) else f"http://{target}"
        timeout = int(kwargs.get("timeout", 8))
        workers = int(kwargs.get("workers", 6))
        # 资源档位:edge 档并发收紧
        profile = kwargs.get("profile")
        if profile is not None:
            workers = max(1, min(workers, int(profile.exposure_workers)))

        hits, errors = await asyncio.to_thread(
            probe_exposure, url, timeout=timeout, workers=workers,
        )

        for hit in hits:
            # 自签证书降级抓到的命中:内容签名验证仍成立(真响应),
            # 但信道未验证 → 置信度降 20 并在描述里如实打标
            degraded = hit.get("tls_verified") is False
            confidence = hit["confidence"] - 20 if degraded else hit["confidence"]
            tls_note = "(TLS 未校验:自签证书)" if degraded else ""
            self.storage.add_finding(
                task_id=self.task_id, target=hit["url"],
                finding_type="exposure",
                title=hit["title"],
                description=f"签名验证命中(HTTP {hit['status']},"
                            f" evidence={hit['evidence'][:80]!r}){tls_note}",
                target_type="site", severity=hit["severity"],
                source=self.name, confidence=confidence,
            )

        sr = self.make_source_result(
            data=hits, source=self.name, start_time=start,
            error=None if hits or not errors else errors[0],
            error_type=None if hits or not errors else "network",
        )
        return ModuleResult(
            success=bool(hits) or not errors,  # 全网络失败才算模块失败
            target=target, found=len(hits),
            duration_seconds=time.time() - start,
            sources=[sr], errors=list(errors),
            metadata={"hits": hits, "errors": errors, "paths_probed": 16},
        )
