#!/usr/bin/env python3
"""Litehouse 极限压测 — 模拟受限环境下的真实工作负载(零假数据)。

自限手段(进程内生效,不是嘴上说说):
  --mem-mb N    resource.setrlimit(RLIMIT_AS) — 超出直接 MemoryError
  --pin-cpu     os.sched_setaffinity 钉到 1 核
  --profile P   Litehouse 资源档(default/vps/edge)控 SQLite 缓存与并发

压力阶段(全合成输入、真实计算与真实 IO,不碰外网):
  S1 存储风暴   bulk_insert 10 万域名 + 聚合查询
  S2 指纹风暴   2015 条规则 × 100 份最坏情况响应(50KB)
  S3 关联风暴   2000 端口/200 IP 全表跑 37 条关联规则
  S4 高延迟风暴 本地 300ms 慢速站点:爬虫预算爬取 + 16 条敏感路径探测
                (模拟高延迟/低带宽网络)
  S5 全链路轮转 fetch→指纹→入库→关联 × 20 轮(仿真扫描流水线)

判停:任一阶段 MemoryError/未捕获异常 = FAIL(如实打印在哪个阶段、
当时 RSS/VSZ);全部完成 = PASS,打印每阶段墙钟与峰值 RSS。

用法:
    python3 benchmarks/stress.py --mem-mb 1548 --pin-cpu --profile vps
    python3 benchmarks/stress.py --mem-mb 128  --pin-cpu --profile edge
"""
import argparse
import os
import resource
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

parser = argparse.ArgumentParser()
parser.add_argument("--mem-mb", type=int, default=None,
                    help="RLIMIT_AS 地址空间上限(MB);不设 = 不限")
parser.add_argument("--pin-cpu", action="store_true", help="钉 1 核")
parser.add_argument("--profile", default=None, choices=[None, "default", "vps", "edge"])
parser.add_argument("--scale", type=int, default=1,
                    help="行数放大器:S1/S3 按 N 倍加压(1.5GB 档压到痛用)")
args = parser.parse_args()

# glibc 每线程 malloc arena 会虚占 64MB 地址空间 ×N 线程,RLIMIT_AS 下直接爆。
# arena 数是 malloc 初始化时读的,只能 re-exec 自身注入(边缘设备同款手法)
if args.mem_mb and os.environ.get("MALLOC_ARENA_MAX") is None:
    _env = {**os.environ, "MALLOC_ARENA_MAX": "2"}
    os.execve(sys.executable, [sys.executable] + sys.argv, _env)

# 限址空间必须赶在重 import 之前
if args.mem_mb:
    resource.setrlimit(resource.RLIMIT_AS, (args.mem_mb * 1024 * 1024,) * 2)
    print(f"[limit] RLIMIT_AS = {args.mem_mb}MB")
if args.pin_cpu:
    os.sched_setaffinity(0, {0})
    print("[limit] CPU affinity = {0}(1 核)")
if args.mem_mb:
    # 线程栈默认 8MB 虚存/条;压到 512KB(爬虫/探测的 worker 栈深够用)
    threading.stack_size(512 * 1024)

from arl_lite.core.profiles import get_profile                      # noqa: E402
from arl_lite.core.resource_guard import rss_mb                     # noqa: E402
from arl_lite.db.storage import Storage                             # noqa: E402
from arl_lite.core import correlation_engine as ce                  # noqa: E402
from arl_lite.core.fingerprint_engine import match_all              # noqa: E402
from arl_lite.modules.recon.fingerprints.fingerprint import (       # noqa: E402
    load_all_fingerprints,
)
from arl_lite.integrations.crawler import crawl                     # noqa: E402
from arl_lite.integrations.exposure import probe_exposure           # noqa: E402

PROFILE = get_profile(args.profile)
import tempfile                                                      # noqa: E402
import uuid                                                          # noqa: E402

os.environ.setdefault("HOME", tempfile.mkdtemp(prefix="arl_stress_"))

STAGES: list[tuple[str, float, float]] = []  # (name, wall_s, peak_rss_mb)


def vsize_mb() -> float:
    try:
        with open("/proc/self/status", "rb") as f:
            for line in f:
                if line.startswith(b"VmSize:"):
                    return int(line.split()[1]) / 1024.0
    except (OSError, ValueError, IndexError):
        pass
    return 0.0


def stage(name: str, fn):
    """跑一个阶段:计时 + 峰值 RSS,MemoryError 如实上报并 FAIL"""
    before = rss_mb()
    t0 = time.perf_counter()
    try:
        detail = fn()
    except MemoryError as e:
        wall = time.perf_counter() - t0
        print(f"  ✗ {name}: MemoryError at {wall:.1f}s "
              f"(rss={rss_mb():.0f}MB vsize={vsize_mb():.0f}MB)")
        print(f"STRESS FAIL @ {name}")
        sys.exit(2)
    wall = time.perf_counter() - t0
    peak = max(rss_mb(), before)
    STAGES.append((name, wall, peak))
    print(f"  ✓ {name}: {wall:.1f}s  peak_rss={peak:.0f}MB  vsize={vsize_mb():.0f}MB"
          + (f"  ({detail})" if detail else ""))


