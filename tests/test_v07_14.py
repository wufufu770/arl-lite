"""tests/test_v07_14.py — v0.7.14 第三轮实测修复回归测试

对齐第三轮实测报告:
  1. test_resources.py get_profile(None) 断言环境依赖(1.6GiB 测试机落 vps
     红灯)——已在该套件内打内存桩确定化,本套件不重复
  2. 根域无 A/AAAA 不回退 www:iflydigital.com 根域无解析,主动模块全挂
     "No address associated with hostname",实际可访问 www.<domain>
  3. httpx 黑洞端口尾部耗时:8443 无响应仍 15.1s(宽限竞速补发的请求
     又挂满整个 timeout,链路墙钟 = grace + timeout)
  4. 子域 whois 必然失败:whois 是根域级记录,不回退注册域查询

全部离线:monkeypatch + 本地 socket,零真实外网。
"""
import asyncio
import os
import pathlib
import socket as _socket
import sys
import tempfile
import threading
import time
import uuid
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_HOME = tempfile.mkdtemp(prefix="arl_v0714_")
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


# ============ 1. resolve_active_target:根域无解析 → www 回退 ============
def test_resolve_active_target():
    print("\n[Test 1] resolve_active_target 裸域解析兜底")
    import arl_lite.core.task_runner as TR

    # 假解析:只有这两个 host 算"有 A/AAAA 记录"
    fake = lambda host: host in ("www.iflydigital.example", "example.ok")

    with patch.object(TR, "_resolves", fake):
        # 1a. 根域无解析,www 有 → 回退 + 说明
        t, note = TR.resolve_active_target("iflydigital.example")
        assert t == "www.iflydigital.example" and note, (t, note)
        assert "无 A/AAAA" in note and "www.iflydigital.example" in note
        ok(f"根域无解析 → {t}(带如实说明)")

        # 1b. 根域可解析 → 原样
        t, note = TR.resolve_active_target("example.ok")
        assert t == "example.ok" and note is None
        ok("根域可解析 → 原目标,无说明")

        # 1c. 都解析不了 → 原样返回,由模块如实报 resolve 错误
        t, note = TR.resolve_active_target("dead.invalid")
        assert t == "dead.invalid" and note is None
        ok("根域和 www 都无解析 → 原目标(不造假)")

        # 1d. 已带 www 前缀 → 不再叠加
        t, note = TR.resolve_active_target("www.dead.invalid")
        assert (t, note) == ("www.dead.invalid", None)
        ok("www. 前缀目标不二次回退")

    # 1e. 纯 IP / URL / CIDR / 单标签:不进域名分支(不调 getaddrinfo)
    for t in ("192.168.1.5", "::1", "http://a.com/x", "10.0.0.0/24", "localhost"):
        with patch.object(TR, "_resolves",
                          lambda h: (_ for _ in ()).throw(AssertionError("不应解析"))):
            got, note = TR.resolve_active_target(t)
        assert got == t and note is None, (t, got, note)
    ok("IP/URL/CIDR/单标签原样放行,零解析调用")

    # 1f. 空串防御
    assert TR.resolve_active_target("") == ("", None)
    assert TR.resolve_active_target(None) == ("", None)  # type: ignore[arg-type]
    ok("空/None 目标安全返回")


