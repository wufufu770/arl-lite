#!/usr/bin/env python3
"""能力包测试:WP8 爬虫 / WP9 TLS 证书情报 / WP10 子域接管 / WP11 敏感路径 / WP12 报告

纪律:纯函数单测零网络;网络类用本地确定性 http.server,不碰真实站点。
"""
import asyncio
import json
import os
import sys
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ["HOME"] = tempfile.mkdtemp(prefix="arl_cap_")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from arl_lite.integrations.crawler import (
    _clean_url, _LinkParser, extract_subdomains, crawl,
)

CHECKS = 0


def ok(cond, msg):
    global CHECKS
    if not cond:
        raise AssertionError(msg)
    CHECKS += 1
    print(f"  [ok] {msg}")


# =========================
# WP8 纯函数
# =========================
print("WP8 crawler: pure functions")

u, key = _clean_url("http://a.example.com/p?q=1#frag", "a.example.com")
ok(u == "http://a.example.com/p?q=1" and key == ("http", "a.example.com", "/p"),
   "query 保留在 URL、去重键丢 query/fragment")
ok(_clean_url("https://other.com/x", "a.example.com") is None, "跨站 URL 拒绝")
ok(_clean_url("javascript:void(0)", "a.com") is None, "javascript: 伪协议拒绝")
ok(_clean_url("mailto:a@b.com", "a.com") is None, "mailto: 拒绝")
ok(_clean_url("http://u:p@a.com/x", "a.com") is None, "带 userinfo 的 URL 拒绝")
ok(_clean_url("ftp://a.com/x", "a.com") is None, "非 http(s) scheme 拒绝")
u2, k2 = _clean_url("http://a.com:8080/x/", "a.com")
ok(k2 == ("http", "a.com", "/x"), "端口保留、尾斜杠归一")

subs = extract_subdomains(
    "host: api.example.com & a.b.example.com mail:x@mail.example.com "
    "evil: not.example.com.evil.net bare: EXAMPLE.COM upper: API2.Example.Com",
    "example.com",
)
ok("api.example.com" in subs and "a.b.example.com" in subs,
   "子域多级提取")
ok("mail.example.com" in subs, "邮箱域名部分提取")
ok("example.com" not in subs, "目标域本身不算发现")
ok("example.com.evil.net" not in subs and "not.example.com.evil.net" not in subs,
   "其他域的尾巴不误收")
ok("api2.example.com" in subs, "大小写归一")

p = _LinkParser("http://a.com/")
p.feed("""
<base href="http://a.com/base/">
<a href="one">rel</a><a href="/two">abs</a>
<script src="/app.js"></script><img src="/img.png"><iframe src="//b.com/f"></iframe>
<form action="/login"><input type="password"></form>
<title>  Hello Site </title>
""")
ok("http://a.com/base/one" in p.links and "http://a.com/two" in p.links,
   "<base href> 参与相对链接解析")
ok("http://a.com/app.js" in p.links and "http://a.com/img.png" in p.links,
   "script/img 资产链接提取")
ok("http://b.com/f" in p.links, "协议相对链接提取")
ok("http://a.com/login" in p.links, "form action 提取")
ok(p.title == "Hello Site", "title 提取")
ok(p.has_password_input, "密码表单标记")


# =========================
# WP8 集成:本地确定性站点
# =========================
PAGES = {
    "/": ("text/html", b'<html><head><title>Home</title></head><body>'
          b'<a href="/page2">p2</a><a href="/assets/app.js">js</a>'
          b'<a href="/dup?id=1">dup</a>'
          b'<a href="https://outside.example.net/x">out</a></body></html>'),
    "/page2": ("text/html", b'<html><head><title>Page2</title></head><body>'
               b'<a href="/">home</a><a href="/login">login</a>'
               b'<script>fetch(s3.example.com + "/api/v1/users")</script>'
               b'</body></html>'),
    "/assets/app.js": ("application/javascript",
                       b'var ep = "/api/v2/items";'
                       b'var host = "cdn.example.com";'
                       b'var other = "secret.example.org";'),
    "/login": ("text/html", b'<html><head><title>Login</title></head><body>'
               b'<form action="/do"><input type="password" name="pw"></form>'
               b'</body></html>'),
    "/big": ("text/html", b'<a href="/l1">..</a>' * 1),  # 深度链,测 max_depth
}
for i in range(1, 6):
    PAGES[f"/l{i}"] = ("text/html", f'<a href="/l{i+1}">next</a>'.encode())


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        entry = PAGES.get(path)
        if entry is None:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"not found")
            return
        ctype, body = entry
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # 静默测试日志
        pass


srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_port}"

print("WP8 crawler: integration (local deterministic site)")
r = crawl(f"{base}/", target_domain="example.com", max_pages=30, timeout=5)
urls = {p.url for p in r.pages}
status_map = {p.url: p.status for p in r.pages}
ok(len(r.pages) == 8, f"爬到 8 页(4 个 200 + 4 个 404 接口候选), got {sorted(urls)}")
ok(f"{base}/assets/app.js" in urls and f"{base}/login" in urls, "JS 资产与登录页入队并爬取")
ok(f"{base}/api/v1/users" in urls and status_map[f"{base}/api/v1/users"] == 404,
   "JS 接口路径作为候选探测,404 如实记录")
ok(f"{base}/outside.example.net/x" not in str(urls), "跨站链接不爬")
ok("/api/v1/users" in r.js_paths and "/api/v2/items" in r.js_paths,
   f"JS 接口路径提取, got {r.js_paths}")
ok("cdn.example.com" in r.subdomains and "s3.example.com" in r.subdomains,
   f"JS/HTML 子域提取, got {r.subdomains}")
ok("secret.example.org" not in r.subdomains, "范围外域不收")
ok(r.login_pages == [f"{base}/login"], "登录页发现")
titles = {p.url: p.title for p in r.pages}
ok(titles.get(f"{base}/") == "Home" and titles.get(f"{base}/login") == "Login",
   "页面 title 提取")
ok(r.errors == [], f"零错误, got {r.errors}")

# 预算硬顶:链式页面 /l1→/l5,max_pages=3 应恰爬 3 页
r2 = crawl(f"{base}/l1", target_domain="example.com", max_pages=3, timeout=5)
ok(r2.pages_fetched == 3, f"max_pages=3 硬顶, got {r2.pages_fetched}")

# 入口 URL 三态:坏 scheme / 不可达
r3 = crawl("ftp://127.0.0.1/x", target_domain="example.com")
ok(not r3.ok and r3.errors, "非 http(s) 入口:错误如实上报")
r4 = crawl(f"{base}/never404", target_domain="example.com", timeout=5)
ok(r4.pages_fetched == 1 and r4.pages_failed == 0 and len(r4.pages) == 1
   and r4.pages[0].status == 404, "404 页面:保留 status,不算 network 失败")

# 模块层:入库 + metadata
from arl_lite.db.storage import Storage
from arl_lite.modules.recon.sites.crawler import CrawlerModule

st = Storage(workspace=f"cap_wp8_{uuid.uuid4().hex[:8]}")
m = CrawlerModule(task_id=1, workspace_id=st.workspace_id, storage=st)
mr = asyncio.run(m.run(f"{base}/", max_pages=30, timeout=5,
                       target_domain="example.com"))
ok(mr.success and mr.found == 8, f"模块层 found=8(含 404 探测), got {mr.found}")
ok(mr.metadata["subdomains"] and mr.metadata["login_pages"], "metadata 携带子域/登录页")
domains = {row["domain"] for row in st.query("domains")}
ok("cdn.example.com" in domains and "s3.example.com" in domains,
   f"子域入库 domains 表, got {domains}")
sites = {row["url"] for row in st.query("sites")}
ok(f"{base}/login" in sites and len(sites) == 4,
   f"仅 200 页面入库 sites(4 个),404 接口候选不进表, got {sites}")
findings = [row for row in st.query("findings") if row["finding_type"] == "crawler_login"]
ok(len(findings) == 1 and findings[0]["severity"] == "medium", "登录页 finding 入库")
srv.shutdown()

print("WP8 ALL PASS")

# =========================
# WP9 TLS 证书情报
# =========================
print("WP9 tls_cert: pure functions")
from arl_lite.integrations.tls_info import (
    _parse_cert_dict, cert_findings, san_subdomains,
)

