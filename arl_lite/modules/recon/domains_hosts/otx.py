"""arl_lite.modules.recon.domains_hosts.otx

AlienVault OTX 被动子域查询模块。

注意(实测):匿名请求也会被拒(403,反爬/区域策略),需要 OTX API key。
"""
from __future__ import annotations

import logging
import time

from ....core.base_module import BaseModule, ModuleResult
from ....integrations.otx import collect_subdomains

log = logging.getLogger("arl_lite.modules.otx")


class OtxModule(BaseModule):
    name = "otx"
    category = "recon/domains-hosts"
    description = "通过 AlienVault OTX 被动 DNS 查询子域(匿名常 403,需 OTX API key)"
    input_type = "domain"
    output_type = "domain"
    required_tools = []
    author = "arl-lite"
    version = "0.2.0"

    async def run(self, target: str, **kwargs) -> ModuleResult:
        start = time.time()
        timeout = int(kwargs.get("timeout", 60))  # OTX 慢

        subs, err, err_type = await collect_subdomains(target, timeout=timeout)
        sr = self.make_source_result(
            data=subs, source=self.name, start_time=start,
            error=err, error_type=err_type
        )

        for sub in subs:
            self.storage.add_domain(
                task_id=self.task_id, domain=sub,
                source=self.name, confidence=55
            )

        return ModuleResult(
            success=sr.ok, target=target, found=len(subs),
            duration_seconds=time.time() - start,
            sources=[sr], errors=[err] if err else [],
            metadata={"source": "otx.alienvault.com", "timeout": timeout}
        )
