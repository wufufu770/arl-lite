"""arl_lite.core.correlation_engine

关联分析执行器:跑 YAML 规则对资产做高危组合检测。

设计:
- 规则格式参考 modules/analysis/rules/ 下的 37 条现成规则
- 不用 PyYAML,自己解析(4 个核心字段够用)
- 3 个动作:collect / cross_ref / exclusion
- collect 命中 → cross_ref 必须存在 → exclusion 必须不存在 → headline 输出

纪律:
- SQL 注入防护:所有 SQL 通过 storage.query() 的白名单
- 规则失败不 crash,记录 skipped 原因
- 输出写入 correlations 表(已有 schema)
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

log = logging.getLogger("arl_lite.core.correlation_engine")


# =========================
# 数据结构
# =========================

@dataclass
class RuleAction:
    """规则中的一条 SQL 片段"""
    table: str           # 目标表
    where: str           # WHERE 子句(不含 WHERE 关键字)
    description: str = ""


@dataclass
class Rule:
    """一条关联分析规则"""
    name: str
    description: str
    risk: int  # 0-10
    tags: list[str] = field(default_factory=list)
    collect: list[RuleAction] = field(default_factory=list)
    cross_ref: list[RuleAction] = field(default_factory=list)
    exclusion: list[RuleAction] = field(default_factory=list)
    headline: str = ""
    advice: str = ""
    # 聚合型规则:collect 命中总数 >= count_min 时,整个 workspace 报一条
    # (而不是每个目标各报一条)。None = 普通逐目标规则
    count_min: int | None = None
    identity: str = "auto"  # auto / port / site / host / domain / workspace
    # 单条 collect action 的行数评估上限(v0.7.11 起规则可覆盖;
    # 默认 EVAL_ROW_LIMIT。超限 = 规则显式失败,保留旧风险不清空)
    # v0.7.13:纯聚合规则(count_min,无 cross_ref/exclusion)改走流式
    # 分块累计,不再受此上限约束(10 万级域名实测曾误判截断);本上限
    # 仍约束逐目标规则和带逐行过滤的聚合规则
    max_rows: int = 10000
    validation_errors: list[str] = field(default_factory=list)


@dataclass
class CorrelationHit:
    """规则一次命中"""
    rule_name: str
    risk: int
    target: dict  # 命中目标的字段(用于 headline 格式化)
    headline: str  # 格式化后的输出
    advice: str = ""
    tags: list[str] = field(default_factory=list)
    description: str = ""  # 规则描述(save_correlations 用,免去重复加载规则)
    matched_count: int = 1  # 该 hit 覆盖的资产数(聚合规则 = 全部命中数)
    evidence_preview: str | None = None  # 聚合规则的证据摘要 JSON(可选)
    identity: str = "auto"


class CorrelationEvaluation(list):
    """List-compatible hits with the provenance needed to resolve old results."""

    def __init__(self, storage):
        super().__init__()
        self.evaluated_run = uuid4().hex
        self.workspace_id = storage.workspace_id
        self.db_path = str(storage.db_path.resolve())
        self.successful_rules: set[str] = set()
        self.failed_rules: dict[str, str] = {}


# =========================
# 极简 YAML 解析(只支持本规则格式)
# =========================

# 缩进深度
LIST_KEYS = {"collect", "cross_ref", "exclusion", "tags"}
# 单条 collect action 的行数评估上限:超限 = 规则显式失败(结果缺失但
# 不崩溃,旧风险保留)。默认 10000(v0.7.10 的 1000 在真实数据量下漏检);
# 规则可用 max_rows 覆盖。行数爆炸由 SQL 预算(_guarded_query)兜底
EVAL_ROW_LIMIT = 10000
# 聚合规则(count_min)的 evidence_preview 行数上限:
# 全量 dump 会把十万行级 JSON 塞进单条 correlations 行
EVIDENCE_PREVIEW_CAP = 200

SCALAR_KEYS = {"name", "description", "risk", "headline", "advice", "count_min", "identity", "max_rows"}


def _unquote(s: str) -> str:
    """去掉字符串两端的引号(单/双)"""
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        return s[1:-1]
    return s


def _parse_flow_list(value: str) -> list[str]:
    """解析 YAML 行内列表 '[a, b, c]' → ['a', 'b', 'c'](不支持嵌套)"""
    inner = value[1:-1].strip()
    if not inner:
        return []
    return [_unquote(x) for x in inner.split(",") if _unquote(x)]


def _parse_yaml(text: str) -> Rule:
    lines = text.split("\n")
    rule = Rule(name="", description="", risk=0)
    current_list: list | None = None
    current_list_key: str | None = None  # current_list 属于哪个字段(tags 需特殊处理)
    current_action: dict | None = None
    pending_key: str | None = None  # 收集多行 scalar
    pending_value: list[str] = []

    def flush_scalar():
        nonlocal pending_key, pending_value
        if pending_key is not None:
            v = "\n".join(pending_value).rstrip()
            if pending_key == "risk":
                # 风险值兜底:失败用 0 + 警告(不让 parse 抛)
                try:
                    parsed = int(v.strip())
                except (ValueError, TypeError):
                    log.warning(f"rule risk value {v!r} not int, default 0")
                    parsed = 0
                # 截到合法范围 0-10
                rule.risk = max(0, min(10, parsed))
            elif pending_key == "name":
                rule.name = v.strip()
            elif pending_key == "description":
                rule.description = v.strip()
            elif pending_key == "headline":
                rule.headline = v.strip()
            elif pending_key == "advice":
                rule.advice = v
            elif pending_key == "identity":
                rule.identity = v.strip()
            elif pending_key == "count_min":
                try:
                    rule.count_min = int(v.strip())
                except ValueError:
                    rule.validation_errors.append("invalid count_min")
            elif pending_key == "max_rows":
                try:
                    rule.max_rows = max(1, int(v.strip()))
                except ValueError:
                    rule.validation_errors.append("invalid max_rows")
            pending_key = None
            pending_value = []

    def flush_action():
        nonlocal current_action
        if current_action is not None and current_list is not None:
            if "table" in current_action and "where" in current_action:
                current_list.append(RuleAction(**current_action))
            else:
                # 缺 table/where 的项直接丢会静默损规则,必须留痕
                log.warning(f"rule '{rule.name}' list item missing table/where, skipped: {current_action}")
                rule.validation_errors.append("action missing table/where")
            current_action = None

    i = 0
    while i < len(lines):
        line = lines[i]
        # 跳过空行和注释
        if not line.strip() or line.strip().startswith("#"):
            i += 1
            continue
        # 计算缩进
        indent = len(line) - len(line.lstrip())
        stripped = line.strip()

        if indent == 0 and ":" in stripped:
            # 顶层 key
            flush_scalar()
            flush_action()
            current_list = None
            current_list_key = None
            key, _, value = stripped.partition(":")
            key = key.strip()
            value = value.strip()
            if key in SCALAR_KEYS:
                if value and value not in ("|", ">"):
                    # 单行值(去引号)
                    unquoted = _unquote(value)
                    if key == "risk":
                        # 风险值兜底
                        try:
                            parsed = int(unquoted)
                        except (ValueError, TypeError):
                            log.warning(f"rule risk value {unquoted!r} not int, default 0")
                            parsed = 0
                        rule.risk = max(0, min(10, parsed))
                    elif key == "count_min":
                        try:
                            rule.count_min = int(unquoted)
                        except (ValueError, TypeError):
                            log.warning(f"rule count_min value {unquoted!r} not int, ignored")
                            rule.validation_errors.append("invalid count_min")
                    elif key == "max_rows":
                        try:
                            rule.max_rows = max(1, int(unquoted))
                        except (ValueError, TypeError):
                            log.warning(f"rule max_rows value {unquoted!r} not int, ignored")
                            rule.validation_errors.append("invalid max_rows")
                    else:
                        setattr(rule, key, unquoted)
                else:
                    # 多行 scalar(literal | 或 folded >)
                    pending_key = key
                    pending_value = []
            elif key in LIST_KEYS:
                if value.startswith("[") and value.endswith("]"):
                    # 行内列表(现有 37 条规则的 tags 全是这个形式)
                    if key == "tags":
                        rule.tags.extend(_parse_flow_list(value))
                    else:
                        log.warning(f"flow-style list not supported for '{key}', ignored")
                        if value != "[]":
                            rule.validation_errors.append(f"unsupported {key} list")
                else:
                    current_list = getattr(rule, key)
                    current_list_key = key
            else:
                log.warning(f"unknown top-level key: {key}")
                pending_key = None
                pending_value = []
        elif pending_key is not None and indent >= 2:
            # 收集多行 scalar 的内容
            pending_value.append(line.lstrip())
        elif indent >= 2 and current_list is not None and stripped.startswith("- "):
            # 列表项
            flush_action()
            item = stripped[2:].strip()
            if current_list_key == "tags":
                # tags 是标量列表,不是 RuleAction 列表
                rule.tags.append(_unquote(item))
            else:
                current_action = {}
                if ":" in item:
                    k, _, v = item.partition(":")
                    current_action[k.strip()] = _unquote(v.strip())
        elif indent >= 4 and current_action is not None and ":" in stripped:
            # 列表项的子字段
            k, _, v = stripped.partition(":")
            current_action[k.strip()] = _unquote(v.strip())
        else:
            rule.validation_errors.append(f"unrecognized rule line: {stripped}")
        i += 1
    flush_scalar()
    flush_action()
    return rule


def load_rule(path: Path) -> Rule:
    """从 .yml 文件加载单条规则

    utf-8-sig 兼容 Windows 编辑器留下的 BOM(BOM 会让首行 key 变 '\\ufeffname',
    规则静默死亡)。解析后强校验 name/collect:规则文件写错必须显式报错,
    静默 0 命中对检测工具是最危险的失败模式。
    """
    text = path.read_text(encoding="utf-8-sig")
    rule = _parse_yaml(text)
    if not rule.name:
        raise ValueError(f"rule {path.name}: missing 'name'")
    if not rule.collect:
        raise ValueError(f"rule {path.name}: missing/empty 'collect' (bad indent? tabs? '-table:' without space?)")
    _validate_rule(rule)
    return rule


def load_all_rules(rules_dir: str | Path) -> list[Rule]:
    """加载目录下所有 .yml 规则"""
    p = Path(rules_dir)
    if not p.exists():
        log.warning(f"rules dir not found: {p}")
        return []
    rules = []
    for f in sorted(p.glob("*.yml")):
        try:
            rules.append(load_rule(f))
        except Exception as e:
            log.error(f"failed to load rule {f.name}: {e}")
    log.info(f"loaded {len(rules)} correlation rules from {p}")
    return rules


# =========================
# 执行器
# =========================

ALLOWED_TABLES = {"domains", "hosts", "ports", "sites", "findings"}

# 规则 where 片段的执行预算。check_filter_sql 只拦写操作,拦不住
# `WITH RECURSIVE` 无限递归这类只读查询——那条 SQL 会在 C 层死循环,
# 连 SIGALRM 都打不断,进程只能 SIGKILL。连接本身有常驻 120s 兜底预算,
# 这里把规则 SQL 收紧到 5s。
_RULE_SQL_BUDGET_SECONDS = 5.0


def _guarded_query(storage, sql: str, params: list, budget: float = _RULE_SQL_BUDGET_SECONDS) -> list:
    """在 storage 的当前连接上执行带预算的查询

    预算经 _conn(sql_budget=...) 在进入上下文时设置——旧写法"先设
    deadline 再进 _conn()"会被 _conn 的无条件刷新覆盖,预算从未生效
    (实测 WITH RECURSIVE 跑满 120s 才被打断;ARL-06,与 PR#8 同结论)。
    """
    if budget <= 0:
        raise ValueError("query budget must be positive")
    with storage._conn(sql_budget=budget) as conn:
        return conn.execute(sql, params).fetchall()


@lru_cache(maxsize=512)
def _placeholder_patterns(where: str) -> tuple[tuple[str, "re.Pattern[str]"], ...]:
    """解析 where 里实际出现的 `X.key` 占位符,预编译对应模式

    每 target × 全键 re.compile/re.escape 是旧实现的隐形热点(千目标
    规则 = 数万次重编译);where 文本不变,按文本缓存一次编译终身受用。
    只保留 where 里出现的键:其余键的模式代入必然空转。
    """
    keys: list[str] = []
    for m in re.finditer(r"\b\w+\.(\w+)\b", where):
        k = m.group(1)
        if k not in keys:
            keys.append(k)
    return tuple(
        (k, re.compile(rf"\b\w+\.{re.escape(k)}\b")) for k in keys
    )


def _resolve_where(where: str, target: dict) -> str:
    """占位符替换:把 SQL 中的 `ports.ip` 替换为 target 的实际值

    用 lambda 返回替换串,避免值里的反斜杠被当成 re 模板转义
    (re.PatternError 会让整条规则静默 0 命中)。
    """
    for key, pat in _placeholder_patterns(where):
        if key not in target:
            continue
        val_str = str(target[key]).replace("'", "''")
        where = pat.sub(lambda m, v=val_str: f"'{v}'", where)
    return where


# 流式评估(v0.7.13):count_min 规则(无 cross_ref/exclusion)不再一次性
# 拉 max_rows 行判定截断,而是分块游标累计——10 万级域名实测曾把
# subdomain_count_high 打成 "collect exceeds 10000-row evaluation limit"
# (规则失败 → 旧风险保留 → 泄到 risk top)。计数只花 O(chunk) 内存。
_STREAM_CHUNK = 5000
_EVAL_HARD_CAP = 1_000_000  # 流式安全顶:超过仍显式失败(防病态全表循环)


def _stream_collect(rule: Rule, storage) -> tuple[int, list[dict]]:
    """分块累计 count_min 规则的 collect 行数。

    返回 (总行数, evidence 预览样本);行数无上限(硬顶除外),预算
    只花在每块 _STREAM_CHUNK 行上。表/where 校验与 _exec_action 同源。
    """
    total = 0
    preview: list[dict] = []
    for action in rule.collect:
        if action.table not in ALLOWED_TABLES:
            raise ValueError(f"rule action table '{action.table}' not in whitelist")
        base = f"SELECT * FROM {action.table} WHERE workspace_id = ?"
        params: list = [storage.workspace_id]
        if action.where and action.where.strip():
            from ..db.storage import check_filter_sql
            try:
                check_filter_sql(action.where)
            except ValueError as e:
                raise ValueError(f"rule {action.table} where clause rejected: {e}") from e
            base += f" AND ({action.where})"
        last_id = None
        while True:
            sql = base
            p = list(params)
            if last_id is not None:
                sql += " AND id < ?"   # keyset 分页(id DESC),OFFSET 不随深度变慢
                p.append(last_id)
            sql += " ORDER BY id DESC LIMIT ?"
            p.append(_STREAM_CHUNK)
            try:
                rows = _guarded_query(storage, sql, p)
            except Exception as e:
                raise RuntimeError(f"rule action exec failed ({action.table}): {e}") from e
            if not rows:
                break
            total += len(rows)
            if len(preview) < EVIDENCE_PREVIEW_CAP:
                preview.extend(dict(r) for r in rows[:EVIDENCE_PREVIEW_CAP - len(preview)])
            if total > _EVAL_HARD_CAP:
                raise RuntimeError(f"collect exceeds {_EVAL_HARD_CAP}-row hard cap")
            last_id = rows[-1]["id"]
            if len(rows) < _STREAM_CHUNK:
                break
    return total, preview


def _run_pure_count_rule(rule: Rule, storage) -> list[CorrelationHit]:
    """纯聚合规则:流式累计行数,≥ count_min 出一条 workspace 级命中。

    零行也完成表/where 校验(_stream_collect 在分页前构造并校验 SQL),
    语义与逐行路径一致:合法的零命中才有资格关闭旧风险。
    """
    count, preview = _stream_collect(rule, storage)
    if count < rule.count_min:
        return []
    target = {"aggregate": "workspace", "count": count}
    try:
        headline = rule.headline.format(count=count)
    except Exception:
        headline = rule.headline
    return [CorrelationHit(
        rule_name=rule.name,
        risk=rule.risk,
        target=target,
        headline=headline,
        advice=rule.advice,
        tags=list(rule.tags),
        description=rule.description,
        matched_count=count,
        evidence_preview=json.dumps(
            preview[:EVIDENCE_PREVIEW_CAP], ensure_ascii=False, default=str),
        identity="workspace",
    )]


def _exec_action(action: RuleAction, storage, max_rows: int = EVAL_ROW_LIMIT) -> list[dict]:
    """执行一条 SQL 片段(只读,带白名单 + 执行预算)"""
    if action.table not in ALLOWED_TABLES:
        raise ValueError(f"rule action table '{action.table}' not in whitelist")
    ws = storage.workspace_id
    sql = f"SELECT * FROM {action.table} WHERE workspace_id = ?"
    params: list = [ws]
    if action.where and action.where.strip():
        try:
            from ..db.storage import check_filter_sql
            check_filter_sql(action.where)
        except ValueError as e:
            raise ValueError(f"rule {action.table} where clause rejected: {e}") from e
        sql += f" AND ({action.where})"
    # One extra row detects truncation. A partial result cannot resolve old risk.
    sql += f" ORDER BY id DESC LIMIT {max_rows + 1}"
    try:
        rows = _guarded_query(storage, sql, params)
        if len(rows) > max_rows:
            raise ValueError(f"collect exceeds {max_rows}-row evaluation limit")
        return [dict(r) for r in rows]
    except Exception as e:
        raise RuntimeError(f"rule action exec failed ({action.table}): {e}") from e


def _build_match_query(action: RuleAction, target: dict, storage) -> tuple[str, list]:
    """构造 cross_ref/exclusion 的探测 SQL(SELECT 1 ... LIMIT 1)

    SQL 中的 ports.ip / sites.ip 等会自动替换成 target 的实际值。
    结构性错误(表白名单/占位符替换/where 校验)直接上抛——ARL-05 语义:
    规则必须显式失败,不能把坏 SQL 伪装成"无命中"。
    """
    if action.table not in ALLOWED_TABLES:
        raise ValueError(f"rule action table '{action.table}' not in whitelist")
    ws = storage.workspace_id
    sql = f"SELECT 1 FROM {action.table} WHERE workspace_id = ?"
    params: list = [ws]
    if action.where and action.where.strip():
        # 占位符替换(v0.7.9:模式预编译缓存 + lambda 替换防转义炸弹)
        try:
            where = _resolve_where(action.where, target)
        except Exception as e:
            raise ValueError(f"cross_ref placeholder substitution failed: {e}") from e
        try:
            from ..db.storage import check_filter_sql
            check_filter_sql(where)
        except ValueError as e:
            raise ValueError(f"cross_ref where clause rejected: {e}") from e
        sql += f" AND ({where})"
    return sql + " LIMIT 1", params


def _cross_ref_match(action: RuleAction, target: dict, storage) -> bool:
    """交叉引用:对于 target,执行 action 查 SQL,如果有任何命中返回 True"""
    sql, params = _build_match_query(action, target, storage)
    try:
        rows = _guarded_query(storage, sql, params)
        return len(rows) > 0
    except Exception as e:
        raise RuntimeError(f"cross_ref failed: {e}") from e


def _exclusion_match(action: RuleAction, target: dict, storage) -> bool:
    """排除:和 cross_ref 一样,但返回 True 表示"应该排除" """
    return _cross_ref_match(action, target, storage)


def _validate_rule(rule: Rule) -> None:
    if rule.validation_errors:
        raise ValueError("; ".join(rule.validation_errors))
    if not rule.name or not rule.collect:
        raise ValueError("rule requires name and collect")
    if rule.identity not in {"auto", "port", "site", "host", "domain", "workspace"}:
        raise ValueError(f"unsupported identity: {rule.identity}")
    if rule.count_min is not None and rule.count_min <= 0:
        raise ValueError("count_min must be positive")


def run_rule(rule: Rule, storage) -> CorrelationEvaluation:
    """Evaluate one rule; failures retain old risk rather than resembling no hits."""
    result = CorrelationEvaluation(storage)
    try:
        _validate_rule(rule)
        hits = _run_rule(rule, storage)
        for hit in hits:
            _target_identity(hit)
        result.extend(hits)
        result.successful_rules.add(rule.name)
    except Exception as e:
        result.failed_rules[rule.name] = str(e)
        log.warning(f"rule '{rule.name}' evaluation failed: {e}")
    return result


def _run_rule(rule: Rule, storage) -> list[CorrelationHit]:
    """跑单条规则,返回命中列表"""
    if not rule.name:
        return []
    hits: list[CorrelationHit] = []

    # 纯聚合规则(count_min,无逐行过滤):流式分块累计,行数不设
    # max_rows 上限(10 万级域名不再误判截断);带 cross_ref/exclusion 的
    # 聚合规则仍走下方逐行路径(逐行探测天然有 N+1 成本,保留 max_rows)
    if rule.count_min is not None and not rule.cross_ref and not rule.exclusion:
        return _run_pure_count_rule(rule, storage)

    # 1. 收集所有 collect 命中
    collect_targets: list[dict] = []
    seen_hashes: set[tuple[str, str]] = set()
    for action in rule.collect:
        for target in _exec_action(action, storage, rule.max_rows):
            # Hashes identify assets within their table, not across asset types.
            asset_key = (action.table, target.get("hash") or str(sorted(target.items())))
            if asset_key not in seen_hashes:
                seen_hashes.add(asset_key)
                collect_targets.append(target)

    # Validate all action definitions, including when collect returned no rows.
    from ..db.storage import check_filter_sql
    for action in rule.cross_ref + rule.exclusion:
        if action.table not in ALLOWED_TABLES:
            raise ValueError(f"rule action table '{action.table}' not in whitelist")
        check_filter_sql(action.where)

    if not collect_targets and (rule.cross_ref or rule.exclusion):
        # Even a zero-hit collect needs valid cross-reference SQL before the
        # rule can authoritatively close previous hits. Substitute the collect
        # column names with neutral values to validate target placeholders.
        probe_target = {}
        with storage._conn() as conn:
            for action in rule.collect:
                for column in conn.execute(f"PRAGMA table_info({action.table})"):
                    probe_target[column["name"]] = ""
        for action in rule.cross_ref + rule.exclusion:
            _cross_ref_match(action, probe_target, storage)

    # Apply the same filters to count-based and per-asset rules.
    # N+1 消除(v0.7.9):同一条 action 对不同 target 生成相同 SQL 时
    # (无占位符,或占位符解析出同一个值——同 IP 的几十个端口是典型),
    # 查询结果必然一致,按 SQL 文本记忆化。结构错误(表/占位符/where)
    # 仍即时上抛,失败规则整体作废(ARL-05 语义),不做失败缓存。
    match_cache: dict[str, bool] = {}

    def _match_cached(action: RuleAction, target: dict) -> bool:
        prepared = _build_match_query(action, target, storage)
        sql, params = prepared
        cached = match_cache.get(sql)
        if cached is None:
            rows = _guarded_query(storage, sql, params)
            cached = len(rows) > 0
            match_cache[sql] = cached
        return cached

    filtered_targets = []
    for target in collect_targets:
        cross_matches = [_match_cached(act, target) for act in rule.cross_ref]
        exclusion_matches = [_match_cached(act, target) for act in rule.exclusion]
        if all(cross_matches) and not any(exclusion_matches):
            filtered_targets.append(target)
    collect_targets = filtered_targets

    if not collect_targets:
        return []

    # 1b. 聚合型规则(count_min):workspace 级判断,命中只报一条,
    # 覆盖全部资产。旧的逐目标模式对"总数 ≥ N"这类规则会每个目标
    # 误报一条且完全没有阈值判断。
    if rule.count_min is not None:
        if len(collect_targets) < rule.count_min:
            return []
        target = {"aggregate": "workspace", "count": len(collect_targets)}
        try:
            headline = rule.headline.format(count=len(collect_targets))
        except Exception:
            headline = rule.headline
        hits.append(CorrelationHit(
            rule_name=rule.name,
            risk=rule.risk,
            target=target,
            headline=headline,
            advice=rule.advice,
            tags=list(rule.tags),
            description=rule.description,
            matched_count=len(collect_targets),
            evidence_preview=json.dumps(
                collect_targets[:EVIDENCE_PREVIEW_CAP], ensure_ascii=False, default=str),
            identity="workspace",
        ))
        return hits

    # Render the filtered per-target results.
    for target in collect_targets:
        # 格式化 headline
        try:
            headline = rule.headline.format(**{k: v for k, v in target.items() if isinstance(v, (str, int, float))})
        except KeyError:
            headline = rule.headline
        except Exception:
            headline = rule.headline

        hits.append(CorrelationHit(
            rule_name=rule.name,
            risk=rule.risk,
            target=target,
            headline=headline,
            advice=rule.advice,
            tags=list(rule.tags),
            description=rule.description,
            identity=rule.identity,
        ))

    return hits


def run_all_rules(storage, rules_dir: str | Path | None = None,
                  rules_override: list[Rule] | None = None) -> CorrelationEvaluation:
    """跑所有规则,返回所有命中

    Args:
        storage: Storage 实例
        rules_dir: 规则目录(可省,默认)
        rules_override: 自定义规则列表(测试用,优先级高于目录加载)
    """
    if rules_override is not None:
        rules = rules_override
    else:
        if rules_dir is None:
            rules_dir = Path(__file__).parent.parent / "modules" / "analysis" / "rules"
        rules = load_all_rules(rules_dir)
    log.info(f"running {len(rules)} correlation rules")

    all_hits = CorrelationEvaluation(storage)
    for rule in rules:
        try:
            hits = run_rule(rule, storage)
            log.info(f"  rule '{rule.name}': {len(hits)} hit(s)")
            all_hits.extend(hits)
            all_hits.successful_rules.update(hits.successful_rules)
            all_hits.failed_rules.update(hits.failed_rules)
        except Exception as e:
            log.error(f"rule '{rule.name}' crashed: {e}")
            all_hits.failed_rules[rule.name] = str(e)

    log.info(f"total correlations: {len(all_hits)}")
    return all_hits


def _target_identity(hit: CorrelationHit) -> tuple[str, str]:
    target = hit.target
    identity = hit.identity
    if identity == "workspace" or "aggregate" in target:
        return "workspace@workspace", "aggregate"
    if identity == "auto":
        if target.get("url"):
            identity = "site"
        elif target.get("port") is not None and target.get("ip"):
            identity = "port"
        elif target.get("target"):
            return str(target["target"]), target.get("target_type") or "other"
        elif target.get("host"):
            return str(target["host"]), "host"
        elif target.get("domain"):
            return str(target["domain"]), "domain"
        elif target.get("ip"):
            return str(target["ip"]), "ip"
        else:
            raise ValueError("correlation target has no stable asset identity")
    if identity == "port":
        address = target.get("ip") or target.get("host")
        if not address or target.get("port") is None:
            raise ValueError("port identity requires ip/host and port")
        address = f"[{address}]" if ":" in str(address) else str(address)
        protocol = str(target.get("protocol") or "tcp").lower()
        return f"{protocol}://{address}:{int(target['port'])}", "port"
    if identity == "site":
        value = target.get("url") or target.get("target")
    elif identity == "host":
        value = target.get("ip") or target.get("host") or target.get("domain")
    elif identity == "domain":
        value = target.get("domain") or target.get("host")
    else:
        raise ValueError(f"unsupported identity: {identity}")
    if not value:
        raise ValueError(f"{identity} identity requires its asset identifier")
    return str(value), identity


def _archive_correlation(conn, row: dict, evaluated_run: str) -> None:
    conn.execute(
        """INSERT OR IGNORE INTO correlation_history
           (workspace_id, rule_name, target, evaluated_run, status, snapshot, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (row["workspace_id"], row["rule_name"], row["target"], evaluated_run,
         row["status"], json.dumps(row, ensure_ascii=False, default=str),
         datetime.utcnow().isoformat()),
    )


def save_correlations(storage, hits: list[CorrelationHit]) -> int:
    """Save a complete evaluation atomically, preserving evidence history.

    Ordinary lists remain supported, but cannot resolve old hits because they
    lack successful evaluation metadata. An empty successful evaluation can.
    Errors roll back the entire save and propagate to the caller.
    """
    if isinstance(hits, CorrelationEvaluation):
        if (hits.workspace_id != storage.workspace_id
                or hits.db_path != str(storage.db_path.resolve())):
            raise ValueError("correlation evaluation belongs to another workspace")
        evaluated_run = hits.evaluated_run
        successful = hits.successful_rules - hits.failed_rules.keys()
        failed = hits.failed_rules
    else:
        evaluated_run, successful, failed = uuid4().hex, set(), {}

    groups: dict[tuple[str, str], list[CorrelationHit]] = {}
    for hit in hits:
        if hit.rule_name in failed:
            continue
        target, _ = _target_identity(hit)
        groups.setdefault((hit.rule_name, target), []).append(hit)

    count = 0
    now = datetime.utcnow().isoformat()
    with storage._conn() as conn:
        for (rule_name, target), matches in groups.items():
            hit = matches[0]
            _, target_type = _target_identity(hit)
            assets = []
            for match in matches:
                if match.evidence_preview:
                    evidence = json.loads(match.evidence_preview)
                    assets.extend(evidence if isinstance(evidence, list) else [evidence])
                else:
                    assets.append(match.target)
            evidence = json.dumps(assets, ensure_ascii=False, default=str)
            # Preserve the old version even for legacy rows before updating.
            previous = conn.execute(
                "SELECT * FROM correlations WHERE workspace_id=? AND rule_name=? AND target=?",
                (storage.workspace_id, rule_name, target),
            ).fetchone()
            if previous:
                _archive_correlation(conn, dict(previous),
                                     previous["evaluated_run"] or f"legacy-{previous['id']}")
            cur = conn.execute(
                """INSERT INTO correlations
                   (workspace_id, rule_name, rule_description, risk, target,
                    target_type, headline, advice, tags, matched_assets,
                    matched_count, evidence, detected_at, status, evaluated_run)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)
                   ON CONFLICT(workspace_id, rule_name, target) DO UPDATE SET
                     rule_description=excluded.rule_description, risk=excluded.risk,
                     target_type=excluded.target_type, headline=excluded.headline,
                     advice=excluded.advice, tags=excluded.tags,
                     matched_assets=excluded.matched_assets,
                     matched_count=excluded.matched_count, evidence=excluded.evidence,
                     detected_at=excluded.detected_at, status='active',
                     evaluated_run=excluded.evaluated_run, resolved_run=NULL,
                     resolved_at=NULL""",
                (storage.workspace_id, rule_name, hit.description,
                 max(match.risk for match in matches), target, target_type,
                 hit.headline, hit.advice, json.dumps(hit.tags, ensure_ascii=False),
                 evidence, sum(match.matched_count for match in matches), evidence,
                 now, evaluated_run),
            )
            count += cur.rowcount
            row = conn.execute(
                "SELECT * FROM correlations WHERE workspace_id=? AND rule_name=? AND target=?",
                (storage.workspace_id, rule_name, target),
            ).fetchone()
            _archive_correlation(conn, dict(row), evaluated_run)

        for rule_name in successful:
            # The new active rows carry this evaluation ID. All older active
            # rows for this workspace/rule are absent from its complete result.
            old_rows = conn.execute(
                """SELECT * FROM correlations WHERE workspace_id=? AND rule_name=?
                   AND status='active' AND (evaluated_run IS NULL OR evaluated_run<>?)""",
                (storage.workspace_id, rule_name, evaluated_run),
            ).fetchall()
            for row in old_rows:
                _archive_correlation(conn, dict(row),
                                     row["evaluated_run"] or f"legacy-{row['id']}")
                conn.execute(
                    """UPDATE correlations SET status='resolved', resolved_run=?, resolved_at=?
                       WHERE id=? AND workspace_id=?""",
                    (evaluated_run, now, row["id"], storage.workspace_id),
                )
                resolved = dict(row)
                resolved.update(status="resolved", resolved_run=evaluated_run, resolved_at=now)
                _archive_correlation(conn, resolved, evaluated_run)
    return count
