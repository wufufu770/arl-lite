"""arl_lite.modules.recon.sites.httpx_probe

HTTP 站点探活模块(纯 urllib,无 httpx 依赖)。
"""
from __future__ import annotations

import logging
import time

from ....core.base_module import BaseModule, ModuleResult
from ....integrations.httpx_probe import probe

log = logging.getLogger("arl_lite.modules.httpx_probe")


class HttpxProbeModule(BaseModule):
    name = "httpx_probe"
    category = "recon/sites"
    description = "HTTP 站点探活(标题/状态码/Server/技术栈)"
    input_type = "host"
    output_type = "site"
    required_tools = []
    author = "arl-lite"
    version = "0.2.0"

    async def run(self, target: str, **kwargs) -> ModuleResult:
        start = time.time()
        # target 可能是单个 host,或者逗号分隔的 host:port 列表
        # 也可能上游传 "host:80,host:443" 形式
        # 这里简化:target 是 host,ports 从 kwargs 来
        timeout = int(kwargs.get("timeout", 10))
        concurrency = int(kwargs.get("concurrency", 50))
        ports = kwargs.get("ports") or [80, 443, 8080, 8443]
        schemes = kwargs.get("schemes") or ["http", "https"]

        results = []
        unreachable: list[dict] = []
        async for site in probe(
            target, ports=ports, schemes=schemes,
            timeout=timeout, concurrency=concurrency, include_errors=True,
        ):
            if site.get("error"):
                # 传输层不可达 = UNKNOWN 观测,不是源失败(v0.7.15 四轮实测:
                # 8443 黑洞端口曾把"已探到 3 站点"的源标 FAILED,单源任务
                # exit 1)。观测语义与 portscan unknown 端口一致:同源其它
                # 端口已给出站点时,黑洞端口只降置信,不翻成败
                unreachable.append(
                    {"url": site["url"], "error": site["error"],
                     "host": site.get("host"), "port": site.get("port")})
                if site.get("host") and site.get("port"):
                    self.storage.record_port_unknown(
                        self.task_id, str(site["host"]), int(site["port"]),
                        self.name, f"http probe unreachable: {site['error']}")
                continue
            results.append(site)
            self.storage.add_site(
                task_id=self.task_id,
                url=site["url"],
                host=site["host"],
                ip=None,
                port=site["port"],
                scheme=site["scheme"],
                title=site["title"],
                server=site.get("server", ""),
                status_code=site["status"],
                tech=site["tech"],
                module=self.name,
                # 证书校验失败的 https 站点内容可能被 MITM 伪造,置信度降级
                confidence=70 if site.get("tls_verified") in (True, None) else 30,
            )

        # 部分成功 = 成功源(errors 为空 → 任务 DONE/exit 0);
        # 全败才如实标失败(ARL-01:总失败不得伪装成空结果成功)
        module_errors: list[str] = []
        if not results and unreachable:
            first = unreachable[0]
            module_errors = [f"{first['url']}: {first['error']}"]

        sr = self.make_source_result(
            data=results, source=self.name, start_time=start,
            error=module_errors[0] if module_errors else None,
            error_type="network" if module_errors else None,
        )

        return ModuleResult(
            success=sr.ok, target=target, found=len(results),
            duration_seconds=time.time() - start,
            sources=[sr], errors=module_errors,
            metadata={
                "scanned_ports": ports, "schemes": schemes,
                "unreachable": unreachable[:20],
                "unreachable_count": len(unreachable),
            }
        )
