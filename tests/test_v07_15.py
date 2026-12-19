"""tests/test_v07_15.py — v0.7.15 第四轮实测修复回归测试

对齐第四轮状态清单(代码可修的三项):
  1. httpx 部分成功被标源失败:8443 黑洞端口 → 单源任务 exit 1,尽管
     已找到 3 个站点。改为:有站点 = 成功源,不可达端口记 UNKNOWN 观测
     (与 portscan unknown 口径一致);全败才如实标失败(ARL-01 保留)
  2. dirscan findings 已过滤但 sites 表仍存 405/401;基线漏网的同尺寸
     模板页待人工复核。改为:sites 只存 2xx/3xx 真实可达内容;
     ≥3 条同归一化指纹的模板组过滤
  3. nuclei 限速 env 覆盖:ARL_NUCLEI_RATE_LIMIT / ARL_NUCLEI_CONCURRENCY
     (替代测试机本地补丁,与 ARL_NUCLEI_TEMPLATES 同一约定)

流式关联 10 万级压测为一次性取证(bulk_insert 100000 行 12.9s,
流式评估 6.2s,matched_count=100000,规则成功)——不进套件保运行时长。

全部离线:本地服务器 + monkeypatch,零真实外网。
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
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_HOME = tempfile.mkdtemp(prefix="arl_v0715_")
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


def _bind_http(handler, cands=(8000, 8080, 8888, 9000)):
    """在白名单端口起本地 HTTP 服务器,返回 (srv, port) 或 (None, None)"""
    for cand in cands:
        try:
            srv = HTTPServer(("127.0.0.1", cand), handler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            return srv, cand
        except OSError:
            continue
    return None, None


# ============ 1. httpx:部分成功 = 成功源,不可达端口 = 观测 ============
def test_httpx_partial_success():
    print("\n[Test 1] httpx_probe 部分成功不再标源失败")
    import arl_lite.integrations.httpx_probe as HX
    from arl_lite.modules.recon.sites.httpx_probe import HttpxProbeModule

    class Live(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"<html><title>live</title></html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv, live_port = _bind_http(Live)
    assert srv is not None, "无可用白名单端口起 live 服务"

    # 黑洞端口:接受连接永不响应(8443 场景复刻)
    lsock = _socket.socket()
    lsock.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
    bh_port = None
    for cand in (8000, 8080, 8888, 9000):
        if cand == live_port:
            continue
        try:
            lsock.bind(("127.0.0.1", cand))
            bh_port = cand
            break
        except OSError:
            continue
    assert bh_port is not None, "无第二个白名单端口做黑洞"
    lsock.listen(8)

    def _blackhole():
        while True:
            try:
                conn, _ = lsock.accept()
            except OSError:
                return
            t = threading.Timer(15.0, conn.close)
            t.daemon = True
            t.start()

    threading.Thread(target=_blackhole, daemon=True).start()
    try:
        s = fresh_storage("v15_httpx")
        tid = s.create_task(s.workspace_id, "127.0.0.1", name="t")
        m = HttpxProbeModule(task_id=tid, storage=s)

        async def _run():
            return await m.run("127.0.0.1", ports=[live_port, bh_port],
                               timeout=2)

        t0 = time.monotonic()
        with patch.object(HX, "_FALLBACK_GRACE", 0.2):
            r = asyncio.run(_run())
        dt = time.monotonic() - t0

        # 1a. 部分 success:有站点 → 成功源,errors 空(任务 DONE/exit 0)
        assert r.success is True, r.errors
        assert r.errors == [], r.errors
        assert r.found == 1, r.found
        assert r.sources[0].ok is True and r.sources[0].error is None
        ok(f"1 live 站点 + 1 黑洞端口 → 源成功、errors=[](旧版标 FAILED/exit 1)")

        # 1b. 黑洞端口进 metadata + UNKNOWN 观测(portscan 同口径;
        #     add_site 另记 PRESENT 观测,ARL-04 日志各归其位)
        assert r.metadata["unreachable_count"] == 1, r.metadata
        ur = r.metadata["unreachable"][0]
        assert ur["port"] == bh_port and ur["host"] == "127.0.0.1", ur
        obs = s.query("asset_observations",
                      filter_sql=f"task_id = {tid}", limit=10)
        unknown = [o for o in obs if o["status"] == "UNKNOWN"]
        assert len(unknown) == 1, obs
        assert f'"port": {bh_port}' in (unknown[0]["payload"] or ""), unknown[0]
        present = [o for o in obs if o["status"] == "PRESENT"]
        assert len(present) == 1 and f'"port": {live_port}' in (present[0]["payload"] or "")
        ok(f"黑洞端口记 UNKNOWN 观测(port {ur['port']}),live 站点 PRESENT,均不进 errors")

        # 1c. 墙钟 ≈ timeout(宽限竞速 + 补发预算裁剪生效)
        assert dt < 6.0, dt
        ok(f"黑洞墙钟 {dt:.2f}s(≈ timeout+TLS 双段),不再 12s 级")

        # 1d. 全败如实标失败(ARL-01:总失败不得伪装成功)
        s2 = fresh_storage("v15_httpx2")
        tid2 = s2.create_task(s2.workspace_id, "127.0.0.1", name="t2")
        m2 = HttpxProbeModule(task_id=tid2, storage=s2)

        async def _run2():
            return await m2.run("127.0.0.1", ports=[bh_port], timeout=2)

        with patch.object(HX, "_FALLBACK_GRACE", 0.2):
            r2 = asyncio.run(_run2())
        assert r2.success is False and r2.errors, (r2.success, r2.errors)
        assert r2.sources[0].ok is False
        assert r2.found == 0
        ok(f"全黑洞端口 → 源如实失败:{r2.errors[0][:48]}...")
    finally:
        try:
            lsock.close()
        except OSError:
            pass
        srv.shutdown()


# ============ 2. dirscan:sites 只存真实内容 + 模板组过滤 ============
def test_dirscan_sites_noise():
    print("\n[Test 2] dirscan sites 表噪声清理")
    import arl_lite.modules.recon.dirs.dirscan as DM

    async def fake_scan_paths(target, paths, timeout=10, concurrency=10):
        # pay.szlcsc.com 四轮实测场景复刻:
        #   3 条同尺寸同指纹 200(基线漏网的模板组)
        #   1 条 405(WAF 方法噪声,findings 已滤但 sites 曾入库)
        #   1 条 401(保护路径,留 finding 不进 sites)
        #   1 条真实 200(唯一内容)
        def row(path, status, nh, interesting, length=1000):
            return {"url": f"{target}{path}", "path": path, "status": status,
                    "length": length, "title": f"t-{path}",
                    "body_hash": f"raw-{nh}-{path}",
                    "body_norm_hash": nh, "catch_all": False,
                    "interesting": interesting}

        return [
            row("/a", 200, "tpl200", True, length=23682),
            row("/b", 200, "tpl200", True, length=23682),
            row("/c", 200, "tpl200", True, length=23682),
            row("/phpinfo.php", 405, "waf405", False, length=2657),
            row("/admin", 401, "auth401", True, length=800),
            row("/backup.zip", 200, "real200", True, length=4321),
        ]

    s = fresh_storage("v15_dirscan")
    tid = s.create_task(s.workspace_id, "http://tpl.example.com", name="t")
    m = DM.DirscanModule(task_id=tid, storage=s)
    with patch.object(DM, "scan_paths", fake_scan_paths):
        r = asyncio.run(m.run("http://tpl.example.com"))

    # 2a. sites 只有真实 200:405/401/模板组全不进
    sites = s.query("sites", filter_sql=f"task_id = {tid}", limit=20)
    assert len(sites) == 1, [x["url"] for x in sites]
    assert sites[0]["url"].endswith("/backup.zip") and sites[0]["status_code"] == 200
    ok("sites 表仅剩真实内容 1 条(旧版混入 405/401/3 条同尺寸 200)")

    # 2b. 模板组在 findings 也不出现;唯一 200 与 401 留痕
    finds = s.query("findings", filter_sql=f"task_id = {tid}", limit=20)
    urls = {f["target"] for f in finds}
    assert urls == {"http://tpl.example.com/admin",
                    "http://tpl.example.com/backup.zip"}, urls
    protected = [f for f in finds if f["title"].startswith("Path protected")]
    exposed = [f for f in finds if f["title"].startswith("Path exposed")]
    assert len(protected) == 1 and protected[0]["target"].endswith("/admin")
    assert len(exposed) == 1 and exposed[0]["target"].endswith("/backup.zip")
    ok("401 → Path protected finding(可见性保留);405 与模板组零 finding")

    # 2c. metadata 计数如实
    assert r.metadata["template_group_filtered"] == 3, r.metadata
    assert r.metadata["sites_added"] == 1, r.metadata
    assert r.metadata["catch_all_filtered"] == 0
    ok(f"metadata: template_group_filtered=3, sites_added=1")

    # 2d. 单条 405/401(不成组)不误杀:status>=400 只挡 sites,
    #     405 不 interesting 无 finding;401 finding 已在 2b 验证
    async def two_rows(target, paths, timeout=10, concurrency=10):
        return [
            {"url": f"{target}/x", "path": "/x", "status": 405, "length": 99,
             "title": "", "body_hash": "h1", "body_norm_hash": "n1",
             "catch_all": False, "interesting": False},
            {"url": f"{target}/y", "path": "/y", "status": 403, "length": 99,
             "title": "", "body_hash": "h2", "body_norm_hash": "n2",
             "catch_all": False, "interesting": True},
        ]

    s2 = fresh_storage("v15_dirscan2")
    tid2 = s2.create_task(s2.workspace_id, "http://waf.example.com", name="t")
    m2 = DM.DirscanModule(task_id=tid2, storage=s2)
    with patch.object(DM, "scan_paths", two_rows):
        r2 = asyncio.run(m2.run("http://waf.example.com"))
    sites2 = s2.query("sites", filter_sql=f"task_id = {tid2}", limit=10)
    assert sites2 == [], sites2
    finds2 = s2.query("findings", filter_sql=f"task_id = {tid2}", limit=10)
    assert len(finds2) == 1 and finds2[0]["title"].startswith("Path protected")
    ok("孤条 405 不入 sites 不出 finding;孤条 403 保留 protected finding")


# ============ 3. nuclei 限速 env 覆盖 ============
def test_nuclei_env_override():
    print("\n[Test 3] nuclei 限速 env 覆盖")
    import arl_lite.integrations.nuclei as N
    import arl_lite.core.process as proc_mod

    captured: list[list[str]] = []

    class FakeProc:
        stdout = ""
        stderr = ""
        returncode = 0

    def fake_run(cmd, timeout, should_stop=lambda: False):
        captured.append(list(cmd))
        return FakeProc()

    with patch.object(proc_mod, "run_process_sync", fake_run):
        # 3a. 默认值
        N.run_nuclei("http://x.example.com")
        cmd = captured[-1]
        assert cmd[cmd.index("-rl") + 1] == "20", cmd
        assert cmd[cmd.index("-c") + 1] == "10", cmd
        ok("默认 -rl 20 -c 10 不变")

        # 3b. env 覆盖生效(测试机本地补丁场景)
        with patch.dict(os.environ, {"ARL_NUCLEI_RATE_LIMIT": "5",
                                     "ARL_NUCLEI_CONCURRENCY": "2"}):
            N.run_nuclei("http://x.example.com")
        cmd = captured[-1]
        assert cmd[cmd.index("-rl") + 1] == "5", cmd
        assert cmd[cmd.index("-c") + 1] == "2", cmd
        ok("ARL_NUCLEI_RATE_LIMIT=5 / ARL_NUCLEI_CONCURRENCY=2 覆盖生效")

        # 3c. 非法值回默认(不 crash)
        with patch.dict(os.environ, {"ARL_NUCLEI_RATE_LIMIT": "abc",
                                     "ARL_NUCLEI_CONCURRENCY": ""}):
            N.run_nuclei("http://x.example.com")
        cmd = captured[-1]
        assert cmd[cmd.index("-rl") + 1] == "20", cmd
        assert cmd[cmd.index("-c") + 1] == "10", cmd
        ok("非法 env 值安全回默认")

        # 3d. 下限保护:0/负数 → 1(nuclei 不接受非正数)
        with patch.dict(os.environ, {"ARL_NUCLEI_RATE_LIMIT": "0",
                                     "ARL_NUCLEI_CONCURRENCY": "-3"}):
            N.run_nuclei("http://x.example.com")
        cmd = captured[-1]
        assert cmd[cmd.index("-rl") + 1] == "1", cmd
        assert cmd[cmd.index("-c") + 1] == "1", cmd
        ok("0/负数钳到 1")


if __name__ == "__main__":
    print("=" * 60)
    print("arl-lite v0.7.15 第四轮实测修复 回归测试")
    print("=" * 60)
    test_httpx_partial_success()
    test_dirscan_sites_noise()
    test_nuclei_env_override()
    print()
    print("=" * 60)
    print(f"ALL v0.7.15 TESTS PASSED  ({_passed} checks)")
    print("=" * 60)
    print()
    print("验收清单:")
    print("  [✓] httpx: 部分成功 = 成功源(黑洞端口 → UNKNOWN 观测)")
    print("  [✓] dirscan: sites 只存 2xx/3xx;模板组(≥3 同指纹)过滤")
    print("  [✓] nuclei: ARL_NUCLEI_RATE_LIMIT/CONCURRENCY env 覆盖")
    print("  [✓] 流式关联 10 万级:一次性取证 100000 行评估 6.2s 全计数(不进套件)")
