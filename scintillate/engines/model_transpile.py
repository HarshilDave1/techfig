"""Restricted Python -> JavaScript transpiler for Scintillate models.

Two layers share one AST whitelist:

1. *Binding expressions* — ``expr_to_js`` (T2 behaviour, unchanged): the small
   expression subset accepted by ``scintillate.engines.params.safe_eval``.  An
   optional ``extra_funcs`` set (T3) whitelists calls to model functions.
2. *Model functions* (T3) — ``module_to_js`` / ``function_to_js`` transpile a
   restricted Python module (top-level ``def`` blocks only) so the same
   numerical model can run inside the interactive SVG runtime.  The Python
   side executes the identical source via ``exec_model_source`` after the
   same ``validate_model_source`` pass, so ``verify_model`` can cross-check
   both implementations numerically with Node.

Supported statement subset (anything else raises :class:`TranspileError`,
a ``ValueError`` subclass, with the source line number): ``return``,
assignment / augmented assignment, 2-name tuple unpacking,
``for i in range(...)`` (1-3 args), ``while``, ``if/elif/else``, ``pass``,
``break``/``continue``, bare call statements, a leading docstring, and
``<list>.append(x)`` statements.  Expressions add (on top of the binding
subset): calls to other model functions.

Mappings: ``**`` -> ``Math.pow(a, b)``; ``//`` -> ``Math.floor(a / b)``;
``range`` -> JS for-loop; ``.append`` -> ``.push``; ``len(x)`` -> ``x.length``;
``sum(xs)`` -> ``xs.reduce((a, b) => a + b, 0)`` inside model functions
(binding expressions keep the T2 ``__tf_sum`` runtime helper);
``abs/min/max/round`` -> ``Math.*``; ``math.X`` -> ``Math.X``.

Known parity notes — surfaced by ``verify_model`` rather than silently
ignored: ``%`` follows the dividend's sign in JS but the divisor's in Python
(negative operands disagree); a JS for-loop leaves its induction variable one
increment past the final Python iteration value if read after the loop;
Python raises ``ZeroDivisionError`` where JS yields ``Infinity``.

Residual risk: Python models execute in a restricted AST sandbox with bounded loop
iterations (``MAX_LOOP_ITERATIONS``), but in-process execution has no hard wall-clock
timeout; environments evaluating untrusted models should enforce process-level execution
timeouts (e.g. timeout / subprocessing).
"""
import ast
import json
import math
import random
import shutil
import subprocess
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

_MATH_CONST = {"pi": "PI", "e": "E", "tau": "TAU", "inf": "Infinity", "nan": "NaN"}
_MATH_FUNCS = {
    "sin", "cos", "tan", "asin", "acos", "atan", "atan2", "sqrt", "exp",
    "log", "log10", "log2", "fabs", "floor", "ceil", "hypot", "pow",
    "cbrt", "trunc",
}
_MATH_ARITY = {"pow": (2, 2), "atan2": (2, 2), "hypot": (1, None)}
_HELPER_FUNCS = {"abs", "min", "max", "round", "len", "fmt", "sum"}
_BIN_OPS = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.Mod: "%"}
_CMP_OPS = {
    ast.Eq: "===", ast.NotEq: "!==", ast.Lt: "<", ast.LtE: "<=",
    ast.Gt: ">", ast.GtE: ">=",
}

# Names a model source may not define or assign (they shadow the helper
# namespace shared by the Python and JS sides).
_RESERVED_NAMES = {"math", "abs", "min", "max", "round", "len", "sum", "range", "fmt"}

# Python identifiers that would break the emitted JavaScript.
_JS_RESERVED = {
    "break", "case", "catch", "class", "const", "continue", "debugger",
    "default", "delete", "do", "else", "export", "extends", "finally",
    "for", "function", "if", "import", "in", "instanceof", "let", "new",
    "return", "super", "switch", "this", "throw", "try", "typeof", "var",
    "void", "while", "with", "yield", "enum", "await", "null", "true",
    "false", "undefined", "NaN", "Infinity", "arguments", "eval",
    "Math", "__fmt", "__tf_sum", "__tf_d", "__tf_series_d",
}

# Helper calls and math members allowed inside model functions (must have
# mappings in BOTH the Python exec namespace and the JS emitter).
_MODEL_HELPERS = {"len", "sum", "abs", "min", "max", "round"}
_MODEL_MATH = _MATH_FUNCS | set(_MATH_CONST)


class TranspileError(ValueError):
    """Raised when a node has no JavaScript mapping or fails the whitelist."""


class _Ctx:
    """Transpile context.

    ``extra_funcs``: names allowed as plain call targets (model functions).
    ``module_mode``: True while transpiling a model function body — enables
    the ``sum`` -> ``reduce`` and ``<list>.append`` -> ``push`` mappings and
    rejects ``fmt``.  Binding expressions (ctx=None) behave exactly as T2.
    """

    __slots__ = ("extra_funcs", "module_mode")

    def __init__(self, extra_funcs: Iterable[str] = (), module_mode: bool = False):
        self.extra_funcs = frozenset(extra_funcs)
        self.module_mode = module_mode


def expr_to_js(expr: str, extra_funcs: Optional[Iterable[str]] = None) -> str:
    """Transpile a restricted Python expression to JavaScript source.

    Args:
        expr: Python expression string.
        extra_funcs: Optional names (e.g. model functions) allowed as call
            targets.  Without it the T2 binding-subset behaviour is exact.

    Raises:
        TranspileError: On syntax errors or unsupported AST nodes (also a
            ValueError, matching the T2 contract).
    """
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise TranspileError(f"Invalid expression syntax: {expr!r}") from exc
    ctx = _Ctx(extra_funcs=extra_funcs) if extra_funcs else None
    return _trans(tree.body, ctx)


