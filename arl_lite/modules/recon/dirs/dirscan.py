"""arl_lite.modules.recon.dirs.dirscan

目录扫描 — 纯 stdlib HTTP,并发探测常见路径。

设计:
- 内置 80+ 路径 wordlist(常见后台/敏感文件/API/备份)
- 启发式过滤:基于 status_code + content_length + body 特征
- catch-all 基线过滤(v0.7.12):随机不存在路径的响应指纹命中 = 模板页噪声,
  不入 sites/不出 finding(此前 catch-all 站点曾一次产出 237 条误报)
- 并发:asyncio + semaphore
- 3 态返回:ok / data / error
- 无 pip 依赖,2G 内存友好
"""
from __future__ import annotations

import logging
import time

from ....core.base_module import BaseModule, ModuleResult
from ....integrations.dirscan import scan_paths

log = logging.getLogger("arl_lite.modules.dirscan")


# 80+ 常见路径(精选 — 不依赖 wordlist 文件,避免 IO)
DEFAULT_WORDLIST = [
    # 后台
    "admin", "admin.php", "admin/login", "admin/index", "administrator",
    "manager", "manage", "backend", "backoffice", "console",
    "cms", "wp-admin", "wp-login.php", "login", "logout", "user/login",
    "auth", "auth/login", "signin", "signup", "register",
    # API
    "api", "api/v1", "api/v2", "api/v3", "v1", "v2",
    "graphql", "swagger", "swagger-ui", "swagger.json", "swagger.yaml",
    "openapi.json", "openapi.yaml", "docs", "redoc",
    # 配置/管理
    "config", "config.json", "config.yaml", "config.yml", "config.php",
    "settings", "settings.json", "settings.xml",
    "status", "health", "healthz", "healthcheck", "ready", "readyz",
    "info", "info.php", "phpinfo.php", "test.php", "debug",
    "metrics", "prometheus", "actuator", "actuator/env",
    # 备份/敏感
    "backup", "backup.zip", "backup.tar.gz", "backup.sql", "backup.bak",
    "dump.sql", "db.sql", "database.sql",
    "old", "old.zip", "old.bak", "test", "test.php",
    ".git", ".git/HEAD", ".git/config", ".gitignore", ".env",
    ".htaccess", ".htpasswd", ".DS_Store",
    # 文档
    "robots.txt", "sitemap.xml", "humans.txt", "security.txt",
    "changelog.txt", "readme.md", "README.md", "LICENSE",
    "package.json", "composer.json", "Gemfile", "requirements.txt",
    # 错误/默认
    "404", "500", "503", "maintenance",
    # 业务
    "upload", "uploads", "files", "file", "download", "downloads",
    "static", "assets", "public", "resources", "media",
    "images", "img", "css", "js", "fonts",
    "data", "tmp", "temp", "cache", "log", "logs",
]


