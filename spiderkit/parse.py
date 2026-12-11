"""解析层：统一节点接口 + 受限但绝不静默出错的 CSS→XPath 转换器。

设计取舍（评审后修订）：

1. **首选 cssselect**（纯 Python，无编译风险）。装了它就精确，不再靠手写转换器。
2. 内置转换器只作为"没装 cssselect 时的降级"，并且**遇到不支持的语法直接抛
   `UnsupportedSelector`**，绝不静默降级成 `匹配所有`。

   上一版最危险的行为是：`a[href*=pdf]` 被编译成 `.//a` —— 不报错、不空，
   而是把整页所有 `<a>` 都当命中。这类 bug 在生产上会被当成"数据正常"。

3. 引号 / 方括号 / 圆括号 / 反斜杠内的字符不参与组合符切分。
4. 伪类在**所属的复合选择器上就地编译**，不再挪到整个表达式末尾。
5. XPath 1.0 不解析 `&apos;` 这类实体，含引号的值用 `concat()` 拼接。

支持的语法（其余一律抛 `UnsupportedSelector`）：

    tag  *  .class  #id
    [attr]  [attr=v]  [attr~=v]  [attr^=v]  [attr$=v]  [attr*=v]  [attr|=v]
    E F   E > F   E + F   E ~ F   E, F
    :first-child  :last-child  :nth-child(n)  :nth-of-type(n)
"""
from __future__ import annotations

import re
from typing import Any, Iterator


class UnsupportedSelector(Exception):
    """内置转换器不支持这个选择器。装 cssselect 即可解决，或改写选择器。"""


# ---------------------------------------------------------------- 节点包装


class Node:
    """同时适配 selectolax 节点与 lxml 元素。"""

    __slots__ = ("_el",)

    def __init__(self, el: Any) -> None:
        self._el = el

    @property
    def raw(self) -> Any:
        return self._el

    # ---- 查询

    def css(self, selector: str) -> list["Node"]:
        el = self._el
        if hasattr(el, "css") and not hasattr(el, "cssselect"):
            return [Node(n) for n in el.css(selector)]
        try:
            return [Node(n) for n in el.cssselect(selector)]
        except ImportError:
            return [Node(n) for n in el.xpath(css_to_xpath(selector))]

    def xpath(self, expr: str) -> list["Node"]:
        out = []
        for h in self._el.xpath(expr):
            out.append(Node(h) if _is_element(h) else _Scalar(h))
        return out

    # ---- 内容

    def text_content(self) -> str:
        el = self._el
        if hasattr(el, "text_content"):
            try:
                return el.text_content().strip()
            except Exception:
                return ""
        if hasattr(el, "itertext"):
            return "".join(el.itertext()).strip()
        return str(el).strip()

    @property
    def text(self) -> str:
        return self.text_content()

    @property
    def attributes(self) -> dict[str, str]:
        el = self._el
        if hasattr(el, "attributes"):
            try:
                return dict(el.attributes)
            except Exception:
                return {}
        if hasattr(el, "attrib"):
            return dict(el.attrib)
        return {}

    @property
    def attrib(self) -> dict[str, str]:
        return self.attributes

    def get(self, attr: str, default: str | None = None) -> str | None:
        return self.attributes.get(attr, default)

    @property
    def tag(self) -> str:
        el = self._el
        for name in ("tag", "tag_name", "tagName"):
            v = getattr(el, name, None)
            if isinstance(v, str):
                return v.lower()
        return ""

    @property
    def html(self) -> str:
        el = self._el
        if hasattr(el, "html"):
            try:
                return el.html
            except Exception:
                pass
        return str(el)

    def __repr__(self) -> str:
        return f"<Node {self.tag} {self.text_content()[:40]!r}>"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Node) and self._el is other._el

    def __hash__(self) -> int:
        return id(self._el)


class _Scalar:
    """xpath 命中字符串/数字时的包装，让调用方不用类型判断。"""

    __slots__ = ("_v",)

    def __init__(self, v: Any) -> None:
        self._v = v

    def text_content(self) -> str:
        return str(self._v).strip()

    @property
    def text(self) -> str:
        return self.text_content()

    @property
    def attributes(self) -> dict[str, str]:
        return {}

    def __repr__(self) -> str:
        return f"<Scalar {self._v!r}>"


def _is_element(h: Any) -> bool:
    return hasattr(h, "xpath") or hasattr(h, "css") or hasattr(h, "attributes")


# ---------------------------------------------------------------- XPath 字面量


def xpath_literal(v: str) -> str:
    """把任意字符串安全转成 XPath 1.0 字面量。

    XPath 1.0 没有转义序列，也不解析 `&apos;`。含单引号时必须换引号，
    两种引号都有时只能用 concat() 拼。
    """
    if "'" not in v:
        return "'%s'" % v
    if '"' not in v:
        return '"%s"' % v
    parts = [p for p in v.split("'")]
    inner = ", \"'\", ".join("'%s'" % p for p in parts)
    return "concat(%s)" % inner


