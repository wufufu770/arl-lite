"""arl_lite.core.fingerprint_engine

ARL 风格指纹匹配引擎 — 编译执行版。

规则语法(子集,与 0.7 语义一致):
- header['key']                 # 取 header(键大小写不敏感)
- body / title / status / headers
- ==, !=, in, not in            # 宽松等值/包含(一律 str+lower 比较)
- .contains('str')              # 包含(大小写不敏感)
- .startsWith('str')            # 前缀
- .endsWith('str')              # 后缀
- .lower() / .upper() / .strip()
- &&, ||, !                     # 逻辑(预处理转 and/or/not)
- (expr)                        # 括号

性能设计(2015 条规则 × 每站点全量匹配是 recon 主开销):
1. 每条规则只"编译"一次:AST → 节点改写(方法调用/比较符 → _f_* 辅助
   函数)→ compile() 成字节码。匹配时 eval 字节码,不再逐节点递归解释。
2. body/title/headers 的小写副本只算一次(旧实现 .contains 每条规则
   都把 100KB body 重新 lower 一遍,一次匹配 = 2000 × 100KB 拷贝)。
3. 空 body 剪枝:编译期分析规则,若"body 为空 ⇒ 规则必为假"(纯 body
   正向断言,无 not/!=/not in),空 body 时直接跳过。

安全设计(等价旧 AST 解释器,但校验前移到编译期):
- 规则解析后先做 AST 白名单校验,非法节点/越权属性整条拒绝(旧版
  ALLOWED_NODES 是死代码,靠求值时逐节点抛错兜底)
- eval 的 globals 里 __builtins__ 置空;规则只能触达 body/title/status/
  headers/header 五个变量和 _f_* 辅助函数;Attribute 只允许 str 的
  lower/upper/strip;Subscript 只允许 header['key'] 形式
- 单条规则编译/求值失败一律按"不命中"处理,不影响其他规则
"""
from __future__ import annotations

import ast
import json
import logging
from pathlib import Path
from typing import Any

log = logging.getLogger("arl_lite.core.fingerprint_engine")


# ---------------- 内置安全上下文 ----------------

class FingerprintContext:
    """规则可访问的"变量空间" — 严格白名单

    可用变量:
    - header['name']   单个 header(键大小写不敏感)
    - headers          全部 header 拼成的 "k: v" 串(ARL 指纹库的语义:
                       在任意 header 值里找子串,而不是只看 server)
    - body / title / status
    - *_l              编译执行用的预小写副本(规则文本里不可直接引用)
    """

    def __init__(self, headers: dict, body: str, title: str = "", status: int = 0):
        # headers 可能为 None(测试/异常路径),防御一下
        hdrs = headers or {}
        body = body[:100 * 1024]  # 限制大小,防 OOM
        self._data = {
            "header": {k.lower(): v for k, v in hdrs.items()},  # 大小写不敏感
            "headers": "\n".join(f"{k}: {v}" for k, v in hdrs.items()),
            "body": body,
            "title": title,
            "status": status,
            # 每响应各 lower 一次(一次 C 级拷贝),替代旧版每条规则一次
            "body_l": body.lower(),
            "title_l": title.lower(),
            "headers_l": self._data_headers_lower(hdrs),
            # 4-gram 预筛索引;match_one 独立调用时为 None(helper 回落直扫)
            "_grams": None,
        }

    @staticmethod
    def _data_headers_lower(hdrs: dict) -> str:
        return "\n".join(f"{k}: {v}" for k, v in hdrs.items()).lower()

    def get(self, key: str) -> Any:
        return self._data.get(key)


# ---------------- 辅助函数(eval globals,规则唯一可触达面) ----------------

def _f_eq(a, b) -> bool:
    """宽松等值(都按字符串比较,大小写不敏感)— 旧 _eq 语义"""
    return str(a).lower() == str(b).lower()


def _f_neq(a, b) -> bool:
    return not _f_eq(a, b)


def _f_in(a, b) -> bool:
    try:
        return str(a).lower() in str(b).lower()
    except (TypeError, ValueError):
        return False


def _f_notin(a, b) -> bool:
    return not _f_in(a, b)


def _f_contains(obj, *args) -> bool:
    """旧 _CallMethod('contains') 语义:obj 小写后找任一子串"""
    if not isinstance(obj, str):
        return False
    s = obj.lower()
    for a in args:
        if isinstance(a, str) and a.lower() in s:
            return True
    return False