fake = {
    "subject": ((("commonName", "stg.example.com"),),
                (("organizationName", "Example"),)),
    "issuer": ((("commonName", "stg.example.com"),),
               (("organizationName", "Example"),)),
    "notBefore": "Jan  1 00:00:00 2026 GMT",
    "notAfter": "Apr  1 00:00:00 2026 GMT",  # 相对 2026-12-16 已过期
    "subjectAltName": (("DNS", "stg.example.com"), ("DNS", "vpn.example.com"),
                       ("DNS", "*.wild.example.com"), ("DNS", "other.net"),
                       ("DNS", "example.com"), ("IP Address", "10.0.0.1")),
}
parsed = _parse_cert_dict(fake)
ok(parsed["self_signed"] is True, "主题==签发者 → 自签判定")
ok(parsed["expired"] is True, "notAfter 早于当前 → 过期判定")
ok(parsed["days_left"] is not None and parsed["days_left"] < 0, "days_left 为负")
ok(set(san_subdomains(parsed, "example.com")) == {"stg.example.com", "vpn.example.com"},
   "SAN 子域:收 *.root,跳过通配符/IP/裸根/外域")

soon = dict(fake)
import time as _time
_na = _time.gmtime(_time.time() + 10 * 86400)
soon["notAfter"] = _time.strftime("%b %d %H:%M:%S %Y GMT", _na)
soon["notBefore"] = "Jan  1 00:00:00 2026 GMT"
parsed2 = _parse_cert_dict(soon)
ok(parsed2["expired"] is False and 0 <= parsed2["days_left"] <= 30, "10 天后到期:未过期 + days_left")
titles2 = {f["title"] for f in cert_findings(parsed2)}
ok("TLS 证书 30 天内到期" in titles2 and "TLS 证书为自签名" in titles2,
   f"到期+自签 finding 草稿, got {titles2}")

good = dict(fake)
good["issuer"] = ((("commonName", "Example CA G3"),),)
good["notAfter"] = _time.strftime("%b %d %H:%M:%S %Y GMT",
                                  _time.gmtime(_time.time() + 400 * 86400))
parsed3 = _parse_cert_dict(good)
ok(parsed3["self_signed"] is False and parsed3["expired"] is False, "CA 签发未过期:无异常")
ok(cert_findings(parsed3) == [], "正常证书零 finding")

print("WP9 tls_cert: integration (local self-signed TLS server)")
import ssl as _ssl
import subprocess as _sp

tmpdir = tempfile.mkdtemp(prefix="arl_cap_tls_")
CERT = os.path.join(tmpdir, "cert.pem")
KEY = os.path.join(tmpdir, "key.pem")
# -days 1:到期检测的纯逻辑已在上面的单测覆盖(notAfter 假数据),
# 这里打的是真实握手/自签/SAN 链路
sp = _sp.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
              "-keyout", KEY, "-out", CERT, "-days", "1",
              "-subj", "/CN=stg.certexample.com",
              "-addext", "subjectAltName=DNS:stg.certexample.com,DNS:vpn.certexample.com"],
             capture_output=True)
if sp.returncode == 0:
    ok(sp.returncode == 0, f"openssl 生成自签证书, stderr={sp.stderr[:120]!r}")

    tctx = _ssl.SSLContext(_ssl.PROTOCOL_TLS_SERVER)
    tctx.load_cert_chain(CERT, KEY)
    tsrv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    tsrv.socket = tctx.wrap_socket(tsrv.socket, server_side=True)
    threading.Thread(target=tsrv.serve_forever, daemon=True).start()
    tport = tsrv.server_port

    from arl_lite.integrations.tls_info import inspect_cert
    info, err, etype = inspect_cert("127.0.0.1", port=tport, timeout=5,
                                    sni="stg.certexample.com")
    ok(info is not None, f"自签证书握手取到情报, err={err}")
    if info:
        ok(info["self_signed"] is True, "真实握手:自签判定")
        ok("stg.certexample.com" in info["san"] and "vpn.certexample.com" in info["san"],
           f"真实握手 SAN 提取, got {info['san']}")
        ok(set(san_subdomains(info, "certexample.com")) ==
           {"stg.certexample.com", "vpn.certexample.com"}, "SAN → 子域候选")

    from arl_lite.modules.recon.domains_hosts.tls_cert import TLSCertModule
    st9 = Storage(workspace=f"cap_wp9_{uuid.uuid4().hex[:8]}")
    m9 = TLSCertModule(task_id=1, workspace_id=st9.workspace_id, storage=st9)
    # 按 IP 扫 + SNI:真实扫描里"证书名 ≠ 解析名"是常态
    mr9 = asyncio.run(m9.run("127.0.0.1", tls_port=tport, timeout=5,
                             sni="stg.certexample.com",
                             target_domain="certexample.com"))
    ok(mr9.success, f"模块层跑通, errors={mr9.errors}")
    ok(mr9.metadata["self_signed"] is True, "模块 metadata 自签")
    doms9 = {r["domain"] for r in st9.query("domains")}
    ok({"stg.certexample.com", "vpn.certexample.com"} <= doms9,
       f"SAN 子域入库, got {doms9}")
    finds9 = [r["title"] for r in st9.query("findings")]
    ok("TLS 证书为自签名" in finds9, f"自签 finding 入库, got {finds9}")
    tsrv.shutdown()
