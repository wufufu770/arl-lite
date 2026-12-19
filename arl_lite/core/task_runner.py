"""arl_lite.core.task_runner

任务运行器:接收一个 target + 一组 modules,串行执行,记录状态。

Phase 1 实现,够用就好,不引入 Celery/Redis。
"""
from __future__ import annotations

import os
import time
import json
import socket
import logging
import asyncio
import ipaddress
import threading
from datetime import datetime

from .base_module import BaseModule, ModuleResult, SourceResult
from .profiles import ResourceProfile, get_profile
from .resource_guard import ResourceGuard
from .scope import check_scope
from ..db.storage import Storage
from ..modules.registry import discover_modules

log = logging.getLogger("arl_lite.task_runner")


def _resolves(host: str) -> bool:
    """host 是否有 A/AAAA 记录(getaddrinfo);调用方负责入线程"""
    try:
        socket.getaddrinfo(host, None)
        return True
    except socket.gaierror:
        return False


def resolve_host_ips(host: str) -> list[str]:
    """host 的去重 A/AAAA 地址列表;解析失败返回 [](调用方负责入线程)"""
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return []
    ips: list[str] = []
    for info in infos:
        ip = str(info[4][0])
        if ip not in ips:
            ips.append(ip)
    return ips


def resolve_active_target(target: str) -> tuple[str, str | None]:
    """主动模块的目标解析兜底:裸根域无 A/AAAA 时尝试 www.<domain>。

    背景(v0.7.14 三轮实测第 2 条):iflydigital.com 根域无解析记录,
    主动模块(portscan/httpx_probe/dirscan/exposure/crawler/fingerprint/
    tls_cert)全部 "No address associated with hostname";真实可访问的是
    www.iflydigital.com。只处理裸域名(IP/URL/CIDR/已带 www 前缀原样返回);
    返回 (生效目标, 回退说明);没回退时说明为 None。解析失败时返回原目标,
    由各模块如实报 resolve 错误——不造假数据。
    """
    t = (target or "").strip()
    if not t or "://" in t or "/" in t or "@" in t:
        return t, None
    try:
        ipaddress.ip_address(t)
        return t, None  # 纯 IP(v4/v6)无解析问题
    except ValueError:
        pass
    if t.count(".") < 1 or t.lower().startswith("www."):
        return t, None
    if _resolves(t):
        return t, None
    www = f"www.{t}"
    if _resolves(www):
        log.warning(
            f"target {t} has no A/AAAA record; active modules -> {www}")
        return www, f"根域 {t} 无 A/AAAA 记录,主动模块已改用 {www}(被动情报模块保持原目标)"
    return t, None