def _trans(node: ast.AST, ctx: Optional[_Ctx] = None) -> str:
    if isinstance(node, ast.Constant):
        v = node.value
        if isinstance(v, bool):
            return "true" if v else "false"
        if v is None:
            return "null"
        if isinstance(v, (int, float)):
            return repr(v)
        if isinstance(v, str):
            return json.dumps(v)
        raise TranspileError(f"Unsupported constant: {v!r}")
    if isinstance(node, ast.Name):
        return "Math" if node.id == "math" else node.id
    if isinstance(node, (ast.List, ast.Tuple)):
        return "[" + ", ".join(_trans(e, ctx) for e in node.elts) + "]"
    if isinstance(node, ast.Subscript):
        sl = node.slice
        if isinstance(sl, ast.Slice):
            raise TranspileError("Slices are not supported in JS transpile")
        return f"{_trans(node.value, ctx)}[{_trans(sl, ctx)}]"
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Pow):
            return f"Math.pow({_trans(node.left, ctx)}, {_trans(node.right, ctx)})"
        if isinstance(node.op, ast.FloorDiv):
            return f"Math.floor({_trans(node.left, ctx)} / {_trans(node.right, ctx)})"
        op = _BIN_OPS.get(type(node.op))
        if op is None:
            raise TranspileError(f"Unsupported binary operator: {type(node.op).__name__}")
        return f"({_trans(node.left, ctx)} {op} {_trans(node.right, ctx)})"
    if isinstance(node, ast.UnaryOp):
        o = _trans(node.operand, ctx)
        if isinstance(node.op, ast.USub):
            return f"(-{o})"
        if isinstance(node.op, ast.UAdd):
            return f"(+{o})"
        if isinstance(node.op, ast.Not):
            return f"(!{o})"
        raise TranspileError(f"Unsupported unary operator: {type(node.op).__name__}")
    if isinstance(node, ast.Compare):
        parts: List[str] = []
        left = node.left
        for op, comp in zip(node.ops, node.comparators):
            js_op = _CMP_OPS.get(type(op))
            if js_op is None:
                raise TranspileError(f"Unsupported comparison: {type(op).__name__}")
            parts.append(f"{_trans(left, ctx)} {js_op} {_trans(comp, ctx)}")
            left = comp
        return "(" + " && ".join(parts) + ")"
    if isinstance(node, ast.BoolOp):
        js_op = "&&" if isinstance(node.op, ast.And) else "||"
        return "(" + f" {js_op} ".join(_trans(v, ctx) for v in node.values) + ")"
    if isinstance(node, ast.IfExp):
        return (f"({_trans(node.test, ctx)} ? {_trans(node.body, ctx)}"
                f" : {_trans(node.orelse, ctx)})")
    if isinstance(node, ast.Attribute):
        if not (isinstance(node.value, ast.Name) and node.value.id == "math"):
            raise TranspileError("Only 'math.<name>' attribute access is supported")
        if node.attr in _MATH_CONST:
            return f"Math.{_MATH_CONST[node.attr]}"
        raise TranspileError(f"math.{node.attr} has no JS mapping")
    if isinstance(node, ast.Call):
        return _trans_call(node, ctx)
    raise TranspileError(f"Unsupported node: {type(node).__name__}")


def _trans_call(node: ast.Call, ctx: Optional[_Ctx]) -> str:
    if node.keywords:
        raise TranspileError("Keyword arguments are not supported")
    args = [_trans(a, ctx) for a in node.args]
    func = node.func

    if isinstance(func, ast.Attribute):
        if isinstance(func.value, ast.Name) and func.value.id == "math":
            name = func.attr
            if name in _MATH_CONST:
                raise TranspileError(f"math.{name} is a constant, not a function")
            if name not in _MATH_FUNCS:
                raise TranspileError(f"math.{name} has no JS mapping")
            lo, hi = _MATH_ARITY.get(name, (1, 1))
            if len(args) < lo or (hi is not None and len(args) > hi):
                hi_repr = "n" if hi is None else hi
                raise TranspileError(
                    f"math.{name}: expected {lo}..{hi_repr} args, got {len(args)}"
                )
            return f"Math.{name}({', '.join(args)})"
        if (
            ctx is not None and ctx.module_mode
            and func.attr == "append" and isinstance(func.value, ast.Name)
        ):
            if len(args) != 1:
                raise TranspileError(".append takes exactly 1 argument")
            return f"{func.value.id}.push({args[0]})"
        raise TranspileError("Only 'math.<fn>(...)' calls are supported")

    if isinstance(func, ast.Name):
        name = func.id
        if name in _HELPER_FUNCS:
            if name == "len":
                if len(args) != 1:
                    raise TranspileError("len() takes exactly 1 argument")
                return f"{args[0]}.length"
            if name == "fmt":
                if ctx is not None and ctx.module_mode:
                    raise TranspileError("fmt() is not allowed in model functions")
                if len(args) != 2:
                    raise TranspileError("fmt() takes exactly 2 arguments")
                return f"__fmt({', '.join(args)})"
            if name == "sum":
                if len(args) != 1:
                    raise TranspileError("sum() takes exactly 1 argument")
                if ctx is not None and ctx.module_mode:
                    return f"{args[0]}.reduce((a, b) => a + b, 0)"
                return f"__tf_sum({args[0]})"
            if name in ("min", "max"):
                if not args:
                    raise TranspileError(f"{name}() takes at least 1 argument")
                if len(args) == 1:
                    return f"Math.{name}(...{args[0]})"
                return f"Math.{name}({', '.join(args)})"
            if name == "round":
                if len(args) == 1:
                    return f"__tf_round_even({args[0]}, 0)"
                if len(args) == 2:
                    return f"__tf_round_even({args[0]}, {args[1]})"
                raise TranspileError("round() takes 1 or 2 arguments")
            return f"Math.{name}({', '.join(args)})"
        if ctx is not None and name in ctx.extra_funcs:
            return f"{name}({', '.join(args)})"
        if ctx is not None and ctx.module_mode and name == "range":
            raise TranspileError("range() is only allowed in for-loop headers")
        raise TranspileError(f"Function '{name}' has no JS mapping")

    raise TranspileError("Unsupported call form")


