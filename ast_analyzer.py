import argparse
import ast
import json
import sys
from pathlib import Path
from typing import Any

CONTAINER_NODES: tuple[type[ast.AST], ...] = (
    ast.If,
    ast.With,
    ast.AsyncWith,
    ast.Try,
)
if hasattr(ast, "TryStar"):  # Python 3.11+ 的 except*
    CONTAINER_NODES = (*CONTAINER_NODES, ast.TryStar)


def _format_func_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """将函数/方法节点格式化为规范签名（含装饰器、参数、默认值与返回值标注）"""
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    args_str = ast.unparse(node.args)
    ret_str = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    sig = f"{prefix} {node.name}({args_str}){ret_str}"

    if node.decorator_list:
        decs = " ".join(f"@{ast.unparse(d)}" for d in node.decorator_list)
        return f"{decs} {sig}"
    return sig


def _format_class_signature(node: ast.ClassDef) -> str:
    """将类定义格式化为规范字符串（含装饰器与继承列表）"""
    bases = [ast.unparse(b) for b in node.bases]
    for kw in node.keywords:
        if kw.arg is None:
            bases.append(f"**{ast.unparse(kw.value)}")
        else:
            bases.append(f"{kw.arg}={ast.unparse(kw.value)}")

    base_part = f"({', '.join(bases)})" if bases else ""
    sig = f"class {node.name}{base_part}"

    if node.decorator_list:
        decs = " ".join(f"@{ast.unparse(d)}" for d in node.decorator_list)
        return f"{decs} {sig}"
    return sig


def _record_signature(signatures: dict[str, str], name: str, sig: str) -> None:
    """记录签名；遇到同名定义（如 @property/@setter、条件分支定义）时拼接保留"""
    if name in signatures:
        signatures[name] = f"{signatures[name]} | {sig}"
    else:
        signatures[name] = sig


def _collect_body(
    body: list[ast.stmt],
    prefix: str,
    signatures: dict[str, str],
) -> None:
    """提取当前作用域的函数与类（下钻条件/异常/上下文容器，但绝不进入函数体）"""
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            full_name = f"{prefix}{node.name}"
            _record_signature(signatures, full_name, _format_func_signature(node))
        elif isinstance(node, ast.ClassDef):
            full_name = f"{prefix}{node.name}"
            _record_signature(signatures, full_name, _format_class_signature(node))
            _collect_body(node.body, f"{full_name}.", signatures)
        elif isinstance(node, CONTAINER_NODES):
            _collect_body(node.body, prefix, signatures)
            for attr in ("orelse", "finalbody"):
                sub = getattr(node, attr, None)
                if sub:
                    _collect_body(sub, prefix, signatures)
            for handler in getattr(node, "handlers", []):
                _collect_body(handler.body, prefix, signatures)
        elif hasattr(ast, "Match") and isinstance(node, ast.Match):
            for case in node.cases:
                _collect_body(case.body, prefix, signatures)


from bisect import bisect_left
import re

CPP_EXTS = {".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx"}


def _build_line_index(text: str) -> list[int]:
    """预扫描全部换行符下标，配合 bisect_left 以 O(log N) 计算 1-based 行号"""
    return [i for i, ch in enumerate(text) if ch == "\n"]


def _line_at(line_index: list[int], pos: int) -> int:
    """返回字符偏移 pos 对应的 1-based 行号（等价于 text.count('\n', 0, pos) + 1）"""
    return bisect_left(line_index, pos) + 1
VERILOG_EXTS = {".v", ".sv", ".vh"}
ANALYZABLE_EXTS = {".py"} | CPP_EXTS | VERILOG_EXTS

_CPP_SKIP_NAMES = {
    "if", "else", "for", "while", "switch", "catch", "return",
    "sizeof", "alignof", "decltype", "delete", "throw", "new",
    "case", "goto", "co_return", "co_await",
}
_CPP_CTOR_QUALIFIERS = {
    "explicit", "constexpr", "consteval", "inline", "virtual", "friend",
}


def _detect_suffix(filename: str) -> str:
    """剥离 diff_sources 附加的 (old)/(new) 标签后提取小写扩展名"""
    clean_name = re.sub(r"\((?:old|new)\)$", "", filename.strip())
    return Path(clean_name).suffix.lower()