# ============ 2. TaskRunner 接线:主动模块吃回退目标,被动保持 ============
def test_runner_wiring():
    print("\n[Test 2] TaskRunner 按模块类型分发回退目标")
    import arl_lite.core.task_runner as TR
    from arl_lite.core.base_module import BaseModule, ModuleResult

    class FakeActive(BaseModule):
        name, category = "fake_active", "recon/sites"
        input_type = "url"
        received: list[str] = []

        async def run(self, target, **kwargs):
            FakeActive.received.append(target)
            return ModuleResult(success=True, target=target, found=0,
                                duration_seconds=0, sources=[])

    class FakePassive(BaseModule):
        name, category = "fake_passive", "recon/domains-hosts"
        input_type = "domain"
        received: list[str] = []

        async def run(self, target, **kwargs):
            FakePassive.received.append(target)
            return ModuleResult(success=True, target=target, found=0,
                                duration_seconds=0, sources=[])

    FakeActive.received = []
    FakePassive.received = []
    s = fresh_storage("v14_runner")
    runner = TR.TaskRunner(storage=s, workspace_id=s.workspace_id)
    with patch.object(TR, "discover_modules",
                      lambda: {"fake_active": FakeActive, "fake_passive": FakePassive}), \
         patch.object(TR, "_resolves",
                      lambda h: h.startswith("www.")):
        result = asyncio.run(runner.run(
            target="noresolv.example", modules=["fake_active", "fake_passive"]))

    assert FakeActive.received == ["www.noresolv.example"], FakeActive.received
    ok("主动模块(url/host/site 类)拿到 www 回退目标")

    assert FakePassive.received == ["noresolv.example"], FakePassive.received
    ok("被动情报模块(domain 类)保持原目标")

    fb = result.metadata.get("active_target_fallback") or {}
    assert fb.get("to") == "www.noresolv.example" and fb.get("from") == "noresolv.example"
    assert result.target == "noresolv.example"  # 聚合结果仍报用户输入的原目标
    ok("聚合 metadata 留痕 from/to,task 目标串不篡改")

    # 无回退(根域可解析):metadata 无该键
    s2 = fresh_storage("v14_runner2")
    FakeActive.received = []
    runner2 = TR.TaskRunner(storage=s2, workspace_id=s2.workspace_id)
    with patch.object(TR, "discover_modules",
                      lambda: {"fake_active": FakeActive}), \
         patch.object(TR, "_resolves", lambda h: True):
        result2 = asyncio.run(runner2.run(
            target="live.example", modules=["fake_active"]))
    assert FakeActive.received == ["live.example"]
    assert "active_target_fallback" not in result2.metadata
    ok("可解析目标零替换,metadata 干净")


# ============ 3. whois 注册域剥离 ============
def test_registrable_domain():
    print("\n[Test 3] _registrable_domain 剥离规则")
    from arl_lite.modules.recon.dns.whois import _registrable_domain as reg

    assert reg("www.iflydigital.com") == "iflydigital.com"
    ok("www.子域 → 注册域")

    assert reg("a.b.deep.example.com") == "example.com"
    ok("多级子域剥到底")

    assert reg("example.com.cn") == "example.com.cn"
    assert reg("shop.example.co.jp") == "example.co.jp"
    ok("二级 TLD(com.cn/co.jp)保 3 段")

    assert reg("example.com") == "example.com"
    assert reg("example.invalid") == "example.invalid"
    ok("已是注册域原样返回")