# ---- model-source validation (shared by transpiler and Python exec) --------


def _verr(node: ast.AST, msg: str) -> TranspileError:
    lineno = getattr(node, "lineno", 0)
    return TranspileError(f"line {lineno}: {msg}")


_ALLOWED_MODEL_NODE_TYPES = (
    ast.Module,
    ast.FunctionDef,
    ast.arguments,
    ast.arg,
    # Statements
    ast.Return,
    ast.Assign,
    ast.AugAssign,
    ast.For,
    ast.While,
    ast.If,
    ast.Pass,
    ast.Break,
    ast.Continue,
    ast.Expr,
    # Expressions
    ast.Constant,
    ast.Name,
    ast.List,
    ast.Tuple,
    ast.Subscript,
    ast.BinOp,
    ast.UnaryOp,
    ast.Compare,
    ast.BoolOp,
    ast.IfExp,
    ast.Attribute,
    ast.Call,
    # Contexts
    ast.Load,
    ast.Store,
    # Binary operators
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.Pow,
    # Unary operators
    ast.USub,
    ast.UAdd,
    ast.Not,
    # Comparison operators
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    # Boolean operators
    ast.And,
    ast.Or,
)


def _check_ident(name: str, lineno: int, kind: str) -> None:
    if "__" in name:
        raise TranspileError(f"line {lineno}: dunder name '{name}' is not allowed")
    if name in _RESERVED_NAMES:
        raise TranspileError(f"line {lineno}: '{name}' is not allowed as a {kind}")
    if name in _JS_RESERVED:
        raise TranspileError(f"line {lineno}: '{name}' is a reserved JavaScript word")