else:
    print("  [skip] openssl 不可用,跳过本地 TLS 握手集成测试")

# 3 态:非 TLS 端口(plain HTTP server)→ 真实错误上报
from arl_lite.integrations.tls_info import inspect_cert as _inspect
info_e, err_e, etype_e = _inspect("127.0.0.1", port=srv.server_port, timeout=5)
ok(info_e is None and err_e and etype_e == "network",
   f"对明文端口做 TLS 握手 → 三态错误({etype_e}: {err_e[:60]})")

# 3 态:连接不存在的端口
info_e2, err_e2, etype_e2 = _inspect("127.0.0.1", port=1, timeout=2)
ok(info_e2 is None and err_e2, "连接拒绝 → 三态错误")

print("WP9 ALL PASS")

# =========================
# WP10 子域名接管检测
# =========================
print("WP10 takeover: pure functions")
from arl_lite.integrations.takeover import (
    check_takeover, match_fingerprint, resolve_cname,
)

ok(match_fingerprint("user1.github.io")["service"] == "GitHub Pages",
   "CNAME 后缀 → 服务指纹")
ok(match_fingerprint("bucket.s3-website-us-east-1.amazonaws.com")["service"] == "AWS S3",
   "S3 website 后缀命中")
ok(match_fingerprint("safe.example.com") is None, "非指纹后缀不误配")
ok(match_fingerprint("evil.com.github.io.attacker.net") is None,
   "后缀必须真正结尾(attacker.net 不误配)")

res, err, et = check_takeover("victim.example.com", "user1.github.io",
                              fetch=lambda u, t: (
                                  404,
                                  "<html>There isn't a GitHub Pages site here.</html>",
                                  ""))
ok(res is not None and res["verdict"] == "vulnerable"
   and res["service"] == "GitHub Pages", "双证据命中 → vulnerable")
ok("There isn't a GitHub Pages site here" in res["evidence"], "evidence 含签名上下文")

res2, err2, _ = check_takeover("ok.example.com", "user1.github.io",
                               fetch=lambda u, t: (200, "<html>My Site</html>", ""))
ok(res2 is None and err2 == "", "CNAME 匹配但内容不符 → 不报")

res3, err3, et3 = check_takeover("down.example.com", "user1.github.io",
                                 fetch=lambda u, t: (0, "", "TimeoutError: x"))
ok(res3 is None and err3 and et3 == "network", "取页失败 → 三态不可判定")

res4, _, _ = check_takeover("x.example.com", "plain.example.com",
                            fetch=lambda u, t: (404, "There isn't a GitHub Pages site here.", ""))
ok(res4 is None, "页面签名命中但 CNAME 不指向服务 → 不报(防纯 404 误报)")

print("WP10 takeover: real CNAME resolution (local fake DNS)")
import socket as _sock
import struct as _struct
import time as _wp10_time


def _enc_name(name: str) -> bytes:
    out = b""
    for part in name.rstrip(".").split("."):
        out += bytes([len(part)]) + part.encode()
    return out + b"\x00"


