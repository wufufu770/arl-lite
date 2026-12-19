"""tests/test_v07_16.py — v0.7.16 第五轮实测修复回归测试

对齐第五轮状态清单(代码可修的 5 项):
  1. hosts 死表激活:add_host 有定义零调用者,stats hosts 恒 0 →
     runner 解析点 + portscan 解析点 + dns A/AAAA 记录三处落库
  2. profile 预算检测:只看 MemTotal 漏 cgroup 限额与可用内存 →
     预算 = min(MemTotal, cgroup memory.max, MemAvailable)
  3. scope 白名单:传什么扫什么 → --scope / ARL_SCOPE,出界拒扫记 FAILED
  4. subfinder 限速 opt-in:ARL_SUBFINDER_RATE_LIMIT 透传 -rl
  5. nuclei matcher 级去重:同模板同目标多 matcher 曾合并 1 条 finding

全部离线:monkeypatch + 本地 socket,零真实外网。
"""
import asyncio
import os
import pathlib
import sys
import tempfile
import uuid
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_HOME = tempfile.mkdtemp(prefix="arl_v0716_")
os.environ["HOME"] = _HOME

from arl_lite.db.storage import Storage

_passed = 0


def ok(msg: str) -> None:
    global _passed
    _passed += 1
    print(f"  [✓] {msg}")


def fresh_storage(name: str) -> Storage:
    unique = f"{name}_{uuid.uuid4().hex[:8]}"
    return Storage(workspace=unique, workspace_root=(
        pathlib.Path(_HOME) / "ws" / unique))


# ============ 1. scope 白名单 ============
def test_scope():
    print("\n[Test 1] scope 白名单匹配与拒单")
    from arl_lite.core.scope import parse_scope, check_scope

    entries = parse_scope("example.com, 10.0.0.0/8, 192.168.1.5, [::1]")
    kinds = sorted(k for k, _ in entries)
    assert kinds == ["cidr", "domain", "ip", "ip"], entries
    ok("scope 解析:域名/IP/CIDR/IPv6 自动识别")

    assert check_scope("example.com", "example.com")[0]
    assert check_scope("a.b.example.com", "example.com")[0]
    assert not check_scope("evilexample.com", "example.com")[0]
    ok("域名精确/子域后缀 ∈;同形异主域 ∉")

    assert check_scope("http://App.Example.COM:8443/x",
                       "example.com")[0], "URL/host:port/大小写要归一"
    ok("URL scheme/端口/大小写归一到 host 再匹配")

    assert check_scope("192.168.1.5", "192.168.1.5")[0]
    assert check_scope("10.42.0.7", "10.0.0.0/8")[0]
    assert not check_scope("11.0.0.1", "10.0.0.0/8")[0]
    assert check_scope("[::1]", "::1")[0]
    ok("IP 精确 / CIDR 包含 / IPv6")

    # 互不串:域名目标不吃 IP 条目
    assert not check_scope("example.com", "10.0.0.0/8")[0]
    ok("域名目标不被 CIDR 条目误放行(互不串)")

    ok_flag, why = check_scope("evil.com", "example.com")
    assert not ok_flag and "evil.com" in why
    assert not check_scope("example.com", "")[0]
    assert not check_scope("example.com", " ,, ")[0]
    ok(f"出界/空 scope 拒绝并给出原因:{why[:36]}")

    # runner 拒单:任务记 FAILED 留审计,模块一个都不跑
    import arl_lite.core.task_runner as TR
    from arl_lite.core.base_module import BaseModule, ModuleResult

    class NoRun(BaseModule):
        name, category = "no_run_fixture", "fixture"
        input_type = "domain"
        called = False

        async def run(self, target, **kwargs):
            NoRun.called = True
            return ModuleResult(success=True, target=target, found=0,
                                duration_seconds=0, sources=[])

    s = fresh_storage("v16_scope")
    runner = TR.TaskRunner(storage=s, workspace_id=s.workspace_id)
    with patch.object(TR, "discover_modules", lambda: {"no_run": NoRun}):
        r = asyncio.run(runner.run(target="evil.com",
                                   modules=["no_run"], scope="example.com"))
    assert NoRun.called is False, "出界目标不得执行任何模块"
    assert r.success is False and "scope 拒绝" in r.errors[0], r.errors
    assert r.metadata.get("scope_rejected") is True
    assert r.sources[0].error_type == "scope"
    tasks = s.query("tasks", limit=5)
    assert tasks and tasks[0]["status"] == "FAILED"
    assert "scope 拒绝" in (tasks[0].get("error_message") or "")
    ok(f"出界拒单:模块未执行,任务 FAILED 留审计({tasks[0]['status']})")

    # 在界目标正常通过(模块缺失类错误与 scope 无关)
    s2 = fresh_storage("v16_scope2")
    runner2 = TR.TaskRunner(storage=s2, workspace_id=s2.workspace_id)
    with patch.object(TR, "discover_modules", lambda: {"no_run": NoRun}):
        r2 = asyncio.run(runner2.run(target="sub.example.com",
                                     modules=["no_run"], scope="example.com"))
    assert "scope 拒绝" not in (r2.errors or [""]), r2.errors
    ok("在界目标正常放行")


