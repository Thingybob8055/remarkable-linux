"""Renderer for reMarkable's JSON page-template format (".template" files).

Contains no template data: definitions are loaded at runtime from the user's own copy of the
official app (see official_templates.py). Format, as found in the app's definitions:

  {name, orientation: "portrait"|"landscape", constants: [{name: value-or-expression}, …],
   items: [ group | path | text ]}
  group  {boundingBox: {x, y, width, height}, repeat?: {rows, columns}, children: [...]}
         repeat counts: an integer/expression, "down" / "up" / "right" / "left", or "infinite"
  path   {data: ["M", x, y, "L", x, y, "C", x1, y1, x2, y2, x, y, "Z", …],
          strokeWidth?, strokeColor?, fillColor?}
  text   {text, fontSize, position: {x, y}}

Numbers may be expressions over constants and the built-ins templateWidth, templateHeight,
parentWidth, parentHeight and paperOriginX, using + - * / % ( ) comparisons, && || and ?:.
"""

from __future__ import annotations

import math
import re

TEMPLATE_ALPHA = 0.22  # lines: the official app shows template ink as faint grey
FILL_ALPHA = 0.6  # filled marks (dots, boxes) read darker than lines
DEFAULT_STROKE = 1.0
MAX_TILES = 4000

_TOKEN = re.compile(r"\s*(?:(\d+\.\d*|\.\d+|\d+)|([A-Za-z_][A-Za-z_0-9]*)|(\|\||&&|==|!=|>=|<=|[-+*/%()?:<>!]))")


class ExprError(ValueError):
    pass


def _tokenize(s: str):
    pos, out = 0, []
    while pos < len(s):
        m = _TOKEN.match(s, pos)
        if not m or m.end() == pos:
            if s[pos:].strip() == "":
                break
            raise ExprError(f"bad expression near {s[pos:pos + 12]!r}")
        num, ident, op = m.groups()
        out.append(("n", float(num)) if num else ("i", ident) if ident else ("o", op))
        pos = m.end()
    return out


class _Parser:
    """Precedence climbing: ?: < || < && < == != < comparisons < + - < * / % < unary."""

    BIN = [("||",), ("&&",), ("==", "!="), ("<", ">", "<=", ">="), ("+", "-"), ("*", "/", "%")]

    def __init__(self, toks):
        self.t, self.k = toks, 0

    def peek(self):
        return self.t[self.k] if self.k < len(self.t) else (None, None)

    def take(self, op=None):
        tok = self.peek()
        if op is not None and tok != ("o", op):
            raise ExprError(f"expected {op!r}")
        self.k += 1
        return tok

    def parse(self):
        node = self.ternary()
        if self.k != len(self.t):
            raise ExprError("trailing tokens")
        return node

    def ternary(self):
        cond = self.binary(0)
        if self.peek() == ("o", "?"):
            self.take("?")
            a = self.ternary()
            self.take(":")
            b = self.ternary()
            return ("?", cond, a, b)
        return cond

    def binary(self, level):
        if level == len(self.BIN):
            return self.unary()
        node = self.binary(level + 1)
        while self.peek()[0] == "o" and self.peek()[1] in self.BIN[level]:
            op = self.take()[1]
            node = (op, node, self.binary(level + 1))
        return node

    def unary(self):
        tok = self.peek()
        if tok == ("o", "-"):
            self.take()
            return ("neg", self.unary())
        if tok == ("o", "+"):
            self.take()
            return self.unary()
        if tok == ("o", "!"):
            self.take()
            return ("not", self.unary())
        if tok == ("o", "("):
            self.take()
            node = self.ternary()
            self.take(")")
            return node
        if tok[0] == "n":
            self.take()
            return ("num", tok[1])
        if tok[0] == "i":
            self.take()
            return ("var", tok[1])
        raise ExprError("unexpected token")


_CACHE: dict[str, tuple] = {}