class TaskRunner:
    """任务运行器(单进程版)

    用法:
        storage = Storage(workspace="default")
        runner = TaskRunner(storage=storage, workspace_id=1)
        result = await runner.run(target="example.com", modules=["subfinder", "crtsh"])
    """

    def __init__(self, storage: Storage, workspace_id: int,
                 profile: ResourceProfile | None = None,
                 guard: ResourceGuard | None = None):
        self.storage = storage
        self.workspace_id = workspace_id
        # 资源档位 + 内存看门狗(小内存机器先于系统 OOM 主动降速)
        self.profile = profile or get_profile(None)
        self.guard = guard
        self.current_task_id: int = 0
        self._modules: list[BaseModule] = []
        self._stop_requested = threading.Event()
        self._module_tasks: list[asyncio.Task] = []
        self._event_loop = None

    def mark_stopped(self) -> None:
        """SIGTERM 触发:只置事件,不做 DB 写

        信号处理器里做 SQLite 写会被别的连接的写锁阻塞(Ctrl+C"按了没反应"),
        状态回写挪到 run() 收尾统一处理。
        """
        self._stop_requested.set()
        if self.current_task_id > 0:
            log.info(f"task {self.current_task_id} stop requested (will be marked STOPPED on finalize)")

    def request_stop_all(self) -> None:
        """SIGTERM 触发:通知所有 module 停止"""
        self._stop_requested.set()
        for m in self._modules:
            m.request_stop()
        loop = self._event_loop
        if loop and loop.is_running():
            for task in self._module_tasks:
                loop.call_soon_threadsafe(task.cancel)
        log.debug(f"stop requested for {len(self._modules)} modules")

    def cleanup(self) -> None:
        """atexit 钩子:释放资源"""
        # 当前无资源需要释放,留接口
        log.debug("cleanup done")

    async def run(
        self, target: str, modules: list[str] | None = None,
        preset: str | None = None, config: dict | None = None,
        scope: str | None = None,
    ) -> ModuleResult:
        """Finalize tasks even when setup, persistence or cancellation aborts."""
        try:
            return await self._run(target, modules, preset, config, scope)
        except BaseException as exc:
            if self.current_task_id:
                status = "STOPPED" if self._stop_requested.is_set() or isinstance(exc, asyncio.CancelledError) else "FAILED"
                self.storage.update_task_status(self.current_task_id, status,
                    finished_at=datetime.utcnow().isoformat(), error_message=type(exc).__name__)
            raise
        finally:
            self.current_task_id = 0
            self._modules = []
            self._module_tasks = []
            self._event_loop = None
            self._stop_requested.clear()

    async def _run(
        self,
        target: str,
        modules: list[str] | None = None,
        preset: str | None = None,
        config: dict | None = None,
        scope: str | None = None,
    ) -> ModuleResult:
        """跑一个任务(Phase 1:串行)

        Args:
            target: 目标(域名/IP/URL)
            modules: 模块名列表(如 ["subfinder", "crtsh"])
            preset: preset 名(暂未实现,Phase 2)
            config: 模块配置覆盖
            scope: 范围白名单(逗号分隔域名/IP/CIDR);None 时回落
                ARL_SCOPE 环境变量,两者都空则不校验(如实提示)

        Returns:
            聚合的 ModuleResult
        """
        started = time.time()
        sources_total = len(modules or [])
        sources_ok = 0
        sources_failed = 0
        all_errors: list[str] = []

        # 0. scope 白名单(v0.7.16 四轮实测 P2):此前传什么扫什么,授权
        # 只靠 workspace 命名与日志;设了 scope(--scope / ARL_SCOPE)后
        # 出界目标在派发前被拒,任务记 FAILED 留审计。未配置时如实提示
        # (不改变行为——工具不假设用户有授权清单)
        scope_spec = (str(scope) if scope is not None
                      else os.environ.get("ARL_SCOPE", "")).strip()
        if scope_spec:
            allowed, why = check_scope(target, scope_spec)
            if not allowed:
                log.warning(f"scope 拒绝目标 {target}: {why}")
                task_id = self.storage.create_task(
                    workspace_id=self.workspace_id,
                    name=f"scan {target}",
                    target=target,
                    modules=json.dumps(modules or []),
                    config=json.dumps(config or {}),
                    sources_total=sources_total or 1,
                )
                self.storage.update_task_status(
                    task_id, "FAILED", finished_at=datetime.utcnow().isoformat(),
                    sources_ok=0, sources_failed=sources_total or 1,
                    error_message=f"scope 拒绝: {why}",
                )
                return ModuleResult(
                    success=False, target=target, found=0,
                    duration_seconds=time.time() - started,
                    sources=[SourceResult(ok=False, source="scope",
                                          error=f"scope 拒绝: {why}",
                                          error_type="scope")],
                    errors=[f"scope 拒绝: {why}"],
                    metadata={"scope_rejected": True, "task_id": task_id},
                )
            log.info(f"scope 校验通过: {why}")

        # 1. 创建任务记录
        task_id = self.storage.create_task(
            workspace_id=self.workspace_id,
            name=f"scan {target}",
            target=target,
            modules=json.dumps(modules or []),
            config=json.dumps(config or {}),
            sources_total=sources_total,
        )
        self.current_task_id = task_id
        log.info(f"task {task_id} started: target={target} modules={modules}")

        # 2. 标记 RUNNING
        self.storage.update_task_status(
            task_id, "RUNNING", started_at=datetime.utcnow().isoformat()
        )

        # 3. 发现并实例化模块
        available = discover_modules()
        selected = []
        for mod_name in modules or []:
            if mod_name not in available:
                err = f"module '{mod_name}' not found (available: {sorted(available.keys())})"
                log.error(err)
                all_errors.append(err)
                sources_failed += 1
                self.storage.record_source_status(task_id, mod_name, False, error_type="module_missing", error_message=err)
                continue
            mod_cls = available[mod_name]
            # 关键:注入 storage 实例,避免 Module 内部 new
            mod_instance = mod_cls(
                task_id=task_id,
                workspace_id=self.workspace_id,
                config=config,
                storage=self.storage,
            )
            selected.append(mod_instance)

        self._modules = selected

        # v0.7.14:根域无 A/AAAA → 主动模块回退 www.<domain>(解析一次缓存,
        # 全 task 共用;被动情报模块 input_type="domain" 保持原目标,查询参数
        # 语义不受解析影响)
        active_target, fallback_note = target, None
        if any(m.input_type != "domain" for m in selected):
            active_target, fallback_note = await asyncio.to_thread(
                resolve_active_target, target)
            # hosts 表激活(v0.7.16 四轮实测 P2:add_host 有定义零调用者,
            # stats hosts 恒 0):这里是最统一的解析点,域名↔IP 关系落库;
            # 多 IP 记首个(ports/sites 各有逐 IP 行,host 行取主解析)
            try:
                bare = active_target.split("/", 1)[0]
                if bare and "/" not in target:
                    ips = await asyncio.to_thread(resolve_host_ips, bare)
                    if ips:
                        try:
                            ipaddress.ip_address(bare)
                            host_name, host_ip = bare, bare
                        except ValueError:
                            host_name, host_ip = bare, ips[0]
                        self.storage.add_host(
                            task_id=self.current_task_id, host=host_name,
                            ip=host_ip, source="dns", confidence=70)
            except ValueError:
                pass  # 超长/非法输入不挡扫描主流程(解析错误由模块如实报)

        # 记录每个源的状态(并发前后都会写)
        # 这里预占位,结果在并发后写

        # 4. 并发执行(Phase 2:9 源并行,总时间 = max 而非 sum)
        results: list[ModuleResult] = []
        if not selected:
            log.warning(f"task {task_id} no modules selected")
        else:
            async def _run_one(mod):
                # 主动模块吃回退后的目标(有回退时);被动模块原样
                run_target = (active_target
                              if fallback_note and mod.input_type != "domain"
                              else target)
                if mod.should_stop():
                    log.warning(f"task {task_id} stopped before {mod.name}")
                    return None
                # 看门狗:超硬顶拒绝启动新模块(诚实报错,不硬闯 OOM)
                if self.guard is not None:
                    allowed, rss, reason = self.guard.check()
                    if not allowed:
                        err = (f"[resource-guard] skip {mod.name}: {reason}"
                               f" (profile={self.profile.name})")
                        log.warning(err)
                        return ModuleResult(
                            success=False, target=target, found=0,
                            duration_seconds=0, errors=[err],
                            sources=[], metadata={"resource_blocked": True},
                        )
                try:
                    log.info(f"[{mod.name}] running on {run_target}...")
                    await mod.setup()
                    # profile 注入:各模块按需取(并发/预算/子进程开关)
                    result = await mod.run(run_target, profile=self.profile)
                    if self.guard is not None:
                        trimmed, rss = self.guard.maybe_trim()
                        if trimmed:
                            log.info(f"[resource-guard] soft watermark crossed "
                                     f"({rss:.1f}MB), trimmed caches")
                    # ARL-01:模块成功/失败都必须有可归因的 SourceResult,
                    # 否则"按 sources 统计"会漏掉整个失败源
                    if not result.sources:
                        result.sources = [SourceResult(
                            ok=result.success, source=mod.name,
                            error=None if result.success else "; ".join(result.errors) or "module failed without source details",
                            error_type=None if result.success else "module_failure")]
                    log.info(
                        f"[{mod.name}] done: found={result.found} "
                        f"duration={result.duration_seconds:.1f}s errors={len(result.errors)}"
                    )
                    return result
                except asyncio.CancelledError:
                    self.storage.record_source_status(task_id, mod.name, False,
                        error_type="cancelled", error_message="execution stopped")
                    raise
                except Exception as e:
                    log.exception(f"[{mod.name}] crashed: {e}")
                    return ModuleResult(
                        success=False, target=target, found=0,
                        duration_seconds=0, errors=[f"{mod.name} crashed: {e}"],
                        sources=[SourceResult(ok=False, source=mod.name,
                                              error=f"{type(e).__name__}: {e}", error_type="module_crash")],
                    )
                finally:
                    await mod.teardown()

            # asyncio.gather 让所有 module 并发跑
            # return_exceptions=True 防止一个 module 异常杀掉其他
            self._event_loop = asyncio.get_running_loop()
            self._module_tasks = [asyncio.create_task(_run_one(mod)) for mod in selected]
            if self._stop_requested.is_set():
                self.request_stop_all()
            gathered = await asyncio.gather(*self._module_tasks, return_exceptions=True)
            for r in gathered:
                if isinstance(r, BaseException):
                    all_errors.append(f"gather: {type(r).__name__}: {r}")
                    sources_failed += 1
                    continue
                if r is None:
                    continue
                results.append(r)
                for src in r.sources:
                    if src.ok:
                        sources_ok += 1
                    else:
                        sources_failed += 1
                    # 入库 source_status(零假数据纪律)
                    self.storage.record_source_status(
                        task_id=task_id,
                        source_name=src.source,
                        ok=src.ok,
                        found_count=len(src.data),
                        duration_seconds=src.duration,
                        error_type=src.error_type,
                        error_message=src.error,
                    )
                all_errors.extend(r.errors)

        # 5. 收尾
        finished_at = datetime.utcnow().isoformat()
        # SIGTERM:mark_stopped 只置了事件,这里统一回写 STOPPED
        cur_status = self.storage.get_task_status(task_id)
        if cur_status == "RUNNING":
            if self._stop_requested.is_set():
                final_status = "STOPPED"
            elif sources_ok > 0 and sources_failed > 0:
                # 部分成功:与 CLI 的"任一源成功即 exit 0"口径一致,
                # 而 FAILED 专指 0 源成功(cron 看 exit code,人看 task 状态)
                final_status = "DONE_PARTIAL"
            elif sources_ok > 0:
                final_status = "DONE"
            else:
                final_status = "FAILED"
            self.storage.update_task_status(
                task_id, final_status, finished_at=finished_at,
                sources_ok=sources_ok, sources_failed=sources_failed
            )
        else:
            # 已被改过状态(异常路径),补完 sources 统计
            self.storage.update_task_status(
                task_id, cur_status,
                sources_ok=sources_ok, sources_failed=sources_failed
            )

        self.current_task_id = 0
        self._modules = []
        self._stop_requested.clear()

        # 6. 聚合结果
        total_found = sum(r.found for r in results)
        meta = {"task_id": task_id, "modules_run": len(results)}
        if fallback_note:
            # 回退如实留痕:聚合 metadata + 各主动模块结果的 target 即回退值;
            # 不进 errors(替换不是失败,不该把 success 翻成 False)
            meta["active_target_fallback"] = {
                "from": target, "to": active_target, "note": fallback_note}
        return ModuleResult(
            success=not all_errors,
            target=target,
            found=total_found,
            duration_seconds=time.time() - started,
            sources=[s for r in results for s in r.sources],
            errors=all_errors,
            metadata=meta,
        )