def is_analyzable_file(file_path: str) -> bool:
    """判断文件后缀是否支持接口签名级分析"""
    return _detect_suffix(file_path) in ANALYZABLE_EXTS


def _mask_c_style_source(
    code: str,
    *,
    mask_strings: bool = True,
    mask_single_quotes: bool = True,
) -> str:
    """内存中忽略 // 与 /* */ 注释（可选掩码字符串/字符内容），严格保持原字符长度与换行行号"""
    out: list[str] = []
    i = 0
    n = len(code)
    quote_chars = ('"', "'") if mask_single_quotes else ('"',)
    while i < n:
        ch = code[i]
        nxt = code[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            while i < n and code[i] != "\n":
                out.append(" ")
                i += 1
        elif ch == "/" and nxt == "*":
            out.extend((" ", " "))
            i += 2
            while i < n:
                if code[i] == "*" and i + 1 < n and code[i + 1] == "/":
                    out.extend((" ", " "))
                    i += 2
                    break
                out.append("\n" if code[i] == "\n" else " ")
                i += 1
        elif ch in quote_chars:
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                c = code[i]
                if c == "\\" and i + 1 < n:
                    if mask_strings:
                        out.append(" ")
                        out.append("\n" if code[i + 1] == "\n" else " ")
                    else:
                        out.append(c)
                        out.append(code[i + 1])
                    i += 2
                    continue
                if c == quote:
                    out.append(c)
                    i += 1
                    break
                if mask_strings:
                    out.append("\n" if c == "\n" else " ")
                else:
                    out.append(c)
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _strip_c_style_comments_keep_lines(code: str) -> str:
    """兼容辅助函数：掩码 C 风格注释与字符串内容，保留换行"""
    return _mask_c_style_source(code, mask_strings=True, mask_single_quotes=True)


def _find_matching_delim(text: str, open_idx: int, open_ch: str, close_ch: str, limit: int | None = None) -> int:
    """从 open_idx 起配平定界符，返回匹配关闭符下标；未闭合则返回 limit - 1"""
    end = len(text) if limit is None else min(limit, len(text))
    depth = 0
    for idx in range(open_idx, end):
        ch = text[idx]
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return idx
    return max(open_idx, end - 1)


def _find_matching_brace(text: str, open_idx: int, limit: int | None = None) -> int:
    """从 '{' 位置起配平花括号，返回对应 '}' 下标；未闭合则返回 limit - 1"""
    return _find_matching_delim(text, open_idx, "{", "}", limit=limit)


def _skip_cpp_ws_and_semicolons(text: str, pos: int, end: int) -> int:
    """跳过空白、换行及空分号"""
    while pos < end and text[pos] in " \t\r\n;":
        pos += 1
    return pos


def _skip_cpp_preprocessor(text: str, pos: int, end: int) -> int:
    """跳过以 # 开头的一整条逻辑预处理指令（支持反斜杠续行）"""
    while pos < end:
        nl = text.find("\n", pos, end)
        if nl == -1:
            return end
        prev = nl - 1
        while prev >= pos and text[prev] == "\r":
            prev -= 1
        if prev >= pos and text[prev] == "\\":
            pos = nl + 1
            continue
        return nl + 1
    return end


_CPP_ACCESS_RE = re.compile(r"(?:public|protected|private)(?:\s+slots)?\s*:")
_CPP_TYPE_HEAD_RE = re.compile(
    r"(?:template\s*<[^>{;]+>\s*)?"
    r"(?:(class|struct|enum(?:\s+class|\s+struct)?))\b"
)
_CPP_OP_CALL_RE = re.compile(
    r"((?:[A-Za-z_]\w*::)*operator\s*"
    r"(?:\(\)|\[\]|->\*|->|<<=|>>=|<=>|<=|>=|==|!=|&&|\|\||\+\+|--|\+=|-=|\*=|/=|%=|&=|\|=|\^=|<<|>>"
    r"|[+\-*/%^&|~!=<>,]"
    r"|\s+(?:new\s*\[\]|delete\s*\[\]|new|delete|co_await)"
    r"|\s+[A-Za-z_][\w:<>,\*&\s]*?))\s*\("
)
_CPP_UE_MACRO_RE = re.compile(r"([A-Z][A-Z0-9_]{2,})\s*\(")


def _find_cpp_decl_end(clean: str, pos: int, end: int) -> tuple[int, str, int]:
    """扫描单条 C/C++ 声明到终止符 '{' 或 ';'，兼容构造函数成员初始化列表（如 : a(1), b{2}）
    返回 (term_idx, term_char, sig_end_idx)
    """
    i = pos
    paren_depth = 0
    angle_depth = 0
    saw_param_close = -1
    in_init_list = False
    sig_end_idx = -1

    while i < end:
        ch = clean[i]
        nxt = clean[i + 1] if i + 1 < end else ""
        if ch == "(":
            paren_depth += 1
        elif ch == ")":
            if paren_depth > 0:
                paren_depth -= 1
                if paren_depth == 0 and angle_depth == 0 and not in_init_list:
                    saw_param_close = i
        elif paren_depth == 0 and not in_init_list:
            if ch == "-" and nxt == ">":
                i += 2
                continue
            if ch == "<" and nxt not in ("<", "="):
                angle_depth += 1
            elif ch == ">" and nxt not in (">", "=") and angle_depth > 0:
                angle_depth -= 1
            elif ch == ":" and nxt != ":" and saw_param_close != -1:
                # 构造函数成员初始化列表起点（排除 :: 与位域）
                prev = clean[i - 1] if i > pos else ""
                if prev != ":":
                    in_init_list = True
                    sig_end_idx = i
            elif ch == ";":
                return i, ";", (sig_end_idx if sig_end_idx != -1 else i)
            elif ch == "{":
                return i, "{", (sig_end_idx if sig_end_idx != -1 else i)
        elif in_init_list and paren_depth == 0:
            if ch == "{":
                # 判断该 '{' 是初始化器大括号（如 m_y{0}）还是函数体大括号
                close_b = _find_matching_brace(clean, i, limit=end)
                after = close_b + 1
                while after < end and clean[after] in " \t\r\n":
                    after += 1
                if after < end and clean[after] in (",", "{"):
                    i = close_b + 1
                    continue
                return i, "{", sig_end_idx
            if ch == ";":
                return i, ";", sig_end_idx
        i += 1
    return end, "", (sig_end_idx if sig_end_idx != -1 else end)


def _extract_cpp_callable_info(
    hdr_clean: str,
    hdr_sig: str,
    scope_prefix: str,
    class_name: str | None,
) -> tuple[str, str] | None:
    """从单条 C/C++ 声明头提取 (symbol_name, normalized_signature)；非函数/构造/运算符则返回 None"""
    stripped = hdr_clean.strip()
    if not stripped:
        return None
    first_tok = stripped.split(None, 1)[0]
    if first_tok in _CPP_SKIP_NAMES or first_tok in ("typedef", "using", "static_assert"):
        return None
    if re.match(r"^friend\s+(?:class|struct|enum)\b", stripped):
        return None

    # 1. 优先识别 operator 重载与类型转换运算符
    op_match = _CPP_OP_CALL_RE.search(hdr_clean)
    if op_match:
        op_raw = " ".join(op_match.group(1).split())
        # 规范化 operator== / operator= / operator() 的内部空格
        op_norm = re.sub(r"operator\s+([^\w\s])", r"operator\1", op_raw)
        if "::" in op_norm:
            full_name = op_norm
        else:
            full_name = f"{scope_prefix}{op_norm}"
        sig = " ".join(hdr_sig.split())
        return full_name, sig

    # 2. 找顶层参数列表 '('（跳过 template<...> 内的括号）
    param_open = -1
    angle_depth = 0
    idx = 0
    while idx < len(hdr_clean):
        ch = hdr_clean[idx]
        nxt = hdr_clean[idx + 1] if idx + 1 < len(hdr_clean) else ""
        if ch == "-" and nxt == ">":
            idx += 2
            continue
        if ch == "<" and nxt not in ("<", "="):
            angle_depth += 1
        elif ch == ">" and nxt not in (">", "=") and angle_depth > 0:
            angle_depth -= 1
        elif angle_depth == 0:
            if ch == "=":
                # '=' 出现在参数列表 '(' 之前，说明是变量初始化而非函数声明
                return None
            if ch == "(":
                param_open = idx
                break
        idx += 1

    if param_open == -1:
        return None

    prefix = hdr_clean[:param_open].strip()
    name_match = re.search(r"((?:[A-Za-z_]\w*::)*~?[A-Za-z_]\w*)\s*$", prefix)
    if not name_match:
        return None

    raw_name = name_match.group(1)
    short_name = raw_name.split("::")[-1]
    if short_name in _CPP_SKIP_NAMES or raw_name in _CPP_SKIP_NAMES:
        return None

    ret_part = prefix[: name_match.start()].strip()
    ret_tokens = ret_part.split()

    # 判断是否为合法构造 / 析构函数（无返回类型，或仅有 explicit/constexpr/inline/virtual 等修饰符）
    is_in_class_ctor_dtor = bool(
        class_name and (raw_name == class_name or raw_name == f"~{class_name}")
    )
    parts = raw_name.split("::")
    is_out_of_line_ctor_dtor = (
        len(parts) >= 2 and (parts[-1] == parts[-2] or parts[-1] == f"~{parts[-2]}")
    )

    if not ret_part:
        if not (is_in_class_ctor_dtor or is_out_of_line_ctor_dtor):
            return None
    else:
        if ret_tokens[0] in _CPP_SKIP_NAMES:
            return None
        if all(tok in _CPP_CTOR_QUALIFIERS for tok in ret_tokens):
            if not (is_in_class_ctor_dtor or is_out_of_line_ctor_dtor):
                return None

    full_name = raw_name if "::" in raw_name else f"{scope_prefix}{raw_name}"
    sig = " ".join(hdr_sig.split())
    return full_name, sig


def _scan_cpp_scope(
    clean: str,
    no_comments: str,
    start: int,
    end: int,
    scope_prefix: str,
    class_name: str | None,
    symbols: list[dict[str, Any]],
    seen_keys: set[tuple[str, int, str]],
    line_index: list[int] | None = None,
) -> None:
    """按作用域扫描 C/C++ 类型、函数、构造/析构函数与运算符重载，自动跳过函数体"""
    if line_index is None:
        line_index = _build_line_index(clean)
    pos = start
    while pos < end:
        pos = _skip_cpp_ws_and_semicolons(clean, pos, end)
        if pos >= end:
            break

        if clean[pos] == "#":
            pos = _skip_cpp_preprocessor(clean, pos, end)
            continue

        acc = _CPP_ACCESS_RE.match(clean, pos, end)
        if acc:
            pos = acc.end()
            continue

        # 跳过独立行的全大写宏调用（如 UE5 的 UCLASS() / UFUNCTION(...) / GENERATED_BODY()）
        macro_m = _CPP_UE_MACRO_RE.match(clean, pos, end)
        if macro_m and macro_m.group(1) != class_name:
            close_p = _find_matching_delim(clean, macro_m.end() - 1, "(", ")", limit=end)
            after_p = close_p + 1
            while after_p < end and clean[after_p] in " \t":
                after_p += 1
            if after_p >= end or clean[after_p] in ("\n", "\r", ";"):
                pos = after_p + (1 if after_p < end and clean[after_p] == ";" else 0)
                continue

        # namespace 块
        ns_m = re.match(r"namespace\b([^{;]*)\{", clean[pos:end])
        if ns_m:
            brace_idx = pos + ns_m.end() - 1
            close_brace = _find_matching_brace(clean, brace_idx, limit=end)
            ns_name = " ".join(ns_m.group(1).split())
            next_prefix = f"{scope_prefix}{ns_name}::" if ns_name else scope_prefix
            _scan_cpp_scope(clean, no_comments, brace_idx + 1, close_brace, next_prefix, None, symbols, seen_keys, line_index)
            pos = close_brace + 1
            continue

        # extern "C" { ... }
        ext_m = re.match(r'extern\s+"[^"]*"\s*\{', clean[pos:end])
        if ext_m:
            brace_idx = pos + ext_m.end() - 1
            close_brace = _find_matching_brace(clean, brace_idx, limit=end)
            _scan_cpp_scope(clean, no_comments, brace_idx + 1, close_brace, scope_prefix, class_name, symbols, seen_keys, line_index)
            pos = close_brace + 1
            continue

        # class / struct / enum 声明（排除返回类型为 class/struct 的函数，如 struct Foo* make();）
        type_m = _CPP_TYPE_HEAD_RE.match(clean, pos, end)
        if type_m:
            term_idx, term_ch, _ = _find_cpp_decl_end(clean, pos, end)
            head_clean = clean[pos:term_idx]
            if term_ch == "{" and "(" not in head_clean:
                close_brace = _find_matching_brace(clean, term_idx, limit=end)
                kind_kw = type_m.group(1)
                head_before_colon = head_clean.split(":", 1)[0]
                type_name_m = re.search(r"([A-Za-z_]\w*)\s*(?:final\s*)?$", head_before_colon)
                if type_name_m:
                    tname = type_name_m.group(1)
                    full_tname = f"{scope_prefix}{tname}"
                    start_line = _line_at(line_index, pos)
                    end_line = _line_at(line_index, close_brace)
                    sig = " ".join(no_comments[pos:term_idx].split())
                    key = (full_tname, start_line, sig)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        symbols.append({
                            "name": full_tname,
                            "kind": "type",
                            "signature": sig,
                            "start_line": start_line,
                            "end_line": end_line,
                        })
                    if kind_kw in ("class", "struct"):
                        _scan_cpp_scope(
                            clean,
                            no_comments,
                            term_idx + 1,
                            close_brace,
                            f"{full_tname}::",
                            tname,
                            symbols,
                            seen_keys,
                            line_index,
                        )
                pos = close_brace + 1
                continue

        # 普通声明 / 函数 / 成员函数 / 构造与析构 / 运算符重载
        term_idx, term_ch, sig_end_idx = _find_cpp_decl_end(clean, pos, end)
        if not term_ch:
            break

        hdr_clean = clean[pos:sig_end_idx]
        hdr_sig = no_comments[pos:sig_end_idx]
        if term_ch == "{":
            close_brace = _find_matching_brace(clean, term_idx, limit=end)
            end_pos_for_line = close_brace
            next_pos = close_brace + 1
        else:
            end_pos_for_line = term_idx
            next_pos = term_idx + 1

        parsed = _extract_cpp_callable_info(hdr_clean, hdr_sig, scope_prefix, class_name)
        if parsed is not None:
            full_name, sig = parsed
            start_line = _line_at(line_index, pos)
            end_line = _line_at(line_index, end_pos_for_line)
            key = (full_name, start_line, sig)
            if key not in seen_keys:
                seen_keys.add(key)
                symbols.append({
                    "name": full_name,
                    "kind": "function",
                    "signature": sig,
                    "start_line": start_line,
                    "end_line": end_line,
                })

        pos = next_pos


def extract_cpp_symbols(source: str) -> list[dict[str, Any]]:
    """提取 C/C++ 类/结构体/枚举、函数、构造/析构函数及运算符重载签名与起止行号（不修改原文件）"""
    clean = _mask_c_style_source(source, mask_strings=True, mask_single_quotes=True)
    no_comments = _mask_c_style_source(source, mask_strings=False, mask_single_quotes=True)
    symbols: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int, str]] = set()
    line_index = _build_line_index(clean)
    _scan_cpp_scope(clean, no_comments, 0, len(clean), "", None, symbols, seen_keys, line_index)
    symbols.sort(key=lambda item: (item["start_line"], item["name"]))
    return symbols