def _ev(node, env):
    op = node[0]
    if op == "num":
        return node[1]
    if op == "var":
        if node[1] in ("true", "false"):
            return 1.0 if node[1] == "true" else 0.0
        if node[1] not in env:
            raise ExprError(f"unknown name {node[1]!r}")
        return env[node[1]]
    if op == "neg":
        return -_ev(node[1], env)
    if op == "not":
        return 0.0 if _ev(node[1], env) else 1.0
    if op == "?":
        return _ev(node[2], env) if _ev(node[1], env) else _ev(node[3], env)
    a = _ev(node[1], env)
    if op == "||":
        return a if a else _ev(node[2], env)
    if op == "&&":
        return _ev(node[2], env) if a else a
    b = _ev(node[2], env)
    return {"+": lambda: a + b, "-": lambda: a - b, "*": lambda: a * b,
            "/": lambda: a / b if b else 0.0, "%": lambda: math.fmod(a, b) if b else 0.0,
            "<": lambda: float(a < b), ">": lambda: float(a > b), "<=": lambda: float(a <= b),
            ">=": lambda: float(a >= b), "==": lambda: float(a == b), "!=": lambda: float(a != b)}[op]()


def evaluate(value, env):
    """A number, or an expression string over ``env``."""
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        raise ExprError(f"unsupported value {value!r}")
    ast = _CACHE.get(value)
    if ast is None:
        ast = _CACHE[value] = _Parser(_tokenize(value)).parse()
    return _ev(ast, env)


def _color(c, default):
    if not isinstance(c, str) or not c.startswith("#"):
        return default
    h = c[1:]
    if len(h) == 6:
        h += "ff"
    if len(h) != 8:
        return default
    r, g, b, a = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4, 6))
    return (r, g, b, a)


def _tiles(spec, start, size, extent):
    """Offsets (in units of ``size``) for one repeat axis covering [0, extent]."""
    if spec is None or size <= 0:
        return [0]
    if spec in ("down", "right"):
        n = int(math.ceil((extent - start) / size)) + 1
        return list(range(0, max(1, min(n, MAX_TILES))))
    if spec in ("up", "left"):
        n = int(math.ceil((start + size) / size)) + 1
        return [-k for k in range(0, max(1, min(n, MAX_TILES)))]
    if spec == "infinite":
        lo = int(math.floor(-start / size)) - 1
        hi = int(math.ceil((extent - start) / size)) + 1
        if hi - lo > MAX_TILES:
            hi = lo + MAX_TILES
        return list(range(lo, hi))
    return None  # a count: resolved by the caller


