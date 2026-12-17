"""arl_lite.core.resource_guard

内存看门狗 — 纯 stdlib,零假数据(RSS 读 /proc/self/status 的真实值)。

三个动作:
  rss_mb()        当前进程真实 RSS(无 /proc 的平台退回 ru_maxrss 峰值)
  check()         超硬顶? → TaskRunner 跳过下一个模块(带诚实的错误原因)
  trim()          超软水位? → gc + 清各模块的 lru_cache(统计清楚再清)

定位:不是 OOM killer 替代品,是"在还来得及的时候主动降速"——
2G/1.5G/128MB 机器上,让工具自己先于系统 OOM 收敛。
"""
from __future__ import annotations

import gc
import logging
import resource

log = logging.getLogger("arl_lite.resource_guard")


def rss_mb() -> float:
    """当前进程 RSS(MB)。/proc 可读 → VmRSS(实时);否则 ru_maxrss(峰值)"""
    try:
        with open("/proc/self/status", "rb") as f:
            for line in f:
                if line.startswith(b"VmRSS:"):
                    kb = int(line.split()[1])
                    return kb / 1024.0
    except (OSError, ValueError, IndexError):
        pass
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


class ResourceGuard:
    """RSS 看门狗

    Args:
        soft_mb: 软水位(MB)。超过 → trim() 收缩缓存
        hard_mb: 硬顶(MB)。超过 → check() 返回 False,调用方拒绝启动新模块
        caches: 需要收缩的 lru_cache 可调用对象列表(可选)
    """

    def __init__(self, soft_mb: float | None = None, hard_mb: float | None = None,
                 caches: list | None = None):
        self.soft_mb = soft_mb
        self.hard_mb = hard_mb
        self.caches = caches or []
        self.trim_count = 0
        self.block_count = 0

    def check(self) -> tuple[bool, float, str]:
        """(是否允许继续, 当前 RSS, 原因)"""
        rss = rss_mb()
        if self.hard_mb is not None and rss >= self.hard_mb:
            self.block_count += 1
            return False, rss, f"RSS {rss:.1f}MB ≥ hard cap {self.hard_mb}MB"
        return True, rss, ""

    def maybe_trim(self) -> tuple[bool, float]:
        """超软水位则 gc + 清缓存。返回 (是否触发了收缩, 当前 RSS)"""
        rss = rss_mb()
        if self.soft_mb is None or rss < self.soft_mb:
            return False, rss
        self.trim()
        return True, rss_mb()

    def trim(self) -> None:
        for c in self.caches:
            clear = getattr(c, "cache_clear", None)
            if callable(clear):
                try:
                    clear()
                except Exception as e:  # 收缩失败不致命,但要留痕
                    log.debug(f"cache clear failed: {e}")
            elif isinstance(c, dict):
                # dict 型缓存(如指纹编译产物 _RULE_CODE):清掉换内存,
                # 重建只花一次冷编译(~0.7s),软水位场景划算
                c.clear()
        gc.collect()
        self.trim_count += 1