def _extract_verilog_callable_name(header_after_kw: str) -> str:
    """从 Verilog function/task 关键字之后、首个 ';' 之前的头部文本中提取真实符号名"""
    text = header_after_kw.strip()
    if not text:
        return ""
    # 若为 ANSI 风格（末尾带参数列表 (...)），剥离末尾参数列表后再取最后一个标识符
    paren_idx = text.find("(")
    before_paren = text[:paren_idx] if paren_idx != -1 else text
    ids = re.findall(r"[A-Za-z_]\w*", before_paren)
    return ids[-1] if ids else ""


def extract_verilog_symbols(source: str) -> list[dict[str, Any]]:
    """提取 Verilog/SystemVerilog module / function / task 块与端口/参数/返回值签名（不修改原文件）"""
    # Verilog 中单引号用于 8'd0 / 1'b0 进制字面量，不能当作 C 字符字面量剥离
    clean = _mask_c_style_source(source, mask_strings=True, mask_single_quotes=False)
    no_comments = _mask_c_style_source(source, mask_strings=False, mask_single_quotes=False)
    line_index = _build_line_index(clean)
    symbols: list[dict[str, Any]] = []

    block_re = re.compile(r"\b(module|function|task)\b")
    end_kw_map = {"module": "endmodule", "function": "endfunction", "task": "endtask"}
    body_port_re = re.compile(r"(?m)(?:^|(?<=;))\s*((?:input|output|inout|parameter)\b[^;]*;)")
    nested_subblock_re = re.compile(r"\b(?:function\b.*?\bendfunction|task\b.*?\bendtask)\b", re.S)

    for m in block_re.finditer(clean):
        kind = m.group(1)
        end_kw = end_kw_map[kind]
        end_match = re.search(rf"\b{end_kw}\b", clean[m.end() :])
        end_pos = (m.end() + end_match.end()) if end_match else len(clean)
        start_line = _line_at(line_index, m.start())
        end_line = _line_at(line_index, max(m.start(), end_pos - 1))

        semi_idx = clean.find(";", m.end(), end_pos)
        if semi_idx == -1:
            continue

        header_clean = clean[m.end() : semi_idx]
        header_sig = " ".join(no_comments[m.start() : semi_idx].split())

        if kind == "module":
            mod_name_m = re.match(r"\s*(?:automatic\s+|static\s+)?([A-Za-z_]\w*)", header_clean)
            if not mod_name_m:
                continue
            name = mod_name_m.group(1)
            body_raw = no_comments[semi_idx + 1 : end_pos]
            # 排除模块内部 function/task 自己的 input/output 声明，避免污染 module 端口签名
            body_for_mod = nested_subblock_re.sub(" ", body_raw)
            body_decls = [" ".join(bm.group(1).split()) for bm in body_port_re.finditer(body_for_mod)]
            sig = f"{header_sig} ; {' '.join(body_decls)}" if body_decls else header_sig
        else:
            name = _extract_verilog_callable_name(header_clean)
            if not name:
                continue
            body_raw = no_comments[semi_idx + 1 : end_pos]
            body_decls = [" ".join(bm.group(1).split()) for bm in body_port_re.finditer(body_raw)]
            sig = f"{header_sig} ; {' '.join(body_decls)}" if body_decls else header_sig

        symbols.append({
            "name": name,
            "kind": kind,
            "signature": sig,
            "start_line": start_line,
            "end_line": end_line,
        })

    symbols.sort(key=lambda item: (item["start_line"], item["name"]))
    return symbols


