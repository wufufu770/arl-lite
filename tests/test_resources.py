"""arl-lite 资源档位/品牌/交互 测试(Phase 8:Litehouse 化)

覆盖:
- 资源档位:三档参数规格 + get_profile 边界
- storage tuning:PRAGMA cache_size/mmap_size 按档真实生效(经 _conn 读回)
- 资源看门狗:rss_mb 对 /proc 如实;check 硬顶拦截;maybe_trim 软水位收缩
- TaskRunner:超硬顶拒启模块(resource_blocked 元数据);profile 注入模块
- 爬虫 robots.txt:Disallow 生效、入口豁免、注释/UA 组解析
- 品牌:Litehouse 常量 + BANNER + CLI --profile 档位
全部本地、零外网。
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import threading
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from arl_lite.brand import BANNER, NAME, NAME_ZH, TAGLINE
from arl_lite.cli import build_parser
from arl_lite.core import task_runner as tr
from arl_lite.core.base_module import ModuleResult, SourceResult
from arl_lite.core.profiles import PROFILES, ResourceProfile, get_profile
from arl_lite.core.resource_guard import ResourceGuard, rss_mb
from arl_lite.core.task_runner import TaskRunner
from arl_lite.db.storage import Storage
from arl_lite.integrations.crawler import _parse_robots, crawl


GREEN = "\033[92m"
RED = "\033[91m"
RESET = "\033[0m"


def ok(msg: str):
    print(f"  {GREEN}✓{RESET} {msg}")


def fail(msg: str):
    print(f"  {RED}✗{RESET} {msg}")
    raise AssertionError(msg)


# =============================================================
# Test 1: 资源档位规格
# =============================================================

def test_profiles_spec():
    print("\n[Test 1] 资源档位规格(三档)")
    assert set(PROFILES) == {"default", "vps", "edge"}, set(PROFILES)

    spec = {
        #         cache  mmap port httpx expo crawl crawC nuclei fp_cap
        "default": (2000,   64,  500,  32,   6,  30,   4,  True,  100 * 1024),
        "vps":     (2000,   16,  200,  16,   4,  20,   3,  True,   80 * 1024),
        "edge":    (500,     0,  100,   8,   3,  10,   2,  False,  48 * 1024),
    }
    for name, exp in spec.items():
        p = PROFILES[name]
        got = (p.sqlite_cache_kb, p.sqlite_mmap_mb, p.port_concurrency,
               p.httpx_workers, p.exposure_workers, p.crawler_max_pages,
               p.crawler_concurrency, p.nuclei_default, p.fp_body_cap)
        assert got == exp, f"{name}: {got} != {exp}"
        assert p.memory_floor, f"{name} 缺 memory_floor 提示"
    ok("三档并发/缓存/预算规格全对(default/vps/edge)")

    # edge 的 mmap=0 是防 RSS 双计的关键,必须显式为 0 而不是漏配
    assert PROFILES["edge"].sqlite_mmap_mb == 0
    assert PROFILES["edge"].nuclei_default is False
    ok("edge: mmap 关 + nuclei 子进程默认关")

    # get_profile 边界。None/'' 自 v0.7.13 起按内存自动选档(v0.7.16 起
    # 预算 = min(MemTotal, cgroup, MemAvailable)),断言打预算桩确定化,
    # 不依赖宿主机真实内存(实测:8GB 开发机全绿、1.6GiB 测试机落 vps 红灯)
    from arl_lite.core import profiles as _pm
    _orig_detect = _pm.detect_memory_budget_mb
    try:
        for _mb, _want in ((8192, "default"), (1536, "vps"), (512, "edge")):
            _pm.detect_memory_budget_mb = lambda mb=_mb: mb
            got = get_profile(None)
            assert got.name == _want, f"budget={_mb}MB: {got.name} != {_want}"
            got2 = get_profile("")
            assert got2 is got, f"'' 与 None 应同走自动档: {got2.name} != {got.name}"
        # 读不到内存(非 Linux/容器)→ default 兜底
        _pm.detect_memory_budget_mb = lambda: None
        assert get_profile(None) is PROFILES["default"], "detect=None 应兜底 default"
    finally:
        _pm.detect_memory_budget_mb = _orig_detect
    try:
        get_profile("nope")
        fail("未知名应 ValueError")
    except ValueError as e:
        assert "available" in str(e) and "edge" in str(e), str(e)
    ok("get_profile: 自动档三档边界(桩)+ 无内存信息兜底;未知名 ValueError")

    # storage_tuning 形状
    t = get_profile("edge").storage_tuning()
    assert t == {"cache_kb": 500, "mmap_mb": 0}, t
    ok(f"storage_tuning() → {t}")


# =============================================================
# Test 2: PRAGMA 按档真实生效(经 _conn 读回,不是新连接)
# =============================================================

def test_storage_tuning_pragmas():
    print("\n[Test 2] storage PRAGMA 按档生效")
    with tempfile.TemporaryDirectory() as td:
        for name, (exp_cache, exp_mmap) in {
            "default": (-2000, 64 * 1024 * 1024),
            "vps": (-2000, 16 * 1024 * 1024),
            "edge": (-500, 0),
        }.items():
            s = Storage(f"tune_{name}", td,
                        tuning=PROFILES[name].storage_tuning())
            with s._conn() as conn:
                got_cache = conn.execute("PRAGMA cache_size").fetchone()[0]
                got_mmap = conn.execute("PRAGMA mmap_size").fetchone()[0]
            assert got_cache == exp_cache, f"{name} cache {got_cache} != {exp_cache}"
            assert got_mmap == exp_mmap, f"{name} mmap {got_mmap} != {exp_mmap}"
            ok(f"{name}: cache_size={got_cache}KB mmap_size={got_mmap / 1048576:.0f}MB")

        # 不传 tuning = 现行默认(default 档数值)
        s0 = Storage("tune_none", td)
        with s0._conn() as conn:
            assert conn.execute("PRAGMA cache_size").fetchone()[0] == -2000
            assert conn.execute("PRAGMA mmap_size").fetchone()[0] == 64 * 1024 * 1024
        ok("不传 tuning → default 档数值(行为不变)")


# =============================================================
# Test 3: 资源看门狗(rss 如实 / check 拦 / trim 收缩)
# =============================================================

def test_resource_guard():
    print("\n[Test 3] 资源看门狗")
    # rss_mb 与 /proc 直接读一致(诚实性)
    proc_rss = None
    with open("/proc/self/status", "rb") as f:
        for line in f:
            if line.startswith(b"VmRSS:"):
                proc_rss = int(line.split()[1]) / 1024.0
    assert proc_rss is not None
    got = rss_mb()
    assert got > 0
    assert abs(got - proc_rss) < 5.0, f"rss_mb={got} vs /proc={proc_rss}"
    ok(f"rss_mb()={got:.1f}MB 与 /proc VmRSS={proc_rss:.1f}MB 一致")

    # check:硬顶拦截
    g = ResourceGuard(soft_mb=None, hard_mb=rss_mb() - 1)
    allowed, rss, reason = g.check()
    assert allowed is False and rss >= rss_mb() - 1
    assert "hard cap" in reason
    assert g.block_count == 1
    ok(f"超硬顶 → 拦截(reason={reason!r})")

    # check:宽裕 → 放行
    g2 = ResourceGuard(hard_mb=rss_mb() + 500)
    allowed2, _, _ = g2.check()
    assert allowed2 is True and g2.block_count == 0
    ok("低于硬顶 → 放行")

    # maybe_trim:低于软水位不动
    calls = []
    @lru_cache(maxsize=128)
    def _cached(x):
        return x
    _cached(1)
    dict_cache = {"rule": "code"}  # 模拟 _RULE_CODE dict 型缓存
    g3 = ResourceGuard(soft_mb=rss_mb() + 1000, caches=[_cached, dict_cache])
    trimmed, _ = g3.maybe_trim()
    assert trimmed is False and len(_cached.cache_info()) > 0
    assert dict_cache == {"rule": "code"}
    ok("低于软水位 → 不收缩")

    # maybe_trim:超软水位 → gc + lru_cache 清空 + dict 清空
    g4 = ResourceGuard(soft_mb=rss_mb() - 0.5, caches=[_cached, dict_cache])
    trimmed, rss_after = g4.maybe_trim()
    assert trimmed is True and g4.trim_count == 1
    assert _cached.cache_info().currsize == 0
    assert dict_cache == {}
    ok(f"超软水位 → 收缩(lru 清空 + dict 清空,trim_count={g4.trim_count})")

    # trim 对坏 cache 对象不致命
    class _Bad:
        def cache_clear(self):
            raise RuntimeError("boom")
    g5 = ResourceGuard(caches=[_Bad()])
    g5.trim()  # 不应抛
    ok("收缩失败不致命(留痕继续)")


# =============================================================
# Test 4: TaskRunner — 看门狗拦截 + profile 注入
# =============================================================

class _FakeModule:
    """离线假模块:验证 guard 拦截与 profile 注入契约,不碰网络"""
    name = "dummy"
    category = "recon"
    input_type = "domain"  # v0.7.14 起 TaskRunner 按此分流 www 回退目标
    ran = False
    got_profile = None

    def __init__(self, task_id=None, workspace_id=None, config=None, storage=None):
        pass

    def should_stop(self):
        return False

    async def setup(self):
        pass

    async def teardown(self):
        pass

    async def run(self, target, **kwargs):
        _FakeModule.ran = True
        _FakeModule.got_profile = kwargs.get("profile")
        src = SourceResult(ok=True, data=["a"], source="dummy", duration=0.01)
        return ModuleResult(success=True, target=target, found=1,
                            duration_seconds=0.01, sources=[src])


def test_task_runner_guard_and_profile():
    print("\n[Test 4] TaskRunner 看门狗拦截 + profile 注入")
    orig = tr.discover_modules
    tr.discover_modules = lambda: {"dummy": _FakeModule}
    try:
        with tempfile.TemporaryDirectory() as td:
            s = Storage("guard-run", td)

            # 4a: 超硬顶 → 拒启模块,mod.run 不被调
            runner = TaskRunner(storage=s, workspace_id=s.workspace_id,
                                guard=ResourceGuard(hard_mb=0.001))
            _FakeModule.ran = False
            result = asyncio.run(runner.run(target="x.com", modules=["dummy"]))
            assert _FakeModule.ran is False, "硬顶下不应执行模块"
            assert any("[resource-guard]" in e for e in result.errors), result.errors
            assert result.success is False
            ok(f"硬顶拦截: errors={result.errors[:1]}, mod.run 未调, "
               f"success={result.success}")

            # 4b: 宽裕 → 模块执行,profile 注入到位
            runner2 = TaskRunner(storage=s, workspace_id=s.workspace_id,
                                 profile=get_profile("edge"))
            _FakeModule.ran = False
            _FakeModule.got_profile = None
            result2 = asyncio.run(runner2.run(target="x.com", modules=["dummy"]))
            assert _FakeModule.ran is True
            assert isinstance(_FakeModule.got_profile, ResourceProfile)
            assert _FakeModule.got_profile.name == "edge"
            assert result2.success is True and result2.found == 1
            ok(f"profile 注入: mod 收到 edge 档, found={result2.found}")

            # 4c: 软水位触发的 trim 在模块后发生(不炸流程)
            runner3 = TaskRunner(storage=s, workspace_id=s.workspace_id,
                                 profile=get_profile("edge"),
                                 guard=ResourceGuard(soft_mb=0.001))
            result3 = asyncio.run(runner3.run(target="x.com", modules=["dummy"]))
            assert result3.success is True
            assert runner3.guard.trim_count >= 1
            ok(f"软水位 trim 收尾: trim_count={runner3.guard.trim_count}")
    finally:
        tr.discover_modules = orig


# =============================================================
# Test 5: 爬虫 robots.txt 合规
# =============================================================

class _RobotsSite(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: set[str] = set()

    def do_GET(self):
        _RobotsSite.seen.add(self.path)
        if self.path == "/robots.txt":
            body = (b"# comment\nUser-Agent: *\nDisallow: /private\n"
                    b"User-Agent: otherbot\nDisallow: /\n")
            ctype = "text/plain"
        else:
            body = (b"<html><body><a href='/public/a'>a</a>"
                    b"<a href='/private/x'>x</a></body></html>")
            ctype = "text/html"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def test_crawler_robots():
    print("\n[Test 5] 爬虫 robots.txt 合规")
    # 5a: 解析器单测 — 组选择/注释/空 Disallow
    rules = _parse_robots(
        "# hi\nUser-agent: *\nDisallow: /a\nDisallow:\n"
        "User-agent: arl-lite\nDisallow: /b\n"
        "User-agent: other\nDisallow: /c\n")
    assert sorted(rules) == ["/a", "/b"], rules  # * 与精确 UA 组合并;other 组不收
    assert _parse_robots("User-agent: *\nAllow: /") == []
    ok(f"_parse_robots 组合并(*/精确 UA),other 组不收 → {rules}")

    # 5b: 真服务器 — Disallow 生效,入口豁免
    _RobotsSite.seen = set()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _RobotsSite)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        r = crawl(base + "/", target_domain="127.0.0.1", max_pages=10, timeout=5)
        assert r.robots_rules == 1, f"robots_rules={r.robots_rules}"
        assert r.pages_fetched >= 2
        fetched = {p.url for p in r.pages}
        assert any("/public/a" in u for u in fetched), fetched
        assert not any("/private/x" in u for u in fetched), fetched
        assert "/private/x" not in _RobotsSite.seen
        ok(f"robots_rules=1;/public 爬到;/private 未爬(seen={sorted(_RobotsSite.seen)})")

        # 入口豁免:用户直接指定 /private/ 入口,尊重用户意愿照爬
        r2 = crawl(base + "/private/entry", target_domain="127.0.0.1",
                   max_pages=5, timeout=5)
        assert r2.pages_fetched >= 1
        ok("入口 URL 豁免 robots(用户指定即用户意愿)")
    finally:
        srv.shutdown()

    # 5c: robots 拉取失败 = 无规则,爬取继续
    class _Dead(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_error(404)

        def log_message(self, *a):
            pass

    srv2 = ThreadingHTTPServer(("127.0.0.1", 0), _Dead)
    threading.Thread(target=srv2.serve_forever, daemon=True).start()
    try:
        r3 = crawl(f"http://127.0.0.1:{srv2.server_port}/", max_pages=2, timeout=5)
        assert r3.robots_rules == 0
        ok("robots 404 → 无规则,爬取不受阻")
    finally:
        srv2.shutdown()


# =============================================================
# Test 6: 品牌 Litehouse + CLI --profile
# =============================================================

def test_brand_and_cli():
    print("\n[Test 6] 品牌 + CLI")
    assert NAME == "Litehouse"
    assert NAME_ZH == "轻灯塔"
    assert "Litehouse" in BANNER and NAME_ZH in BANNER
    assert TAGLINE
    ok(f"品牌常量: {NAME} / {NAME_ZH} / {TAGLINE}")

    p = build_parser()
    # run 子命令有 --profile 且三档可选
    import argparse
    argv = ["run", "-t", "example.com", "--profile", "edge"]
    args = p.parse_args(argv)
    assert getattr(args, "profile") == "edge"
    try:
        p.parse_args(["run", "-t", "example.com", "--profile", "turbo"])
        fail("未知档应被 argparse 拒")
    except SystemExit:
        pass
    ok("CLI --profile {default,vps,edge} 可解析,未知档被拒")


# =============================================================
# Main
# =============================================================

def main():
    print("=" * 60)
    print("arl-lite 0.8.0 资源档位/品牌/交互 测试")
    print("=" * 60)

    test_profiles_spec()
    test_storage_tuning_pragmas()
    test_resource_guard()
    test_task_runner_guard_and_profile()
    test_crawler_robots()
    test_brand_and_cli()

    print("\n" + "=" * 60)
    print(f"{GREEN}ALL RESOURCE-PHASE TESTS PASSED{RESET}")
    print("=" * 60)
    print("\n验收清单:")
    print("  [✓] 三档资源规格 + get_profile 边界")
    print("  [✓] PRAGMA 按档真实生效(default/vps/edge)")
    print("  [✓] 看门狗:rss 如实 / 硬顶拦 / 软水位 trim / 失败不致命")
    print("  [✓] TaskRunner:resource_blocked 拒启 + profile 注入")
    print("  [✓] robots.txt:Disallow 生效 + 入口豁免 + 404 无规则")
    print("  [✓] 品牌 Litehouse + CLI --profile")


if __name__ == "__main__":
    main()