# ============ 2. hosts 死表激活 ============
def test_hosts_wiring():
    print("\n[Test 2] hosts 表三个产出端")
    import arl_lite.core.task_runner as TR
    from arl_lite.core.base_module import BaseModule, ModuleResult

    class Active(BaseModule):
        name, category = "active_fixture", "fixture"
        input_type = "url"

        async def run(self, target, **kwargs):
            return ModuleResult(success=True, target=target, found=0,
                                duration_seconds=0, sources=[])

    # 2a. runner 解析点:域名 ↔ IP 落库
    s = fresh_storage("v16_hosts")
    runner = TR.TaskRunner(storage=s, workspace_id=s.workspace_id)
    with patch.object(TR, "discover_modules", lambda: {"a": Active}), \
         patch.object(TR, "_resolves", lambda h: True), \
         patch.object(TR, "resolve_host_ips", lambda h: ["93.184.216.34"]):
        r = asyncio.run(runner.run(target="live.example", modules=["a"]))
    rows = s.query("hosts", limit=10)
    assert len(rows) == 1 and rows[0]["host"] == "live.example", rows
    assert rows[0]["ip"] == "93.184.216.34" and rows[0]["module"] == "dns"
    assert r.errors == [], r.errors
    ok(f"runner 解析点:hosts 1 行(host=live.example, ip={rows[0]['ip']})")

    # 2b. dns 模块:A/AAAA 记录落库(A 后 AAAA 覆盖,逐记录关系在 findings)
    import arl_lite.modules.recon.dns.dns as dns_mod

    def fake_lookup(domain, server="8.8.8.8", timeout=5, should_stop=lambda: False):
        return {"A": [{"value": "1.2.3.4", "name": domain},
                      {"value": "5.6.7.8", "name": domain}],
                "AAAA": [{"value": "2607:f8b0:4004:800::200e", "name": domain}],
                "MX": [], "NS": [], "TXT": [], "SOA": [], "CNAME": []}

    s2 = fresh_storage("v16_hosts2")
    tid = s2.create_task(s2.workspace_id, "multi.example.com", name="t")
    dm = dns_mod.DNSModule(task_id=tid, storage=s2)
    with patch.object(dns_mod, "lookup", fake_lookup):
        r2 = asyncio.run(dm.run("multi.example.com"))
    rows2 = s2.query("hosts", filter_sql=f"task_id = {tid}", limit=10)
    assert len(rows2) == 1 and rows2[0]["host"] == "multi.example.com"
    assert rows2[0]["ip"] == "2607:f8b0:4004:800::200e"  # AAAA 后写覆盖
    a_finds = s2.query("findings", filter_sql="finding_type = 'dns_a'", limit=10)
    assert len(a_finds) == 2, len(a_finds)
    ok("dns 模块:A×2 + AAAA → hosts 行(AAAA 覆盖),逐记录仍进 findings")

    # 2c. portscan 解析点:裸 IP 记自身
    from arl_lite.modules.recon.ports.portscan import PortscanModule

    s3 = fresh_storage("v16_hosts3")
    tid3 = s3.create_task(s3.workspace_id, "127.0.0.1", name="t")
    pm = PortscanModule(task_id=tid3, storage=s3)
    r3 = asyncio.run(pm.run("127.0.0.1", ports="1", timeout_per_port=0.2,
                            prefer="python"))
    rows3 = s3.query("hosts", filter_sql=f"task_id = {tid3}", limit=10)
    assert len(rows3) == 1 and rows3[0]["host"] == "127.0.0.1", rows3
    assert rows3[0]["ip"] == "127.0.0.1" and rows3[0]["module"] == "portscan"
    ok("portscan 解析点:裸 IP 目标 host=ip 自记")

    # 2d. stats/query 口径:hosts 非空(stats 直接数表,无需改代码,验证行在)
    assert s3.query("hosts", limit=100)
    ok("query hosts / stats hosts 不再恒空")