def _f_startswith(obj, *args) -> bool:
    if not isinstance(obj, str):
        return False
    s = obj.lower()
    for a in args:
        if isinstance(a, str) and s.startswith(a.lower()):
            return True
    return False


def _f_endswith(obj, *args) -> bool:
    if not isinstance(obj, str):
        return False
    s = obj.lower()
    for a in args:
        if isinstance(a, str) and s.endswith(a.lower()):
            return True
    return False


def _f_header(d, key) -> Any:
    """header['Key'] 语义:键 lower 后查 dict,缺省返回 ''"""
    if isinstance(d, dict):
        return d.get(str(key).lower(), "")
    return ""


def _f_contains_l(s, *args) -> bool:
    """预小写串专用(编译器对 body_l/title_l/headers_l 自动选用):
    s 已 lower,不再拷贝,只 lower 针(短串)"""
    for a in args:
        if isinstance(a, str) and a.lower() in s:
            return True
    return False


def _f_startswith_l(s, *args) -> bool:
    for a in args:
        if isinstance(a, str) and s.startswith(a.lower()):
            return True
    return False


def _f_endswith_l(s, *args) -> bool:
    for a in args:
        if isinstance(a, str) and s.endswith(a.lower()):
            return True
    return False


def _build_grams(*strs: str) -> frozenset:
    """响应所有可搜文本的 4-gram 集合(预筛索引)

    必要条件语义:needle 若出现在任一串里,其(首/尾)4 字符必然也在该串
    4-gram 集合里。needle 的 4-gram 不在集合 → 整条子串扫描可直接跳过。

    构建 zip+join 走 C 级循环(实测 11KB body ~3.5ms;逐字符 Python 循环
    要 ~30ms,反把省下的扫描钱赔光)。
    """
    grams: set[str] = set()
    for s in strs:
        if len(s) >= 4:
            grams.update(map("".join, zip(s, s[1:], s[2:], s[3:])))
    return frozenset(grams)


def _f_contains_g(s, grams, *needles) -> bool:
    """带 4-gram 预筛的 contains(仅预小写副本使用);grams=None 回落直扫"""
    for nd in needles:
        if not isinstance(nd, str):
            continue
        ndl = nd.lower()
        key = ndl[:4]
        if grams and len(key) == 4 and key not in grams:
            continue  # 首四字符不在集合 → 必然不在串里,免扫描
        if ndl in s:
            return True
    return False


def _f_startswith_g(s, grams, *needles) -> bool:
    for nd in needles:
        if not isinstance(nd, str):
            continue
        ndl = nd.lower()
        key = ndl[:4]
        if grams and len(key) == 4 and key not in grams:
            continue  # 前缀出现 ⇒ 其首 4 字符是串的 4-gram
        if s.startswith(ndl):
            return True
    return False


def _f_endswith_g(s, grams, *needles) -> bool:
    for nd in needles:
        if not isinstance(nd, str):
            continue
        ndl = nd.lower()
        key = ndl[-4:]
        if grams and len(key) == 4 and key not in grams:
            continue  # 后缀出现 ⇒ 其尾 4 字符是串的 4-gram
        if s.endswith(ndl):
            return True
    return False


_METHOD_HELPERS = {"contains": "_f_contains", "startsWith": "_f_startswith",
                   "endsWith": "_f_endswith"}
_COMPARE_HELPERS = {ast.Eq: "_f_eq", ast.NotEq: "_f_neq",
                    ast.In: "_f_in", ast.NotIn: "_f_notin"}
_HELPER_NAMES = {n for n in (_METHOD_HELPERS.values())} | set(_COMPARE_HELPERS.values()) | {"_f_header"} | {
    "_f_contains_l", "_f_startswith_l", "_f_endswith_l",
    "_f_contains_g", "_f_startswith_g", "_f_endswith_g"}
# 规则可引用的变量(编译期 Name 白名单;*_l / _grams 由编译器内部引入)
_USER_NAMES = {"header", "headers", "body", "title", "status",
               "body_l", "title_l", "headers_l", "_grams"}
