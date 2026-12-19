"""tests/test_v07_13.py — v0.7.13 第二轮实测优化回归测试

对齐第二轮实测报告:
  1. 关联引擎纯聚合规则流式评估(10 万级域名曾把 subdomain_count_high
     打成 "collect exceeds 10000-row evaluation limit" → 规则失败 →
     旧风险保留 → 泄进 risk top)
  2. dirscan catch-all 强化:nonce 归一化 hash(阿里云 WAF 405 动态页)、
     3 条基线、405 不再 interesting、401/403 标题分档(protected)
  3. whois 全局节流(注册局按来源 IP 限速,40/45 失败)+ 限速重试 2 次 +
     限速/无数据错误分类
  4. httpx_probe 宽限竞速回退(串行链实测整轮 +21%)+ 老 TLS 版本放宽重试
  5. crt.sh 重试加深(3 次 2/4/8s)
  6. portscan 多 IP 域名并发扫(单资产 302s 实测)
  7. profile 按总内存自动选档(1.6GiB 机器硬套 default)
  8. risk top 遗留 aggregate 行防御过滤(老版本行在规则失败时永挂 top)

全部离线:本地服务器 + monkeypatch,零真实外网。
"""
import asyncio
import os
import pathlib
import ssl
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_HOME = tempfile.mkdtemp(prefix="arl_v0713_")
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


# ============ 1. 关联引擎流式评估 ============
def test_engine_streaming():
    print("\n[Test 1] 关联引擎纯聚合流式评估")
    from arl_lite.core.correlation_engine import Rule, RuleAction, run_rule

    s = fresh_storage("v13_engine")
    s.create_task(s.workspace_id, "big.example.com", name="t")
    rows = [{"domain": f"h{i:05d}.example.com", "module": "crtsh",
             "hash": f"dh{i}"} for i in range(12000)]
    r = s.bulk_insert("domains", rows)
    assert r["errors"] == []

    # 1a. 12000 行 > 旧上限 10000:纯 count_min 应成功完整计数
    rule = Rule("subdomain_count_high", "", 6,
                collect=[RuleAction("domains", "domain like '%.example.com'")],
                count_min=100)
    res = run_rule(rule, s)
    assert res.successful_rules == {"subdomain_count_high"}, res.failed_rules
    assert len(res) == 1 and res[0].matched_count == 12000, (len(res), res[0].matched_count)
    assert res[0].identity == "workspace"
    ok(f"12000 行流式计数完整成功(旧版 10000 上限 → 规则失败):matched={res[0].matched_count}")

    # 1b. 阈值未达:零命中且规则成功(有权关闭旧风险)
    rule2 = Rule("small_count", "", 6,
                 collect=[RuleAction("domains", "domain like '%.other.org'")],
                 count_min=100)
    res2 = run_rule(rule2, s)
    assert res2.successful_rules == {"small_count"} and len(res2) == 0
    ok("低于阈值零命中,规则成功")

    # 1c. 带逐行过滤的聚合规则仍走行列表路径(10000 上限语义保留)
    rule3 = Rule("filtered_count", "", 6,
                 collect=[RuleAction("domains", "domain like '%.example.com'")],
                 cross_ref=[RuleAction("domains", "domain like '%.example.com'")],
                 count_min=100)
    res3 = run_rule(rule3, s)
    assert "filtered_count" in res3.failed_rules
    assert "10000-row" in res3.failed_rules["filtered_count"]
    ok("带 cross_ref 的聚合规则保留 max_rows 显式失败语义")

    # 1d. 流式硬顶:超 _EVAL_HARD_CAP 仍显式失败(防病态全表循环)
    import arl_lite.core.correlation_engine as CE
    rule4 = Rule("huge_count", "", 6,
                 collect=[RuleAction("domains", "domain like '%.example.com'")],
                 count_min=100)
    with patch.object(CE, "_EVAL_HARD_CAP", 3000):
        res4 = run_rule(rule4, s)
    assert "huge_count" in res4.failed_rules
    assert "hard cap" in res4.failed_rules["huge_count"]
    ok("流式硬顶(可调)超限仍显式失败,旧风险保留")


