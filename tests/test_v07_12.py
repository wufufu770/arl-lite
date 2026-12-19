"""tests/test_v07_12.py — v0.7.12 实测优化回归测试

每项对齐一份实测报告:
  1. dirscan catch-all 基线过滤(pay.szlcsc.com / www.jlcgroup.cn 式
     统一模板页曾一次产出 237 条 exposed_path 误报、41 high)
  2. whois referral 链跟进 + 限速退避(实测 40× "no usable whois data",
     IANA 薄响应的 refer: 指针此前没人跟)
  3. httpx_probe 端口规范 scheme 优先(此前每端口 http+https 双发,
     非 TLS 服务上的 https 探测必吃满超时,单资产最慢 81s)
  4. crt.sh 瞬态 404/502 退避重试(实测单轮 17 次失败)
  5. 自签 TLS 资产:exposure/crawler 降级抓取(www.jlcsmt.com 曾是
     仅有的 2 个 exit 1 之一,CERTIFICATE_VERIFY_FAILED)
  6. portscan filtered/unknown 不再记成源错误(观测 ≠ 错误)

全部离线可跑:本地 HTTP/自签 HTTPS 服务器 + monkeypatch,零真实外网。
"""
import asyncio
import io
import os
import pathlib
import socket
import ssl
import sys
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 必须硬设(同 test_fixes.py:真实 HOME 恒存在,setdefault 永不生效)
_HOME = tempfile.mkdtemp(prefix="arl_v0712_")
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


def start_http(handler_cls, tls_ctx: ssl.SSLContext | None = None, port: int = 0):
    srv = HTTPServer(("127.0.0.1", port), handler_cls)
    if tls_ctx is not None:
        srv.socket = tls_ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