_LOWERED = {"body": "body_l", "title": "title_l", "headers": "headers_l"}
_LOWERED_L = set(_LOWERED.values())  # body_l 等预小写名(改写产物也可作为目标)
_ALLOWED_ATTRS = {"lower", "upper", "strip"}
# 方法调用 → 带 4-gram 预筛的 helper(仅预小写副本路径)
_GRAM_HELPERS = {"_f_contains_l": "_f_contains_g", "_f_startswith_l": "_f_startswith_g",
                 "_f_endswith_l": "_f_endswith_g"}


# ---------------- 编译:AST 改写 + 校验 + compile ----------------

class _Rewrite(ast.NodeTransformer):
    """把规则 AST 改写成纯函数调用形态:

    - X.contains(a)  → _f_contains(X, a);startsWith/endsWith 同理
    - X == Y 等      → _f_eq(X, Y) 等(保留宽松比较语义)
    - header['k']    → _f_header(header, 'k')(键大小写不敏感 + 默认 '')
    - body.lower()   → body_l(预小写副本,免每规则一次 100KB 拷贝)
    """

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        f = node.func
        # X.lower() → body_l / title_l / headers_l(预计算副本)
        if (isinstance(f, ast.Attribute) and f.attr == "lower" and not node.args
                and isinstance(f.value, ast.Name) and f.value.id in _LOWERED):
            return ast.copy_location(
                ast.Name(id=_LOWERED[f.value.id], ctx=ast.Load()), node)
        # X.contains(a) → _f_contains(X, a)
        if isinstance(f, ast.Attribute) and f.attr in _METHOD_HELPERS:
            target = f.value
            # 目标是 body/title/headers(原始名或预小写名)→ 直连预小写副本
            # + 注入 _grams 走 4-gram 预筛(header 值是短串,无需预筛)
            already_low = False
            if isinstance(target, ast.Name):
                if target.id in _LOWERED:
                    target = ast.copy_location(
                        ast.Name(id=_LOWERED[target.id], ctx=ast.Load()), target)
                    already_low = True
                elif target.id in _LOWERED_L:
                    already_low = True
            if already_low:
                helper = _GRAM_HELPERS[_METHOD_HELPERS[f.attr] + "_l"]
                args = [target, ast.Name(id="_grams", ctx=ast.Load())] + node.args
            else:
                helper = _METHOD_HELPERS[f.attr]
                args = [target] + node.args
            return ast.copy_location(
                ast.Call(func=ast.Name(id=helper, ctx=ast.Load()),
                         args=args, keywords=[]),
                node)
        return node

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        self.generic_visit(node)
        # 单操作符(链式比较由校验拒绝);支持的操作符转 _f_*
        if len(node.ops) != 1 or len(node.comparators) != 1:
            return node  # 交给校验拒绝
        name = _COMPARE_HELPERS.get(type(node.ops[0]))
        if name is None:
            return node
        return ast.copy_location(
            ast.Call(func=ast.Name(id=name, ctx=ast.Load()),
                     args=[node.left, node.comparators[0]], keywords=[]),
            node)

    def visit_Subscript(self, node: ast.Subscript) -> ast.AST:
        self.generic_visit(node)
        # 只允许 header['key'] 形式(其余由校验拒绝)
        if isinstance(node.value, ast.Name) and node.value.id == "header":
            return ast.copy_location(
                ast.Call(func=ast.Name(id="_f_header", ctx=ast.Load()),
                         args=[node.value, node.slice], keywords=[]),
                node)
        return node


def _validate(tree: ast.AST) -> str | None:
    """编译期白名单校验,返回拒绝原因(None=通过)

    旧版 ALLOWED_NODES 是死代码,非法节点要等求值时才暴露(每站点重复
    抛错);现在编译期一次性拒绝,坏规则零匹配期开销。
    """
    # Attribute 必须是某 Call 的 func,且 attr ∈ lower/upper/strip
    in_call = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            in_call.add(id(n.func))
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute):
            if id(n) not in in_call or n.attr not in _ALLOWED_ATTRS:
                return f"unsupported attribute .{n.attr}"
        elif isinstance(n, ast.Name):
            if n.id not in _USER_NAMES and n.id not in _HELPER_NAMES:
                return f"unknown name '{n.id}'"
        elif isinstance(n, ast.Call):
            if not isinstance(n.func, ast.Name) or n.func.id not in _HELPER_NAMES:
                # 剩下的 Call 只能是 str 方法调用(upper/strip)或已被改写
                if not isinstance(n.func, ast.Attribute):
                    return "unsupported call target"
        elif isinstance(n, (ast.Compare, ast.Subscript)):
            # 改写后不该残留(残留 = 不支持的操作符/下标)
            return f"unsupported {type(n).__name__} (chained comparison? non-header subscript?)"
        elif not isinstance(n, (ast.Expression, ast.Constant, ast.Load,
                                ast.BoolOp, ast.And, ast.Or,
                                ast.UnaryOp, ast.Not)):
            return f"unsupported node {type(n).__name__}"
    return None