# ============ 3. profile 预算检测 ============
def test_profile_budget():
    print("\n[Test 3] 内存预算 = min(MemTotal, cgroup, MemAvailable)")
    from arl_lite.core import profiles as P

    # cgroup 文本解析
    assert P.parse_cgroup_limit_mb("max") is None
    assert P.parse_cgroup_limit_mb("") is None
    assert P.parse_cgroup_limit_mb("abc") is None
    assert P.parse_cgroup_limit_mb("0") is None
    assert P.parse_cgroup_limit_mb(str(1 << 62)) is None  # v1 无限大
    assert P.parse_cgroup_limit_mb("1073741824") == 1024  # 1GB
    assert P.parse_cgroup_limit_mb("536870912") == 512    # 512MB
    ok("cgroup memory.max 解析:max/v1 无限大/非法 → None;字节→MB")

    # 三探针取最小(逐个 stub,验证组合逻辑)
    orig = (P.detect_mem_total_mb, P.detect_cgroup_limit_mb,
            P.detect_mem_available_mb)
    try:
        P.detect_mem_total_mb, P.detect_cgroup_limit_mb = (lambda: 8192,
                                                           lambda: None)
        P.detect_mem_available_mb = lambda: None
        assert P.detect_memory_budget_mb() == 8192
        P.detect_cgroup_limit_mb = lambda: 512
        assert P.detect_memory_budget_mb() == 512  # 容器限额压过宿主总量
        P.detect_mem_available_mb = lambda: 400
        assert P.detect_memory_budget_mb() == 400  # 可用量再压(1.6GiB/400MB 机器)
        assert P.get_profile(None).name == "edge"  # 400MB → edge(旧版选 vps)
        P.detect_mem_total_mb = lambda: None
        P.detect_cgroup_limit_mb = lambda: None
        P.detect_mem_available_mb = lambda: None
        assert P.detect_memory_budget_mb() is None
        assert P.get_profile(None).name == "default"
    finally:
        P.detect_mem_total_mb, P.detect_cgroup_limit_mb, P.detect_mem_available_mb = orig
    ok("预算 = min(三者);容器限 512MB/可用 400MB → edge(旧版按总内存选 vps)")