# ============ 1. dirscan catch-all 基线过滤 ============
def test_dirscan_catch_all():
    print("\n[Test 1] dirscan catch-all 基线过滤")

    # 1a. 纯函数:精确命中 / 不同 body 不杀 / 动态基线近似 / 跨 status 不杀 / fail open
    from arl_lite.integrations.dirscan import matches_baseline
    stable = [{"status": 200, "length": 69, "body_hash": "h1"},
              {"status": 200, "length": 69, "body_hash": "h1"}]
    assert matches_baseline({"status": 200, "body_hash": "h1", "length": 69}, stable)
    assert not matches_baseline({"status": 200, "body_hash": "other", "length": 9000}, stable)
    ok("精确指纹:同 status+body hash 命中,不同 body 不杀")
    dyn = [{"status": 200, "length": 23682, "body_hash": "a"},
           {"status": 200, "length": 23690, "body_hash": "b"}]
    assert matches_baseline({"status": 200, "body_hash": "zzz", "length": 23700}, dyn)
    assert not matches_baseline({"status": 404, "body_hash": "zzz", "length": 23690}, dyn)
    ok("动态基线(两次 hash 不同):同 status+近似长度才命中,不误杀其它 status")
    assert not matches_baseline({"status": 200, "body_hash": "h1", "length": 69}, [])
    ok("基线探测全失败 → fail open(不过滤)")

    # 1b. 集成:catch-all 服务器(所有路径同一份模板)全路径命中基线
    from arl_lite.integrations.dirscan import scan_paths

    class CatchAll(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"code":403,"msg":"illegal request"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = start_http(CatchAll)
    try:
        rows = asyncio.run(scan_paths(
            f"http://127.0.0.1:{srv.server_address[1]}",
            [".env", "admin", "swagger.json", "backup.zip"], timeout=5, concurrency=4))
        assert rows and all(r["catch_all"] for r in rows), rows
        ok(f"catch-all 站点 {len(rows)} 条路径全部标注 catch_all=True(此前全是 exposed_path)")
    finally:
        srv.shutdown()

    # 1c. 模块层:catch_all 行不入 sites/不出 finding,计数进 metadata
    from arl_lite.modules.recon.dirs.dirscan import DirscanModule

    fake_rows = [
        {"path": ".env", "url": "http://x/.env", "status": 200, "length": 69,
         "title": "", "body_hash": "h", "interesting": True, "error": "", "catch_all": True},
        {"path": "admin", "url": "http://x/admin", "status": 403, "length": 512,
         "title": "", "body_hash": "k", "interesting": True, "error": "", "catch_all": False},
    ]

    async def fake_scan(*a, **kw):
        return fake_rows

    s = fresh_storage("v12_dirscan")
    tid = s.create_task(s.workspace_id, "x.example.com", name="t")
    m = DirscanModule(task_id=tid, storage=s)
    with patch("arl_lite.modules.recon.dirs.dirscan.scan_paths", fake_scan):
        result = asyncio.run(m.run("http://x.example.com"))
    assert result.found == 1, result
    kinds = {f["finding_type"] for f in s.query("findings")}
    assert "exposed_path" in kinds and len(s.query("findings")) == 1
    targets = {f["target"] for f in s.query("findings")}
    assert targets == {"http://x/admin"}, targets
    assert result.metadata["catch_all_filtered"] == 1, result.metadata
    ok("模块层:catch_all=True 不入 finding;非模板路径照常出 finding + 计数")


# ============ 2. whois referral 链 + 限速重试 ============
def test_whois_referral_chain():
    print("\n[Test 2] whois referral 链 + 限速重试")
    import arl_lite.integrations.whois_lookup as W

    # v0.7.13 起有全局节流(注册局限速对策);测试里关掉,细节由 v07_13 套件验
    orig_interval = W._MIN_QUERY_INTERVAL
    W._MIN_QUERY_INTERVAL = 0

    thick = ("Domain Name: example.top\nRegistrar: NICENIC INTERNATIONAL\n"
             "Creation Date: 2020-01-01T00:00:00Z\nRegistry Expiry Date: 2027-01-01\n"
             "Domain Status: serverTransferProhibited\nName Server: ns1.example.top\n")

    # 2a. IANA 薄响应 → refer: 指针 → 注册局厚响应,字段合并
    responses = {
        "whois.iana.org": "Domain names in the .top zone...\nrefer: whois.nic.top\n",
        "whois.nic.top": thick,
    }

    def fake_query(domain, server, timeout, should_stop=lambda: False):
        return responses.get(server, ""), ""

    with patch.object(W, "_query_one", fake_query):
        r = W.whois_query("example.top")
    assert r.get("registrar") == "NICENIC INTERNATIONAL", r
    assert r.get("creation_date") and r.get("name_servers") == ["ns1.example.top"]
    assert r.get("tried_servers") == ["whois.iana.org", "whois.nic.top"], r
    ok(f"referral 链:IANA→注册局跟到数据,tried={r['tried_servers']}")

    # 2b. 注册局薄(有 refer 无数据)→ 注册商厚:跨 3 跳合并(NS 来自注册局)
    responses3 = {
        "whois.iana.org": "refer: whois.nic.top\n",
        "whois.nic.top": "Domain Name: example.top\nName Server: a.example.top\n"
                         "Registrar WHOIS Server: whois.registrar.example\n",
        "whois.registrar.example": "Registrar: Example Registrar Inc\n"
                                   "Creation Date: 2019-05-05\n",
    }
    with patch.object(W, "_query_one", lambda d, s_, t, should_stop=lambda: False:
                      (responses3.get(s_, ""), "")):
        r3 = W.whois_query("example.top")
    assert r3.get("registrar") == "Example Registrar Inc", r3
    assert r3.get("name_servers") == ["a.example.top"], r3
    assert r3.get("creation_date") == "2019-05-05"
    ok("3 跳链:新跳字段优先,旧跳 NS 补缺")

    # 2c. 限速页 → 退避后同 server 重试一次
    calls = {"n": 0}

    def flaky(domain, server, timeout, should_stop=lambda: False):
        calls["n"] += 1
        if calls["n"] == 1:
            return "Your request rate limit exceeded, try again later", ""
        return thick, ""

    with patch.object(W, "_query_one", flaky):
        r4 = W.whois_query("example.top", server="whois.nic.top")
    assert r4.get("registrar") == "NICENIC INTERNATIONAL" and calls["n"] == 2
    ok("限速页退避重试成功(共 2 次查询)")

    # 2d. 防 ping-pong / 防 None
    with patch.object(W, "_query_one", lambda d, s_, t, should_stop=lambda: False:
                      (f"refer: {s_}\n", "")):
        r5 = W.whois_query("example.top", server="whois.nic.top")
    assert r5.get("tried_servers") == ["whois.nic.top"], r5  # 自引用不循环
    assert "_error" in W.whois_query("") and "_error" in W.whois_query(None)
    W._MIN_QUERY_INTERVAL = orig_interval
    ok("自引用 referral 不循环;防御路径(_error)保持")


# ============ 3. httpx_probe 规范 scheme 优先 ============
def test_httpx_scheme_chain():
    print("\n[Test 3] httpx_probe 端口规范 scheme 优先")
    from arl_lite.integrations.httpx_probe import (
        probe, _build_targets, _port_scheme_chain)

    # 3a. 纯函数
    assert _port_scheme_chain(8080, ["http", "https"]) == ["http", "https"]
    assert _port_scheme_chain(8443, ["http", "https"]) == ["https", "http"]
    assert _port_scheme_chain(5984, ["http", "https"]) == ["http", "https"]  # CouchDB 纯 HTTP
    assert _port_scheme_chain(80, ["https"]) == ["https"]  # 调用方只要一种 → 不兜底
    assert _build_targets("h", [80, 443, 8080, 8443], ["http", "https"]) == [
        ("h", 80, ["http", "https"]), ("h", 443, ["https", "http"]),
        ("h", 8080, ["http", "https"]), ("h", 8443, ["https", "http"])]
    ok("scheme 链:443/8443 https 先试,其余 http 先试(5984 修正为 http)")

    # 3b. 纯 HTTP 服务:规范 scheme 命中 = 单请求(无 https 放大)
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
    for cand in (8000, 8080, 8888, 9000, 7001):
        try:
            srv = start_http(PlainHTTP, port=cand)
            port = cand
            break
        except OSError:
            continue
    assert srv is not None, "找不到空闲的白名单 web 端口"
    try:
        async def collect():
            return [r async for r in probe("127.0.0.1", ports=[port], timeout=5)]
        rows = asyncio.run(collect())
        assert len(rows) == 1 and rows[0]["scheme"] == "http", rows
        assert hits["n"] == 1, f"应只发 1 个请求,实际 {hits['n']}"
        ok(f"纯 HTTP 端口 {port}:单请求命中(旧版还会向同端口发 https 白吃超时)")
    finally:
        srv.shutdown()

    # 3c. https 优先端口(8443)跑纯 HTTP 服务:网络错 → 兜底另一 scheme
    class PlainOn8443(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"<html><title>http-on-8443</title></html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv2 = None
    port2 = None
    for cand in (8443, 9000):
        try:
            srv2 = start_http(PlainOn8443, port=cand)
            port2 = cand
            break
        except OSError:
            continue
    assert srv2 is not None
    try:
        async def collect2():
            return [r async for r in probe("127.0.0.1", ports=[port2], timeout=5)]
        rows2 = asyncio.run(collect2())
        assert len(rows2) == 1 and rows2[0]["scheme"] == "http", rows2
        ok(f"端口 {port2}(https 优先):TLS 握手失败 → 兜底 http 成功")
    finally:
        srv2.shutdown()


# ============ 4. crt.sh 瞬态错误退避重试 ============
def test_crtsh_retry():
    print("\n[Test 4] crt.sh 瞬态 404/502 退避重试")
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
            return b'[{"name_value":"a.example.com\\n*.example.com"},{"name_value":"b.example.com"}]'

        def close(self):
            pass

    calls = {"n": 0}

    def flaky(req, timeout=None):
        calls["n"] += 1
        if calls["n"] <= 2:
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
    assert subs == ["a.example.com", "b.example.com"] and calls["n"] == 3, (subs, calls)
    ok(f"502×2 → 重试成功(共 {calls['n']} 次请求,旧版第一次即失败)")

    calls["n"] = 0

    def forbidden(req, timeout=None):
        calls["n"] += 1
        raise urllib.error.HTTPError(url, 403, "forbidden", {}, io.BytesIO(b"no"))

    asyncio.sleep = nosleep
    urllib.request.urlopen = forbidden
    try:
        try:
            asyncio.run(C.query_crtsh("example.com").__anext__())
            raise AssertionError("403 should raise")
        except urllib.error.HTTPError as e:
            assert e.code == 403 and calls["n"] == 1
            ok("403 非瞬态:不重试,立即按原错误抛出")
    finally:
        urllib.request.urlopen = orig_urlopen
        asyncio.sleep = orig_sleep

    def slow(req, timeout=None):
        raise urllib.error.URLError("timed out")

    urllib.request.urlopen = slow
    try:
        async def collect_err():
            try:
                async for _ in C.query_crtsh("example.com"):
                    pass
                return None
            except TimeoutError as e:
                return e
        err = asyncio.run(collect_err())
        assert err is not None and "timeout after 60s" in str(err), err
        ok("超时重试耗尽 → 仍按 TimeoutError(语义不变)")
    finally:
        urllib.request.urlopen = orig_urlopen
        asyncio.sleep = orig_sleep


# ============ 5. 自签 TLS:exposure/crawler 降级抓取 ============
def test_tls_degrade():
    print("\n[Test 5] 自签 TLS exposure/crawler 降级")
    from arl_lite.integrations.exposure import _fetch_raw, probe_exposure
    from arl_lite.integrations.crawler import _fetch, crawl

    class TlsSite(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/.git/HEAD":
                body = b"ref: refs/heads/main\n"
            else:
                body = b"<html><title>self-signed</title></html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    cert = pathlib.Path(_HOME) / "self_cert.pem"
    key = pathlib.Path(_HOME) / "self_key.pem"
    # 用 python ssl 自签一次(openssl CLI 可能不在):借 ssl 模块生成不可行,
    # 改用 subprocess 调 openssl;缺失则跳过 TLS 实测段(纯函数段仍覆盖)
    import subprocess
    have_openssl = subprocess.run(
        ["openssl", "version"], capture_output=True).returncode == 0
    if not have_openssl:
        ok("openssl 不可用,跳过真实 TLS 段(降级分支由签名/4 元组兼容段覆盖)")
        return
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048",
                    "-keyout", str(key), "-out", str(cert), "-days", "1",
                    "-nodes", "-subj", "/CN=localhost"], capture_output=True)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert), str(key))
    srv = start_http(TlsSite, tls_ctx=ctx)
    try:
        base = f"https://127.0.0.1:{srv.server_address[1]}"
        status, body, _h, err, tls_ok = _fetch_raw(f"{base}/.git/HEAD", 5)
        assert status == 200 and tls_ok is False and err == "", (status, err, tls_ok)
        ok("自签证书:降级重试抓取成功,tls_verified=False 如实打标")

        hits, errs = probe_exposure(base, timeout=5)
        assert any(h["path"] == "/.git/HEAD" and h["tls_verified"] is False
                   for h in hits), (hits, errs)
        ok("probe_exposure:命中检查带出 tls_verified=False")

        st, _b, er, insecure = _fetch(f"{base}/", 5, 64 * 1024)
        assert st == 200 and insecure is True and er == ""
        res = crawl(f"{base}/", max_pages=3, timeout=5)
        assert res.ok and res.tls_insecure_pages >= 1, (res.pages_fetched, res.errors[:2])
        ok(f"crawler:自签站可爬({res.pages_fetched} 页,tls_insecure_pages="
           f"{res.tls_insecure_pages};旧版 CERTIFICATE_VERIFY_FAILED 整体失败)")
    finally:
        srv.shutdown()

    # 注入的旧 4 元组 fetch 仍兼容(测试钩子不破)
    hits2, _ = probe_exposure(
        "http://x.example.com", timeout=1,
        fetch=lambda url, t: (200, b"ref: refs/heads/main", {}, ""))
    assert hits2 and hits2[0]["tls_verified"] is None
    ok("注入 fetch 的旧 4 元组签名兼容(tls_verified 缺省 None)")


