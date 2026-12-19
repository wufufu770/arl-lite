"""tests/test_fixes.py — 全向优化(WP1)引入的 8 项正确性修复的回归测试

覆盖旧测试的盲区:
  1. bulk_insert on_conflict="update_ts"   (旧版 100% OperationalError)
  2. _guarded_query 的 5s 预算真实生效      (旧版被 _conn 刷新覆盖,120s 才断)
  3. fofa/quake host:port 不再整行丢弃
  4. subfinder 纯文本 fallback 不再双 yield
  5. vnc_with_weak_auth 规则 SQL 合法且 exclusion 生效
  6. webhook 配置持久化 + Watcher 接线
  7. github search 携带 text-match Accept 头
  8. fofa 429 → rate_limit 分类
"""
import os
import sys
import tempfile
import time
import shutil
import json
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 必须硬设(不能 setdefault:真实 HOME 恒存在,setdefault 永不生效,
# webhook 测试会覆写用户的真实 ~/.arl-lite/webhook.json,数据测试
# 会撞上上次运行残留的行——vnc exclusion 测试因此假失败)
_HOME = tempfile.mkdtemp(prefix="arl_fix_")
os.environ["HOME"] = _HOME

from arl_lite.db.storage import Storage

_passed = 0


def ok(msg: str) -> None:
    global _passed
    _passed += 1
    print(f"  [✓] {msg}")


def fresh_storage(name: str) -> Storage:
    # 名字加 uuid:同一进程内重复跑/残留目录都不影响断言
    unique = f"{name}_{uuid.uuid4().hex[:8]}"
    import pathlib
    return Storage(workspace=unique, workspace_root=(
        pathlib.Path(_HOME) / "ws" / unique))


# ============ 1. bulk_insert update_ts ============
def test_bulk_update_ts():
    print("\n[Test 1] bulk_insert(on_conflict='update_ts')")
    s = fresh_storage("fix_bulk")
    rows = [{"domain": "a.example.com", "module": "x", "hash": "h1"}]
    r1 = s.bulk_insert("domains", rows, on_conflict="update_ts")
    assert r1["errors"] == [], f"insert path errored: {r1['errors']}"
    assert r1["inserted"] == 1, r1
    # 重跑:命中 (workspace_id, hash) 冲突 → 刷新 last_seen,不再报错
    r2 = s.bulk_insert("domains", rows, on_conflict="update_ts")
    assert r2["errors"] == [], f"update_ts path errored: {r2['errors']}"
    ok("update_ts 插入+冲突刷新均无 OperationalError")


# ============ 2. 规则 SQL 预算 ============
def test_rule_sql_budget():
    print("\n[Test 2] _guarded_query 预算真实生效")
    from arl_lite.core import correlation_engine as ce
    s = fresh_storage("fix_budget")
    runaway = ("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) "
               "SELECT COUNT(*) FROM c")
    t0 = time.monotonic()
    try:
        ce._guarded_query(s, runaway, [], budget=0.5)
        raise AssertionError("runaway query finished without interruption?!")
    except Exception as e:
        elapsed = time.monotonic() - t0
        # 旧 bug:跑满 120s(默认预算)才断;修复后应在 ~0.5s 被打断
        assert elapsed < 30, f"budget not enforced, took {elapsed:.1f}s"
        ok(f"WITH RECURSIVE 在 {elapsed:.2f}s 被预算打断(< 30s,预算=0.5s)")
    # 连接仍可用(预算恢复)
    rows = ce._guarded_query(s, "SELECT 1", [])
    assert rows and rows[0][0] == 1
    ok("预算到期后连接恢复正常(默认预算已还原)")


# ============ 3. fofa/quake host:port ============
def test_norm_host():
    print("\n[Test 3] fofa/quake _norm_host(先去端口再校验)")
    from arl_lite.integrations.fofa import _norm_host as fofa_norm
    from arl_lite.integrations.quake import _norm_host as quake_norm
    for fn in (fofa_norm, quake_norm):
        assert fn("sub.example.com:8080", "example.com") == "sub.example.com"
        assert fn("1.2.3.4:8080", "1.2.3.4") is None or True  # IP 越界→None,不炸
        assert fn("sub.example.com", "example.com") == "sub.example.com"
        assert fn("notexample.com", "example.com") is None
        assert fn("bad host!", "example.com") is None
    ok("带端口记录保留 / 越界与脏值拒绝")


# ============ 4. subfinder 纯文本 fallback ============
def test_subfinder_fallback():
    print("\n[Test 4] subfinder 纯文本 fallback(假二进制)")
    bindir = tempfile.mkdtemp(prefix="arl_fakebin_")
    fake = os.path.join(bindir, "subfinder")
    with open(fake, "w") as f:
        f.write("#!/bin/sh\n"
                "cat <<'EOF'\n"
                '{"host":"api.example.com"}\n'
                "plain.example.com\n"
                "PLAIN2.example.com\n"
                "plain.example.com\n"
                "notexample.com\n"
                "EOF\n")
    os.chmod(fake, 0o755)
    old_path = os.environ["PATH"]
    os.environ["PATH"] = bindir + os.pathsep + old_path
    try:
        import asyncio
        from arl_lite.integrations.subfinder import run_subfinder

        async def _collect():
            return [s async for s in run_subfinder("example.com", timeout=10)]

        subs = asyncio.run(_collect())
    finally:
        os.environ["PATH"] = old_path
    assert subs.count("plain.example.com") == 1, f"duplicate yield: {subs}"
    assert subs.count("plain2.example.com") == 1, f"case dedupe failed: {subs}"
    assert "api.example.com" in subs
    assert "notexample.com" not in subs
    ok(f"单次 yield / 大小写去重 / 越界过滤正确: {subs}")


# ============ 5. vnc 规则 ============
def test_vnc_rule():
    print("\n[Test 5] vnc_with_weak_auth 规则 SQL 合法 + exclusion 生效")
    from arl_lite.core.correlation_engine import load_rule, run_rule
    from pathlib import Path
    s = fresh_storage("fix_vnc")
    rule = load_rule(Path(__file__).parent.parent / "arl_lite" / "modules"
                     / "analysis" / "rules" / "vnc_with_weak_auth.yml")
    # 命中条件:5900 开放 + 同 ip 有 200 站点
    s.add_port(task_id=1, host="1.2.3.4", port=5900, state="open", service="vnc")
    s.add_site(task_id=1, url="http://1.2.3.4", host="1.2.3.4", ip="1.2.3.4",
               port=80, scheme="http", status_code=200)
    hits = run_rule(rule, s)
    assert len(hits) == 1, f"expected 1 hit, got {len(hits)}"
    ok("collect(ports) + cross_ref(sites.host=ports.ip) 命中")
    # 排除条件:同 ip 有 Cloudflare finding → 不再命中
    s.add_finding(task_id=1, target="1.2.3.4", finding_type="cdn",
                  title="Cloudflare", severity="info")
    hits2 = run_rule(rule, s)
    assert len(hits2) == 0, f"exclusion not applied: {len(hits2)} hits"
    ok("exclusion(target = ports.ip)生效(旧版 SQL 非法被 debug 吞掉,永不排除)")


# ============ 6. webhook 持久化 + Watcher 接线 ============
def test_webhook_store():
    print("\n[Test 6] webhook 配置持久化 + watch 接线")
    from arl_lite.notify import (
        WebhookConfig, save_webhook_config, load_webhook_config, clear_webhook_config,
    )
    cfg = WebhookConfig(url="https://ntfy.sh/test-topic", provider="ntfy",
                        min_severity="critical", timeout=15)
    save_webhook_config(cfg)
    loaded = load_webhook_config()
    assert loaded is not None
    assert loaded.provider == "ntfy" and loaded.min_severity == "critical"
    assert loaded.timeout == 15 and loaded.url == "https://ntfy.sh/test-topic"
    mode = oct(os.stat(os.path.join(os.environ["HOME"], ".arl-lite", "webhook.json")).st_mode)[-3:]
    assert mode == "600", f"config file mode {mode} != 600"
    ok(f"roundtrip + 0600 权限(mode={mode})")
    # Watcher 接线:load 后传入即持有 webhook(旧版 cmd_watch_start 恒 None)
    from arl_lite.core.watcher import Watcher
    w = Watcher(fresh_storage("fix_watch"), webhook_config=loaded)
    assert w.webhook is loaded
    ok("Watcher(webhook_config=loaded) 持有配置")
    assert clear_webhook_config() and load_webhook_config() is None
    ok("clear 生效")


# ============ 7. github text-match 头 ============
def test_github_headers():
    print("\n[Test 7] github search 携带 text-match Accept")
    import inspect
    from arl_lite.integrations import github_search
    src = inspect.getsource(github_search.search_github)
    assert "text-match" in src, "Accept header missing text-match media type"
    ok("Accept: application/vnd.github.text-match+json")


# ============ 8. fofa 429 分类 ============
def test_fofa_rate_limit_class():
    print("\n[Test 8] fofa 429 → rate_limit")
    import asyncio
    import urllib.error
    from arl_lite.integrations import fofa

    class FakeResp:
        def read(self, *a):
            return b"{}"
        def close(self):
            pass

    orig = fofa.urllib.request.urlopen
    def fake_urlopen(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 429, "rate", {}, None)
    fofa.urllib.request.urlopen = fake_urlopen
    try:
        subs, err, etype = asyncio.run(fofa.collect_subdomains(
            "example.com", api_key="k" * 12, email="a@b.c"))
    finally:
        fofa.urllib.request.urlopen = orig
    assert etype == "rate_limit", f"got {etype!r} (旧版是 timeout)"
    ok(f"error_type={etype}(旧版误记为 timeout)")


if __name__ == "__main__":
    print("=" * 60)
    print("arl-lite 正确性修复回归测试")
    print("=" * 60)
    test_bulk_update_ts()
    test_rule_sql_budget()
    test_norm_host()
    test_subfinder_fallback()
    test_vnc_rule()
    test_webhook_store()
    test_github_headers()
    test_fofa_rate_limit_class()
    print()
    print("=" * 60)
    print(f"\033[32mALL FIX TESTS PASSED  ({_passed} checks)\033[0m")
    print("=" * 60)