def _is_docstring_stmt(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _skip_docstring(body: List[ast.stmt]) -> List[ast.stmt]:
    if body and _is_docstring_stmt(body[0]):
        return body[1:]
    return body


def _collect_locals(body: List[ast.stmt]) -> Set[str]:
    """Names assigned anywhere in the function (Python scoping: local everywhere)."""
    out: Set[str] = set()

    def add(target: ast.expr) -> None:
        if isinstance(target, ast.Name):
            out.add(target.id)
        elif isinstance(target, ast.Tuple):
            for e in target.elts:
                if isinstance(e, ast.Name):
                    out.add(e.id)

    def walk(stmts: List[ast.stmt]) -> None:
        for s in stmts:
            if isinstance(s, ast.Assign):
                for t in s.targets:
                    add(t)
            elif isinstance(s, ast.AugAssign):
                add(s.target)
            elif isinstance(s, ast.For):
                add(s.target)
                walk(s.body)
            elif isinstance(s, (ast.While, ast.If)):
                walk(s.body)
                walk(s.orelse)

    walk(_skip_docstring(body))
    return out


class _FnCheck:
    """Whitelist validator for one model function body."""

    def __init__(self, fn: ast.FunctionDef, known: Set[str]):
        self.fn = fn
        self.known = known
        self.params = {a.arg for a in fn.args.args}
        self.locals = _collect_locals(fn.body)

    def _known_name(self, name: str) -> bool:
        return name in self.params or name in self.locals or name in self.known

    def _check_target_name(self, node: ast.Name) -> None:
        _check_ident(node.id, node.lineno, "variable name")
        if node.id in self.known:
            raise _verr(node, f"variable '{node.id}' collides with a model function name")

    def check_stmt(self, node: ast.stmt) -> None:
        # An Expr whose value is a bare tuple/name/list attribute access
        # (e.g. an unused docstring) is handled via _check_call below.
        if isinstance(node, ast.Return):
            if node.value is not None:
                self.check_expr(node.value)
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    self._check_target_name(t)
                elif isinstance(t, ast.Tuple):
                    if len(t.elts) != 2 or not all(isinstance(e, ast.Name) for e in t.elts):
                        raise _verr(node, "only 2-name tuple unpacking is supported")
                    for e in t.elts:
                        self._check_target_name(e)
                else:
                    raise _verr(
                        node, f"assignment target '{type(t).__name__}' is not supported"
                    )
            self.check_expr(node.value)
        elif isinstance(node, ast.AugAssign):
            if not isinstance(node.target, ast.Name):
                raise _verr(node, "augmented assignment target must be a plain name")
            self._check_target_name(node.target)
            if not isinstance(
                node.op,
                (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod, ast.FloorDiv, ast.Pow),
            ):
                raise _verr(node, "augmented assignment operator is not supported")
            self.check_expr(node.value)
        elif isinstance(node, ast.For):
            if not isinstance(node.target, ast.Name):
                raise _verr(node, "for-loop target must be a plain name")
            self._check_target_name(node.target)
            it = node.iter
            if not (
                isinstance(it, ast.Call)
                and isinstance(it.func, ast.Name)
                and it.func.id == "range"
            ):
                raise _verr(node, "for loops must iterate over range(...)")
            if not 1 <= len(it.args) <= 3:
                raise _verr(node, "range() takes 1 to 3 arguments")
            if it.keywords:
                raise _verr(node, "range() does not accept keyword arguments")
            for a in it.args:
                self.check_expr(a)
            if node.orelse:
                raise _verr(node, "for/else is not supported")
            for s in node.body:
                self.check_stmt(s)
        elif isinstance(node, ast.While):
            self.check_expr(node.test)
            if node.orelse:
                raise _verr(node, "while/else is not supported")
            for s in node.body:
                self.check_stmt(s)
        elif isinstance(node, ast.If):
            self.check_expr(node.test)
            for s in node.body:
                self.check_stmt(s)
            for s in node.orelse:
                self.check_stmt(s)
        elif isinstance(node, (ast.Pass, ast.Break, ast.Continue)):
            pass
        elif isinstance(node, ast.Expr):
            if _is_docstring_stmt(node):
                raise _verr(node, "string statements are only allowed as the docstring")
            self.check_expr(node.value, allow_append=True)
        else:
            raise _verr(
                node, f"statement '{type(node).__name__}' is not allowed in model functions"
            )

    def check_expr(self, node: ast.expr, allow_append: bool = False) -> None:
        if isinstance(node, ast.Constant):
            return
        if isinstance(node, ast.Name):
            _check_ident(node.id, node.lineno, "name")
            if not (node.id == "math" or self._known_name(node.id)):
                raise _verr(node, f"name '{node.id}' is not defined in the model")
            return
        if isinstance(node, (ast.List, ast.Tuple)):
            for e in node.elts:
                self.check_expr(e)
            return
        if isinstance(node, ast.Subscript):
            if isinstance(node.slice, ast.Slice):
                raise _verr(node, "slices are not supported")
            self.check_expr(node.value)
            self.check_expr(node.slice)
            return
        if isinstance(node, ast.BinOp):
            if not isinstance(
                node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow)
            ):
                raise _verr(node, f"operator '{type(node.op).__name__}' is not supported")
            self.check_expr(node.left)
            self.check_expr(node.right)
            return
        if isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, (ast.USub, ast.UAdd, ast.Not)):
                raise _verr(node, f"operator '{type(node.op).__name__}' is not supported")
            self.check_expr(node.operand)
            return
        if isinstance(node, ast.Compare):
            for op in node.ops:
                if not isinstance(
                    op, (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)
                ):
                    raise _verr(node, f"comparison '{type(op).__name__}' is not supported")
            self.check_expr(node.left)
            for c in node.comparators:
                self.check_expr(c)
            return
        if isinstance(node, ast.BoolOp):
            for v in node.values:
                self.check_expr(v)
            return
        if isinstance(node, ast.IfExp):
            self.check_expr(node.test)
            self.check_expr(node.body)
            self.check_expr(node.orelse)
            return
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id == "math":
                if node.attr not in _MODEL_MATH:
                    raise _verr(node, f"math.{node.attr} is not supported in models")
                return
            raise _verr(node, "only 'math.<name>' attribute access is allowed")
        if isinstance(node, ast.Call):
            self._check_call(node, allow_append)
            return
        raise _verr(
            node, f"expression '{type(node).__name__}' is not allowed in model functions"
        )

    def _check_call(self, node: ast.Call, allow_append: bool) -> None:
        if node.keywords:
            raise _verr(node, "keyword arguments are not supported")
        func = node.func
        if isinstance(func, ast.Attribute):
            if isinstance(func.value, ast.Name) and func.value.id == "math":
                if func.attr not in _MODEL_MATH:
                    raise _verr(node, f"math.{func.attr} is not supported in models")
            elif (
                allow_append
                and isinstance(func.value, ast.Name)
                and func.attr == "append"
                and len(node.args) == 1
            ):
                if not self._known_name(func.value.id):
                    raise _verr(node, f"name '{func.value.id}' is not defined in the model")
            else:
                raise _verr(
                    node, "only 'math.<fn>' calls (or '<list>.append' statements) are allowed"
                )
        elif isinstance(func, ast.Name):
            if func.id == "range":
                raise _verr(node, "range() is only allowed in for-loop headers")
            if func.id not in _MODEL_HELPERS and func.id not in self.known:
                raise _verr(node, f"call to '{func.id}' is not defined in the model")
            if func.id == "len" and len(node.args) != 1:
                raise _verr(node, "len() takes exactly 1 argument")
            if func.id == "sum" and len(node.args) != 1:
                raise _verr(node, "sum() takes exactly 1 argument")
            if func.id in ("min", "max") and len(node.args) < 1:
                raise _verr(node, f"{func.id}() takes at least 1 argument")
            if func.id == "round" and len(node.args) not in (1, 2):
                raise _verr(node, "round() takes 1 or 2 arguments")
        else:
            raise _verr(node, "unsupported call form")
        for a in node.args:
            self.check_expr(a)


def _validate_node_allowlist(root: ast.AST) -> None:
    if getattr(root, "type_ignores", None):
        raise _verr(root, "type comments are not allowed")
    for node in ast.walk(root):
        if not isinstance(node, _ALLOWED_MODEL_NODE_TYPES):
            raise _verr(node, f"syntax '{type(node).__name__}' is not allowed in model source")

        if getattr(node, "type_comment", None) is not None:
            raise _verr(node, "type comments are not allowed")

        if isinstance(node, ast.Name):
            if "__" in node.id:
                raise _verr(node, f"dunder name '{node.id}' is not allowed")

        elif isinstance(node, ast.Attribute):
            if "__" in node.attr:
                raise _verr(node, f"dunder attribute '{node.attr}' is not allowed")

        elif isinstance(node, ast.FunctionDef):
            if "__" in node.name:
                raise _verr(node, f"dunder name '{node.name}' is not allowed")
            if node.returns is not None:
                raise _verr(node, "return annotations are not allowed")
            if node.decorator_list:
                raise _verr(node, "decorators are not allowed")

        elif isinstance(node, ast.arg):
            if "__" in node.arg:
                raise _verr(node, f"dunder name '{node.arg}' is not allowed")
            if node.annotation is not None:
                raise _verr(node, "parameter annotations are not allowed")

        elif isinstance(node, ast.arguments):
            if getattr(node, "posonlyargs", None):
                target = node.posonlyargs[0]
                raise _verr(target, "positional-only parameters are not allowed")
            if (
                node.vararg or node.kwarg or node.kwonlyargs
                or node.defaults or any(d is not None for d in node.kw_defaults)
            ):
                target = (
                    node.vararg
                    or node.kwarg
                    or (node.kwonlyargs and node.kwonlyargs[0])
                    or (node.defaults and node.defaults[0])
                    or node
                )
                raise _verr(target, "only plain positional parameters are allowed")

        elif isinstance(node, ast.Constant):
            if isinstance(node.value, int) and node.value.bit_length() > 1024:
                raise _verr(node, "numeric literal magnitude exceeds limit")

        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
            if (
                isinstance(node.right, ast.Constant)
                and isinstance(node.right.value, (int, float))
                and abs(node.right.value) > MAX_MODEL_EXPONENT
            ):
                raise _verr(node, f"exponent magnitude exceeds limit ({MAX_MODEL_EXPONENT})")