# ============ 4. whois 模块:子域无数据 → 回退根域 ============
def test_whois_root_fallback():
    print("\n[Test 4] whois 子域回退注册域查询")
    import arl_lite.modules.recon.dns.whois as WM

    def usable(root="example.com"):
        return {"server": "whois.verisign-grs.com", "registrar": "ACME, Inc.",
                "creation_date": "2020-01-01", "expiration_date": "2027-01-01",
                "status": ["clientTransferProhibited"],
                "name_servers": ["ns1.example.com"],
                "tried_servers": ["whois.verisign-grs.com"], "domain": root}

    def unusable(domain=""):
        return {"server": "whois.verisign-grs.com", "registrar": "?",
                "creation_date": None, "expiration_date": None,
                "status": [], "name_servers": [],
                "tried_servers": ["whois.verisign-grs.com"],
                "_queried": domain}

    # 4a. 子域无数据 → 回退根域成功;finding 落在根域,metadata 标注回退
    s = fresh_storage("v14_whois")
    tid = s.create_task(s.workspace_id, "www.example.com", name="t")
    m = WM.WhoisModule(task_id=tid, storage=s)
    calls: list[str] = []

    def fake_q(domain, **kw):
        calls.append(domain)
        return usable() if domain == "example.com" else unusable(domain)

    with patch.object(WM, "whois_query", fake_q):
        r = asyncio.run(m.run("www.example.com"))
    assert calls == ["www.example.com", "example.com"], calls
    assert r.success and r.found == 1
    assert r.metadata.get("whois_fallback_root") == "example.com"
    frows = s.query("findings", filter_sql="finding_type = 'whois'", limit=10)
    assert frows and frows[0]["target"] == "example.com", frows[:1]
    ok(f"先查子域再回退根域({calls[0]} → {calls[1]}),finding 落根域+metadata 标注")

    # 4b. 限流页不回退:同一台服务器,再打一发还是限流
    s = fresh_storage("v14_whois2")
    tid = s.create_task(s.workspace_id, "www.example.com", name="t")
    m = WM.WhoisModule(task_id=tid, storage=s)
    calls = []
    limited = dict(unusable(), _rate_limited=True)
    with patch.object(WM, "whois_query", lambda d, **kw: calls.append(d) or limited):
        r = asyncio.run(m.run("www.example.com"))
    assert calls == ["www.example.com"], calls
    assert "rate-limited" in r.errors[0] and "root fallback" not in r.errors[0]
    assert r.sources[0].error_type == "rate_limit"
    ok("限流不回退(省节流窗口),错误分类保持 rate_limit")

    # 4c. 原域+根域都无数据:报错如实提两次尝试
    s = fresh_storage("v14_whois3")
    tid = s.create_task(s.workspace_id, "www.example.com", name="t")
    m = WM.WhoisModule(task_id=tid, storage=s)
    with patch.object(WM, "whois_query", lambda d, **kw: unusable(d)):
        r = asyncio.run(m.run("www.example.com"))
    assert not r.success
    assert "root fallback example.com also no data" in r.errors[0], r.errors
    ok(f"两次都无数据:{r.errors[0][:64]}...")

    # 4d. 目标已是注册域:无数据不再回退自己
    s = fresh_storage("v14_whois4")
    tid = s.create_task(s.workspace_id, "example.com", name="t")
    m = WM.WhoisModule(task_id=tid, storage=s)
    calls = []
    with patch.object(WM, "whois_query", lambda d, **kw: calls.append(d) or unusable(d)):
        r = asyncio.run(m.run("example.com"))
    assert calls == ["example.com"], calls
    assert "no usable whois data" in r.errors[0] and "root fallback" not in r.errors[0]
    ok("根域目标不自己回退自己")

    # 4e. 首查即成功:零额外查询,metadata 无回退标注
    s = fresh_storage("v14_whois5")
    tid = s.create_task(s.workspace_id, "example.com", name="t")
    m = WM.WhoisModule(task_id=tid, storage=s)
    calls = []
    with patch.object(WM, "whois_query",
                      lambda d, **kw: calls.append(d) or usable()):
        r = asyncio.run(m.run("example.com"))
    assert calls == ["example.com"] and r.success
    assert r.metadata.get("whois_fallback_root") is None
    ok("首查成功零回退,metadata 不标 fallback")


