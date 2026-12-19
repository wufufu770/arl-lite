"""arl_lite.modules.recon.dns.dns

DNS 详细记录枚举 module。

设计:
- 输入:域名
- 输出:finding(DNS 配置 / SPF / DMARC / 异常)
- 用 stdlib 自己解析(零依赖)
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from ....core.base_module import BaseModule, ModuleResult
from ....integrations.dns_lookup import lookup

log = logging.getLogger("arl_lite.modules.dns")


class DNSModule(BaseModule):
    name = "dns"
    category = "recon/dns"
    description = "DNS 详细记录枚举(A/AAAA/NS/MX/TXT/SOA/CNAME)"
    input_type = "domain"
    output_type = "finding"
    required_tools = []
    author = "arl-lite"
    version = "0.6.0"

    async def run(self, target: str, **kwargs) -> ModuleResult:
        start = time.time()
        # target 应该是域名
        target_domain = target.replace("http://", "").replace("https://", "").split("/")[0]
        dns_server = kwargs.get("dns_server", "8.8.8.8")
        timeout = int(kwargs.get("timeout", 5))

        try:
            # lookup 内部已是单 socket 7 类记录并发(WP5),同步 select 循环:
            # 入线程跑,事件循环不冻结;should_stop 穿透,停止后不再发新查询
            result = await asyncio.to_thread(
                lookup, target_domain, server=dns_server, timeout=timeout,
                should_stop=self.should_stop,
            )
        except Exception as e:
            log.exception(f"dns lookup failed: {e}")
            return ModuleResult(
                success=False, target=target, found=0,
                duration_seconds=time.time() - start,
                sources=[],
                errors=[f"{type(e).__name__}: {e}"],
            )

        # 汇总
        total_records = sum(len(v) for k, v in result.items() if isinstance(v, list))

        def _addr_evidence(r: dict) -> str:
            """A/AAAA evidence 与 target 口径一致(name=查询域)。

            经 CNAME 链解析时 DNS answer 的 owner name 是链末端主机,
            直接 str(r) 会出现 target 是查询域、evidence.name 是 CNAME
            末端的矛盾展示(实测反馈);链末端另存 cname_chain 字段。
            """
            rec = dict(r)
            answer_name = rec.pop("name", "")
            if answer_name and answer_name.rstrip(".") != target_domain.rstrip("."):
                rec["cname_chain"] = answer_name
            rec["name"] = target_domain
            return json.dumps(rec, ensure_ascii=False, default=str)

        # 入库 — DNS 记录作为 finding 存(便于搜索)
        if result.get("A"):
            for r in result["A"]:
                self.storage.add_finding(
                    task_id=self.task_id,
                    target=f"{target_domain} → {r['value']}",
                    finding_type="dns_a",
                    title=f"A: {r['value']}",
                    description=f"DNS A record",
                    evidence=_addr_evidence(r),
                    severity="info",
                    source=self.name,
                )
            # hosts 表激活(v0.7.16):A 记录是域名↔IP 的最直接证据,
            # 多条 A 记录时 host 行取末条(upsert 同 host 刷新);
            # 完整逐记录关系仍在 dns_a findings 里
            try:
                self.storage.add_host(
                    task_id=self.task_id, host=target_domain,
                    ip=result["A"][-1]["value"], source=self.name,
                    confidence=70)
            except (ValueError, KeyError, TypeError):
                pass  # 解析结果畸形不挡其余记录入库
        if result.get("AAAA"):
            for r in result["AAAA"]:
                self.storage.add_finding(
                    task_id=self.task_id,
                    target=f"{target_domain} → {r['value']}",
                    finding_type="dns_aaaa",
                    title=f"AAAA: {r['value']}",
                    description=f"DNS AAAA record",
                    evidence=_addr_evidence(r),
                    severity="info",
                    source=self.name,
                )
            try:
                self.storage.add_host(
                    task_id=self.task_id, host=target_domain,
                    ip=result["AAAA"][-1]["value"], source=self.name,
                    confidence=70)
            except (ValueError, KeyError, TypeError):
                pass
        if result.get("MX"):
            for r in result["MX"]:
                pref = r.get("preference", "?")
                self.storage.add_finding(
                    task_id=self.task_id,
                    target=f"{target_domain} MX → {r['value']}",
                    finding_type="dns_mx",
                    title=f"MX: {r['value']} (pref={pref})",
                    description=f"Mail server",
                    evidence=str(r),
                    severity="info",
                    source=self.name,
                )
        if result.get("NS"):
            for r in result["NS"]:
                self.storage.add_finding(
                    task_id=self.task_id,
                    target=f"{target_domain} NS → {r['value']}",
                    finding_type="dns_ns",
                    title=f"NS: {r['value']}",
                    description=f"Name server",
                    evidence=str(r),
                    severity="info",
                    source=self.name,
                )
        if result.get("TXT"):
            for r in result["TXT"]:
                # 特殊:SPF / DMARC
                val = r["value"]
                sev = "info"
                title_prefix = "TXT"
                if "v=spf1" in val:
                    title_prefix = "SPF"
                elif "DMARC" in val.upper() or "v=DMARC" in val:
                    title_prefix = "DMARC"
                if "v=DMARC" not in val and "DMARC" not in val.upper() and target_domain.startswith("_dmarc"):
                    title_prefix = "DMARC"
                self.storage.add_finding(
                    task_id=self.task_id,
                    target=f"{target_domain} TXT",
                    finding_type="dns_txt",
                    title=f"{title_prefix}: {val[:80]}",
                    description=f"DNS TXT record",
                    evidence=val[:500],
                    severity=sev,
                    source=self.name,
                )

        sr = self.make_source_result(
            data=result, source=self.name, start_time=start,
        )
        return ModuleResult(
            success=sr.ok, target=target, found=total_records,
            duration_seconds=time.time() - start,
            sources=[sr], errors=[],
            metadata={
                "dns_server": dns_server,
                "record_types": {k: len(v) for k, v in result.items() if isinstance(v, list)},
            }
        )