# resolve_cname 永远发 CNAME 类型查询 → 假 DNS 按 qname 分路:
#   take.*  → CNAME victim1.github.io
#   noalias.* → NOERROR 空应答(无 CNAME)
def _fake_dns():
    s = _sock.socket(_sock.AF_INET, _sock.SOCK_DGRAM)
    s.bind(("127.0.0.1", 15399))
    while True:
        data, addr = s.recvfrom(4096)
        txid = _struct.unpack(">H", data[:2])[0]
        qname = data[12:data.rfind(b"\x00", 0, -4) + 1]
        if qname not in (_enc_name("take.example.com"), _enc_name("noalias.example.com")):
            continue  # 无关查询不回包
        if qname == _enc_name("noalias.example.com"):
            s.sendto(_struct.pack(">HHHHHH", txid, 0x8180, 1, 0, 0, 0)
                     + data[12:], addr)
            continue
        target_wire = _enc_name("victim1.github.io")
        an = (_struct.pack(">HHIH", 5, 1, 300, len(target_wire)) + target_wire)
        s.sendto(_struct.pack(">HHHHHH", txid, 0x8180, 1, 1, 0, 0)
                 + data[12:] + b"\xc0\x0c" + an, addr)


_dns_thread = threading.Thread(target=_fake_dns, daemon=True)
_dns_thread.start()
_wp10_time.sleep(0.2)

cname, err, et = resolve_cname("take.example.com", server="127.0.0.1:15399", timeout=3)
ok(cname == "victim1.github.io" and err == "", f"真实 CNAME 查询(假 DNS), got {cname}")
cname2, err2, et2 = resolve_cname("noalias.example.com", server="127.0.0.1:15399", timeout=3)
ok(cname2 is None and err2 == "", "无 CNAME 记录 → (None, 空错误) 合法状态")

print("WP10 takeover: module orchestration")
import arl_lite.modules.recon.domains_hosts.takeover as tk_mod

st10 = Storage(workspace=f"cap_wp10_{uuid.uuid4().hex[:8]}")
for d in ("take.example.com", "ok.example.com", "plain.example.com",
          "slow.example.com", "a.take.example.com"):
    st10.add_domain(task_id=1, domain=d, source="cap")

m10 = tk_mod.TakeoverModule(task_id=1, workspace_id=st10.workspace_id, storage=st10)


def _fake_fetch(url, timeout):
    # 精确匹配主机,防止 a.take.example.com 被子串误伤
    if url == "http://take.example.com/":
        return 404, "oops ... There isn't a GitHub Pages site here. ... bye", ""
    return 200, "<html>normal site</html>", ""


tk_mod.resolve_cname = lambda name, server="8.8.8.8", timeout=5.0: (
    ("victim1.github.io", "", "") if name.startswith(("take.example.com", "a.take."))
    else ((None, "", "") if "slow" not in name else (None, "timeout: no response", "network"))
)
tk_mod.check_takeover = lambda d, c, timeout=8.0, fetch=None: check_takeover(
    d, c, timeout, fetch=_fake_fetch)

mr10 = asyncio.run(m10.run("take.example.com", dns_server="127.0.0.1:15399", timeout=3))
ok(mr10.success and mr10.found == 1, f"恰好 1 个接管命中, got {mr10.found}")
ok(mr10.metadata["candidates"] == 5, f"候选 = 表内 4 + target 去重, got {mr10.metadata['candidates']}")
ok(mr10.metadata["cname_matched"].get("take.example.com") == "victim1.github.io"
   and mr10.metadata["cname_matched"].get("a.take.example.com") == "victim1.github.io"
   and "ok.example.com" not in mr10.metadata["cname_matched"],
   "cname_map: take/a.take 命中, ok/plain 无别名, slow 超时")
findings10 = [r for r in st10.query("findings")
              if r["finding_type"] == "subdomain_takeover"]
ok(len(findings10) == 1 and findings10[0]["severity"] == "high"
   and findings10[0]["target"] == "take.example.com",
   "接管 finding 入库(severity=high, target=受影响域)")
ok(findings10 and "victim1.github.io" in findings10[0]["description"]
   and "There isn't a GitHub Pages site here." in findings10[0]["description"],
   "finding 描述带 CNAME + 页面签名证据链")
ok("slow.example.com" in mr10.metadata["dns_errors"], "DNS 失败域如实进 metadata.dns_errors(不吞)")

print("WP10 ALL PASS")

# =========================
# WP11 敏感路径暴露探测
# =========================
print("WP11 exposure: verifiers (pure)")
from arl_lite.integrations.exposure import EXPOSURE_CHECKS, probe_exposure

SPA = b"<html><head><title>App</title></head><body><div id=root></div></body></html>"
for c in EXPOSURE_CHECKS:
    assert not c.verify(200, SPA, {}), f"SPA 全回退被误报: {c.path}"
