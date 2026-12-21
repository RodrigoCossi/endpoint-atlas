"""Minimal GraphQL document parser (no dependencies).

Covers what shows up in real client traffic: operations (with variables and directives), named
fragments, inline fragments, aliases, arguments and literal values. Validates nothing.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

_TOKEN_RE = re.compile(
    r'''
    (?P<ws>[\s,\ufeff]+|\#[^\n]*)
  | (?P<block>"""(?:\\"""|[^"]|"(?!""))*""")
  | (?P<string>"(?:\\.|[^"\\\n])*")
  | (?P<spread>\.\.\.)
  | (?P<number>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
  | (?P<name>[_A-Za-z][_0-9A-Za-z]*)
  | (?P<punct>[!$&()\:=@\[\]{}|])
    ''',
    re.X,
)


class GraphQLSyntaxError(ValueError):
    pass


def tokenize(src: str) -> list[tuple[str, str]]:
    out, pos = [], 0
    while pos < len(src):
        m = _TOKEN_RE.match(src, pos)
        if not m:
            raise GraphQLSyntaxError(f"unexpected character at {pos}: {src[pos:pos + 20]!r}")
        pos = m.end()
        kind = m.lastgroup
        if kind == "ws":
            continue
        out.append((kind, m.group()))
    return out


def tokenize_spans(src: str):
    """Like `tokenize`, with offsets: yields (kind, text, start, end) for each significant token."""
    pos = 0
    while pos < len(src):
        m = _TOKEN_RE.match(src, pos)
        if not m:
            raise GraphQLSyntaxError(f"unexpected character at {pos}: {src[pos:pos + 20]!r}")
        pos = m.end()
        if m.lastgroup != "ws":
            yield m.lastgroup, m.group(), m.start(), m.end()


@dataclass
class Var:
    name: str


@dataclass
class Field:
    name: str
    alias: str | None = None
    args: dict[str, Any] = field(default_factory=dict)
    selections: list | None = None

    @property
    def key(self) -> str:
        return self.alias or self.name


@dataclass
class FragmentSpread:
    name: str


@dataclass
class InlineFragment:
    type_condition: str | None
    selections: list


@dataclass
class Operation:
    kind: str  # query | mutation | subscription
    name: str | None
    variables: dict[str, str]  # name → type (e.g. "ID!")
    selections: list


@dataclass
class Fragment:
    name: str
    type_condition: str
    selections: list


@dataclass
class Document:
    operations: list[Operation]
    fragments: dict[str, Fragment]

    def operation(self, name: str | None = None) -> Operation | None:
        if name:
            for op in self.operations:
                if op.name == name:
                    return op
        return self.operations[0] if self.operations else None


class _Parser:
    def __init__(self, src: str):
        self.toks = tokenize(src)
        self.i = 0

    def peek(self, offset=0):
        j = self.i + offset
        return self.toks[j] if j < len(self.toks) else ("eof", "")

    def take(self, value: str | None = None, kind: str | None = None):
        tok = self.peek()
        if (value is not None and tok[1] != value) or (kind is not None and tok[0] != kind):
            raise GraphQLSyntaxError(f"expected {value or kind}, got {tok[1]!r}")
        self.i += 1
        return tok

    def at(self, value: str) -> bool:
        return self.peek()[1] == value and self.peek()[0] in ("punct", "spread", "name")

    # -------------------------------------------------------------- document

    def document(self) -> Document:
        ops, frags = [], {}
        while self.peek()[0] != "eof":
            if self.at("{"):
                ops.append(Operation("query", None, {}, self.selection_set()))
            elif self.at("fragment"):
                f = self.fragment()
                frags[f.name] = f
            elif self.peek()[1] in ("query", "mutation", "subscription"):
                ops.append(self.operation())
            else:
                raise GraphQLSyntaxError(f"unexpected definition: {self.peek()[1]!r}")
        return Document(ops, frags)

    def operation(self) -> Operation:
        kind = self.take(kind="name")[1]
        name = self.take(kind="name")[1] if self.peek()[0] == "name" else None
        variables = {}
        if self.at("("):
            self.take("(")
            while not self.at(")"):
                self.take("$")
                vname = self.take(kind="name")[1]
                self.take(":")
                variables[vname] = self.type_ref()
                if self.at("="):
                    self.take("=")
                    self.value()
                self.directives()
            self.take(")")
        self.directives()
        return Operation(kind, name, variables, self.selection_set())

    def fragment(self) -> Fragment:
        self.take("fragment")
        name = self.take(kind="name")[1]
        self.take("on")
        tc = self.take(kind="name")[1]
        self.directives()
        return Fragment(name, tc, self.selection_set())

    def type_ref(self) -> str:
        if self.at("["):
            self.take("[")
            inner = self.type_ref()
            self.take("]")
            t = f"[{inner}]"
        else:
            t = self.take(kind="name")[1]
        if self.at("!"):
            self.take("!")
            t += "!"
        return t

    def directives(self):
        while self.at("@"):
            self.take("@")
            self.take(kind="name")
            if self.at("("):
                self.arguments()

    def selection_set(self) -> list:
        self.take("{")
        sels = []
        while not self.at("}"):
            sels.append(self.selection())
        self.take("}")
        return sels

    def selection(self):
        if self.peek()[0] == "spread":
            self.take(kind="spread")
            if self.at("on"):
                self.take("on")
                tc = self.take(kind="name")[1]
                self.directives()
                return InlineFragment(tc, self.selection_set())
            if self.at("{") or self.at("@"):
                self.directives()
                return InlineFragment(None, self.selection_set())
            name = self.take(kind="name")[1]
            self.directives()
            return FragmentSpread(name)
        name = self.take(kind="name")[1]
        alias = None
        if self.at(":"):
            self.take(":")
            alias, name = name, self.take(kind="name")[1]
        args = self.arguments() if self.at("(") else {}
        self.directives()
        sels = self.selection_set() if self.at("{") else None
        return Field(name, alias, args, sels)

    def arguments(self) -> dict:
        self.take("(")
        args = {}
        while not self.at(")"):
            n = self.take(kind="name")[1]
            self.take(":")
            args[n] = self.value()
        self.take(")")
        return args

    def value(self):
        kind, text = self.peek()
        if text == "$" and kind == "punct":
            self.take("$")
            return Var(self.take(kind="name")[1])
        if text == "[" and kind == "punct":
            self.take("[")
            items = []
            while not self.at("]"):
                items.append(self.value())
            self.take("]")
            return items
        if text == "{" and kind == "punct":
            self.take("{")
            obj = {}
            while not self.at("}"):
                k = self.take(kind="name")[1]
                self.take(":")
                obj[k] = self.value()
            self.take("}")
            return obj
        self.i += 1
        if kind == "number":
            return float(text) if any(c in text for c in ".eE") else int(text)
        if kind in ("string", "block"):
            return text.strip('"')
        if kind == "name":
            return {"true": True, "false": False, "null": None}.get(text, _Enum(text))
        raise GraphQLSyntaxError(f"unexpected value: {text!r}")


@dataclass
class _Enum:
    value: str


def parse(src: str) -> Document:
    return _Parser(src).document()


# ---------------------------------------------------------------- SDL (type system) check

_BUILTIN_SCALARS = {"String", "Int", "Float", "Boolean", "ID"}


def parse_sdl(src: str) -> dict[str, str]:
    """Parses the type-system subset Endpoint Atlas emits and checks that every referenced type is defined.

    Covers `schema`, `scalar`, `type`/`interface` (with `implements`), `union`, `enum` and `input`,
    descriptions, arguments with defaults and directives. Returns {type name: kind}; raises
    GraphQLSyntaxError on a syntax error or an undefined type reference.
    """
    p = _Parser(src)
    defined: dict[str, str] = {}
    refs: set[str] = set()

    def skip_desc():
        while p.peek()[0] in ("string", "block"):
            p.i += 1

    def ref(t: str):
        refs.add(t.strip("[]!").strip("[]!"))

    def type_ref():
        t = p.type_ref()
        ref(re.sub(r"[\[\]!]", "", t))

    def directives():
        while p.at("@"):
            p.take("@")
            p.take(kind="name")
            if p.at("("):
                p.arguments()

    def input_values(close: str):
        while not p.at(close):
            skip_desc()
            p.take(kind="name")
            p.take(":")
            type_ref()
            if p.at("="):
                p.take("=")
                p.value()
            directives()

    while p.peek()[0] != "eof":
        skip_desc()
        kw = p.take(kind="name")[1]
        if kw == "schema":
            directives()
            p.take("{")
            while not p.at("}"):
                p.take(kind="name")
                p.take(":")
                type_ref()
            p.take("}")
            continue
        name = p.take(kind="name")[1]
        if name in defined:
            raise GraphQLSyntaxError(f"type defined twice: {name}")
        if kw == "scalar":
            directives()
        elif kw in ("type", "interface"):
            if p.at("implements"):
                p.take("implements")
                if p.at("&"):
                    p.take("&")
                ref(p.take(kind="name")[1])
                while p.at("&"):
                    p.take("&")
                    ref(p.take(kind="name")[1])
            directives()
            p.take("{")
            if p.at("}"):
                raise GraphQLSyntaxError(f"{kw} {name} has no fields")
            while not p.at("}"):
                skip_desc()
                p.take(kind="name")
                if p.at("("):
                    p.take("(")
                    input_values(")")
                    p.take(")")
                p.take(":")
                type_ref()
                directives()
            p.take("}")
        elif kw == "union":
            directives()
            p.take("=")
            if p.at("|"):
                p.take("|")
            ref(p.take(kind="name")[1])
            while p.at("|"):
                p.take("|")
                ref(p.take(kind="name")[1])
        elif kw == "enum":
            directives()
            p.take("{")
            while not p.at("}"):
                skip_desc()
                p.take(kind="name")
                directives()
            p.take("}")
        elif kw == "input":
            directives()
            p.take("{")
            input_values("}")
            p.take("}")
        else:
            raise GraphQLSyntaxError(f"unexpected definition: {kw!r}")
        defined[name] = kw
    missing = refs - set(defined) - _BUILTIN_SCALARS
    if missing:
        raise GraphQLSyntaxError(f"undefined types: {', '.join(sorted(missing))}")
    return defined
