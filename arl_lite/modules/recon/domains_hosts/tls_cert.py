"""arl_lite.modules.recon.domains_hosts.tls_cert

TLS 证书情报模块:对 host:443 做真实握手,产出三块资产:
  - SAN 里的 *.目标域 子域候选 → domains 表
  - 过期 / 30 天内到期 / 自签 → findings(高置信,内容即证据)
  - 证书明细(subject/issuer/notAfter/SAN)→ metadata

纯 stdlib(ssl + socket),入线程跑不冻结事件循环。
"""
from __future__ import annotations

import asyncio
import logging
import time

from ....core.base_module import BaseModule, ModuleResult
from ....integrations.tls_info import cert_findings, inspect_cert, san_subdomains

log = logging.getLogger("arl_lite.modules.tls_cert")


class TLSCertModule(BaseModule):
    name = "tls_cert"
    category = "recon/domains-hosts"
    description = "TLS 证书情报(SAN 子域提取 + 过期/自签/到期检测,真实握手)"
    input_type = "host"
    output_type = "domain"
    required_tools = []
    author = "arl-lite"
    version = "0.1.0"

    async def run(self, target: str, **kwargs) -> ModuleResult:
        start = time.time()
        host = target.replace("http://", "").replace("https://", "").split("/")[0]
        host = host.split(":")[0]
        port = int(kwargs.get("tls_port", 443))
        timeout = int(kwargs.get("timeout", 8))
        sni = kwargs.get("sni") or host  # 按 IP 扫描时证书名 ≠ 解析名

        info, err, err_type = await asyncio.to_thread(
            inspect_cert, host, port, timeout, sni,
        )
        if info is None:
            sr = self.make_source_result(
                data=[], source=self.name, start_time=start,
                error=err, error_type=err_type or "network",
            )
            return ModuleResult(
                success=False, target=target, found=0,
                duration_seconds=time.time() - start,
                sources=[sr], errors=[err],
                metadata={"host": host, "port": port},
            )

        # 根域:优先 TaskRunner 传 target_domain;否则用 SAN/CN 里最长共同后缀
        # 也拿不准时,退化为"target 本身"
        root = kwargs.get("target_domain") or host
        subs = san_subdomains(info, root)

        for sub in subs:
            self.storage.add_domain(
                task_id=self.task_id, domain=sub, source=self.name, confidence=80,
            )

        draft_findings = cert_findings(info)
        for fd in draft_findings:
            self.storage.add_finding(
                task_id=self.task_id, target=host,
                finding_type="tls_cert",
                title=fd["title"], description=fd["description"],
                target_type="host", severity=fd["severity"],
                source=self.name, confidence=fd["confidence"],
            )

        sr = self.make_source_result(
            data=subs, source=self.name, start_time=start,
        )
        return ModuleResult(
            success=True, target=target, found=len(subs),
            duration_seconds=time.time() - start,
            sources=[sr], errors=[],
            metadata={
                "host": host, "port": port,
                "subject_cn": info["subject_cn"], "issuer_cn": info["issuer_cn"],
                "not_before": info["not_before"], "not_after": info["not_after"],
                "expired": info["expired"], "days_left": info["days_left"],
                "self_signed": info["self_signed"],
                "san": info["san"], "san_subdomains": subs,
                "findings": draft_findings,
            },
        )