ok(True, f"{len(EXPOSURE_CHECKS)} 条检查器对 SPA 回退页全部不误报")

V = {c.path: c.verify for c in EXPOSURE_CHECKS}
ok(V["/.git/HEAD"](200, b"ref: refs/heads/main\n", {}), ".git/HEAD 签名命中")
ok(V["/.git/HEAD"](200, b"<html>ref: refs/</html>", {}) is False, ".git/HEAD 对 HTML 壳不误报")
ok(V["/.git/config"](200, b"[core]\n\trepositoryformatversion = 0\n", {}), ".git/config 命中")
ok(V["/.env"](200, b"DB_PASSWORD=secret\nAPP_KEY=xyz\n", {}), ".env KEY= 行命中")
ok(V["/.env"](200, b"<html>we talk about A=B config</html>", {}) is False, ".env 对 HTML 壳不误报")
ok(V["/.env"](200, b"we talk about lowercase_key=1\n", {}) is False, ".env 小写键不算")
ok(V["/actuator"](200, b'{"_links":{"self":{"href":"http://x/actuator"}}}', {}), "actuator 命中")
ok(V["/actuator/env"](200, b'{"propertySources":[],"activeProfiles":[]}', {}), "actuator/env 命中")
ok(V["/swagger.json"](200, b'{"openapi":"3.0.1","paths":{}}', {}), "openapi JSON 命中")
ok(V["/swagger.json"](200, b'we talk about "swagger" in a blog post', {}) is False,
   "swagger 非开头的 JSON 不误报")
ok(V["/phpinfo.php"](200, b"phpinfo() ... PHP Version 8.1.2 ...", {}), "phpinfo 命中")
ok(V["/druid/index.html"](200, b"<title>Druid Stat Index</title>", {}), "druid 命中")
ok(V["/manager/html"](200, b"<h1>Apache Tomcat/9.0 Manager App</h1>", {}), "tomcat manager 命中")
ok(V["/.DS_Store"](200, b"\x00Bud1" + b"\x00" * 32, {}), ".DS_Store 魔数命中")
ok(V["/.svn/wc.db"](200, b"SQLite format 3\x00rest", {}), "svn wc.db SQLite 头命中")
ok(V["/server-status"](200, b"Apache Server Status for 10.0.0.1", {}), "server-status 命中")
ok(V["/metrics"](200, b"# HELP go_goroutines Number of goroutines.\n# TYPE go_goroutines gauge\n", {}),
   "prometheus metrics 命中")
ok(V["/graphql"](200, b"GET query missing.", {}), "graphql GET 探测命中")
ok(V["/debug/vars"](200, b'{"memstats":{},"cmdline":["/app"]}', {}), "go expvar 命中")

print("WP11 exposure: integration (local site with 3 real exposures)")
PAGES11 = {
    "/.git/HEAD": ("text/plain", b"ref: refs/heads/main\n"),
    "/.env": ("text/plain", b"DB_PASSWORD=secret\nAPP_KEY=xyz\n"),
    "/actuator": ("application/json",
                  b'{"_links":{"self":{"href":"http://t/actuator"}}}'),
}


class _Handler11(BaseHTTPRequestHandler):
    def do_GET(self):
        entry = PAGES11.get(self.path.split("?")[0])
        if entry is None:
            body = SPA  # 其余路径全部 SPA 回退(误报试金石)
            code = 200
        else:
            body, code = entry[1], 200
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


srv11 = ThreadingHTTPServer(("127.0.0.1", 0), _Handler11)
threading.Thread(target=srv11.serve_forever, daemon=True).start()
base11 = f"http://127.0.0.1:{srv11.server_port}"

hits, errs = probe_exposure(base11, timeout=5)
ok(len(hits) == 3, f"恰好 3 个签名验证命中(.git/.env/actuator), got {[h['path'] for h in hits]}")
ok({h["path"] for h in hits} == {"/.git/HEAD", "/.env", "/actuator"}, "命中路径正确")
ok(all("evidence" in h and h["evidence"] for h in hits), "每条命中带证据片段")
ok(errs == [], f"零网络错误, got {errs}")

from arl_lite.modules.recon.dirs.exposure import ExposureModule