# ============ 5. httpx 宽限竞速:黑洞尾部裁剪 ============
def test_httpx_blackhole_trim():
    print("\n[Test 5] httpx_probe 黑洞端口尾部耗时裁剪")
    import arl_lite.integrations.httpx_probe as HX
    from arl_lite.integrations.httpx_probe import probe

    # 黑洞服务器:接受连接但永不响应(真黑洞端口行为)
    bh_port = None
    lsock = _socket.socket()
    lsock.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
    for cand in (8000, 8080, 8888, 9000):
        try:
            lsock.bind(("127.0.0.1", cand))
            bh_port = cand
            break
        except OSError:
            continue
    assert bh_port is not None, "无可用白名单端口"
    lsock.listen(8)

    def _blackhole():
        while True:
            try:
                conn, _ = lsock.accept()
            except OSError:
                return
            # 握住连接不回应,10s 后自灭(daemon,进程退出不阻塞)
            t = threading.Timer(10.0, conn.close)
            t.daemon = True
            t.start()

    threading.Thread(target=_blackhole, daemon=True).start()
    try:
        rec: list[tuple[str, float]] = []
        orig_do = HX._do_request

        def spy(url, t, *a, **kw):
            # https 兜底立即快速失败(模拟另一 scheme 网络错),不拖墙钟
            if url.startswith("https://"):
                rec.append((url, t))
                return {"error": "fast-fail", "status": 0}
            rec.append((url, t))
            return orig_do(url, t, *a, **kw)

        async def _collect(timeout_val, schemes=("http", "https")):
            return [r async for r in probe(
                "127.0.0.1", ports=[bh_port], timeout=timeout_val,
                schemes=list(schemes))]

        t0 = time.monotonic()
        with patch.object(HX, "_FALLBACK_GRACE", 0.2), \
             patch.object(HX, "_do_request", spy):
            rows = asyncio.run(_collect(2))
        dt = time.monotonic() - t0

        # 5a. 关键断言:宽限期到期补发的请求,预算被裁到 max(timeout/2, timeout-grace)
        #     = max(1.0, 1.8) = 1.8(旧版发全量 timeout=2.0,墙钟 grace+timeout)
        http_calls = [x for x in rec if x[0].startswith("http://")]
        https_calls = [x for x in rec if x[0].startswith("https://")]
        assert len(http_calls) == 1 and http_calls[0][1] == 2, http_calls
        assert len(https_calls) == 1 and https_calls[0][1] == 1.8, https_calls
        ok(f"宽限到期补发预算 1.8s(旧版 2.0s 全额);黑洞墙钟 {dt:.2f}s ≈ timeout")
        assert dt < 4.0, dt  # 旧链路语义下也 ~2.2s,兜住回归即可;关键看上面预算值

        # 5b. 全败无行(include_errors=False 口径不变)
        assert rows == []
        ok("黑洞+兜底快速失败 → 零有效行,无假数据")

        # 5c. 快速失败路径:预算不打折(从未监听的端口 → 立即 refused,
        #     补发全额 timeout)。注意不能用"刚 close 的黑洞端口":背板
        #     队列里已 ack 的连接仍会完成握手,表现成黑洞而非 refused
        closed_port = None
        for cand in (8000, 8080, 8888, 9000):
            if cand == bh_port:
                continue
            probe_sock = _socket.socket()
            probe_sock.settimeout(0.3)
            try:
                probe_sock.connect(("127.0.0.1", cand))
            except OSError:
                closed_port = cand  # connect refused → 就是它
            finally:
                probe_sock.close()
            if closed_port:
                break
        assert closed_port, "未找到空闲白名单端口"

        rec = []

        async def _collect_closed():
            return [r async for r in probe(
                "127.0.0.1", ports=[closed_port], timeout=2,
                schemes=["http", "https"])]

        with patch.object(HX, "_FALLBACK_GRACE", 0.2), \
             patch.object(HX, "_do_request", spy):
            rows = asyncio.run(_collect_closed())
        assert rec and all(t == 2 for _, t in rec), rec
        assert len(rec) == 2, rec  # http 快速失败 → https 立即补发,共两请求
        ok("快速失败(refused)路径补发仍全额预算,行为不变")

        # 5d. 端口全关 → 零行
        assert rows == []
        ok("全关端口零行,零假数据")
    finally:
        try:
            lsock.close()
        except OSError:
            pass


# ============ 6. CLI 回退提示行存在(诚实告知面) ============
def test_cli_fallback_notice():
    print("\n[Test 6] CLI 目标回退提示")
    import inspect
    import arl_lite.cli as cli_mod

    src = inspect.getsource(cli_mod)
    assert "target fallback:" in src
    assert "active_target_fallback" in src
    ok("run 收尾打印 target fallback(用户看得见换目标这件事)")


if __name__ == "__main__":
    print("=" * 60)
    print("arl-lite v0.7.14 第三轮实测修复 回归测试")
    print("=" * 60)
    test_resolve_active_target()
    test_runner_wiring()
    test_registrable_domain()
    test_whois_root_fallback()
    test_httpx_blackhole_trim()
    test_cli_fallback_notice()
    print()
    print("=" * 60)
    print(f"ALL v0.7.14 TESTS PASSED  ({_passed} checks)")
    print("=" * 60)
    print()
    print("验收清单:")
    print("  [✓] resolve_active_target:根域无解析 → www(主动模块)")
    print("  [✓] TaskRunner 接线:主动换目标/被动保持/metadata 留痕")
    print("  [✓] whois 子域 → 注册域回退(限流不回退/双失败报错/零多余查询)")
    print("  [✓] httpx 宽限到期补发预算裁剪(黑洞墙钟 ≈ timeout)")
    print("  [✓] CLI 回退提示行(诚实告知)")