# ============ 2. dirscan 强化 ============
def test_dirscan_hardened():
    print("\n[Test 2] dirscan 归一化基线 + 405 排除 + 标题分档")
    from arl_lite.integrations.dirscan import matches_baseline, _is_interesting

    def waf_page(nonce, norm="normhash"):
        # 阿里云 WAF 405 页风格:2657B,内嵌动态 request id/时间戳
        return {"status": 405, "length": 2657,
                "body_hash": f"raw{nonce}", "body_norm_hash": norm}

    bases = [waf_page(1), waf_page(2), waf_page(3)]
    assert matches_baseline(waf_page(9), bases)
    assert not matches_baseline({"status": 405, "length": 120,
                                 "body_hash": "x", "body_norm_hash": "other"}, bases)
    ok("WAF 动态页(裸 hash 互不相同):归一化 hash + 长度近似命中")

    dyn = [{"status": 200, "length": 23682, "body_hash": "a", "body_norm_hash": "na"},
           {"status": 200, "length": 23690, "body_hash": "b", "body_norm_hash": "nb"},
           {"status": 200, "length": 23671, "body_hash": "c", "body_norm_hash": "nc"}]
    assert matches_baseline({"status": 200, "length": 23685,
                             "body_hash": "z", "body_norm_hash": "nz"}, dyn)
    assert not matches_baseline({"status": 404, "length": 23685,
                                 "body_hash": "z", "body_norm_hash": "nz"}, dyn)
    assert not matches_baseline(waf_page(9, norm="different"), [waf_page(1)])
    ok("全动态模板组(≥2 同 status)近似命中;跨 status/单基线保守不命中")

    far = [{"status": 200, "length": 1000, "body_hash": "a", "body_norm_hash": "na"},
           {"status": 200, "length": 1010, "body_hash": "b", "body_norm_hash": "nb"}]
    assert not matches_baseline({"status": 200, "length": 3000,
                                 "body_hash": "z", "body_norm_hash": "na"}, far)
    ok("长度差 >10% 不凭归一化 hash 误杀真实页面")

    assert not _is_interesting(405, "actuator/env", 2657, "h")
    assert _is_interesting(403, "admin", 500, "h")
    assert _is_interesting(401, "admin", 500, "h")
    assert _is_interesting(200, "x", 10, "h")
    ok("405 不再 interesting(WAF 方法级噪声);401/403 保持")

    # 模块层标题分档
    from arl_lite.modules.recon.dirs.dirscan import DirscanModule

    fake_rows = [
        {"path": "backup.zip", "url": "http://x/backup.zip", "status": 200,
         "length": 9000, "title": "", "body_hash": "h1", "body_norm_hash": "n1",
         "interesting": True, "error": "", "catch_all": False},
        {"path": "admin", "url": "http://x/admin", "status": 403,
         "length": 2657, "title": "", "body_hash": "h2", "body_norm_hash": "n2",
         "interesting": True, "error": "", "catch_all": False},
        {"path": "login", "url": "http://x/login", "status": 302,
         "length": 0, "title": "", "body_hash": "h3", "body_norm_hash": "n3",
         "interesting": True, "error": "", "catch_all": False},
    ]

    async def fake_scan(*a, **kw):
        return fake_rows

    s = fresh_storage("v13_dirscan")
    tid = s.create_task(s.workspace_id, "x.example.com", name="t")
    m = DirscanModule(task_id=tid, storage=s)
    with patch("arl_lite.modules.recon.dirs.dirscan.scan_paths", fake_scan):
        asyncio.run(m.run("http://x.example.com"))
    titles = {f["title"].split(":")[0] for f in s.query("findings")}
    assert titles == {"Path exposed", "Path protected", "Path redirect"}, titles
    sev = {f["title"].split(":")[0]: f["severity"] for f in s.query("findings")}
    assert sev["Path protected"] == "info"
    ok(f"标题分档 exposed/protected/redirect;403 severity=info({sev})")