st11 = Storage(workspace=f"cap_wp11_{uuid.uuid4().hex[:8]}")
m11 = ExposureModule(task_id=1, workspace_id=st11.workspace_id, storage=st11)
mr11 = asyncio.run(m11.run(base11, timeout=5))
ok(mr11.success and mr11.found == 3, f"模块层 3 命中, got {mr11.found}")
f11 = [r for r in st11.query("findings") if r["finding_type"] == "exposure"]
ok(len(f11) == 3 and all(r["severity"] == "high" for r in f11),
   "3 条 exposure finding 入库(high)")
srv11.shutdown()

# 网络级失败三态:整站不可达
hits_e, errs_e = probe_exposure("http://127.0.0.1:1", timeout=2)
ok(hits_e == [] and len(errs_e) >= 10, f"整站不可达:全检查错误留痕({len(errs_e)} 条)")

print("WP11 ALL PASS")

# =========================
# WP12 HTML 报告升级:数据源健康度 + 分布 + 明细 + XSS 纪律
# =========================
print("WP12 html report")
from arl_lite.cli_report_html import write_html_report

st12 = Storage(workspace=f"cap_wp12_{uuid.uuid4().hex[:8]}")
tid12 = st12.create_task(st12.workspace_id, target="cap.example.com", name="cap")
st12.add_domain(task_id=tid12, domain="<script>alert(1)</script>.example.com", source="x")
st12.add_site(task_id=tid12, url="http://evil.site/<img>", host="evil.site", ip=None,
              port=80, scheme="http", title="<b>bold</b> title", status_code=200)
st12.add_port(task_id=tid12, host="10.9.9.9", port=6379, state="open", service="redis")
st12.add_finding(task_id=tid12, target="10.9.9.9", finding_type="exposure",
                 title="Git 仓库暴露", severity="high", source="exposure")
st12.add_finding(task_id=tid12, target="sub.example.com", finding_type="subdomain_takeover",
                 title="疑似子域名接管", severity="high", source="takeover")
st12.record_source_status(task_id=tid12, source_name="crtsh", ok=True, found_count=42,
                          duration_seconds=1.5)
st12.record_source_status(task_id=tid12, source_name="crtsh", ok=True, found_count=10,
                          duration_seconds=0.5)
st12.record_source_status(task_id=tid12, source_name="fofa", ok=False, error_type="auth",
                          error_message="invalid token")

out12 = os.path.join(tempfile.mkdtemp(prefix="arl_cap_rep_"), "report.html")
path12 = write_html_report(st12, "cap_wp12", out12)
raw = path12.read_text(encoding="utf-8")

ok(path12.exists() and path12.stat().st_size > 2000, "报告文件生成")
ok("<script>alert(1)</script>" not in raw
   and "&lt;script&gt;alert(1)&lt;/script&gt;" in raw,
   "资产数据中的 HTML 全部转义(XSS 纪律)")
ok("&lt;b&gt;bold&lt;/b&gt; title" in raw, "site title 转义")
ok("数据源健康度" in raw and "crtsh" in raw and "fofa" in raw,
   "数据源健康度 section 渲染")
ok("100%" in raw and "0%" in raw, "成功率聚合(2 ok / 1 fail)")
ok("[auth] invalid token" in raw, "fofa 末次错误留痕")
ok("发现类型分布" in raw and "subdomain_takeover" in raw, "发现类型分布渲染")
ok("资产明细" in raw and "10.9.9.9:6379" in raw, "资产明细含开放端口")
ok("Git 仓库暴露" in raw and "疑似子域名接管" in raw and "exposure" in raw
   and "subdomain_takeover" in raw,
   "能力包新 finding(takeover/exposure)进入报告")

# 空库报告:不炸、section 齐全
st12e = Storage(workspace=f"cap_wp12e_{uuid.uuid4().hex[:8]}")
out12e = os.path.join(tempfile.mkdtemp(prefix="arl_cap_rep_"), "empty.html")
path12e = write_html_report(st12e, "cap_wp12e", out12e)
raw_e = path12e.read_text(encoding="utf-8")
ok(path12e.exists() and "资产概览" in raw_e and "数据源健康度" in raw_e
   and "资产明细" in raw_e, "空 workspace 报告完整渲染不炸")

print("WP12 ALL PASS")
print(f"CAPABILITIES ALL PASS ({CHECKS} checks)")