class DirscanModule(BaseModule):
    name = "dirscan"
    category = "recon/dirs"
    description = "目录/文件扫描(80+ 内置路径,启发式过滤)"
    input_type = "url"
    output_type = "site"
    required_tools = []
    author = "arl-lite"
    version = "0.5.0"

    async def run(self, target: str, **kwargs) -> ModuleResult:
        """扫描一个 URL

        Args:
            target: URL(必须含 scheme + host,例 http://x.com)
        """
        start = time.time()
        if not target.startswith("http://") and not target.startswith("https://"):
            target = f"http://{target}"

        timeout = int(kwargs.get("timeout", 10))
        # 目录爆破是高请求率操作:并发硬上限 10(外部审查建议),
        # 默认 30 对小站是 DoS 级压力;kwargs 显式传值也压到上限内
        concurrency = min(int(kwargs.get("concurrency", 10)), 10)
        wordlist = kwargs.get("wordlist") or DEFAULT_WORDLIST
        max_paths = int(kwargs.get("max_paths", len(wordlist)))
        paths = wordlist[:max_paths]

        try:
            results = await scan_paths(
                target, paths,
                timeout=timeout, concurrency=concurrency,
            )
        except Exception as e:
            log.exception(f"dirscan failed for {target}: {e}")
            return ModuleResult(
                success=False, target=target, found=0,
                duration_seconds=time.time() - start,
                sources=[],
                errors=[f"{type(e).__name__}: {e}"],
            )

        # 只入库有效响应:错误行(status=0/SSL 错)进 sites 表是脏数据;
        # 404 是目录扫描的预期阴性(实测 117 条入库里 115 条是 404,纯噪声),
        # 不入库;401/403 是"存在但受保护",保留
        valid = [r for r in results
                 if r.get("status", 0) and not r.get("error") and r["status"] != 404]

        # catch-all 过滤(v0.7.12):与随机不存在路径同指纹(status+body hash)
        # 的响应 = 统一模板页,不是真实暴露。实测 catch-all 站点曾凭
        # "非 404 即 interesting" 一次产出 237 条 exposed_path 误报(41 high)。
        # 基线探测失败时 integration 全标 False(fail open = 旧行为)。
        catch_all_rows = [r for r in valid if r.get("catch_all")]
        valid = [r for r in valid if not r.get("catch_all")]
        if catch_all_rows:
            log.info(f"dirscan {target}: filtered {len(catch_all_rows)} "
                     f"catch-all template responses (baseline match)")

        # 模板组过滤(v0.7.15 四轮实测 pay.szlcsc.com:基线漏网后仍剩
        # 3 条同尺寸 200 + 1 条 401 进 sites):≥3 条不同路径同一归一化
        # 指纹 = 同一张模板页(统一 WAF/登录/错误页)。同一文档多路径对
        # 侦察零增量,过滤不损失情报;单条/两条相似不动(真同页可存在)
        groups: dict[tuple, list[int]] = {}
        for i, r in enumerate(valid):
            nh = r.get("body_norm_hash") or ""
            if nh:
                groups.setdefault((r.get("status"), nh), []).append(i)
        tpl_ids = {i for idxs in groups.values() if len(idxs) >= 3 for i in idxs}
        template_group_rows = len(tpl_ids)
        if tpl_ids:
            valid = [r for i, r in enumerate(valid) if i not in tpl_ids]
            log.info(f"dirscan {target}: filtered {template_group_rows} "
                     f"template-group responses (>=3 paths same fingerprint)")

        # sites 只存真实可达内容(2xx/3xx):405(WAF 方法噪声)/401/403
        # 是保护响应,进 sites 是脏数据(四轮实测 sites 表混入 405/401);
        # 401/403 仍以 "Path protected" info finding 留痕,可见性在 findings
        site_rows = [r for r in valid if (r.get("status") or 0) < 400]

        # 端口从 target 实际取,别硬编码 80/443(自定义端口会记错)
        from urllib.parse import urlparse
        parsed = urlparse(target if "//" in target else f"http://{target}")
        scheme = parsed.scheme or "http"
        port = parsed.port or (443 if scheme == "https" else 80)
        host = parsed.hostname or target

        for r in site_rows:
            self.storage.add_site(
                task_id=self.task_id,
                url=r["url"],
                host=host,
                ip=None,
                port=port,
                scheme=scheme,
                title=r.get("title", ""),
                status_code=r.get("status"),
                tech=None,
                module=self.name,
                confidence=80,
            )

        # 把"有意思的"记为 finding(同样只看有效行);标题按状态分档:
        # 2xx/3xx 才叫 exposed,401/403 是"存在但受保护"(实测反馈:
        # 统一叫 exposed 容易把 WAF 403 误读成暴露)
        for r in valid:
            if r.get("interesting"):
                status = r.get("status")
                if status in (401, 403):
                    label = "Path protected"
                elif 300 <= status < 400:
                    label = "Path redirect"
                else:
                    label = "Path exposed"
                self.storage.add_finding(
                    task_id=self.task_id,
                    target=r["url"],
                    finding_type="exposed_path",
                    title=f"{label}: {r['path']}",
                    description=f"HTTP {r['status']}, len={r.get('length', 0)}",
                    evidence=f"path={r['path']} status={r['status']} size={r.get('length', 0)}",
                    severity=self._severity_for(r),
                )

        # 全部探测失败(目标死/SSL 错)如实报错,不伪装成功
        failed = [r for r in results if r.get("error") or not r.get("status", 0)]
        err_msg = f"{len(failed)}/{len(results)} paths failed" if failed and not valid else None

        sr = self.make_source_result(
            data=valid, source=self.name, start_time=start,
            error=err_msg, error_type="network" if err_msg else None,
        )
        return ModuleResult(
            success=sr.ok, target=target, found=len(valid),
            duration_seconds=time.time() - start,
            sources=[sr], errors=[err_msg] if err_msg else [],
            metadata={
                "scanned_paths": len(paths),
                "interesting": sum(1 for r in valid if r.get("interesting")),
                "catch_all_filtered": len(catch_all_rows),
                "template_group_filtered": template_group_rows,
                "sites_added": len(site_rows),
            }
        )

    def _severity_for(self, r: dict) -> str:
        """根据 status + path 决定 severity"""
        path = r.get("path", "").lower()
        if r.get("status") in (200, 201):
            # 敏感路径
            for kw in ("admin", "manager", "console", "config", "backup", ".git",
                       ".env", "htpasswd", "phpinfo", "swagger", "api"):
                if kw in path:
                    return "high"
            return "medium"
        if r.get("status") in (301, 302, 303, 307, 308):
            return "low"
        return "info"
