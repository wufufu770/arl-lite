"""arl_lite.core.profiles

资源档位 — 同一套代码,按机器内存档给出并发/缓存/预算组合。

档位(全部是"安全上线",不是性能魔法):
  default  ≥1.5GB VPS/工作站:现行默认值,2GB 设计基线
  vps      512MB~1.5GB 小机器:砍 mmap/并发/爬虫预算
  edge     128MB 边缘小机(树莓派 Zero/OpenWrt/旧手机 Termux):
           SQLite 页缓存 512KB、mmap 关(避免页缓存双计 RSS)、
           端口并发 100、爬虫 10 页、默认不跑 nuclei 子进程

用法:
    from .profiles import get_profile
    p = get_profile("edge")          # KeyError → ValueError(带可选档列表)
    storage = Storage("ws", tuning=p.storage_tuning())
    runner.run(target, modules, profile=p)   # TaskRunner 注入各模块

诚实声明:ESP32 这类 MicroPython 设备跑不了 CPython 全家桶
(sqlite3/ssl/asyncio/html.parser 都不在 MicroPython 里),edge 档的
适配对象是"能跑 CPython 的最小 Linux 设备"。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ResourceProfile:
    name: str
    desc: str
    memory_floor: str            # 面向的内存档(提示,不是硬限)
    sqlite_cache_kb: int         # PRAGMA cache_size(负值=KB)
    sqlite_mmap_mb: int          # PRAGMA mmap_size;0=关(edge 防 RSS 双计)
    port_concurrency: int        # 端口扫描并发
    httpx_workers: int           # HTTP 探测线程池
    exposure_workers: int        # 敏感路径并发
    crawler_max_pages: int       # 爬虫页预算
    crawler_concurrency: int     # 爬虫同批并行抓取(单目标站,礼貌优先取小)
    nuclei_default: bool         # edge 默认不拉 nuclei 子进程
    fp_body_cap: int             # 指纹 body 截断字节

    def storage_tuning(self) -> dict:
        return {"cache_kb": self.sqlite_cache_kb, "mmap_mb": self.sqlite_mmap_mb}


PROFILES: dict[str, ResourceProfile] = {
    "default": ResourceProfile(
        "default", "标准(2GB 设计基线)", "≥1.5GB",
        sqlite_cache_kb=2000, sqlite_mmap_mb=64,
        port_concurrency=500, httpx_workers=32, exposure_workers=6,
        crawler_max_pages=30, crawler_concurrency=4,
        nuclei_default=True, fp_body_cap=100 * 1024,
    ),
    "vps": ResourceProfile(
        "vps", "小型 VPS(512MB~1.5GB / 1 核)", "≥512MB",
        sqlite_cache_kb=2000, sqlite_mmap_mb=16,
        port_concurrency=200, httpx_workers=16, exposure_workers=4,
        crawler_max_pages=20, crawler_concurrency=3,
        nuclei_default=True, fp_body_cap=80 * 1024,
    ),
    "edge": ResourceProfile(
        "edge", "边缘小机(128MB 树莓派 Zero/OpenWrt/Termux)", "≥128MB",
        sqlite_cache_kb=500, sqlite_mmap_mb=0,
        port_concurrency=100, httpx_workers=8, exposure_workers=3,
        crawler_max_pages=10, crawler_concurrency=2,
        nuclei_default=False, fp_body_cap=48 * 1024,
    ),
}


def detect_mem_total_mb() -> int | None:
    """读 /proc/meminfo 的 MemTotal(Linux);读不到返回 None(非 Linux/容器特殊)"""
    try:
        with open("/proc/meminfo", encoding="ascii") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def detect_mem_available_mb() -> int | None:
    """读 /proc/meminfo 的 MemAvailable;读不到返回 None"""
    try:
        with open("/proc/meminfo", encoding="ascii") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def parse_cgroup_limit_mb(text: str) -> int | None:
    """解析 cgroup memory.max(v2)/memory.limit_in_bytes(v1)文本。

    "max" 或 v1 的无限大值(≥2^60 字节)→ None;0/负数/非数字 → None。
    """
    text = (text or "").strip()
    if not text or text == "max":
        return None
    try:
        raw = int(text)
    except ValueError:
        return None
    if raw <= 0 or raw >= (1 << 60):
        return None
    return raw // (1024 * 1024)  # bytes → MB


def detect_cgroup_limit_mb() -> int | None:
    """读 cgroup 内存限额(cgroup v2 memory.max → v1 limit_in_bytes)"""
    for path in ("/sys/fs/cgroup/memory.max",
                 "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            with open(path, encoding="ascii") as f:
                limit = parse_cgroup_limit_mb(f.read(64))
        except OSError:
            continue
        if limit is not None:
            return limit
    return None


def detect_memory_budget_mb() -> int | None:
    """自动档依据的内存预算 = min(总内存, cgroup 限额, 可用内存)。

    v0.7.16(四轮实测 P2):只看 MemTotal 会漏两件事——容器 cgroup 限额
    (宿主 8GB、容器限 512MB 时按 8GB 选 default 必 OOM)和当前可用量
    (1.6GiB 总内存/400MB 可用的机器选 vps 仍偏激进)。三者取最小,
    读不到的探针跳过;全读不到 → None(非 Linux 兜底 default)。
    """
    probes = (detect_mem_total_mb(), detect_cgroup_limit_mb(),
              detect_mem_available_mb())
    vals = [v for v in probes if v is not None]
    return min(vals) if vals else None


def get_profile(name: str | None) -> ResourceProfile:
    """按名取档;None → 按内存预算自动选档;未知名 ValueError(带可选列表)。

    自动档(v0.7.13 起按内存自动,v0.7.16 起预算 = min(MemTotal,
    cgroup 限额, MemAvailable),容器/低可用量机器不再误判):
      预算 ≥ 2048MB → default;≥ 1024MB → vps;< 1024MB → edge
    读不到内存信息(非 Linux)→ default(2GB 设计基线)。
    显式传入 --profile 时以用户为准,不做自动降档。
    """
    if name is None or name == "":
        mb = detect_memory_budget_mb()
        if mb is None:
            return PROFILES["default"]
        if mb < 1024:
            return PROFILES["edge"]
        if mb < 2048:
            return PROFILES["vps"]
        return PROFILES["default"]
    p = PROFILES.get(name)
    if p is None:
        raise ValueError(f"unknown profile {name!r} (available: {sorted(PROFILES)})")
    return p
