"""arl_lite.modules.recon.dirs.nuclei

Nuclei 集成 — 调外部 nuclei binary(如果装了),否则 fallback 到模板扫描。

设计:
- 优先用真实 nuclei(快、准确、社区模板)
- 没装 nuclei → 跑内建 20+ 模板(.git 暴露、swagger、admin 面板等)
- 解析 JSON Lines 输出
- 3 态返回
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time

from ....core.base_module import BaseModule, ModuleResult
from ....integrations.nuclei import (
    run_nuclei_async, BUILTIN_TEMPLATES, scan_with_templates_async,
)

log = logging.getLogger("arl_lite.modules.nuclei")


class NucleiModule(BaseModule):
    name = "nuclei"
    category = "recon/dirs"
    description = "PoC 联动(nuclei binary + 20+ 内建模板 fallback)"
    input_type = "url"
    output_type = "finding"
    required_tools = ["nuclei"]  # 提示但不强制
    author = "arl-lite"
    version = "0.5.0"

    async def run(self, target: str, **kwargs) -> ModuleResult:
        start = time.time()
        if not target.startswith("http://") and not target.startswith("https://"):
            target = f"http://{target}"

        timeout = int(kwargs.get("timeout", 300))
        severity = kwargs.get("severity", "info,low,medium,high,critical")
        tags = kwargs.get("tags", "")
        # 自定义模板目录:config/kwargs 优先,回落 ARL_NUCLEI_TEMPLATES 环境变量
        # (v0.7.13:此前只能本地补丁硬编码,容器/多环境部署没法带模板目录)
        templates = kwargs.get("templates") or os.environ.get("ARL_NUCLEI_TEMPLATES", "")

        # 1. 有二进制走 nuclei,失败如实上报(ARL-01):不降级、不发起第二种
        #    测量——timeout/进程错/坏行都保留在 ScanResult.error,"真实零命中"
        #    仍算成功,故障不再伪装成空源成功
        # 2. 没有二进制才用内建模板,SourceResult.source 打 nuclei-fallback 标
        #    (subprocess 都走线程池包装,不阻塞事件循环;should_stop 穿透到
        #     run_process_sync/模板循环,取消即杀子进程/停发请求)
        binary = bool(shutil.which("nuclei"))
        outcome = (
            await run_nuclei_async(target, timeout=timeout, severity=severity,
                                   tags=tags, templates=templates,
                                   should_stop=self.should_stop)
            if binary else
            await scan_with_templates_async(target, BUILTIN_TEMPLATES,
                                            should_stop=self.should_stop)
        )
        source = "nuclei" if binary else "nuclei-fallback"
        for r in outcome.data:
            classification = r.get("classification")
            cve = classification.get("cve-id") if isinstance(classification, dict) else None
            if isinstance(cve, list):
                cve = ",".join(str(v) for v in cve)
            # matcher 进 title(v0.7.16 四轮实测 P3):findings 去重键是
            # target|finding_type|title,同模板同目标的多个 matcher 曾共用
            # 标题被合并成 1 条(实测 3 匹配只入库 1)。matcher-name 与
            # 模板名不同时追加,同一 matcher 的重复命中仍照常去重
            display = str(r.get("name", "?"))
            matcher = r.get("matcher-name")
            if matcher and isinstance(matcher, str) and matcher not in display:
                display = f"{display} [{matcher}]"
            # evidence 只留诊断字段:nuclei v3 JSONL 的 template 字段是
            # 整份模板 YAML(含 base64 payload),全量 dump 再截 500 字符
            # 出来全是碎片(实测反馈);模板本体用 template-id 引用即可
            evidence_src = {k: v for k, v in r.items()
                            if k not in ("template", "template-url")}
            self.storage.add_finding(
                task_id=self.task_id,
                target=r.get("matched_at", target),
                finding_type="nuclei_poc" if binary else "builtin_poc",
                title=f"[{r.get('severity', 'info')}] {display}",
                description=r.get("description", ""),
                evidence=json.dumps(evidence_src, ensure_ascii=False, default=str)[:2000],
                severity=(r.get("severity", "info")
                          if isinstance(r.get("severity"), str)
                          and r.get("severity") in ("info", "low", "medium", "high", "critical")
                          else "info"),
                cve=cve,
                source="nuclei" if binary else "builtin",
            )
        sr = self.make_source_result(
            data=outcome.data, source=source, start_time=start,
            error=outcome.error, error_type=outcome.error_type,
        )
        return ModuleResult(
            success=sr.ok, target=target, found=len(outcome.data),
            duration_seconds=time.time() - start,
            sources=[sr], errors=[outcome.error] if outcome.error else [],
            metadata={"engine": "nuclei" if binary else "builtin",
                      "attempted": outcome.attempted, "completed": outcome.completed},
        )
