"""arl_lite.modules.recon.dns.whois

WHOIS module — 查域名注册信息。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from ....core.base_module import BaseModule, ModuleResult
from ....integrations.whois_lookup import whois_query, WHOIS_SERVERS

log = logging.getLogger("arl_lite.modules.whois")


# WHOIS_SERVERS 未收录但同样按二级分配的常见后缀(只用于剥离注册域,
# 不做 whois 服务器路由;真实根域表是 Public Suffix List 的子集,
# 刻意保持小而准,覆盖资产侦察常见 ccTLD)
_KNOWN_2LD = {
    "com.cn", "net.cn", "org.cn", "gov.cn",
    "co.uk", "org.uk", "ac.uk",
    "co.jp", "ne.jp", "or.jp", "ac.jp",
    "com.au", "net.au", "org.au",
    "co.nz", "net.nz", "com.br", "com.mx",
    "co.kr", "co.in", "net.in", "com.tw", "com.hk",
    "com.sg", "com.tr", "com.ar",
}


def _registrable_domain(domain: str) -> str:
    """剥离到可注册根域(whois 记录级别)。

    whois 是根域级记录:查 www.iflydigital.com 注册局回 "No match",
    必然失败(v0.7.14 三轮实测第 4 条)。二级 TLD(com.cn/co.jp 等)
    按协议保 3 段——WHOIS_SERVERS 的二级键 + 上面的常见后缀表。
    """
    labels = [l for l in domain.split(".") if l]
    if len(labels) <= 2:
        return domain
    if ".".join(labels[-2:]) in WHOIS_SERVERS or ".".join(labels[-2:]) in _KNOWN_2LD:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _usable_result(result: dict) -> bool:
    """解析结果里有任一核心字段即算可用(与模块的无数据判定同一口径)"""
    registrar = result.get("registrar", "?")
    return (bool(registrar and registrar != "?")
            or bool(result.get("creation_date"))
            or bool(result.get("expiration_date")))


class WhoisModule(BaseModule):
    name = "whois"
    category = "recon/dns"
    description = "WHOIS 域名注册信息(注册商/到期/状态/NS)"
    input_type = "domain"
    output_type = "finding"
    required_tools = []
    author = "arl-lite"
    version = "0.6.0"

    async def run(self, target: str, **kwargs) -> ModuleResult:
        start = time.time()
        target_domain = target.replace("http://", "").replace("https://", "").split("/")[0]
        timeout = int(kwargs.get("timeout", 10))

        try:
            # whois_query 是同步 socket(43 端口文本协议,timeout 默认 10s):
            # 入线程跑,事件循环不冻结;should_stop 穿透到读循环
            query_domain = target_domain
            result = await asyncio.to_thread(
                whois_query, query_domain, timeout=timeout,
                should_stop=self.should_stop,
            )
        except Exception as e:
            log.exception(f"whois failed: {e}")
            return ModuleResult(
                success=False, target=target, found=0,
                duration_seconds=time.time() - start,
                sources=[],
                errors=[f"{type(e).__name__}: {e}"],
            )

        # 注册域回退(v0.7.14):子域查无数据 → 剥到注册根域再试一次。
        # 限流页不回退——同一台 whois 服务器,再打一发还是限流,白耗节流窗口
        fallback_tried = False
        root_candidate = _registrable_domain(target_domain)
        if ("_error" not in result and not _usable_result(result)
                and root_candidate != target_domain
                and not result.get("_rate_limited")):
            log.info(f"whois: {target_domain} no data, fallback to root {root_candidate}")
            fallback_tried = True
            try:
                result2 = await asyncio.to_thread(
                    whois_query, root_candidate, timeout=timeout,
                    should_stop=self.should_stop,
                )
            except Exception as e2:
                result2 = {"_error": f"{type(e2).__name__}: {e2}"}
            if "_error" not in result2 and _usable_result(result2):
                result = result2
                target_domain = root_candidate  # 数据描述的是根域,如实换名

        if "_error" in result:
            sr = self.make_source_result(
                data=[], source=self.name, start_time=start,
            )
            return ModuleResult(
                success=False, target=target, found=0,
                duration_seconds=time.time() - start,
                sources=[sr],
                errors=[result["_error"]],
            )

        # 入库:核心字段
        server = result.get("server", "?")
        registrar = result.get("registrar", "?")
        # 限流页/空壳响应:解析结果全是占位符时如实报错,不产出脏 finding
        # (v0.7.12 起 referral 链已跟进;v0.7.14 起子域还会先回退根域,
        # 这里兜住"原域+根域都无数据"的最终失败)
        if not _usable_result(result):
            tried = result.get("tried_servers") or [str(result.get("server"))]
            scope = f"; root fallback {root_candidate} also no data" if fallback_tried else ""
            if result.get("_rate_limited"):
                err = f"whois rate-limited after retries{scope} (tried: {', '.join(tried)})"
            else:
                err = f"no usable whois data{scope} (tried: {', '.join(tried)})"
            sr = self.make_source_result(
                data=[], source=self.name, start_time=start,
                error=err,
                error_type="rate_limit" if result.get("_rate_limited") else "parse",
            )
            return ModuleResult(
                success=sr.ok, target=target, found=0,
                duration_seconds=time.time() - start,
                sources=[sr], errors=[sr.error or ""],
            )
        creation = result.get("creation_date", "?")
        expiration = result.get("expiration_date", "?")
        statuses = result.get("status", [])
        nservers = result.get("name_servers", [])

        # 计算剩余天数(简单)
        evidence = json.dumps({
            "server": server,
            "registrar": registrar,
            "creation_date": creation,
            "expiration_date": expiration,
            "statuses": statuses,
            "name_servers": nservers,
        }, ensure_ascii=False)[:500]

        self.storage.add_finding(
            task_id=self.task_id,
            target=target_domain,
            finding_type="whois",
            title=f"WHOIS: {target_domain} via {server}",
            description=f"registrar={registrar} expires={expiration} status={','.join(statuses[:3])}",
            evidence=evidence,
            severity="info",
            source=self.name,
        )

        # 注册人 / email 如果暴露 → 标高(但是 WHOIS 反查)
        registrant = result.get("registrant", "")
        if registrant and "redacted" not in registrant.lower() and "privacy" not in registrant.lower():
            self.storage.add_finding(
                task_id=self.task_id,
                target=target_domain,
                finding_type="whois_registrant",
                title=f"Registrant: {registrant}",
                description="注册人公开(没 privacy 保护)",
                evidence=f"registrant={registrant}",
                severity="medium",
                source=self.name,
            )

        for email in result.get("emails", [])[:3]:
            self.storage.add_finding(
                task_id=self.task_id,
                target=target_domain,
                finding_type="whois_email",
                title=f"Email: {email}",
                description="WHOIS 文本中发现 email",
                evidence=email,
                severity="low",
                source=self.name,
            )

        sr = self.make_source_result(
            data=result, source=self.name, start_time=start,
        )
        return ModuleResult(
            success=sr.ok, target=target, found=1,  # 实际入库 1 条 whois finding
            duration_seconds=time.time() - start,
            sources=[sr], errors=[],
            metadata={
                "registrar": registrar,
                "expiration_date": expiration,
                "name_servers_count": len(nservers),
                "status_count": len(statuses),
                "whois_servers": result.get("tried_servers", []),
                # 子域→根域回退时如实标注(v0.7.14)
                "whois_fallback_root": target_domain if fallback_tried else None,
            }
        )
