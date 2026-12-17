#!/usr/bin/env python3
"""arl-lite 性能基准

测量三块核心开销(优化前后用同一脚本对比):
  1. db_write   — 逐行 upsert(add_domain × N)与批量路径
  2. fp_match   — 指纹库全量匹配(2015 条规则 × M 份响应)
  3. rss        — 匹配期间峰值 RSS

用法:
    python3 benchmarks/bench.py            # 全部
    python3 benchmarks/bench.py db         # 只 DB
    python3 benchmarks/bench.py fp         # 只指纹
"""
import os
import sys
import time
import tempfile
import resource

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def bench_db(n: int = 5000) -> dict:
    """逐行 upsert 吞吐(真实扫描路径:TaskRunner 循环 add_domain)"""
    os.environ["HOME"] = tempfile.mkdtemp(prefix="arl_bench_")
    from arl_lite.db.storage import Storage

    s = Storage(workspace="bench")
    domains = [f"host{i}.example.com" for i in range(n)]

    t0 = time.perf_counter()
    for d in domains:
        s.add_domain(task_id=1, domain=d, source="bench")
    dt_row = time.perf_counter() - t0

    # 重扫一遍(upsert 刷新路径)
    t0 = time.perf_counter()
    for d in domains:
        s.add_domain(task_id=2, domain=d, source="bench2")
    dt_row_rescan = time.perf_counter() - t0

    out = {
        "db_row_insert_per_sec": n / dt_row,
        "db_row_rescan_per_sec": n / dt_row_rescan,
        "db_rows": n,
    }

    # 批量路径(模块 bulk_insert 的真实用法:同一模块同形状行)
    t0 = time.perf_counter()
    r = s.bulk_insert("domains", [
        {"domain": f"bulk{i}.example.com", "module": "bench"} for i in range(n)
    ], on_conflict="ignore")
    dt_bulk = time.perf_counter() - t0
    assert r["errors"] == [] and r["inserted"] == n, r
    out["db_bulk_insert_per_sec"] = n / dt_bulk

    # 批量重扫(update_ts 路径)
    t0 = time.perf_counter()
    r = s.bulk_insert("domains", [
        {"domain": f"bulk{i}.example.com", "module": "bench"} for i in range(n)
    ], on_conflict="update_ts")
    dt_bulk_rescan = time.perf_counter() - t0
    assert r["errors"] == [], r
    out["db_bulk_rescan_per_sec"] = n / dt_bulk_rescan
    return out


def bench_fp(n_responses: int = 50) -> dict:
    """指纹全量匹配吞吐"""
    os.environ.setdefault("HOME", tempfile.mkdtemp(prefix="arl_bench_"))
    from arl_lite.modules.recon.fingerprints.fingerprint import load_all_fingerprints
    from arl_lite.core.fingerprint_engine import match_all

    fps = load_all_fingerprints()

    # 一份"典型"响应:中等 body + 常见 headers
    body = ("<html><head><title>Index of /</title></head><body>"
            + ("<div class='item'>lorem ipsum dolor sit amet</div>" * 200)
            + "</body></html>")
    headers = {
        "Server": "nginx/1.18.0",
        "Content-Type": "text/html; charset=utf-8",
        "X-Powered-By": "PHP/7.4.3",
        "Date": "Wed, 16 Dec 2026 03:14:15 GMT",
    }

    t0 = time.perf_counter()
    total_hits = 0
    for i in range(n_responses):
        total_hits += len(match_all(fps, headers, body, title="Index of /", status=200))
    dt = time.perf_counter() - t0

    return {
        "fp_rules": len(fps),
        "fp_responses": n_responses,
        "fp_match_per_sec": n_responses / dt,
        "fp_ms_per_response": dt * 1000 / n_responses,
        "fp_total_hits": total_hits,
        "rss_mb": rss_mb(),
    }


def main() -> None:
    what = sys.argv[1] if len(sys.argv) > 1 else "all"
    print(f"{'metric':30} {'value':>12}")
    print("-" * 44)
    if what in ("all", "fp"):
        for k, v in bench_fp().items():
            print(f"{k:30} {v:>12.2f}" if isinstance(v, float) else f"{k:30} {v:>12}")
    if what in ("all", "db"):
        for k, v in bench_db().items():
            print(f"{k:30} {v:>12.2f}" if isinstance(v, float) else f"{k:30} {v:>12}")


if __name__ == "__main__":
    main()