def _validate_function(fn: ast.FunctionDef, known: Set[str]) -> List[str]:
    _check_ident(fn.name, fn.lineno, "function name")
    _validate_node_allowlist(fn)
    args = fn.args
    params = [a.arg for a in args.args]
    for p in args.args:
        _check_ident(p.arg, fn.lineno, "parameter name")
    checker = _FnCheck(fn, known)
    for stmt in _skip_docstring(fn.body):
        checker.check_stmt(stmt)
    return params


def validate_model_source(source: str) -> List[ast.FunctionDef]:
    """Validate a restricted model source; return its FunctionDef nodes.

    Raises TranspileError (a ValueError) with the offending line number for
    anything outside the whitelist (non-``def`` module statements, forbidden
    constructs, unknown names, reserved/dunder identifiers).
    """
    try:
        tree = ast.parse(source, mode="exec")
    except SyntaxError as exc:
        raise TranspileError(
            f"Invalid model source syntax: {exc.msg} (line {exc.lineno})"
        ) from exc

    _validate_node_allowlist(tree)

    funcs: List[ast.FunctionDef] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            funcs.append(node)
        else:
            raise _verr(node, "only function definitions are allowed at module level")

    names: Set[str] = set()
    for fn in funcs:
        _check_ident(fn.name, fn.lineno, "function name")
        if fn.name in names:
            raise _verr(fn, f"duplicate function '{fn.name}'")
        names.add(fn.name)
    for fn in funcs:
        _validate_function(fn, names)
    return funcs


# ---- Python-side execution of the same restricted source --------------------


# Cumulative per model-function call (nested loops share one counter).
MAX_LOOP_ITERATIONS = 100_000
MAX_MODEL_EXPONENT = 10_000
MAX_MODEL_INT_BITS = 4096
MAX_MODEL_SEQUENCE_LENGTH = 100_000

_ROUND_EVEN_JS = r"""function __tf_round_even(v, p) {
  p = p || 0;
  v = Number(v);
  if (!isFinite(v)) return v;
  var sign = v < 0 ? -1 : 1;
  var abs = Math.abs(v);
  var s = abs.toPrecision(18);
  var expMatch = /e([+-]?\d+)$/i.exec(s);
  var exp = 0;
  if (expMatch) {
    exp = parseInt(expMatch[1], 10);
    s = s.slice(0, expMatch.index);
  }
  var parts = s.split(".");
  var intPart = parts[0] || "0";
  var fracPart = parts[1] || "";
  var digits = intPart + fracPart;
  var intLen = intPart.length;
  var decPos = intLen + exp;
  while (decPos < 1) { digits = "0" + digits; decPos += 1; }
  while (digits.length < decPos + p + 2) digits += "0";
  var keepLen = decPos + p;
  if (keepLen < 0) return 0;
  var keep = digits.slice(0, keepLen);
  var next = parseInt(digits.charAt(keepLen) || "0", 10);
  var restNonZero = /[1-9]/.test(digits.slice(keepLen + 1));
  var n = keep.length ? parseInt(keep, 10) : 0;
  if (next > 5 || (next === 5 && restNonZero) || (next === 5 && !restNonZero && n % 2 !== 0)) {
    n += 1;
  }
  if (p <= 0) return sign * n;
  var strN = String(n);
  while (strN.length <= p) strN = "0" + strN;
  return sign * Number(strN.slice(0, strN.length - p) + "." + strN.slice(strN.length - p));
}
"""


def _safe_range(*args: Any) -> range:
    try:
        r = range(*args)
        if len(r) > MAX_LOOP_ITERATIONS:
            raise ValueError(
                f"range() length {len(r)} exceeds maximum loop iterations ({MAX_LOOP_ITERATIONS})"
            )
        return r
    except OverflowError:
        raise ValueError(
            f"range() length exceeds maximum loop iterations ({MAX_LOOP_ITERATIONS})"
        )


def _tf_check_loop(cnt: int) -> int:
    if cnt >= MAX_LOOP_ITERATIONS:
        raise ValueError(f"Loop exceeded maximum iterations ({MAX_LOOP_ITERATIONS})")
    return cnt + 1


def _tf_check_pow(left: Any, right: Any) -> Any:
    if isinstance(right, (int, float)) and not isinstance(right, bool) and abs(right) > MAX_MODEL_EXPONENT:
        raise ValueError(f"Exponent magnitude {right} exceeds limit ({MAX_MODEL_EXPONENT})")
    if isinstance(left, int) and isinstance(right, int) and right > 0:
        if left.bit_length() * right > MAX_MODEL_INT_BITS:
            raise ValueError("Exponentiation result exceeds maximum magnitude")
    return left ** right