class Renderer:
    def __init__(self, cr, font="Sans"):
        self.cr, self.font = cr, font

    def render(self, tdef: dict, width: float, height: float, cover_height: float | None = None,
               paper_origin_x: float | None = None):
        """Draw ``tdef`` for a template of width x height; repeats extend to ``cover_height``."""
        env = {"templateWidth": float(width), "templateHeight": float(height),
               "paperOriginX": paper_origin_x if paper_origin_x is not None else width / 2 - height / 2,
               "parentWidth": float(width), "parentHeight": float(height)}
        for c in tdef.get("constants") or []:
            for k, v in c.items():
                try:
                    env[k] = evaluate(v, env)
                except ExprError:
                    env[k] = 0.0
        self.extent = (float(width), float(max(height, cover_height or 0)))
        cr = self.cr
        cr.save()
        self._items(tdef.get("items") or [], env, (0.0, 0.0))
        cr.restore()

    def _items(self, items, env, origin):
        for it in items:
            if not isinstance(it, dict):
                continue
            try:
                t = it.get("type")
                if t == "group":
                    self._group(it, env, origin)
                elif t == "path":
                    self._path(it, env)
                elif t == "text":
                    self._text(it, env)
            except (ExprError, ZeroDivisionError, OverflowError, ValueError):
                continue  # skip an item we can't evaluate rather than failing the page

    def _group(self, it, env, origin):
        bb = it.get("boundingBox") or {}
        x = evaluate(bb.get("x", 0), env)
        y = evaluate(bb.get("y", 0), env)
        w = evaluate(bb.get("width", env["parentWidth"]), env)
        h = evaluate(bb.get("height", env["parentHeight"]), env)
        rep = it.get("repeat") or {}
        ox, oy = origin
        ext_w, ext_h = self.extent
        rows = _tiles(rep.get("rows"), oy + y, h, ext_h)
        if rows is None:
            rows = list(range(int(max(0, min(evaluate(rep["rows"], env), MAX_TILES)))))
        cols = _tiles(rep.get("columns"), ox + x, w, ext_w)
        if cols is None:
            cols = list(range(int(max(0, min(evaluate(rep["columns"], env), MAX_TILES)))))
        child_env = dict(env, parentWidth=w, parentHeight=h)
        cr = self.cr
        for i in rows:
            for j in cols:
                cr.save()
                cr.translate(x + j * w, y + i * h)
                self._items(it.get("children") or [], child_env, (ox + x + j * w, oy + y + i * h))
                cr.restore()

    def _path(self, it, env):
        cr = self.cr
        data = it.get("data") or []
        k, cmd = 0, None
        cr.new_path()

        def num():
            nonlocal k
            v = evaluate(data[k], env)
            k += 1
            return v
        while k < len(data):
            v = data[k]
            if isinstance(v, str) and v in ("M", "L", "C", "Z", "Q", "H", "V"):
                cmd = v
                k += 1
                if cmd == "Z":
                    cr.close_path()
                    continue
            if cmd == "M":
                cr.move_to(num(), num())
                cmd = "L"
            elif cmd == "L":
                cr.line_to(num(), num())
            elif cmd == "C":
                cr.curve_to(num(), num(), num(), num(), num(), num())
            elif cmd == "Q":
                x0, y0 = cr.get_current_point()
                x1, y1, x2, y2 = num(), num(), num(), num()
                cr.curve_to(x0 + 2 / 3 * (x1 - x0), y0 + 2 / 3 * (y1 - y0),
                            x2 + 2 / 3 * (x1 - x2), y2 + 2 / 3 * (y1 - y2), x2, y2)
            elif cmd == "H":
                cr.line_to(num(), cr.get_current_point()[1])
            elif cmd == "V":
                cr.line_to(cr.get_current_point()[0], num())
            else:
                k += 1
        fill = _color(it.get("fillColor"), None)
        stroke = _color(it.get("strokeColor"), (0, 0, 0, 1))
        width = evaluate(it["strokeWidth"], env) if "strokeWidth" in it else DEFAULT_STROKE
        if fill and fill[3] > 0:
            cr.set_source_rgba(fill[0], fill[1], fill[2], fill[3] * FILL_ALPHA)
            if "strokeWidth" in it and width > 0:  # e.g. dots: a filled square plus its outline
                cr.fill_preserve()
                cr.set_line_width(width)
                if "strokeColor" in it:
                    cr.set_source_rgba(stroke[0], stroke[1], stroke[2], stroke[3] * FILL_ALPHA)
                cr.stroke()
            else:
                cr.fill()
            return
        if width > 0 and stroke[3] > 0:
            cr.set_source_rgba(stroke[0], stroke[1], stroke[2], stroke[3] * TEMPLATE_ALPHA)
            cr.set_line_width(width)
            cr.stroke()
        else:
            cr.new_path()

    def _text(self, it, env):
        cr = self.cr
        pos = it.get("position") or {}
        x, y = evaluate(pos.get("x", 0), env), evaluate(pos.get("y", 0), env)
        size = evaluate(it.get("fontSize", 32), env)
        cr.select_font_face(self.font)
        cr.set_font_size(size)
        cr.set_source_rgba(0, 0, 0, 0.45)
        cr.move_to(x, y + size)  # position is the top of the text box
        cr.show_text(str(it.get("text", "")))