# ============ 3. whois 节流 + 限速分类 ============
def test_whois_throttle():
    print("\n[Test 3] whois 全局节流 + 限速重试/分类")
    import arl_lite.integrations.whois_lookup as W

    orig_interval = W._MIN_QUERY_INTERVAL
    W._MIN_QUERY_INTERVAL = 0.15
    try:
        thick = ("Domain Name: example.top\nRegistrar: NICENIC\n"
                 "Creation Date: 2020-01-01\n")
        with patch.object(W, "_query_one", lambda d, s_, t, should_stop=lambda: False:
                          (thick, "")):
            t0 = time.monotonic()
            W.whois_query("example.top")
            W.whois_query("example.top")
            dt = time.monotonic() - t0
        assert dt >= 0.14, f"两次查询间隔应被节流,实际 {dt:.3f}s"
        ok(f"全局节流生效(间隔 {_MIN_QUERY_INTERVAL_STR} → 两次查询 {dt:.2f}s)")
    finally:
        W._MIN_QUERY_INTERVAL = orig_interval

    # 限速重试 2 次(2s/4s 退避 → 用假 time 缩短)
    class FakeTime:
        @staticmethod
        def sleep(_s):
            pass

        @staticmethod
        def monotonic():
            return time.monotonic()

    calls = {"n": 0}

    def flaky(domain, server, timeout, should_stop=lambda: False):
        calls["n"] += 1
        if calls["n"] <= 2:
            return f"request rate limit exceeded (req id {calls['n']:08d})", ""
        return thick, ""

    orig_time = W.time
    W.time = FakeTime
    try:
        with patch.object(W, "_query_one", flaky):
            r = W.whois_query("example.top", server="whois.nic.top")
        assert r.get("registrar") == "NICENIC" and calls["n"] == 3, (r.get("registrar"), calls)
        ok(f"限速页重试 2 次后成功(共 {calls['n']} 次查询)")

        # 最终仍限速:标记 _rate_limited → 模块错误分类为 rate_limit
        def always_limited(domain, server, timeout, should_stop=lambda: False):
            return "rate limit exceeded, try again later", ""

        with patch.object(W, "_query_one", always_limited):
            r2 = W.whois_query("example.top", server="whois.nic.top")
        assert r2.get("_rate_limited") is True and not r2.get("registrar")
        ok("重试耗尽仍限速:_rate_limited=True")

        from arl_lite.modules.recon.dns.whois import WhoisModule
        s = fresh_storage("v13_whois")
        tid = s.create_task(s.workspace_id, "example.top", name="t")
        m = WhoisModule(task_id=tid, storage=s)
        with patch.object(W, "_query_one", always_limited):
            result = asyncio.run(m.run("example.top"))
        assert "rate-limited" in result.errors[0], result.errors
        assert result.sources[0].error_type == "rate_limit"
        ok(f"模块错误分类 rate_limit:{result.errors[0][:50]}...")
    finally:
        W.time = orig_time


_MIN_QUERY_INTERVAL_STR = "0.15s"