def _tf_check_mul(left: Any, right: Any) -> Any:
    if isinstance(left, (str, list, tuple)) and isinstance(right, int):
        if right > 0 and len(left) * right > MAX_MODEL_SEQUENCE_LENGTH:
            raise ValueError(
                f"Sequence multiplication exceeds maximum size ({MAX_MODEL_SEQUENCE_LENGTH})"
            )
    elif isinstance(right, (str, list, tuple)) and isinstance(left, int):
        if left > 0 and len(right) * left > MAX_MODEL_SEQUENCE_LENGTH:
            raise ValueError(
                f"Sequence multiplication exceeds maximum size ({MAX_MODEL_SEQUENCE_LENGTH})"
            )
    elif isinstance(left, int) and isinstance(right, int):
        if left.bit_length() + right.bit_length() > MAX_MODEL_INT_BITS:
            raise ValueError("Integer multiplication exceeds maximum magnitude")
    return left * right  # type: ignore[operator]


class _LoopBoundTransformer(ast.NodeTransformer):
    """Instruments While and For loops to enforce MAX_LOOP_ITERATIONS."""

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.FunctionDef:
        self.generic_visit(node)
        has_loops = any(isinstance(n, (ast.While, ast.For)) for n in ast.walk(node))
        if has_loops:
            init_stmt = ast.Assign(
                targets=[ast.Name(id="__tf_loop_cnt", ctx=ast.Store())],
                value=ast.Constant(value=0),
                lineno=getattr(node, "lineno", 1),
                col_offset=getattr(node, "col_offset", 0),
            )
            ast.copy_location(init_stmt, node)
            idx = 1 if (node.body and _is_docstring_stmt(node.body[0])) else 0
            node.body.insert(idx, init_stmt)
        return node

    def _instrument_loop(self, node: ast.AST) -> ast.AST:
        check_stmt = ast.Assign(
            targets=[ast.Name(id="__tf_loop_cnt", ctx=ast.Store())],
            value=ast.Call(
                func=ast.Name(id="__tf_check_loop", ctx=ast.Load()),
                args=[ast.Name(id="__tf_loop_cnt", ctx=ast.Load())],
                keywords=[],
            ),
            lineno=getattr(node, "lineno", 1),
            col_offset=getattr(node, "col_offset", 0),
        )
        ast.copy_location(check_stmt, node)
        getattr(node, "body").insert(0, check_stmt)
        return node

    def visit_While(self, node: ast.While) -> ast.While:
        self.generic_visit(node)
        return self._instrument_loop(node)  # type: ignore[return-value]

    def visit_For(self, node: ast.For) -> ast.For:
        self.generic_visit(node)
        return self._instrument_loop(node)  # type: ignore[return-value]


class _ResourceBoundTransformer(ast.NodeTransformer):
    """Wrap Pow/Mult so evaluated operands are checked like safe_eval."""

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        self.generic_visit(node)
        if isinstance(node.op, ast.Pow):
            call = ast.Call(
                func=ast.Name(id="__tf_check_pow", ctx=ast.Load()),
                args=[node.left, node.right],
                keywords=[],
            )
            return ast.copy_location(call, node)
        if isinstance(node.op, ast.Mult):
            call = ast.Call(
                func=ast.Name(id="__tf_check_mul", ctx=ast.Load()),
                args=[node.left, node.right],
                keywords=[],
            )
            return ast.copy_location(call, node)
        return node


def exec_model_source(source: str) -> Dict[str, Any]:
    """Execute a validated model source; return ``{function name: callable}``.

    The namespace contains only ``math`` and the helper builtins. Note that
    safety relies strictly on ``validate_model_source``; ``__builtins__ = {}``
    alone cannot prevent Python sandbox escapes if validation is bypassed.
    Loop iterations are bounded by ``MAX_LOOP_ITERATIONS``.
    """
    funcs = validate_model_source(source)
    tree = ast.parse(source, mode="exec")
    tree = _LoopBoundTransformer().visit(tree)
    tree = _ResourceBoundTransformer().visit(tree)
    ast.fix_missing_locations(tree)

    ns: Dict[str, Any] = {
        "__builtins__": {},
        "math": math,
        "range": _safe_range, "len": len, "abs": abs,
        "min": min, "max": max, "sum": sum, "round": round,
        "__tf_check_loop": _tf_check_loop,
        "__tf_check_pow": _tf_check_pow,
        "__tf_check_mul": _tf_check_mul,
    }
    code = compile(tree, "<scintillate-model>", "exec")
    exec(code, ns)
    return {fn.name: ns[fn.name] for fn in funcs}


# ---- statement-level JS emitter ----------------------------------------------