# ============ 4. subfinder 限速 opt-in ============
def test_subfinder_rate_env():
    print("\n[Test 4] subfinder ARL_SUBFINDER_RATE_LIMIT")
    import arl_lite.integrations.subfinder as SF

    captured: list[list[str]] = []

    class FakeProc:
        returncode = 0

        async def communicate(self):
            return (b'{"name": "a.example.com"}\n', b"")

    async def fake_exec(*cmd, **kw):
        captured.append(list(cmd))
        return FakeProc()

    async def _eat(agen):
        async for _ in agen:
            pass

    orig_exec = asyncio.create_subprocess_exec
    orig_which = SF.shutil.which
    try:
        asyncio.create_subprocess_exec = fake_exec
        SF.shutil.which = lambda b: "/fake/subfinder"

        asyncio.run(_eat(SF.run_subfinder("example.com")))
        assert not any("-rl" in c for c in captured[0]), captured[0]
        ok("未设 env:不透传 -rl(旧行为,旧二进制兼容)")

        with patch.dict(os.environ, {"ARL_SUBFINDER_RATE_LIMIT": "5"}):
            asyncio.run(_eat(SF.run_subfinder("example.com")))
        cmd = captured[-1]
        assert cmd[cmd.index("-rl") + 1] == "5", cmd
        ok("ARL_SUBFINDER_RATE_LIMIT=5 → subfinder -rl 5")

        with patch.dict(os.environ, {"ARL_SUBFINDER_RATE_LIMIT": "abc"}):
            asyncio.run(_eat(SF.run_subfinder("example.com")))
        assert not any("-rl" in c for c in captured[-1])
        with patch.dict(os.environ, {"ARL_SUBFINDER_RATE_LIMIT": "0"}):
            asyncio.run(_eat(SF.run_subfinder("example.com")))
        assert not any("-rl" in c for c in captured[-1])
        ok("非法/非正值忽略(不把配置错误伪装成可用限速)")
    finally:
        asyncio.create_subprocess_exec = orig_exec
        SF.shutil.which = orig_which


# ============ 5. nuclei matcher 级去重 ============
def test_nuclei_matcher_dedup():
    print("\n[Test 5] nuclei 同模板多 matcher 不合并")
    from arl_lite.modules.recon.dirs import nuclei as NM
    from arl_lite.integrations.nuclei import ScanResult

    def row(matcher):
        return {"matched_at": "http://tpl.example.com/admin",
                "template-id": "tech-detect",
                "name": "Tech Detect",
                "matcher-name": matcher,
                "severity": "low",
                "info": {"severity": "low", "name": "Tech Detect"},
                "description": "d"}

    fake = ScanResult(
        data=[row("http-matcher"), row("tech-matcher"),
              row("favicon-matcher"), row("http-matcher")],  # 第 4 条重复
        error=None, error_type=None, attempted=1, completed=1)

    s = fresh_storage("v16_nuclei")
    tid = s.create_task(s.workspace_id, "http://tpl.example.com", name="t")
    m = NM.NucleiModule(task_id=tid, storage=s)
    async def fake_run(*a, **kw):
        return fake

    with patch.object(NM, "shutil") as fake_shutil, \
         patch.object(NM, "run_nuclei_async", fake_run):
        fake_shutil.which = lambda b: "/fake/nuclei"
        r = asyncio.run(m.run("http://tpl.example.com"))

    assert r.found == 4, r.found  # 源数据 4 条如实上报
    finds = s.query("findings", filter_sql=f"task_id = {tid}", limit=10)
    assert len(finds) == 3, [f["title"] for f in finds]
    titles = sorted(f["title"] for f in finds)
    assert sum(1 for t in titles if "[http-matcher]" in t) == 1
    assert sum(1 for t in titles if "[tech-matcher]" in t) == 1
    assert sum(1 for t in titles if "[favicon-matcher]" in t) == 1
    ok(f"3 个 matcher → 3 条 finding(旧版合并 1 条);同 matcher 重复仍去重")


if __name__ == "__main__":
    print("=" * 60)
    print("arl-lite v0.7.16 第五轮实测修复 回归测试")
    print("=" * 60)
    test_scope()
    test_hosts_wiring()
    test_profile_budget()
    test_subfinder_rate_env()
    test_nuclei_matcher_dedup()
    print()
    print("=" * 60)
    print(f"ALL v0.7.16 TESTS PASSED  ({_passed} checks)")
    print("=" * 60)
    print()
    print("验收清单:")
    print("  [✓] scope 白名单:域名/IP/CIDR 匹配,出界拒单记 FAILED")
    print("  [✓] hosts 表激活:runner/portscan/dns 三产出端")
    print("  [✓] profile 预算 = min(MemTotal, cgroup, MemAvailable)")
    print("  [✓] subfinder 限速 opt-in env")
    print("  [✓] nuclei matcher 级去重")