# ============ 4. httpx_probe 宽限竞速 + 老 TLS ============
def test_httpx_race():
    print("\n[Test 4] httpx_probe 宽限竞速 + 老 TLS 放宽")
    from arl_lite.integrations.httpx_probe import (
        probe, _legacy_ssl_context, _FALLBACK_GRACE, _port_scheme_chain)

    hits = {"n": 0}

    class PlainHTTP(BaseHTTPRequestHandler):
        def do_GET(self):
            hits["n"] += 1
            body = b"<html><title>plain</title></html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = None
    port = None
    for cand in (8000, 8080, 8888, 9000):
        try:
            srv = HTTPServer(("127.0.0.1", cand), PlainHTTP)
            port = cand
            break
        except OSError:
            continue
    assert srv is not None
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        async def collect():
            t0 = time.monotonic()
            rows = [r async for r in probe("127.0.0.1", ports=[port], timeout=5)]
            return rows, time.monotonic() - t0

        rows, dt = asyncio.run(collect())
        assert len(rows) == 1 and rows[0]["scheme"] == "http" and hits["n"] == 1
        ok(f"规范 scheme 命中仍单请求(宽限期内完成,{dt:.2f}s)")

        # 老 TLS 版本错误:SSLError(非证书)→ 放宽上下文重试成功
        import urllib.request
        import arl_lite.integrations.httpx_probe as HX

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            status = 200
            headers = {"Server": "legacy-tls"}

            def read(self, *a):
                return b"<html><title>legacy</title></html>"

        calls = {"n": 0}

        def fake_urlopen(req, timeout=None, context=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ssl.SSLError("_ssl.c:1091: TLSV1_ALERT_PROTOCOL_VERSION")
            assert context is not None and context.verify_mode == ssl.CERT_NONE
            return FakeResp()

        orig_urlopen = urllib.request.urlopen
        urllib.request.urlopen = fake_urlopen
        try:
            r = HX._do_request("https://legacy.example.com", 5)
        finally:
            urllib.request.urlopen = orig_urlopen
        assert r.get("status") == 200 and r.get("tls_verified") is False, r
        assert calls["n"] == 2
        ok("TLS 版本错误 → 放宽上下文(SECLEVEL=0)重试成功,tls_verified=False")
    finally:
        srv.shutdown()

    ctx = _legacy_ssl_context()
    assert ctx.verify_mode == ssl.CERT_NONE
    chain = _port_scheme_chain(443, ["http", "https"])
    assert chain == ["https", "http"]
    ok("legacy 上下文与 scheme 链不回归")


# ============ 5. crt.sh 重试加深 ============
def test_crtsh_retries3():
    print("\n[Test 5] crt.sh 3 次退避重试")
    import io
    import urllib.error
    import urllib.request
    import arl_lite.integrations.crtsh as C

    async def nosleep(_s):
        pass

    orig_sleep = asyncio.sleep
    asyncio.sleep = nosleep
    url = "https://crt.sh/?q=%25.example.com&output=json"

    class FakeResp:
        def read(self):
            return b'[{"name_value":"a.example.com"}]'

        def close(self):
            pass

    calls = {"n": 0}

    def flaky(req, timeout=None):
        calls["n"] += 1
        if calls["n"] <= 3:
            raise urllib.error.HTTPError(url, 502, "bad gateway", {}, io.BytesIO(b"no"))
        return FakeResp()

    orig_urlopen = urllib.request.urlopen
    urllib.request.urlopen = flaky
    try:
        async def collect():
            return [s async for s in C.query_crtsh("example.com")]
        subs = asyncio.run(collect())
    finally:
        urllib.request.urlopen = orig_urlopen
        asyncio.sleep = orig_sleep
    assert subs == ["a.example.com"] and calls["n"] == 4, (subs, calls)
    ok(f"502×3 → 第 4 次成功(重试预算 3 次 2/4/8s)")


# ============ 6. portscan 多 IP 并发扫 ============
def test_portscan_parallel_hosts():
    print("\n[Test 6] portscan 多 IP 域名并发扫")
    from arl_lite.modules.recon.ports.portscan import PortscanModule

    s = fresh_storage("v13_portscan")
    tid = s.create_task(s.workspace_id, "multi.example.com", name="t")
    hosts = ["192.0.2.10", "192.0.2.11", "192.0.2.12"]
    scan_calls = {"n": 0}

    async def fake_scan(host, ports=None, prefer=None, timeout_per_port=None,
                        concurrency=None, include_closed=None):
        scan_calls["n"] += 1
        await asyncio.sleep(0.4)  # 模拟每主机扫描耗时(串行 = 1.2s)
        return [{"host": host, "port": 443, "state": "open", "service": "https"}], None, None

    m = PortscanModule(task_id=tid, storage=s)
    with patch("arl_lite.modules.recon.ports.portscan.scan", fake_scan), \
         patch("arl_lite.modules.recon.ports.portscan.check_nmap", return_value=False), \
         patch("arl_lite.modules.recon.ports.portscan.resolve_host", return_value=hosts):
        t0 = time.monotonic()
        result = asyncio.run(m.run("multi.example.com", prefer="python"))
        dt = time.monotonic() - t0
    assert scan_calls["n"] == 3 and result.found == 3
    assert dt < 1.0, f"3 主机应并发(≤4),实际 {dt:.2f}s(串行 1.2s)"
    ok(f"3 个 IP 并发扫 {dt:.2f}s(串行约 1.2s;实测 302s 单资产由此缓解)")


# ============ 7. profile 自动档 ============
def test_profile_auto():
    print("\n[Test 7] profile 按内存自动选档")
    from arl_lite.core import profiles as P

    # v0.7.16 起自动档依据 detect_memory_budget_mb(= min 总内存/cgroup/可用),
    # 桩点随之迁移;档位映射语义不变
    orig = P.detect_memory_budget_mb
    try:
        P.detect_memory_budget_mb = lambda: 1638
        assert P.get_profile(None).name == "vps"
        P.detect_memory_budget_mb = lambda: 900
        assert P.get_profile(None).name == "edge"
        P.detect_memory_budget_mb = lambda: 4096
        assert P.get_profile(None).name == "default"
        P.detect_memory_budget_mb = lambda: None
        assert P.get_profile(None).name == "default"
    finally:
        P.detect_memory_budget_mb = orig
    assert P.get_profile("edge").name == "edge"  # 显式指定不受自动档影响
    ok("1.6GiB→vps / <1GiB→edge / ≥2GiB→default / 读不到→default;显式指定优先")


# ============ 8. risk top 遗留 aggregate 防御过滤 ============
def test_risk_legacy_rows():
    print("\n[Test 8] risk top 遗留 aggregate 行过滤")
    from arl_lite.core.risk_score import compute_asset_risks, risk_summary

    s = fresh_storage("v13_risk")
    tid = s.create_task(s.workspace_id, "x.example.com", name="t")
    with s._conn() as conn:
        conn.executemany(
            "INSERT INTO correlations (workspace_id, task_id, rule_name, risk, target,"
            " target_type, headline, status, matched_count, evaluated_run)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 'active', 1, 'run1')",
            [(s.workspace_id, tid, "r1", 7, "api.example.com", "host", "h1"),
             (s.workspace_id, tid, "subdomain_count_high", 6,
              "workspace@workspace", "aggregate", "agg"),
             (s.workspace_id, tid, "legacy_rule", 8,
              '{"aggregate": "workspace"}', "workspace", "legacy json")])
    risks = compute_asset_risks(s)
    targets = [r.target for r in risks]
    assert targets == ["api.example.com"], targets
    assert risk_summary(s)["unique_targets"] == 1
    ok("aggregate / workspace 老口径 / 遗留 JSON 串行都不进 top 榜与资产计数")


if __name__ == "__main__":
    print("=" * 60)
    print("arl-lite v0.7.13 实测优化回归测试")
    print("=" * 60)
    test_engine_streaming()
    test_dirscan_hardened()
    test_whois_throttle()
    test_httpx_race()
    test_crtsh_retries3()
    test_portscan_parallel_hosts()
    test_profile_auto()
    test_risk_legacy_rows()
    print()
    print("=" * 60)
    print(f"\033[32mALL v0.7.13 TESTS PASSED  ({_passed} checks)\033[0m")
    print("=" * 60)