def _emit_stmt(node: ast.stmt, ctx: _Ctx, depth: int) -> List[str]:
    ind = "  " * depth
    if isinstance(node, ast.Return):
        if node.value is None:
            return [ind + "return;"]
        return [f"{ind}return {_trans(node.value, ctx)};"]
    if isinstance(node, ast.Assign):
        out: List[str] = []
        for t in node.targets:
            if isinstance(t, ast.Name):
                out.append(f"{ind}{t.id} = {_trans(node.value, ctx)};")
            else:  # 2-name tuple target (validated)
                a, b = t.elts
                out.append(f"{ind}[{a.id}, {b.id}] = {_trans(node.value, ctx)};")
        return out
    if isinstance(node, ast.AugAssign):
        t = node.target.id
        if isinstance(node.op, ast.FloorDiv):
            return [f"{ind}{t} = Math.floor({t} / {_trans(node.value, ctx)});"]
        if isinstance(node.op, ast.Pow):
            return [f"{ind}{t} = Math.pow({t}, {_trans(node.value, ctx)});"]
        op = _BIN_OPS.get(type(node.op))
        return [f"{ind}{t} {op}= {_trans(node.value, ctx)};"]
    if isinstance(node, ast.For):
        t = node.target.id
        rargs = node.iter.args
        if len(rargs) == 1:
            start, stop, step_node = "0", _trans(rargs[0], ctx), None
        elif len(rargs) == 2:
            start, stop, step_node = _trans(rargs[0], ctx), _trans(rargs[1], ctx), None
        else:
            start = _trans(rargs[0], ctx)
            stop = _trans(rargs[1], ctx)
            step_node = rargs[2]
        if step_node is None:
            cond = f"{t} < {stop}"
            incr = f"{t} += 1"
        else:
            step_js = _trans(step_node, ctx)
            try:
                sv = ast.literal_eval(step_node)
                is_const = isinstance(sv, (int, float)) and not isinstance(sv, bool)
            except (ValueError, TypeError, SyntaxError):
                is_const = False
            if is_const:
                if sv == 0:
                    raise _verr(node, "range() step cannot be zero")
                cond = f"{t} < {stop}" if sv > 0 else f"{t} > {stop}"
                incr = f"{t} += {step_js}"
            else:
                cond = f"(({step_js}) > 0) ? ({t} < {stop}) : ({t} > {stop})"
                incr = f"{t} += ({step_js})"
        out = [f"{ind}for ({t} = {start}; {cond}; {incr}) {{"]
        for s in node.body:
            out.extend(_emit_stmt(s, ctx, depth + 1))
        out.append(ind + "}")
        return out
    if isinstance(node, ast.While):
        out = [f"{ind}while ({_trans(node.test, ctx)}) {{"]
        for s in node.body:
            out.extend(_emit_stmt(s, ctx, depth + 1))
        out.append(ind + "}")
        return out
    if isinstance(node, ast.If):
        return _emit_if(node, ctx, depth)
    if isinstance(node, ast.Expr):
        return [f"{ind}{_trans(node.value, ctx)};"]
    if isinstance(node, ast.Pass):
        return []
    if isinstance(node, ast.Break):
        return [ind + "break;"]
    if isinstance(node, ast.Continue):
        return [ind + "continue;"]
    raise _verr(node, f"cannot emit statement '{type(node).__name__}'")


def _emit_if(node: ast.If, ctx: _Ctx, depth: int) -> List[str]:
    ind = "  " * depth
    out = [f"{ind}if ({_trans(node.test, ctx)}) {{"]
    for s in node.body:
        out.extend(_emit_stmt(s, ctx, depth + 1))
    if node.orelse:
        if len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If):
            sub = _emit_if(node.orelse[0], ctx, depth)
            out.append(ind + "} else " + sub[0][len(ind):])
            out.extend(sub[1:])
            return out
        out.append(ind + "} else {")
        for s in node.orelse:
            out.extend(_emit_stmt(s, ctx, depth + 1))
    out.append(ind + "}")
    return out


def function_to_js(fn: ast.FunctionDef, known_funcs: Optional[Set[str]] = None) -> str:
    """Transpile one validated model function to a JS function declaration."""
    if not isinstance(fn, ast.FunctionDef):
        raise TranspileError("function_to_js expects a FunctionDef node")
    known = set(known_funcs) if known_funcs is not None else {fn.name}
    _validate_function(fn, known)
    ctx = _Ctx(extra_funcs=known, module_mode=True)
    params = [a.arg for a in fn.args.args]
    locals_ = _collect_locals(fn.body)
    lines = [f"function {fn.name}({', '.join(params)}) {{"]
    if locals_:
        lines.append(f"  let {', '.join(sorted(locals_))};")
    for stmt in _skip_docstring(fn.body):
        lines.extend(_emit_stmt(stmt, ctx, 1))
    lines.append("}")
    return "\n".join(lines)


def module_to_js(source: str) -> str:
    """Transpile a restricted model source (all top-level defs) to JavaScript."""
    funcs = validate_model_source(source)
    names = {fn.name for fn in funcs}
    body = "\n\n".join(function_to_js(fn, known_funcs=names) for fn in funcs)
    return _ROUND_EVEN_JS + "\n" + body


# ---- numeric verification against Node --------------------------------------