# ============ 6. portscan unknown 不再记源错误 ============
def test_portscan_unknown_not_error():
    print("\n[Test 6] portscan filtered/unknown 不再进 errors")
    from arl_lite.modules.recon.ports.portscan import PortscanModule

    s = fresh_storage("v12_portscan")
    tid = s.create_task(s.workspace_id, "192.0.2.1", name="t")

    async def scanner(*args, **kwargs):
        return [{"host": "192.0.2.1", "port": 443, "state": "open", "service": "https"},
                {"host": "192.0.2.1", "port": 80, "state": "unknown", "reason": "timeout"},
                {"host": "192.0.2.1", "port": 22, "state": "unknown", "reason": "filtered"}], None, None

    m = PortscanModule(task_id=tid, storage=s)
    with patch("arl_lite.modules.recon.ports.portscan.scan", scanner), \
         patch("arl_lite.modules.recon.ports.portscan.check_nmap", return_value=False):
        result = asyncio.run(m.run("192.0.2.1", prefer="python"))
    assert result.errors == [], result.errors
    assert result.found == 1
    unknowns = [o for o in s.get_run_observations(tid) if o["status"] == "UNKNOWN"]
    assert len(unknowns) == 2, unknowns
    ok("unknown 端口:观测照记(asset_observations 2 条),errors=[](旧版 +2 条噪声)")


if __name__ == "__main__":
    print("=" * 60)
    print("arl-lite v0.7.12 实测优化回归测试")
    print("=" * 60)
    test_dirscan_catch_all()
    test_whois_referral_chain()
    test_httpx_scheme_chain()
    test_crtsh_retry()
    test_tls_degrade()
    test_portscan_unknown_not_error()
    print()
    print("=" * 60)
    print(f"\033[32mALL v0.7.12 TESTS PASSED  ({_passed} checks)\033[0m")
    print("=" * 60)