def extract_symbols(source: str, filename: str = "<string>") -> list[dict[str, Any]]:
    """按文件后缀统一提取符号名、类别、签名与行号区间（支持 .py / C·C++ / Verilog）"""
    ext = _detect_suffix(filename)
    if ext in CPP_EXTS:
        return extract_cpp_symbols(source)
    if ext in VERILOG_EXTS:
        return extract_verilog_symbols(source)

    tree = ast.parse(source, filename=filename)
    py_symbols: list[dict[str, Any]] = []

    def _walk_py(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                full_name = f"{prefix}{node.name}"
                py_symbols.append({
                    "name": full_name,
                    "kind": "function",
                    "signature": _format_func_signature(node),
                    "start_line": getattr(node, "lineno", 1),
                    "end_line": getattr(node, "end_lineno", getattr(node, "lineno", 1)),
                })
            elif isinstance(node, ast.ClassDef):
                full_name = f"{prefix}{node.name}"
                py_symbols.append({
                    "name": full_name,
                    "kind": "class",
                    "signature": _format_class_signature(node),
                    "start_line": getattr(node, "lineno", 1),
                    "end_line": getattr(node, "end_lineno", getattr(node, "lineno", 1)),
                })
                _walk_py(node.body, f"{full_name}.")
            elif isinstance(node, CONTAINER_NODES):
                _walk_py(node.body, prefix)
                for attr in ("orelse", "finalbody"):
                    sub = getattr(node, attr, None)
                    if sub:
                        _walk_py(sub, prefix)
                for handler in getattr(node, "handlers", []):
                    _walk_py(handler.body, prefix)
            elif hasattr(ast, "Match") and isinstance(node, ast.Match):
                for case in node.cases:
                    _walk_py(case.body, prefix)

    _walk_py(tree.body, "")
    return py_symbols


def extract_signatures(source: str, filename: str = "<string>") -> dict[str, str]:
    """解析源码并提取接口签名映射（支持 Python AST 及 C/C++、Verilog 轻量符号提取）"""
    ext = _detect_suffix(filename)
    if ext in CPP_EXTS or ext in VERILOG_EXTS:
        sigs: dict[str, str] = {}
        for item in extract_symbols(source, filename=filename):
            _record_signature(sigs, item["name"], item["signature"])
        return sigs

    tree = ast.parse(source, filename=filename)
    signatures: dict[str, str] = {}
    _collect_body(tree.body, "", signatures)
    return signatures

def _match_module_file(
    base_dir: Path,
    parts: list[str],
    root_resolved: Path,
) -> Path | None:
    """尝试将模块路径段解析为仓库内的 .py 文件或包的 __init__.py"""
    if not parts:
        candidates = [base_dir / "__init__.py"]
    else:
        target = base_dir.joinpath(*parts)
        candidates = [target.with_suffix(".py"), target / "__init__.py"]

    for cand in candidates:
        try:
            resolved = cand.resolve()
            resolved.relative_to(root_resolved)
        except (OSError, ValueError):
            continue
        if resolved.is_file():
            return resolved
    return None


def extract_local_dependencies(file_path: Path, repo_root: Path) -> list[str]:
    """解析单个 Python 文件的 import/from-import，返回其依赖的仓库内本地 .py 文件路径列表"""
    root_resolved = repo_root.resolve()
    file_resolved = file_path.resolve()
    if not file_resolved.is_file():
        return []

    try:
        tree = ast.parse(_read_text(file_resolved), filename=str(file_resolved))
    except (OSError, SyntaxError, ValueError, RecursionError):
        return []

    search_roots = [root_resolved]
    src_dir = root_resolved / "src"
    if src_dir.is_dir():
        search_roots.append(src_dir)

    deps: set[str] = set()

    def _add_if_local(resolved: Path | None) -> None:
        if resolved is None or resolved == file_resolved:
            return
        try:
            rel = resolved.relative_to(root_resolved).as_posix()
            deps.add(rel)
        except ValueError:
            pass

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = [p for p in alias.name.split(".") if p]
                for base in search_roots:
                    hit = _match_module_file(base, parts, root_resolved)
                    if hit is not None:
                        _add_if_local(hit)
                        break
        elif isinstance(node, ast.ImportFrom):
            mod_parts = [p for p in (node.module or "").split(".") if p]
            if node.level > 0:
                base_dir = file_resolved.parent
                escaped = False
                for _ in range(node.level - 1):
                    base_dir = base_dir.parent
                    try:
                        base_dir.relative_to(root_resolved)
                    except ValueError:
                        escaped = True
                        break
                if escaped:
                    continue
                candidate_bases = [base_dir]
            else:
                candidate_bases = search_roots

            for base in candidate_bases:
                matched_any = False
                for alias in node.names:
                    if alias.name == "*":
                        hit = _match_module_file(base, mod_parts, root_resolved)
                        if hit is not None:
                            _add_if_local(hit)
                            matched_any = True
                        continue

                    sub_hit = _match_module_file(
                        base, [*mod_parts, alias.name], root_resolved
                    )
                    if sub_hit is not None:
                        _add_if_local(sub_hit)
                        matched_any = True
                    elif mod_parts:
                        mod_hit = _match_module_file(base, mod_parts, root_resolved)
                        if mod_hit is not None:
                            _add_if_local(mod_hit)
                            matched_any = True

                if matched_any:
                    break

    return sorted(deps)


def diff_sources(
    old_source: str,
    new_source: str,
    file_path: str = "<string>",
) -> dict[str, Any]:
    """比对两版源码的接口签名差异（支持 Python / C·C++ / Verilog）；遇到语法或解析错误时安全返回错误信息"""
    try:
        old_sigs = extract_signatures(old_source, filename=f"{file_path}(old)")
        new_sigs = extract_signatures(new_source, filename=f"{file_path}(new)")
    except (SyntaxError, ValueError, RecursionError) as e:
        lineno = getattr(e, "lineno", None)
        msg = getattr(e, "msg", None) or str(e)
        loc = f"（第 {lineno} 行）" if lineno is not None else ""
        return {
            "file": file_path,
            "has_changes": False,
            "added": [],
            "removed": [],
            "modified": [],
            "error": f"语法解析失败{loc}：{msg}",
        }

    old_keys = set(old_sigs)
    new_keys = set(new_sigs)

    added = [
        {"symbol": k, "signature": new_sigs[k]}
        for k in sorted(new_keys - old_keys)
    ]
    removed = [
        {"symbol": k, "signature": old_sigs[k]}
        for k in sorted(old_keys - new_keys)
    ]
    modified = [
        {"symbol": k, "old": old_sigs[k], "new": new_sigs[k]}
        for k in sorted(old_keys & new_keys)
        if old_sigs[k] != new_sigs[k]
    ]

    return {
        "file": file_path,
        "has_changes": bool(added or removed or modified),
        "added": added,
        "removed": removed,
        "modified": modified,
        "error": None,
    }


def format_diff_report(diff: dict[str, Any]) -> str:
    """将差异结果格式化为易读摘要（供终端打印及后续写入 Agent 信箱）"""
    file_label = diff.get("file") or "<string>"
    if diff.get("error"):
        return f"[跳过] {file_label}: {diff['error']}"

    if not diff.get("has_changes"):
        return f"[无接口变动] {file_label} 仅修改了内部实现或注释，对外签名未变。"

    lines = [f"[接口变动] {file_label} 检测到以下签名变化："]
    for item in diff["added"]:
        lines.append(f"  + 新增 {item['symbol']}: {item['signature']}")
    for item in diff["removed"]:
        lines.append(f"  - 删除 {item['symbol']}: {item['signature']}")
    for item in diff["modified"]:
        lines.append(f"  ~ 修改 {item['symbol']}:")
        lines.append(f"      旧: {item['old']}")
        lines.append(f"      新: {item['new']}")
    return "\n".join(lines)


def _read_text(path: Path) -> str:
    """按 utf-8-sig -> utf-8 -> gb18030 依次尝试解码，兼容 BOM 与中文 GBK 源码"""
    raw = path.read_bytes()
    last_err: UnicodeDecodeError | None = None
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError as e:
            last_err = e
    raise ValueError(f"无法解码文件 {path}（已尝试 UTF-8 / GB18030）：{last_err}") from last_err


def _display_path(path: Path) -> str:
    """优先返回相对当前工作目录的路径，跨目录或跨盘符时回退为绝对路径"""
    resolved = path.resolve()
    try:
        return resolved.relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return str(resolved)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Agent-VCS 多语言接口签名与依赖分析器（接口签名支持 Python / C·C++ / Verilog）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_inspect = sub.add_parser("inspect", help="提取单个源码文件的接口签名（支持 .py / C·C++ / Verilog）")
    p_inspect.add_argument("file", help="源码文件路径")
    p_inspect.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    p_diff = sub.add_parser("diff", help="比对两个源码文件的接口签名差异（支持 .py / C·C++ / Verilog）")
    p_diff.add_argument("old_file", help="旧版本文件路径")
    p_diff.add_argument("new_file", help="新版本文件路径")
    p_diff.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    p_deps = sub.add_parser("deps", help="扫描单个 Python 文件的仓库内本地模块依赖")
    p_deps.add_argument("file", help="Python 文件路径")
    p_deps.add_argument("--root", default=".", help="仓库根目录（默认当前目录）")
    p_deps.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    try:
        if args.cmd == "inspect":
            path = Path(args.file)
            sigs = extract_signatures(_read_text(path), filename=str(path))
            if args.json:
                print(json.dumps(sigs, ensure_ascii=False, indent=2))
            else:
                print(f"[接口清单] {_display_path(path)}（共 {len(sigs)} 项）：")
                for name, sig in sigs.items():
                    print(f"  - {name}: {sig}")
            return 0

        if args.cmd == "deps":
            path = Path(args.file)
            root = Path(args.root)
            deps = extract_local_dependencies(path, root)
            if args.json:
                print(json.dumps(deps, ensure_ascii=False, indent=2))
            else:
                print(f"[本地依赖] {_display_path(path)}（共 {len(deps)} 项）：")
                for dep in deps:
                    print(f"  - {dep}")
            return 0

        old_path = Path(args.old_file)
        new_path = Path(args.new_file)
        diff = diff_sources(
            _read_text(old_path),
            _read_text(new_path),
            file_path=_display_path(new_path),
        )
        if args.json:
            print(json.dumps(diff, ensure_ascii=False, indent=2))
        else:
            print(format_diff_report(diff))
        return 1 if diff.get("error") else 0
    except (OSError, SyntaxError, ValueError, RecursionError, UnicodeDecodeError) as e:
        print(f"[错误] {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())