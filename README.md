# arl-lite (Litehouse 轻灯塔)

> **Litehouse 轻灯塔** — 灯塔 ARL 资产侦察系统的**降级增强版** — 2G 内存友好、最低 128MB 可跑,CLI + TUI,单用户长期资产侦察

[![Version](https://img.shields.io/badge/version-0.7.16-blue)](pyproject.toml)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](pyproject.toml)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Zero Deps](https://img.shields.io/badge/pip_dependencies-0-green)](pyproject.toml)

## 这是什么

> 目标平台:**Linux**(2G 内存 VPS 场景;`--profile edge` 下 128MB 小机可跑)。TUI 需要 Unix 终端;CLI 各子命令在标准 Python 3.10+ 环境均可运行。外部工具(nmap/subfinder/nuclei)为可选依赖,按需安装。

ARL(灯塔 Asset Reconnaissance Lighthouse)是国内流行的红队资产侦察平台,功能强但资源消耗大(Web UI + MongoDB + 多 worker)。`arl-lite` 把它**重写**为:

- **2 GB 内存机器** 跑得动(`--profile edge` 压到 128MB,看门狗主动降速)
- **CLI + TUI**(不要 Web UI)
- **单用户长期资产侦察**(像 sysadmin 自己的工具)
- **零外部 pip 依赖**(PyPI 不可达环境也能跑)
- **全功能保留**:13 个 ARL 核心能力 + 1 个新增(关联分析)+ 7 个扩展(能力包/资源档位/HTML 报告升级)

## 特性

| 类别 | 能力 | 状态 |
|---|---|---|
| **数据源 (9)** | subfinder / crtsh / rapiddns / hackertarget / otx / dnsdumpster / virustotal / quake / fofa | ✓ |
| **侦察模块 (8)** | portscan (nmap+Python) / httpx_probe / fingerprint (2000+ 规则) / dns (自写) / whois / dirscan / nuclei / github | ✓ |
| **能力扩展 (4)** | crawler(同站爬虫+robots.txt 合规) / tls_cert(SAN 子域+到期检测) / takeover(子域接管双证据) / exposure(敏感路径 16 检查内容签名) | ✓ |
| **关联分析 (37 YAML 规则)** | 数据库暴露/管理面板/WordPress/Jenkins/Nacos/Redis/Elasticsearch/SNMP/VNC... | ✓ |
| **AI 集成 (5 边界 + 4 provider)** | ask / report / explain / suggest / fix × OpenAI/Anthropic/Google/Ollama | ✓ |
| **交互** | 14 菜单 TUI(含数据源健康度) / MCP stdio JSON-RPC 2.0 (4 工具) / 6 报告格式 + AI report | ✓ |
| **资源档位** | `--profile default/vps/edge`:同一套代码 2GB→128MB 自动收缩缓存/并发,内存看门狗先于系统 OOM 主动降速 | ✓ |
| **告警** | webhook (ntfy/Slack/通用) + 监控变更事件 + watch 持续模式 | ✓ |
| **性能** | bulk 批量入库(冷表 ~6000 行/s)/ 关联引擎 memoized / 爬虫层级并行 / FTS5 全文搜索 | ✓ |
| **3 态纪律** | `{ok, data, error}` — 失败源如实记录 | ✓ |
| **SIGTERM 优雅停止** | 1s 信号 → 1.26s 任务退出 | ✓ |
| **零假数据** | 失败 = `ok=False, error_type=network/rate_limit/auth` | ✓ |
| **零外部 pip 依赖** | 纯 stdlib,内存 35 MB,2G 机器直接跑 | ✓ |

## 架构 (v0.7.16)

```
arl-lite (Litehouse 轻灯塔)
├── arl_lite/
│   ├── brand.py                      # 品牌单点(NAME/BANNER,换名只动这里) ★ v0.7.9
│   ├── core/
│   │   ├── base_module.py            # BaseModule + 3 态 SourceResult/ModuleResult
│   │   ├── signal_handler.py         # SIGTERM 优雅停止
│   │   ├── task_runner.py            # TaskRunner(asyncio.gather 并发 + 档位注入)
│   │   ├── process.py                # 可取消子进程(terminate→kill,不留孤儿扫描器) ★ v0.7.10
│   │   ├── profiles.py               # 资源档位(default/vps/edge)           ★ v0.7.9
│   │   ├── resource_guard.py         # 内存看门狗(软水位 trim/硬顶拒启)     ★ v0.7.9
│   │   ├── fingerprint_engine.py     # AST 安全求值指纹匹配
│   │   ├── correlation_engine.py     # YAML 规则执行器(37 规则)
│   │   ├── monitor.py                # 监控 CRUD + 变更事件
│   │   ├── risk_score.py             # 风险画像(score + level)
│   │   └── watcher.py                # Watch 模式(持续监控 + 告警)        ★ v0.7
│   ├── db/
│   │   ├── schema.sql                # 14 表 + 4 视图 + 36 索引 + 9 触发器
│   │   └── storage.py                # upsert/diff/query/FTS5 + bulk_insert ★ v0.7
│   ├── integrations/                 # 9 数据源 + portscan + httpx_probe + dns_lookup
│   │                                 #   + whois + crawler + tls_info + takeover + exposure
│   ├── modules/
│   │   ├── recon/
│   │   │   ├── domains_hosts/        # 9 数据源 module + takeover / tls_cert ★ v0.7.9
│   │   │   ├── ports/                # portscan
│   │   │   ├── sites/                # httpx_probe / crawler                 ★ v0.7.9
│   │   │   ├── fingerprints/         # fingerprint
│   │   │   ├── dns/                  # dns / whois
│   │   │   ├── dirs/                 # dirscan / nuclei / exposure           ★ v0.7.9
│   │   │   └── github.py             # github 代码泄漏
│   │   └── analysis/
│   │       └── rules/                # 37 条 YAML 关联分析规则
│   ├── ai/                           # AI 集成(5 边界 + 4 provider)
│   ├── notify/                       # Webhook 通知(ntfy/Slack/通用) + store ★ v0.7
│   ├── mcp/                          # MCP stdio JSON-RPC 2.0
│   ├── fingerprints/                 # 2000+ 条指纹(内置 119 + ARL 库,MIT)
│   ├── tui/                          # 14 菜单 ANSI TUI(含数据源健康度)
│   ├── cli.py                        # 17 子命令(--profile 资源档位)
│   └── cli_report_html.py            # HTML 报告(源健康度/发现分布/资产明细)
├── benchmarks/
│   └── stress.py                     # 极限压测(RLIMIT_AS + 钉核 + 慢站)     ★ v0.7.9
├── tests/                            # 12 套件,全部离线可跑
└── docs/
    ├── PROJECT_PLAN.md               # 完整设计
    └── COMPETITOR_ANALYSIS.md        # 竞品分析(ARL/SpiderFoot 源码直读)
```

## 快速开始

### 安装

```bash
# 零依赖,直接拷走用
tar -xzf arl-lite-v0.7.9.tar.gz
cd arl-lite

# 或者 pip install -e . (但其实不需要,stdlib 就够)
```

### 跑一个任务

```bash
# 跑全部默认模块
arl-lite run -t example.com

# 选特定模块
arl-lite run -t example.com -m dns,whois,subfinder,crtsh,portscan
```

输出:
```
[+] workspace: default
[+] target: example.com
[+] modules: ['dns', 'whois', 'subfinder', 'crtsh', 'portscan']

[+] done in 6.6s
[+] found: 109

[i] source status:
    ✓ dns: 8 found in 1.5s
    ✓ whois: 12 found in 0.5s
    ✓ rapiddns: 3 found in 4.0s
    ✓ portscan: 92 found in 0.5s
    ✗ subfinder: not installed
    ✗ crtsh: 502 Bad Gateway
```

### 查询 / 搜索 / 关联分析

```bash
# 查所有 hosts
arl-lite query hosts

# FTS5 全文搜索(需要 table 位置参数)
arl-lite search sites "mysql"
arl-lite search findings "redis"

# 跑关联分析
arl-lite correlate -w default
  23 correlations, max risk 9
  - dev_port_public: 104.20.23.154:8080
  - snmp_public: 104.20.23.154:161
  - vnc_exposed: 104.20.23.154:5900

# 风险画像
arl-lite risk summary -w default
  total correlations: 23
  by level: medium=9, high=12, critical=2
```

### 导出报告 (5 格式)

```bash
# JSON / CSV / TSV / Markdown / HTML
arl-lite export -w default --format json -o report.json
arl-lite export -w default --format html -o report.html   # ★ 单文件 HTML
arl-lite export -w default --format markdown -o report.md
```

### 持续监控 + 告警 (v0.7)

```bash
# Webhook 配置(本地 dry-run)
arl-lite notify test --provider local --min-severity high

# 实际 webhook(ntfy / Slack / 自建)
arl-lite notify test \
    --provider ntfy \
    --url https://ntfy.sh/your-secret-topic \
    --min-severity critical

# Watch 持续监控
# notify test 只测试、不保存；先明确保存 watch 使用的配置
arl-lite notify set -w family-assets --provider ntfy --url https://ntfy.sh/your-secret-topic --min-severity critical
arl-lite watch add example.com -w family-assets --interval 3600 --modules dns,whois
arl-lite watch add foo.com --interval 7200
arl-lite watch list
arl-lite watch start -w family-assets
# 前台运行,Ctrl+C 停止;变更写入 asset_changes,`arl-lite monitor changes` 可查
```

### MCP (Model Context Protocol) 集成

```bash
# 启动 MCP server (stdio JSON-RPC 2.0)
arl-lite mcp -w default
```

4 个 tools:
- `query_assets` — 查 domains/hosts/ports/sites/findings/correlations/monitors
- `search_findings` — FTS5 全文搜索
- `get_risk` — top N 风险资产
- `run_correlate` — 跑关联分析(参数 min_risk/limit)

### AI 集成 (5 边界点)

```bash
# 配置 provider
arl-lite ai config set openai --api-key sk-... --model gpt-4o
arl-lite ai config set ollama --base-url http://localhost:11434

# 5 个 boundary commands
arl-lite ai ask "解释这个关联分析"
arl-lite ai report -w default
arl-lite ai explain --finding-id 123
arl-lite ai suggest --target example.com
arl-lite ai fix --rule-id dev_port_public
```

## 资源档位 (--profile)

同一套代码按机器内存档自动收缩 SQLite 缓存 / 并发 / 爬虫预算,配内存看门狗
(读 `/proc/self/status` 真实 RSS:超软水位主动清缓存,超硬顶拒启下一个模块并如实报错):

```bash
arl-lite run -t example.com --profile vps    # 512MB~1.5GB 小机器
arl-lite run -t example.com --profile edge   # 128MB 边缘小机
```

| 档位 | 面向 | SQLite cache/mmap | 端口并发 | 爬虫预算(页/并发) | nuclei 子进程 |
|---|---|---|---|---|---|
| `default` | ≥1.5GB(2G 设计基线) | 2MB / 64MB | 500 | 30 页 / 4 并发 | 默认跑 |
| `vps` | 512MB~1.5GB | 2MB / 16MB | 200 | 20 页 / 3 并发 | 默认跑 |
| `edge` | 128MB 小机 | 512KB / 关 | 100 | 10 页 / 2 并发 | 默认不跑 |

极限压测(`benchmarks/stress.py`,真实 RLIMIT_AS 地址空间上限 + CPU 钉 1 核,
本地 300ms 慢站模拟高延迟链路,全部真实计算与真实 IO):

- **1.5GB / 1 核**:`--scale 5`(50 万域名入库 + 10000 端口关联)全程 PASS,峰值 RSS < 400MB
- **128MB / 1 核(edge 档)**:10 万域名 / 2015 指纹 ×100 / 37 关联规则 / 慢网爬取全链路 PASS,
  峰值 RSS 38MB,地址空间 53MB

> 诚实声明:edge 档适配的是**能跑 CPython 的最小 Linux 设备**(树莓派 Zero /
> OpenWrt / 旧手机 Termux)。ESP32 这类 MicroPython 设备跑不了本项目依赖的
> CPython 标准库(sqlite3 / ssl / asyncio / html.parser 均不在 MicroPython 中)。

## 21 modules

```
$ arl-lite tools list
[i] 21 modules available:
  [recon/dirs]
    - dirscan      v0.5.0  目录/文件扫描(80+ 内置路径,启发式过滤)
    - exposure     v0.1.0  敏感路径暴露探测(16 条检查 × 内容签名验证,零状态码误报)
    - nuclei       v0.5.0  PoC 联动(nuclei binary + 20+ 内建模板 fallback)
  [recon/dns]
    - dns          v0.6.0  DNS 详细记录枚举(A/AAAA/NS/MX/TXT/SOA/CNAME)
    - whois        v0.6.0  WHOIS 域名注册信息(注册商/到期/状态/NS)
  [recon/domains-hosts]
    - crtsh        v0.1.0  通过 crt.sh 证书透明度日志查询子域
    - dnsdumpster  v0.2.0  通过 DNSDumpster 被动查询子域
    - fofa         v0.2.0  通过 FOFA 网络空间测绘被动查询子域(需要 API key + email)
    - hackertarget v0.2.0  通过 HackerTarget 被动查询子域
    - otx          v0.2.0  通过 AlienVault OTX 被动 DNS 查询子域
    - quake        v0.2.0  通过 360 Quake 被动查询子域(需要 API token)
    - rapiddns     v0.2.0  通过 RapidDNS 被动查询子域
    - subfinder    v0.1.0  通过 subfinder 枚举子域名(主动,聚合 30+ 被动源)
    - takeover     v0.1.0  子域名接管检测(CNAME 服务指纹 + NX 页签名双证据)
    - tls_cert     v0.1.0  TLS 证书情报(SAN 子域提取 + 过期/自签/到期检测)
    - virustotal   v0.2.0  通过 VirusTotal 被动查询子域(需要 API key)
  [recon/external]
    - github       v0.5.0  GitHub 代码泄漏监控
  [recon/fingerprints]
    - fingerprint  v0.7.1  对 HTTP 响应跑指纹库(2000+ 条,CMS/框架/设备识别)
  [recon/ports]
    - portscan     v0.2.0  端口扫描(nmap 优先,纯 Python fallback)
  [recon/sites]
    - crawler      v0.1.0  同站爬虫(预算爬取 + JS 接口路径 + 子域提取 + 登录页,robots.txt 合规)
    - httpx_probe  v0.2.0  HTTP 站点探活(标题/状态码/Server/技术栈)
```

## 性能

### 入库性能 (自 v0.7.1)

```
5000 行 add_domain(逐行 upsert,真实扫描路径):
  v0.7.0(每行新建连接): 58174 ms
  v0.7.1(线程内复用连接 + WAL synchronous=NORMAL): 9890 ms  ← 5.9x
另提供 bulk_insert 批量 API(同数据集 ~300 ms,供脚本导入用)
```

### 内存 (单任务)

```
RSS:  35 MB (跑全部 9 源 + 端口 + 站点)
适合: 2 GB 内存 VPS
```

### 并发

```
21 module 端到端: ~10-15s (受外部 API 限制)
单 module 单独跑: 0.5-4s
爬虫:层级并行抓取,33 页 × 300ms RTT 10.8s → 3.4s (3.1x)
```

### 极限压测 (v0.7.9,benchmarks/stress.py)

真实 RLIMIT_AS 地址空间上限 + CPU 钉 1 核 + 本地 300ms 慢站,五阶段
(50 万行入库 / 2015 指纹×100 / 37 关联规则 / 慢网爬取探测 / 全链路轮转):

```
default 档 1548MB/1核: PASS   峰值 RSS 68MB   (--scale 5 加压档也 PASS,<400MB)
vps      档 1548MB/1核: PASS   峰值 RSS 55MB
edge     档  128MB/1核: PASS   峰值 RSS 38MB(地址空间 53MB)
```

## 17 子命令

| Command | 功能 |
|---|---|
| `run` | 跑扫描任务(选 module / workspace) |
| `query` | 查资产(7 表) |
| `search` | FTS5 全文搜索 |
| `correlate` | 跑关联分析 |
| `monitor` | 监控 CRUD + 变更事件 |
| `risk` | 风险画像(summary / top) |
| `diff` | 真 diff(资产对比) |
| `export` | 导出(5 格式) |
| `workspace` | workspace 管理 |
| `stats` | 统计 |
| `tui` | 12 菜单交互终端 |
| `ai` | AI 集成(5 边界) |
| `notify` | Webhook 测试 / 配置 ★ v0.7 |
| `watch` | 持续监控 / watch 模式 ★ v0.7 |
| `tools` | 工具管理(check / list) |
| `mcp` | MCP stdio JSON-RPC 2.0 server |
| `version` | 版本 |

## 任务状态与退出码

`run` 的任务状态(可 `arl-lite query tasks` 查看)与进程退出码口径对齐:

| 场景 | task status | exit code |
|---|---|---|
| 全部源成功 | `DONE` | 0 |
| 部分源成功(脚本按 0 处理,details 看 `sources_failed` / `source_status` 表) | `DONE_PARTIAL` | 0 |
| 0 个源成功(全失败 / 模块全部未找到) | `FAILED` | 1 |
| 参数错误(空 modules / 拼错模块名 / workspace 不存在) | — | 2 |
| Ctrl+C / SIGTERM | `STOPPED` | 130 |

## 6 报告格式

| Format | 文件 | 用途 |
|---|---|---|
| `json` | `report.json` | 程序处理 / API |
| `table` | stdout | 终端查看 |
| `csv` | `report.csv` | Excel / 脚本 |
| `tsv` | `report.tsv` | 脚本处理 |
| `markdown` | `report.md` | 文档 / 报告 |
| `html` | `report.html` | 单文件 HTML(内嵌 CSS,无 JS)★ |

(另有 `arl-lite ai report` 命令独立生成 AI 分析报告)

## 5 关键纪律

1. **3 态返回**: `ok=True/False`, `data` / `error`, `error_type` 5 类分类
2. **真 diff**: UNIQUE 索引 + 实际查询对比,不用 `len()` 估计
3. **SIGTERM 优雅**: 信号 → task runner `request_stop()` → 1.26s 退出
4. **死源可见**: 失败的源明确标记 `ok=False + error_type`,不假装数据
5. **scope 授权**: 提示用户输入授权目标,log 记录

## 设计决策

### 为什么不 fork ARL / SpiderFoot?

- **License 风险**: 商业工具 / 协议限制
- **2G 内存不友好**: ARL MongoDB + 6 worker 起步 4 GB
- **过度工程**: Web UI / 多用户 / 队列对我们没用

### 为什么 SQLite + FTS5?

- 零外部依赖
- 足够小数据量(几千-几万资产)
- FTS5 全文搜索比 LIKE 快
- 单一文件备份简单

### 为什么自己写 DNS packet 解析?

- dnspython 装了也不能用(PyPI 不可达)
- DNS 协议不复杂,200 行 stdlib 搞定
- 含压缩指针支持

### 为什么 hand-rolled YAML parser?

- PyYAML 不能用
- 37 条规则都简单,支持 scalar/list/literal block 够用
- 不引 C 依赖

### 为什么 hand-rolled mini LLM client?

- LiteLLM 不能用
- 4 个 provider 协议不复杂,各 30 行 stdlib
- 完全控制 timeout / retry / error mapping

## v0.7.16:第五轮实测修复(5 项,状态清单 P2/P3)

- **hosts 死表激活**:`storage.add_host` 有定义但全仓库 0 调用者,stats
  hosts 恒 0、query hosts 永远为空。三个产出端接线:① task_runner 解析点
  (主动模块解析出的域名↔IP,含 www 回退目标);② portscan 解析点(域名
  取解析 IP,裸 IP 自记,CIDR 目标跳过——展开成员不是解析关系);③ dns
  模块 A/AAAA 记录(多记录取末条 upsert,逐记录关系仍留在 dns_a/dns_aaaa
  findings)。hosts 行存主解析,多 IP 细节仍在 ports/sites 各行
- **profile 预算检测**:只看 MemTotal 漏 cgroup 限额(宿主 8GB、容器限
  512MB 时按 8GB 选 default 必 OOM)与当前可用量(1.6GiB 总内存/400MB
  可用的机器按总量选 vps 仍偏激进)。预算 = min(MemTotal, cgroup
  memory.max[v2]/limit_in_bytes[v1], MemAvailable),三者读不到的跳过,
  全读不到 → default 兜底。容器/低可用机器自动落 edge
- **scope 白名单**:此前传什么扫什么,授权只靠 workspace 命名与日志。
  `--scope example.com,10.0.0.0/8` 或 `ARL_SCOPE` 环境变量(未指定 CLI
  时回落 env;两者都空则不校验并如实提示)。匹配:域名精确/子域后缀,
  IP 精确,CIDR 包含,IPv6;URL/host:port 归一到裸 host 再匹配;域名
  目标只对域名条目匹配(互不串)。出界目标拒扫:模块一个不跑,任务记
  FAILED 留审计,CLI exit 1。诚实声明:scope 是授权声明,不做 DNS/WHOIS
  归属判断
- **subfinder 限速 opt-in**:`ARL_SUBFINDER_RATE_LIMIT` 设定后透传
  subfinder `-rl`(请求/秒)。不默认开——旧版二进制不识别该旗标会进程
  失败,强制默认开等于把"工具缺失"和"配置错误"混在一起;非法/非正值
  忽略。httpx/portscan 并发已由 profile 档位约束
- **nuclei matcher 级去重**:findings 去重键是 target|finding_type|title,
  同模板同目标的多个 matcher 曾共用标题被合并成 1 条(实测 3 匹配入库
  1)。matcher-name 与模板名不同时追加进 title,3 匹配 → 3 条;同一
  matcher 的重复命中仍照常去重

回归:tests/test_v07_16.py(18 checks,全离线:monkeypatch + 本地
portscan 快扫)。

## v0.7.15:第四轮实测修复(3 项,v0.7.14 状态清单)

- **httpx 部分成功不再标源失败(修单源 exit 1)**:8443 黑洞端口超时会
  把"已探到 3 站点"的源标 FAILED,单 httpx 模块运行 exit 1。改为传输层
  不可达 = UNKNOWN 观测(`asset_observations`,与 portscan unknown 端口
  同口径)+ metadata `unreachable` 清单;有站点 = 成功源、errors 空 →
  任务 DONE/exit 0;全败才如实标失败(ARL-01 语义保留)。注:黑洞端口
  墙钟仍 ≈ 单次 timeout(v0.7.14 已裁到 ~10s,黑洞等不来响应是物理事实,
  本轮修的是"超时 ≠ 失败"的口径)
- **dirscan sites 表噪声清理**:findings 已滤但 sites 表仍存 405/401
  (pay.szlcsc.com 实测 3 条同尺寸 200 + 1 条 401)。改为:① sites 只存
  2xx/3xx 真实可达内容——405(WAF 方法噪声)不入库不出 finding,
  401/403 保留 "Path protected" info finding(可见性在 findings,不在
  sites);② 模板组过滤:≥3 条不同路径同一归一化指纹 = 同一张模板页,
  整组过滤(catch-all 基线漏网的兜底;同一文档多路径对侦察零增量),
  metadata 记 `template_group_filtered`/`sites_added`
- **nuclei 限速 env 覆盖**:`ARL_NUCLEI_RATE_LIMIT`/`ARL_NUCLEI_CONCURRENCY`
  可覆盖 -rl/-c 默认值(20/10;非法值回默认,0/负数钳到 1),与
  ARL_NUCLEI_TEMPLATES 同一约定——测试机不再需要本地补丁

**流式关联 10 万级取证**(一次性验证,不进套件):bulk_insert 100,000 行
12.9s,纯聚合规则流式评估 6.2s,`matched_count=100000`,规则成功——
v0.7.13 的 10,000 行上限对纯 count_min 规则确认彻底解除(带逐行过滤的
聚合规则保留显式失败语义不变)。

回归:tests/test_v07_15.py(12 checks,全离线:本地 live/黑洞双端口、
monkeypatch)。外部依赖项(whois/crt.sh 限流与 502、凭证类 fofa/otx/
quake/virustotal/github、14,633 全量模板、真实 AI/通知投递)不在本轮
代码范围,见已知限制。

## v0.7.14:第三轮实测修复(4 项,v0.7.13 45 资产实测反馈)

- **测试红灯 → 确定化**:test_resources.py 仍断言 `get_profile(None)` 恒等
  default,v0.7.13 自动档让断言依赖宿主机真实内存(8GB 开发机全绿、
  1.6GiB 测试机落 vps 红灯)。改为内存桩(8192/1536/512MB 三档边界 +
  读不到内存兜底 default),任何机器结果一致
- **根域无 A/AAAA → 主动模块回退 www**:iflydigital.com 根域无解析记录,
  主动模块全部 "No address associated with hostname",真实可访问的却是
  www.iflydigital.com。TaskRunner 在派发前统一解析一次:裸根域无 A/AAAA
  时,url/host/site 类主动模块改用 `www.<domain>`,被动情报模块(domain
  类)保持原目标(查询参数语义不受解析影响);替换如实留痕——聚合
  metadata `active_target_fallback`、CLI 收尾打印 target fallback、
  各模块结果 target 即回退值。都解析不了时原样返回,模块照旧报 resolve
  错误,不造假数据
- **子域 whois 必然失败 → 注册域回退**:whois 是根域级记录,查
  www.example.com 注册局回 "No match"。先按原目标查,无数据(非限流)
  自动剥到注册根域再试一次(二级 TLD 如 com.cn/co.jp 保 3 段);finding
  落在根域 + metadata `whois_fallback_root` 标注;限流页不回退(同一台
  服务器再打一发还是限流,省节流窗口);两次都无数据时报错注明
  "root fallback ... also no data"
- **httpx 黑洞端口尾部耗时 → 补发预算裁剪**:宽限竞速下黑洞端口墙钟
  仍是 grace + timeout(实测 8443 无响应 15.1s)。宽限期到期才补发的
  scheme 改用 `max(timeout/2, timeout - grace)` 预算——真实 web 服务远
  快于此必应答,黑洞端口等谁都没响应;链路墙钟收敛回 ≈ 单次 timeout
  (10s),快速失败路径不受影响(仍全额预算)

回归:tests/test_v07_14.py(24 checks,全离线:monkeypatch + 本地黑洞
socket/refused 端口/live HTTP 服务器)。

## v0.7.13:第二轮实测优化(9 项,v0.7.12 45 资产实测反馈)

- **P1 关联规则 10 万级漏检 → 流式评估**:纯聚合规则(count_min,无
  cross_ref/exclusion)不再一次性拉满 max_rows 行判截断,改 keyset 分页
  分块累计(5000 行/块),行数无上限(硬顶 100 万防病态循环,超限仍显式
  失败)。实测 12 万行内 subdomain_count_high 从"collect exceeds 10000-row"
  变为完整计数;带逐行过滤的聚合规则保留原上限语义。这条也顺带修掉
  risk top 的遗留 aggregate 泄漏源(规则失败 → 旧风险保留)
- **P1 exposed_path 仍 64 条 → 三级归一化基线 + 405 排除**:新增 nonce
  归一化 hash(时间戳/请求 ID/hex 令牌归一后比对,专治阿里云 WAF 动态
  405 页)+ 基线 3 条(容忍单条抖动)+ 近似模板组(≥2 条同 status 基线
  互异即动态模板,同 status + 长度近似判模板);405 不再 interesting
  (GET 探测的 405 是 WAF 方法级噪声);401/403 标题分档为 "Path
  protected"(不再统称 exposed),severity 仍为 info
- **P1 whois 40/45 失败 → 全局节流**:注册局按来源 IP 限速,45 资产并发
  查询整批撞限速页;查询间隔下限 1.2s,限速页退避 2s/4s 重试 2 次,
  错误信息区分 rate-limited / no usable data(关联 issue 全量数据可用性
  上限仍受注册局政策约束)
- **P1 httpx_probe 64% 失败 + 整轮 +21% → 宽限竞速**:v0.7.12 串行链是
  耗时回退主因;改为规范 scheme 先发、4s 宽限期内未决或快速失败才并行
  发兜底 scheme,墙钟 ≤ 宽限期 + 单次超时。另增老 TLS 放宽重试
  (TLS1.0/SECLEVEL=0,5 个 TLS version error 资产可探到,打标
  tls_verified=False)
- **crt.sh 20/45 失败 → 重试加深**:3 次 2/4/8s 退避(免费公共服务,
  高峰失败属外部依赖限制,只拉满"抖动自愈"窗口)
- **portscan 多 IP 302s → 并发扫**:同域名解析出的多 IP 并发扫(≤4),
  每主机内部端口并发不变
- **default 档位 OOM 风险 → 自动档**:未显式 --profile 时按总内存自动选
  (≥2GB default / ≥1GB vps / <1GB edge;读不到则 default)。实测
  1.6GiB/398MB 可用机器自动落 vps
- **ARL_NUCLEI_TEMPLATES 官方化**:自定义 nuclei 模板目录支持环境变量
  (config/kwargs 优先),不再需要本地补丁
- **risk top 口径**:target_type 为 workspace 老口径、遗留 JSON-dict 串
  的行同样不进逐资产 top 榜与 unique_targets 计数(历史行在规则失败时
  曾永挂 top 榜)

## v0.7.12:实测优化(6 项,单资产级实测反馈)

148 次运行零崩溃(RSS ~115MB / DB 9.8MB)后的第一轮纯优化,全部对齐实测数据:

- **P1 dirscan exposed_path 误报(237 条/41 high)→ catch-all 基线过滤**:
  扫描前并发探测 2 个随机不存在路径,响应指纹(status + body hash)与基线
  一致 = 统一模板页,不入 sites/不出 exposed_path finding(基线探测失败
  fail open 保持旧行为;动态模板退化为同 status + 长度近似匹配,不误杀
  其它 status)。实测 pay.szlcsc.com(全路径统一 69B JSON)与
  www.jlcgroup.cn(全路径同一 200/23682B)这类 catch-all 全部静默
- **whois 40× "no usable whois data" → referral 链跟进**:TLD 不在表里
  落到 IANA 时跟 `refer:`/`Whois Server:` 指针(IANA → 注册局 → 注册商,
  最深 3 跳),新跳字段优先、旧跳 NS/status 补缺;限速页退避 2s 同 server
  重试一次;错误信息带 tried 链路
- **httpx_probe 超时放大(单资产 81s)→ 规范 scheme 优先**:443/8443
  https 先试、其余端口 http 先试(5984 修正为 http,CouchDB 纯 HTTP),
  规范 scheme 命中 = 每端口单请求,只有网络级失败才兜底另一 scheme
  (旧版每端口 http+https 双发,非 TLS 服务上的 https 探测必吃满超时)
- **crt.sh 404/502(17 次)→ 退避重试**:404/429/5xx/超时按 1.5s/3s
  重试最多 2 次,非瞬态(403 等)与重试耗尽后的错误类型语义不变
- **自签 TLS 资产(exit 1)→ 降级抓取**:exposure/crawler 撞
  CERTIFICATE_VERIFY_FAILED 时降级为不校验重试一次并如实打标
  (exposure 命中带 `tls_verified=False` 且置信度 -20,crawler 计
  `tls_insecure_pages`;www.jlcsmt.com 这类全站自签资产从整体失败变为可测)
- **portscan filtered/unknown 记为源错误 → 只记观测**:unknown 仍写
  asset_observations(ARL-04 语义不变),不再进 errors 列表(观测 ≠ 错误)

回归:tests/test_v07_12.py(20 checks,全离线:本地 catch-all 服务器、
自签 TLS 服务器、monkeypatch)。

## v0.7.11:实测回归修复(13 项,容器实测反馈)

- **P1 MCP run_correlate 崩溃**:hits 非空时撞已删的 `target_type` 字段 →
  AttributeError;改返回 identity;phase5 补必命中回归用例
- **P2 关联评估上限漏检**:1000 行 → 默认 10000,规则可用 `max_rows` 覆盖;
  聚合规则 evidence 截到前 200 行(修掉 30 万行 JSON 塞单行的隐患)
- **P2 nuclei 启动 +45s**:关更新检查用 v3 正确旗标 `-disable-update-check`
  (v0.7.10 误删 v2 旗标后每次运行都联网检查更新)
- **P2 TUI 导出随容器消失**:JSON/HTML 改写 `~/.arl-lite/`(CWD 随
  `--rm` 销毁)
- **P3 一批**:github 报错显示格式化后 query(原为 `{target}` 字面量);
  `export --format table -o` 真正写文件(原 0 字节);CLI 下一步提示统一
  `arl-lite`(原为 `__main__.py`);`notify config set/show/clear` 支持 `-w`
  (与 `notify set` 一致,per-workspace 优先、全局 fallback);`watch stop`
  真停(stop 标记文件,运行中的 start ≤1s 优雅退出);OTX 文案纠正
  (匿名实测 403,支持 `OTX_API_KEY` 环境变量);workspace 级聚合伪目标
  (workspace@workspace)不再混进逐资产风险 top 榜;DNS A/AAAA evidence
  与 target 口径一致(CNAME 链末端另存 cname_chain);nuclei finding 的
  evidence 剔除整份模板 YAML、name 解析链补 matcher-name 兜底;dirscan
  404 不再入库(实测 117 条入库里 115 条是 404 噪声)

## v0.7.10:上游 6 个 issue 全部修复(ARL-01..06)

外部代码审查报告的 5 个实测代码缺陷 + 6 个上游未修 issue(PR#8-#13)在本版全部落地:

- **ARL-01 源失败语义**:SourceResult 三态 {ok, data, error};真 0 命中=成功,
  超时/进程错/解析错浮出,不再把故障伪装成"空结果成功"
- **ARL-02 取消落地**:Ctrl+C/stop 真正生效——子进程 terminate→kill 不留孤儿
  扫描器,任务标 STOPPED、CLI 返回 130,源记录 cancelled,teardown 必然执行
- **ARL-03 watch 配置持久化**:watch 列表按 workspace 隔离(workspace_dir/watch.json,
  历史全局文件迁移到 default);`notify set -w` 按 workspace 保存通知配置(不发送),
  watch start 优先取本 workspace 配置、回落全局 `notify config set`
- **ARL-04 逐轮观测日志**:asset_observations 逐轮记录 PRESENT/ABSENT/UNKNOWN;
  失败源 → 同目标同源旧观测置 UNKNOWN(测量失败≠资产消失);端口扫描
  refused=closed 证据、超时=UNKNOWN;watch 变更按轮次归因(task_id)
- **ARL-05 关联身份与生命周期**:关联目标身份按规则声明(auto/port/site/host/
  domain/workspace),端口 `tcp://[addr]:port` 区分协议;correlations 状态机
  active/resolved + correlation_history 逐轮快照;规则失败/截断不清空既有风险;
  workspace 隔离校验;30+ 内置规则带身份声明
- **ARL-06 关联 SQL 预算**:规则 SQL 硬预算(超时打断,LIMIT 截断检测),
  失败规则保留旧风险(ARL-05 语义);v0.7.9 已修的 _conn(sql_budget) 补 budget 校验
- **实测缺陷重做**:nuclei v3 旗标修正(-j 替代已失效的 -json,移除 -no-update-check,
  matched-at/matched_at 双解析);限速 -rl 20 -c 10 -no-interactsh;
  dirscan 并发硬上限 10

## 已知限制

- **found 口径**是各源的记录数求和(混合单位):dns 计记录数、whois 计字段
  数、portscan 计 open 端口——它反映"源活跃度",不是资产数;资产数看
  `stats`/`query` 各表
- **tls_cert found 只计 SAN 显式子域**:证书仅含通配符/根域时 found=0,
  行为正确(通配符给不出确定子域),非缺陷
- **whois 上限受注册局政策约束**:节流 + referral 链 + 限速重试 + 子域
  注册域回退后,部分 TLD(.cn 部分注册商、小众 TLD)仍可能无公开 whois
  或严格限速,错误信息按 rate-limited / no usable data 区分
- **www 回退只换主动模块的目标串**:根域无 A/AAAA 时 portscan/httpx/
  dirscan/exposure/crawler/fingerprint/tls_cert 用 `www.<domain>`,但
  子域枚举/证书透明度等被动源仍以原根域为准——若 www 是独立资产,其
  子域不会因此被动发现
- **crt.sh 高峰失败属外部服务**:重试预算 3 次 2/4/8s 拉满自愈窗口,
  长时间 502 无法在客户端根治
- **YAML 解析器**是手写的(支持 scalar/list/literal-block),复杂 YAML 可能解析失败
- **Nuclei fallback** 模板 22 个,不如社区 5000+ 模板,但纯 stdlib 跑得动;
  完整社区模板目录可用 `ARL_NUCLEI_TEMPLATES=/path/to/templates` 挂载
  (config/kwargs 的 templates 参数优先);限速可用
  `ARL_NUCLEI_RATE_LIMIT`/`ARL_NUCLEI_CONCURRENCY` 覆盖 -rl/-c(默认 20/10)
- **httpx 黑洞端口墙钟 ≈ 单次 timeout**:超时端口记 UNKNOWN 观测不标源
  失败,但等不来响应的等待时间无法在客户端消除
- **hosts 表存主解析**:域名多 IP 时 host 行 upsert 末条/首选,逐 IP 细节
  看 ports/sites 各行与 dns_a/dns_aaaa findings
- **scope 匹配是后缀/包含语义**:域名条目匹配精确或子域(`.example.com`
  结尾),不做 DNS/WHOIS 归属校验——授权边界由使用者声明
- **GitHub 搜索**无 token 时 60 req/h,有 token 5000 req/h
- **AI 集成**不持久化对话历史(每次 stateless)
- **批量入库**目前 6 表,其他表仍需逐行

## 测试覆盖

```
test_phase1.py          基础
test_phase2.py          集成 + 端到端(需网络)
test_phase3.py          关联/监控/调度/TUI/风险
test_phase4.py          AI 集成 + 24 bug regression
test_phase5.py          dirscan/nuclei/github/MCP
test_phase6.py          DNS/WHOIS/HTML 报告
test_phase7.py          bulk/notify/watcher           ★
test_fixes.py           外部审查确认项回归             ★ v0.7.8
test_capabilities.py    能力包 109 检查(爬虫/TLS/接管/暴露) ★ v0.7.9
test_resources.py       档位/看门狗/pragma/robots/品牌  ★ v0.7.9
test_arl_01.py          源失败三态语义                 ★ v0.7.10
test_arl_02.py          取消/并发契约                  ★ v0.7.10
test_arl_03.py          watch 配置持久化               ★ v0.7.10
test_arl_04.py          逐轮观测日志/watch 归因        ★ v0.7.10
test_arl_05.py          关联身份/生命周期/迁移         ★ v0.7.10
test_v07_12.py          catch-all 基线/whois 链/scheme/TLS 降级 ★ v0.7.12
test_v07_13.py          流式关联/归一化基线/节流/竞速/自动档   ★ v0.7.13
test_v07_14.py          www 回退/whois 注册域回退/黑洞裁剪     ★ v0.7.14
test_v07_15.py          httpx 观测口径/sites 噪声/nuclei env   ★ v0.7.15
test_v07_16.py          hosts 接线/scope 白名单/内存预算/限速/matcher ★ v0.7.16
test_edge.py            边界
test_concurrency.py     并发 + 隔离

22 套件全部通过(fails=0);bug audit history: 39 真 bug + 外部审查 ARL-01..06 全部修
```

## Roadmap (2026-09 调研结论)

结论:**继续投入本项目**。ARL 停更后的活跃后继(ARL-Next、nemo_go v3)全是 Web+MongoDB 重平台路线,"2GB 单机 / 零依赖 / CLI"生态位没有直接竞品。

值得借鉴的能力(按性价比排序):

1. **指纹库扩容**:从 ARL webapp.json(MIT,1917 条)导入,适配现有指纹引擎
2. **子域接管检测**:can-i-take-over-xyz 指纹表 + CNAME 链校验,纯 stdlib 约 150 行
3. **ksubdomain 接入**:主动子域枚举(无状态 UDP,低内存),沿用现有 subprocess 架构
4. **ASN/CDN 归属字段**:Team Cymru whois / ipinfo 免费接口,约 50-80 行
5. **preset 分层**(参考 reconftw):慢速/正常/全面三档工作流,纯配置层

不做:Web UI / 多用户平台化 / Mongo+Celery / Amass v4 / 嵌入 GPL 规则(Wappalyzer、OneForAll)。

## License

MIT

## 致谢

- [灯塔 ARL](https://github.com/AttackAllForks/ARL) — 设计参考
- [SpiderFoot](https://github.com/smicallef/spiderfoot) — 关联分析规则参考
- [ProjectDiscovery](https://github.com/projectdiscovery) — subfinder/nuclei
- [crt.sh](https://crt.sh/) — 证书透明度数据源