# =========================
# 本地高延迟站点(S4/S5)
# =========================

class _SlowHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        time.sleep(0.3)  # 模拟高延迟链路
        body = (b"<html><head><title>Edge Box</title></head><body>"
                + b"<div>lorem ipsum dolor sit amet</div>" * 100
                + b"</body></html>")
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Server", "nginx")  # 真实响应头,给指纹轮次真命中
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


_server = ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
threading.Thread(target=_server.serve_forever, daemon=True).start()
SLOW = f"http://127.0.0.1:{_server.server_port}"
print(f"[env] profile={PROFILE.name} slow-site={SLOW} "
      f"rss={rss_mb():.0f}MB vsize={vsize_mb():.0f}MB")

storage = Storage(f"stress_{uuid.uuid4().hex[:8]}", tuning=PROFILE.storage_tuning())
TASK_ID = storage.create_task(storage.workspace_id, "stress.local")  # FK 需要


def s1_storage():
    n = 100_000 * args.scale
    rows = [{"domain": f"bulk{i}.stress.example.com", "module": "stress"}
            for i in range(n)]
    r = storage.bulk_insert("domains", rows, on_conflict="ignore")
    assert r["errors"] == [] and r["inserted"] == n, r
    return f"{r['inserted']} rows, {r['skipped']} skipped"


def s2_fingerprint():
    fps = load_all_fingerprints()
    body = ("<html><head><title>Router Admin</title></head><body>"
            + ("<div class='menu'>cisco asa nginx tomcat weblogic</div>" * 1000)
            + "</body></html>")  # ~55KB 最坏情况(规则高频命中 body 扫描)
    headers = {"Server": "nginx", "Content-Type": "text/html"}
    hits = 0
    for _ in range(100):
        hits += len(match_all(fps, headers, body, title="Router Admin", status=200))
    return f"{len(fps)} rules ×100, {hits} hits"


def s3_correlation():
    rows = []
    for ip_i in range(200 * args.scale):
        ip = f"10.90.{ip_i // 256}.{ip_i % 256}"
        for p in (21, 22, 80, 443, 3306, 6379, 3389, 8080, 8443, 9200):
            rows.append({"ip": ip, "port": p, "protocol": "tcp",
                         "state": "open", "service": "http", "module": "stress"})
    storage.bulk_insert("ports", rows, on_conflict="ignore")
    hits = ce.run_all_rules(storage, rules_override=None)
    return f"{len(hits)} hits"


def s4_slow_network():
    r = crawl(SLOW + "/", target_domain="127.0.0.1",
              max_pages=PROFILE.crawler_max_pages, timeout=10,
              concurrency=PROFILE.crawler_concurrency)
    hits, errs = probe_exposure(SLOW, timeout=10,
                                workers=PROFILE.exposure_workers)
    assert r.pages_fetched > 0
    return f"crawled={r.pages_fetched} exposure_probed=16"


def s5_pipeline():
    """仿真扫描流水线:抓取→指纹→入库→关联,20 轮"""
    fps = load_all_fingerprints()
    import urllib.request
    total_hits = 0
    for i in range(20):
        with urllib.request.urlopen(SLOW + "/", timeout=10) as resp:
            body = resp.read(PROFILE.fp_body_cap).decode("utf-8", errors="ignore")
            hdrs = {k: v for k, v in resp.headers.items()}
        total_hits += len(match_all(fps, hdrs, body, title="Edge Box", status=200))
        storage.add_site(task_id=TASK_ID, url=f"{SLOW}/round{i}", host="127.0.0.1",
                         ip="127.0.0.1", port=_server.server_port, scheme="http",
                         title="Edge Box", status_code=200)
    return f"20 rounds, {total_hits} fp hits"


print()
stage(f"S1 存储风暴({10 * args.scale} 万域名 bulk)", s1_storage)
stage("S2 指纹风暴(2015×100 最坏响应)", s2_fingerprint)
stage(f"S3 关联风暴({2000 * args.scale} 端口 × 37 规则)", s3_correlation)
stage("S4 高延迟风暴(300ms 慢站爬取+探测)", s4_slow_network)
stage("S5 全链路轮转(抓→纹→库 ×20)", s5_pipeline)

print()
print("STRESS PASS — 各阶段墙钟/峰值:")
for name, wall, peak in STAGES:
    print(f"  {name:36} {wall:7.1f}s  rss={peak:6.0f}MB")
print(f"  终态: rss={rss_mb():.0f}MB vsize={vsize_mb():.0f}MB "
      f"(RLIMIT_AS={args.mem_mb or '∞'}MB, cpu={'1' if args.pin_cpu else 'all'}, "
      f"profile={PROFILE.name})")