def _build_rule_ast(rule: str):
    """rule → (改写后的 AST, body_gate, uses_grams) 或 None(拒绝)"""
    py_rule = _preprocess(rule)
    try:
        tree = ast.parse(py_rule, mode="eval")
    except SyntaxError as e:
        log.debug(f"fingerprint syntax error: {rule[:50]}... → {e}")
        return None
    tree = _Rewrite().visit(tree)
    ast.fix_missing_locations(tree)
    reason = _validate(tree)
    if reason:
        log.debug(f"fingerprint rule rejected ({reason}): {rule[:50]}...")
        return None
    return tree, _body_gate(tree), any(
        isinstance(n, ast.Name) and n.id == "_grams" for n in ast.walk(tree))


class _LowerConsts(ast.NodeTransformer):
    """_g 形态的常量参数在编译期 lower(目标串已小写,helper 不再重复 .lower())"""

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        if isinstance(node.func, ast.Name) and node.func.id in (
                "_f_contains_g", "_f_startswith_g", "_f_endswith_g"):
            for a in node.args[2:]:  # [0]=目标串 [1]=_grams
                if isinstance(a, ast.Constant) and isinstance(a.value, str):
                    a.value = a.value.lower()
        return node


def _compile_rule(rule: str):
    """rule → (code | None, body_gate, uses_grams);None code = 语法/校验拒绝

    body_gate=True 表示"body 为空 ⇒ 规则必为假"(纯 body 正向断言),
    空 body 响应可整条跳过。
    uses_grams=True 表示规则引用 _grams 预筛索引,匹配前需构建。
    """
    built = _build_rule_ast(rule)
    if built is None:
        return None, False, False
    tree, gate, uses_grams = built
    tree = _LowerConsts().visit(tree)
    ast.fix_missing_locations(tree)
    try:
        code = compile(tree, "<fp_rule>", "eval")
    except (SyntaxError, ValueError, TypeError) as e:
        log.debug(f"fingerprint compile error: {rule[:50]}... → {e}")
        return None, False, False
    return code, gate, uses_grams


def _body_gate(tree: ast.AST) -> bool:
    """body 为空时规则必不命中 → True(可安全跳过)

    保守判定:只引用 body_l(可含 .lower 链),无 not/!=/not in,
    方法调用全是 contains/startsWith/endsWith 且参数为非空字符串常量,
    比较只允许 == 且另一侧常量非空串。
    """
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    if names - _HELPER_NAMES - {"_grams"} != {"body_l"}:
        return False
    for n in ast.walk(tree):
        if isinstance(n, (ast.UnaryOp, ast.Compare)):
            return False
        if isinstance(n, ast.Call):
            if not isinstance(n.func, ast.Name):
                return False
            if n.func.id in ("_f_neq", "_f_notin", "_f_in", "_f_header"):
                return False
            if n.func.id in ("_f_contains", "_f_startswith", "_f_endswith",
                             "_f_contains_l", "_f_startswith_l", "_f_endswith_l",
                             "_f_contains_g", "_f_startswith_g", "_f_endswith_g",
                             "_f_eq"):
                # 除首个(被测串)外,其余参数必须是非空字符串常量
                # (_g 形态的第二个参数是 _grams Name,不参与检查)
                for a in n.args[1:]:
                    if isinstance(a, ast.Name) and a.id == "_grams":
                        continue
                    if not (isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value):
                        return False
    return True


# eval globals:__builtins__ 置空,规则唯一可触达面是这组 _f_* 辅助函数
_EVAL_GLOBALS = {"__builtins__": {}}
for _name in sorted(_HELPER_NAMES):
    _EVAL_GLOBALS[_name] = globals()[_name]

# 规则 → 编译产物缓存(dict 读写原子,无需锁;None = 已知坏规则)
_RULE_CODE: dict[str, tuple] = {}
_MISS = object()