def _is_numeric_val(v: Any) -> bool:
    """Return True if v is a numeric scalar (int/float, not bool) or a list/tuple thereof."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return True
    if isinstance(v, (list, tuple)):
        return all(_is_numeric_val(x) for x in v)
    return False


def _compare_numeric_vals(
    py_val: Any, js_val: Any, atol: float, rtol: float
) -> Tuple[Optional[float], Optional[str]]:
    """Recursively compare py_val and js_val for numeric/list parity.

    Returns (abs_err, error_msg). If matching, error_msg is None.
    If mismatch, error_msg is non-None and abs_err is the error (if numeric).
    """
    if (
        isinstance(py_val, (int, float))
        and not isinstance(py_val, bool)
        and isinstance(js_val, (int, float))
        and not isinstance(js_val, bool)
    ):
        err = abs(float(py_val) - float(js_val))
        if err > atol + rtol * abs(float(py_val)):
            return err, f"abs_err {err} exceeds tolerance"
        return err, None

    if isinstance(py_val, (list, tuple)) and isinstance(js_val, (list, tuple)):
        if len(py_val) != len(js_val):
            return None, f"list length mismatch: py={len(py_val)} js={len(js_val)}"
        max_err: float = 0.0
        for i, (p, j) in enumerate(zip(py_val, js_val)):
            elem_err, elem_msg = _compare_numeric_vals(p, j, atol, rtol)
            if elem_msg is not None:
                return elem_err, f"element [{i}]: {elem_msg}"
            if elem_err is not None:
                max_err = max(max_err, elem_err)
        return max_err, None

    return None, f"non-numeric comparison: py={py_val!r} js={js_val!r}"


def _coerce_bound(value: Any, name: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"param range for {name!r} is not numeric: {value!r}") from exc


def _sample_arg(rng: random.Random, lo: Any, hi: Any, integer: bool) -> Any:
    if integer:
        return rng.randint(int(lo), int(hi))
    return rng.uniform(float(lo), float(hi))


def verify_model(
    source: str,
    param_ranges: Dict[str, Tuple[Any, Any]],
    n_samples: int = 50,
    seed: int = 0,
    rtol: float = 1e-9,
    atol: float = 1e-12,
    extra_ranges: Optional[Dict[str, Dict[str, Any]]] = None,
    integer_params: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Cross-check a model source between Python and Node.

    Every function whose parameters all appear in ``param_ranges`` (or in
    ``extra_ranges[fn]``) is sampled at ``n_samples`` random argument tuples
    (seeded), evaluated in Python and in Node, and compared with
    ``atol + rtol * |python|``.

    Sampling is continuous (``rng.uniform``) unless the param is listed in
    ``integer_params``. JSON integer min/max no longer silently switch to
    ``randint``.

    Returns ``{ok, n_checked, max_abs_err, mismatches, skipped_functions,
    sampling}``; ``ok`` is ``None`` with ``skipped: "node not found"`` when
    Node is not installed.
    """
    extra_ranges = extra_ranges or {}
    integer_params = integer_params or set()
    funcs = validate_model_source(source)
    node = shutil.which("node")
    if node is None:
        return {"ok": None, "skipped": "node not found"}

    try:
        py_fns = exec_model_source(source)
    except Exception:
        py_fns = {}

    rng = random.Random(seed)
    skipped_functions: List[Dict[str, str]] = []
    checkable_funcs: List[Tuple[Any, List[str], Dict[str, Tuple[Any, Any]]]] = []

    for fn in funcs:
        args = [a.arg for a in fn.args.args]
        fn_extra = extra_ranges.get(fn.name) or {}
        ranges: Dict[str, Tuple[Any, Any]] = {}
        missing: List[str] = []
        for a in args:
            if a in param_ranges:
                lo, hi = param_ranges[a]
            elif a in fn_extra:
                spec_r = fn_extra[a]
                if isinstance(spec_r, (list, tuple)) and len(spec_r) == 2:
                    lo, hi = spec_r
                else:
                    missing.append(a)
                    continue
            else:
                missing.append(a)
                continue
            lo_c, hi_c = _coerce_bound(lo, a), _coerce_bound(hi, a)
            ranges[a] = (lo_c, hi_c)
            if (
                a not in param_ranges
                and isinstance(lo, int) and not isinstance(lo, bool)
                and isinstance(hi, int) and not isinstance(hi, bool)
            ):
                integer_params = set(integer_params)
                integer_params.add(a)
        if missing or not args:
            skipped_functions.append({"name": fn.name, "reason": "unlisted argument"})
            continue

        if fn.name in py_fns:
            mid_args = []
            for a in args:
                lo, hi = ranges[a]
                mid_args.append((lo + hi) / 2.0)
            try:
                test_val = py_fns[fn.name](*mid_args)
                if not _is_numeric_val(test_val):
                    skipped_functions.append({"name": fn.name, "reason": "non-numeric return"})
                    continue
            except Exception:
                pass

        checkable_funcs.append((fn, args, ranges))

    points: List[Dict[str, Any]] = []
    for fn, args, ranges in checkable_funcs:
        for _ in range(n_samples):
            pt_args = []
            for a in args:
                lo, hi = ranges[a]
                pt_args.append(_sample_arg(rng, lo, hi, a in integer_params))
            points.append({
                "fn": fn.name,
                "args": pt_args,
            })

    if not points:
        return {
            "ok": False,
            "n_checked": 0,
            "max_abs_err": 0.0,
            "mismatches": [],
            "skipped_functions": skipped_functions,
            "sampling": "integer" if integer_params else "continuous",
        }

    names = sorted({p["fn"] for p in points})
    harness = (
        module_to_js(source)
        + "\nvar __REF = {" + ", ".join(f"{n}: {n}" for n in names) + "};\n"
        + "var __pts = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n"
        + "var __out = [];\n"
        + "for (var __i = 0; __i < __pts.length; __i++) {\n"
        + "  var __p = __pts[__i];\n"
        + "  try {\n"
        + "    __out.push(__REF[__p.fn].apply(null, __p.args));\n"
        + "  } catch (e) {\n"
        + "    __out.push({__err: String(e)});\n"
        + "  }\n"
        + "}\n"
        + "console.log(JSON.stringify(__out));\n"
    )
    res = subprocess.run(
        [node, "-e", harness],
        input=json.dumps(points), capture_output=True, text=True, timeout=120,
    )
    if res.returncode != 0:
        raise RuntimeError(f"node verification harness failed:\n{res.stderr}")
    js_out = json.loads(res.stdout)

    mismatches: List[Dict[str, Any]] = []
    n_checked = 0
    max_abs_err = 0.0
    for point, js_val in zip(points, js_out):
        n_checked += 1
        try:
            py_val = py_fns[point["fn"]](*point["args"])
        except Exception as exc:
            mismatches.append({
                "fn": point["fn"], "args": point["args"],
                "error": f"{type(exc).__name__}: {exc}",
            })
            continue
        if isinstance(js_val, dict) and "__err" in js_val:
            mismatches.append({
                "fn": point["fn"], "args": point["args"],
                "py": py_val, "error": f"js: {js_val['__err']}",
            })
            continue

        err, err_msg = _compare_numeric_vals(py_val, js_val, atol, rtol)
        if err_msg is not None:
            entry: Dict[str, Any] = {
                "fn": point["fn"],
                "args": point["args"],
                "py": py_val,
                "js": js_val,
            }
            if err is not None:
                entry["abs_err"] = err
            else:
                entry["error"] = err_msg
            mismatches.append(entry)
            continue
        if err is not None:
            max_abs_err = max(max_abs_err, err)

    return {
        "ok": (n_checked > 0) and not mismatches,
        "n_checked": n_checked,
        "max_abs_err": max_abs_err,
        "mismatches": mismatches,
        "skipped_functions": skipped_functions,
        "sampling": "integer" if integer_params else "continuous",
    }