# ---------------------------------------------------------------- CSS → XPath


def css_to_xpath(css: str, prefix: str = ".//") -> str:
    """编译 CSS 选择器。单条不支持即整条抛 UnsupportedSelector。"""
    css = css.strip()
    if not css:
        raise UnsupportedSelector("空选择器")
    groups = [g.strip() for g in _split_groups(css)]
    groups = [g for g in groups if g]
    if not groups:
        raise UnsupportedSelector("空选择器")
    for g in groups:
        if re.search(r"[>+~]\s*$", g):
            raise UnsupportedSelector(f"组合符悬空: {g!r}")
    return " | ".join(_one(g, prefix) for g in groups)


def _split_groups(css: str) -> list[str]:
    """按逗号分组，引号与方括号/圆括号内不切。"""
    out: list[str] = []
    buf: list[str] = []
    depth = 0
    quote = ""
    i, n = 0, len(css)
    while i < n:
        ch = css[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(css[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in "\"'":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        if ch == "," and depth == 0:
            out.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    out.append("".join(buf))
    return out


def _scan(sel: str) -> list[tuple[str, str]]:
    """拆成 [(组合符, 复合选择器)]。引号/括号/转义内的 `> + ~ 空格` 不算组合符。"""
    out: list[tuple[str, str]] = []
    buf: list[str] = []
    comb = ""
    depth = 0
    quote = ""
    i, n = 0, len(sel)

    def flush(next_comb: str) -> None:
        nonlocal buf, comb
        text = "".join(buf).strip()
        if text:
            out.append((comb, text))
        buf = []
        comb = next_comb

    while i < n:
        ch = sel[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(sel[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if depth:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(sel[i + 1])
                i += 2
                continue
            if ch in "([":
                depth += 1
            elif ch in ")]":
                depth -= 1
            i += 1
            continue
        if ch in "\"'":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in "([":
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch in ">+~":
            flush(ch)
            i += 1
            while i < n and sel[i].isspace():
                i += 1
            continue
        if ch.isspace():
            if "".join(buf).strip():
                flush(" ")
            i += 1
            while i < n and sel[i].isspace():
                i += 1
            continue
        buf.append(ch)
        i += 1

    flush("")
    return out


def _one(sel: str, prefix: str) -> str:
    tokens = _scan(sel)
    if not tokens:
        raise UnsupportedSelector(sel)
    parts: list[str] = []
    for idx, (comb, compound) in enumerate(tokens):
        step = _compound_to_step(compound)
        if idx == 0:
            parts.append(prefix + step)
        elif comb == ">":
            parts.append("/" + step)
        elif comb == "+":
            parts.append("/following-sibling::*[1]/self::" + step)
        elif comb == "~":
            parts.append("/following-sibling::" + step)
        elif comb in (" ", ""):
            parts.append("//" + step)
        else:
            raise UnsupportedSelector(f"未知组合符 {comb!r}")
    return "".join(parts)


_RE_TAG = re.compile(r"\*|[a-zA-Z][\w-]*")
_RE_CLASS = re.compile(r"\.([\w-]+)")
_RE_ID = re.compile(r"#([\w-]+)")
_RE_ATTR_BODY = re.compile(r"\[((?:\\.|[^\]\\])*)\]")
_RE_PSEUDO = re.compile(r"::?([\w-]+)(?:\(([^)]*)\))?")


def _compound_to_step(text: str) -> str:
    tag: str | None = None
    classes: list[str] = []
    ids: list[str] = []
    attrs: list[str] = []
    pseudos: list[tuple[str, str | None]] = []

    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == ".":
            m = _RE_CLASS.match(text, i)
            if not m:
                raise UnsupportedSelector(f"无法解析 class: {text!r}")
            classes.append(m.group(1))
            i = m.end()
        elif ch == "#":
            m = _RE_ID.match(text, i)
            if not m:
                raise UnsupportedSelector(f"无法解析 id: {text!r}")
            ids.append(m.group(1))
            i = m.end()
        elif ch == "[":
            m = _RE_ATTR_BODY.match(text, i)
            if not m:
                raise UnsupportedSelector(f"无法解析属性选择器: {text!r}")
            attrs.append(m.group(1))
            i = m.end()
        elif ch == ":":
            if text.startswith("::", i):
                m = _RE_PSEUDO.match(text, i)
                raise UnsupportedSelector(
                    f"不支持伪元素 {'::' + (m.group(1) if m else '')}")
            m = _RE_PSEUDO.match(text, i)
            if not m:
                raise UnsupportedSelector(f"无法解析伪类: {text!r}")
            pseudos.append((m.group(1), m.group(2)))
            i = m.end()
        else:
            if i != 0:
                raise UnsupportedSelector(f"无法解析片段 {text[i:]!r} in {text!r}")
            m = _RE_TAG.match(text, i)
            if not m:
                raise UnsupportedSelector(f"无法解析标签: {text!r}")
            tag = m.group(0)
            i = m.end()

    preds: list[str] = []
    for c in classes:
        preds.append("contains(concat(' ', normalize-space(@class), ' '), %s)"
                     % xpath_literal(" " + c + " "))
    for ident in ids:
        preds.append("@id=%s" % xpath_literal(ident))
    for a in attrs:
        preds.append(_attr_pred(a))
    for name, arg in pseudos:
        preds.append(_pseudo_pred(name, arg, tag))

    real_tag = tag or "*"
    return real_tag + "".join("[%s]" % p for p in preds)


# 操作符用字符类 `[~^$*|]?=` 表达，而不是用 `|` 交替。
# 旧写法 `(~=|\^=|\$=|\*=\|=|=)` 里 `\|` 是**转义竖线**，不参与交替分隔，
# 结果 `\*=` 和 `\|=` 两个分支永远匹配不到 —— `a[href*=pdf]` 因此被编译成
# `.//a`（匹配整页所有链接），静默产出错误数据。
_RE_ATTR = re.compile(r"^\s*([\w:-]+)\s*(?:([~^$*|]?=)\s*(.*?)\s*)?$", re.S)


def _attr_pred(raw: str) -> str:
    m = _RE_ATTR.match(raw)
    if not m:
        raise UnsupportedSelector(f"无法解析属性条件 {raw!r}")
    name, op, val = m.group(1), m.group(2), m.group(3)
    if not op:
        return "@%s" % name

    val = _unquote(val or "")
    if val == "" and op in ("^=", "$=", "*="):
        # CSS 规定：空串做前缀/后缀/子串匹配时永远不匹配
        return "false()"

    lit = xpath_literal(val)
    if op == "=":
        return "@%s=%s" % (name, lit)
    if op == "~=":
        return "contains(concat(' ', normalize-space(@%s), ' '), %s)" % (
            name, xpath_literal(" " + val + " "))
    if op == "^=":
        return "starts-with(@%s, %s)" % (name, lit)
    if op == "$=":
        # XPath 1.0 从 1 开始数，后缀起点 = len - len(v) + 1
        return "substring(@%s, string-length(@%s) - %d)=%s" % (name, name, len(val) - 1, lit)
    if op == "*=":
        return "contains(@%s, %s)" % (name, lit)
    if op == "|=":
        return "(@%s=%s or starts-with(@%s, %s))" % (
            name, lit, name, xpath_literal(val + "-"))
    raise UnsupportedSelector(f"未知属性操作符 {op!r}")


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    return v


def _pseudo_pred(name: str, arg: str | None, tag: str | None) -> str:
    if name == "first-child":
        return "not(preceding-sibling::*)"
    if name == "last-child":
        return "not(following-sibling::*)"
    if name in ("nth-child", "nth-of-type"):
        if not arg or not re.fullmatch(r"\s*\d+\s*", arg):
            raise UnsupportedSelector(f":{name}({arg}) 仅支持整数下标")
        n = int(arg)
        if n < 1:
            raise UnsupportedSelector(f":{name}({arg}) 下标必须 >= 1")
        if name == "nth-child":
            return "count(preceding-sibling::*) = %d" % (n - 1)
        if not tag or tag == "*":
            raise UnsupportedSelector(":nth-of-type 必须带具体标签名")
        return "count(preceding-sibling::%s) = %d" % (tag, n - 1)
    raise UnsupportedSelector(f"不支持的伪类 :{name}")


# ---------------------------------------------------------------- 正文提取


def extract_main_text(html: bytes | str, url: str = "") -> dict[str, str]:
    """正文 / 标题 / 摘要。trafilatura → readability → 粗糙启发式。"""
    raw = html.decode("utf-8", "replace") if isinstance(html, bytes) else html
    try:
        import trafilatura
        out = trafilatura.extract(
            raw, url=url or None, include_comments=False, include_tables=True,
            favor_recall=True, output_format="json",
        )
        if out:
            import json
            d = json.loads(out)
            return {
                "title": d.get("title") or "",
                "text": d.get("text") or "",
                "author": d.get("author") or "",
                "date": d.get("date") or "",
                "sitename": d.get("sitename") or "",
            }
    except Exception:
        pass

    try:
        from readability import Document
        doc = Document(raw)
        return {"title": doc.short_title(), "text": _strip_tags(doc.summary()),
                "author": "", "date": "", "sitename": ""}
    except Exception:
        pass

    return {"title": _rough_title(raw), "text": _strip_tags(raw),
            "author": "", "date": "", "sitename": ""}


def _rough_title(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else ""


def _strip_tags(html: str) -> str:
    html = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", html)
    text = re.sub(r"&nbsp;?", " ", text)
    text = text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    return re.sub(r"[ \t\r\f\v]+", " ", text).strip()


def iter_links(root: Any, base_url: str) -> Iterator[tuple[str, str]]:
    """(绝对 url, 锚文本) 迭代器。"""
    from urllib.parse import urljoin
    for a in root.css("a[href]"):
        href = a.attributes.get("href", "")
        if not href or href.startswith(("javascript:", "mailto:", "#")):
            continue
        yield urljoin(base_url, href), a.text_content()