# 注:曾试验"整库 2015 条规则编译成单个 mega 匹配函数"(每响应一次 eval),
# 实测构建 2.6s(parse 1.1s + unparse 0.4s + 大 compile 1.2s),每响应只省
# ~6ms,回本要 430+ 次匹配——对单发 CLI 是负优化,已否决。逐条编译 +
# eval 的路径(下)在 17.7ms/响应处到达纯 Python 的合理停止点。


# ---------------- 规则文本预处理(不变) ----------------

def _preprocess(rule: str) -> str:
    """把 ARL 风格的 || && ! 转换成 Python 的 or and not

    注意:必须只替换在字符串外的逻辑符号(不能替换 'a||b' 里的)
    简化处理:假设规则里字符串都是单引号,且不含 '||' 这种边界
    """
    result: list[str] = []
    in_str = False
    str_ch = ""
    i = 0
    while i < len(rule):
        c = rule[i]
        if in_str:
            result.append(c)
            if c == "\\" and i + 1 < len(rule):
                result.append(rule[i + 1])
                i += 2
                continue
            if c == str_ch:
                in_str = False
            i += 1
            continue
        # 不在字符串里
        if c in ("'", '"'):
            in_str = True
            str_ch = c
            result.append(c)
            i += 1
            continue
        # 替换逻辑符
        if c == "|" and i + 1 < len(rule) and rule[i + 1] == "|":
            result.append(" or ")
            i += 2
            continue
        if c == "&" and i + 1 < len(rule) and rule[i + 1] == "&":
            result.append(" and ")
            i += 2
            continue
        if c == "!" and (i + 1 >= len(rule) or rule[i + 1] != "="):
            # ! 不是 != 的一部分
            # 也排除 != 的情况
            result.append(" not ")
            i += 1
            continue
        result.append(c)
        i += 1
    return "".join(result)


# ---------------- 公开 API ----------------

def load_fingerprints(path: str | Path) -> list[dict]:
    """加载指纹库"""
    p = Path(path)
    if not p.exists():
        log.warning(f"fingerprint file not found: {p}")
        return []
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        log.info(f"loaded {len(data)} fingerprints from {p.name}")
        return data
    except (json.JSONDecodeError, OSError) as e:
        log.error(f"failed to load fingerprints: {e}")
        return []


def match_one(rule: str, ctx: FingerprintContext) -> bool:
    """匹配单条规则,失败/解析错误返回 False(不抛)"""
    cached = _RULE_CODE.get(rule)
    if cached is None and rule not in _RULE_CODE:
        cached = _compile_rule(rule)
        _RULE_CODE[rule] = cached
    code = cached[0] if cached else None
    if code is None:
        return False
    try:
        return bool(eval(code, _EVAL_GLOBALS, ctx._data))
    except Exception as e:
        log.debug(f"fingerprint eval error: {rule[:50]}... → {e}")
        return False


def match_all(
    fingerprints: list[dict],
    headers: dict,
    body: str,
    title: str = "",
    status: int = 0,
) -> list[dict]:
    """对一份 HTTP 响应跑所有指纹,返回命中的列表

    Returns:
        [{name, category, rule}, ...]
    """
    ctx = FingerprintContext(headers=headers, body=body, title=title, status=status)
    env = ctx._data
    has_body = bool(body)
    code_cache = _RULE_CODE
    hits: list[dict] = []
    for fp in fingerprints:
        rule = fp.get("rule", "")
        if not rule:
            continue
        cached = code_cache.get(rule)
        if cached is None and rule not in code_cache:
            cached = _compile_rule(rule)
            code_cache[rule] = cached
        if cached is None:
            continue
        code, gate, uses_grams = cached
        # 空 body 剪枝:编译期已证明 body 空 ⇒ 必不命中
        if gate and not has_body:
            continue
        if uses_grams and env["_grams"] is None:
            # 4-gram 预筛索引:每响应一次,首条需要它的规则触发构建
            env["_grams"] = _build_grams(env["body_l"], env["title_l"], env["headers_l"])
        try:
            if eval(code, _EVAL_GLOBALS, env):
                hits.append({
                    "name": fp.get("name", "unknown"),
                    "category": fp.get("category", "other"),
                    "rule": rule,
                })
        except Exception as e:
            log.debug(f"fingerprint eval error: {rule[:50]}... → {e}")
    return hits
