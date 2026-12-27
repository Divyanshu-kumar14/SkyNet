"""Compact GBNF grammars for constrained local VLM output.

Jedi `<tool_call>` grammars allow optional JSON whitespace so the model can
emit native formatting while staying inside strict bounds.  Qwen fallback
proposals omit optional JSON whitespace to fit the 120-token output budget and
are compiled from the authoritative action JSON Schema.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import Any

_MAX_PLAN_ACTIONS = 8
_RULE_NAME_RE = re.compile(r"[A-Za-z0-9-]+\Z")

_CHAR_RULE = r"""[^"\\\x7F\x00-\x1F] | [\\] (["\\bfnrt] | "u" [0-9a-fA-F]{4})"""
_SAFE_RAW_CLASS = r'[^"\\\x7F\x00-\x1F]'
_SAFE_RAW_RANGES = ((0x20, 0x21), (0x23, 0x5B), (0x5D, 0x7E), (0x80, 0x10FFFF))
_UNSAFE_RAW_RANGES = ((0x00, 0x1F), (0x22, 0x22), (0x5C, 0x5C), (0x7F, 0x7F))
_QUOTE_LITERAL = r'"\""'
_NORMALIZED_RULE = '"0" ("." [0-9]+)? | "1" ("." "0"+)?'


def _literal(value: str) -> str:
    escaped: list[str] = []
    for char in value:
        codepoint = ord(char)
        if char == "\\":
            escaped.append("\\\\")
        elif char == '"':
            escaped.append('\\"')
        elif char == "\n":
            escaped.append("\\n")
        elif char == "\r":
            escaped.append("\\r")
        elif char == "\t":
            escaped.append("\\t")
        elif codepoint < 0x20:
            escaped.append(f"\\x{codepoint:02x}")
        else:
            escaped.append(char)
    return '"' + "".join(escaped) + '"'


def _json_string(value: str) -> str:
    return _literal(json.dumps(value, ensure_ascii=False))


def _jedi_rules(
    *,
    plan: bool,
    max_actions: int,
    allow_action_line: bool = False,
    require_drag_start: bool = False,
) -> dict[str, str]:
    call_expr = f"tool-call{{1,{max_actions}}}" if plan else "tool-call"
    root = f"action-line {call_expr}" if allow_action_line else call_expr
    lbrace = _literal("{")
    rbrace = _literal("}")
    lbracket = _literal("[")
    rbracket = _literal("]")
    comma = _literal(",")
    colon = _literal(":")
    ws = "ws"
    drag_start = (
        f"( drag-prefix {ws} {comma} {ws} )"
        if (not plan or require_drag_start)
        else f"( drag-prefix {ws} {comma} {ws} )?"
    )

    def member(name: str, value_expr: str) -> str:
        return f"{_json_string(name)} {ws} {colon} {ws} {value_expr}"

    def object_expr(*members: str) -> str:
        return f"{lbrace} {ws} " + f" {ws} {comma} {ws} ".join(members) + f" {ws} {rbrace}"

    def pointer(action: str) -> str:
        return object_expr(
            member("action", _json_string(action)),
            member("coordinate", "coord"),
        )

    def scroll(action: str, *, with_coordinate: bool) -> str:
        members = [
            member("action", _json_string(action)),
            member("pixels", "pixels"),
        ]
        if with_coordinate:
            members.append(member("coordinate", "coord"))
        return object_expr(*members)

    scroll_no_coordinate = scroll("scroll", with_coordinate=False)
    scroll_with_coordinate = scroll("scroll", with_coordinate=True)

    rules: dict[str, str] = {
        "root": root,
        "ws": r"[ \t\r\n]*",
        "tool-call": (
            f"{ws} {_literal('<tool_call>')} {ws} payload {ws} {_literal('</tool_call>')} {ws}"
        ),
        "payload": object_expr(
            member("name", _json_string("computer_use")),
            member("arguments", "arguments"),
        ),
        "arguments": (
            "pointer-args | type-args | key-args | scroll-args | drag-args | wait-args"
            + (" | terminate-args" if plan else "")
        ),
        "pointer-args": " | ".join(
            f"( {pointer(action)} )"
            for action in (
                "mouse_move",
                "left_click",
                "right_click",
                "middle_click",
                "double_click",
            )
        ),
        "type-args": object_expr(
            member("action", _json_string("type")),
            member("text", "string"),
        ),
        "key-args": object_expr(
            member("action", _json_string("key")),
            member(
                "keys",
                f"{lbracket} {ws} string ( {ws} {comma} {ws} string ){{0,7}} {ws} {rbracket}",
            ),
        ),
        "scroll-args": "scroll-no-coordinate-args | scroll-with-coordinate-args",
        "scroll-no-coordinate-args": scroll_no_coordinate,
        "scroll-with-coordinate-args": scroll_with_coordinate,
        "drag-args": object_expr(
            member("action", _json_string("left_click_drag")),
            f"{drag_start} {member('coordinate', 'coord')}",
        ),
        "drag-prefix": (
            f"{member('start_coordinate', 'coord')} | {member('from_coordinate', 'coord')}"
        ),
        "wait-args": object_expr(
            member("action", _json_string("wait")),
            member("time", "wait-time"),
        ),
        "coord": (f"{lbracket} {ws} uint {ws} {comma} {ws} uint {ws} {rbracket}"),
        "uint": '"0" | [1-9] [0-9]{0,6}',
        "pixels": '"-"? [1-9] [0-9]{0,3} ("." [0-9]+)?',
        "wait-time": '"0" ("." [0-9]+)? | [1-4] ("." [0-9]+)? | "5" ("." "0"+)?',
        "char": _CHAR_RULE,
        "string": f"{_QUOTE_LITERAL} char* {_QUOTE_LITERAL}",
    }
    if allow_action_line:
        rules["action-line"] = f'{_literal("Action: ")} [^\\r\\n]{{1,120}} "\\n"'
    if plan:
        rules["terminate-args"] = object_expr(
            member("action", _json_string("terminate")),
            member("status", "status"),
        )
        rules["status"] = f"{_json_string('success')} | {_json_string('failure')}"
    return rules


@lru_cache(maxsize=64, typed=True)
def jedi_tool_call_grammar(
    *,
    plan: bool = False,
    max_actions: int = 1,
    allow_action_line: bool = False,
    require_drag_start: bool = False,
) -> str:
    """Build compact GBNF for Jedi `<tool_call>` payloads.

    ``plan=True`` allows 1..``max_actions`` calls and a trailing terminate
    action; single-step proposals are constrained to exactly one executable
    call.
    """

    if type(max_actions) is not int or not 1 <= max_actions <= _MAX_PLAN_ACTIONS:
        raise ValueError(f"max_actions must be between 1 and {_MAX_PLAN_ACTIONS}")
    rules = _jedi_rules(
        plan=plan,
        max_actions=max_actions,
        allow_action_line=allow_action_line,
        require_drag_start=require_drag_start,
    )
    return "".join(f"{name} ::= {body}\n" for name, body in rules.items())


def _normalize_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    ordered = sorted((lo, hi) for lo, hi in ranges if lo <= hi)
    merged: list[tuple[int, int]] = []
    for lo, hi in ordered:
        if merged and lo <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


def _intersect_ranges(
    left: list[tuple[int, int]], right: tuple[tuple[int, int], ...]
) -> list[tuple[int, int]]:
    result: list[tuple[int, int]] = []
    for lo1, hi1 in left:
        for lo2, hi2 in right:
            lo = max(lo1, lo2)
            hi = min(hi1, hi2)
            if lo <= hi:
                result.append((lo, hi))
    return _normalize_ranges(result)


def _class_codepoint(codepoint: int) -> str:
    if codepoint in (0x5C, 0x5D, 0x2D):
        return "\\" + chr(codepoint)
    if codepoint < 0x20 or codepoint == 0x5E or codepoint == 0x7F:
        return f"\\x{codepoint:02x}"
    if codepoint >= 0x80:
        if codepoint <= 0xFFFF:
            return f"\\u{codepoint:04x}"
        return f"\\U{codepoint:08x}"
    return chr(codepoint)


def _render_ranges(ranges: list[tuple[int, int]]) -> str:
    parts: list[str] = []
    for lo, hi in ranges:
        lower = _class_codepoint(lo)
        parts.append(lower if lo == hi else f"{lower}-{_class_codepoint(hi)}")
    return "".join(parts)


def _render_class(negated: bool, intervals: list[tuple[int, int]]) -> str:
    if negated:
        excluded = _normalize_ranges([*intervals, *_UNSAFE_RAW_RANGES])
        if len(excluded) == 1 and excluded[0] == (0, 0x10FFFF):
            raise ValueError("pattern class excludes every character")
        return "[^" + _render_ranges(excluded) + "]"
    allowed = _intersect_ranges(intervals, _SAFE_RAW_RANGES)
    if not allowed:
        raise ValueError("pattern class cannot be encoded as a raw JSON string character")
    return "[" + _render_ranges(allowed) + "]"


class _RegexPattern:
    """Translate an anchored regex supported by JSON Schema patterns to GBNF AST."""

    def __init__(self, pattern: str) -> None:
        if not isinstance(pattern, str) or len(pattern) < 2:
            raise ValueError("pattern must be an anchored regex string")
        if not pattern.startswith("^"):
            raise ValueError("pattern must be anchored with '^' and '$'")
        if not pattern.endswith("$") or self._escaped(pattern, len(pattern) - 1):
            raise ValueError("pattern must be anchored with '^' and '$'")
        self._src = pattern[1:-1]
        self._pos = 0

    @staticmethod
    def _escaped(text: str, index: int) -> bool:
        backslashes = 0
        cursor = index - 1
        while cursor >= 0 and text[cursor] == "\\":
            backslashes += 1
            cursor -= 1
        return backslashes % 2 == 1

    def parse(self) -> tuple[Any, ...]:
        node = self._parse_alt()
        if self._pos != len(self._src):
            raise ValueError(f"unsupported regex near {self._src[self._pos :]!r}")
        return node

    def _parse_alt(self) -> tuple[Any, ...]:
        branches = [self._parse_seq()]
        while self._pos < len(self._src) and self._src[self._pos] == "|":
            self._pos += 1
            branches.append(self._parse_seq())
        if len(branches) == 1:
            return branches[0]
        return ("alt", branches)

    def _parse_seq(self) -> tuple[Any, ...]:
        nodes: list[tuple[Any, ...]] = []
        while self._pos < len(self._src) and self._src[self._pos] not in "|)":
            nodes.append(self._parse_quantified())
        nonempty = [node for node in nodes if node[0] != "empty"]
        if not nodes:
            return ("empty",)
        if not nonempty:
            return ("empty",)
        if len(nonempty) == 1:
            return nonempty[0]
        return ("seq", nonempty)

    def _parse_quantified(self) -> tuple[Any, ...]:
        node = self._parse_atom()
        if self._pos >= len(self._src) or self._src[self._pos] not in "*+?{":
            return node
        marker = self._src[self._pos]
        if marker in "*+?":
            self._pos += 1
            if marker == "*":
                node = ("rep", node, 0, None)
            elif marker == "+":
                node = ("rep", node, 1, None)
            else:
                node = ("rep", node, 0, 1)
            return node
        end = self._src.find("}", self._pos)
        if end == -1:
            raise ValueError("unterminated regex repetition")
        spec = self._src[self._pos + 1 : end]
        self._pos = end + 1
        if "," in spec:
            minimum_text, maximum_text = spec.split(",", 1)
            minimum = int(minimum_text) if minimum_text else 0
            maximum = int(maximum_text) if maximum_text else None
        else:
            minimum = maximum = int(spec)
        if minimum < 0 or (maximum is not None and maximum < minimum):
            raise ValueError(f"invalid regex repetition {{{spec}}}")
        if minimum > 2000:
            raise ValueError("regex repetition minimum exceeds GBNF limit")
        if maximum is not None and maximum > 2000:
            maximum = None
        return ("rep", node, minimum, maximum)

    def _parse_atom(self) -> tuple[Any, ...]:
        if self._pos >= len(self._src):
            raise ValueError("unexpected end of regex")
        char = self._src[self._pos]
        if char == "(":
            self._pos += 1
            if self._src.startswith("?:", self._pos):
                self._pos += 2
            elif self._src.startswith("?", self._pos):
                raise ValueError("unsupported regex group extension")
            node = self._parse_alt()
            if self._pos >= len(self._src) or self._src[self._pos] != ")":
                raise ValueError("unterminated regex group")
            self._pos += 1
            return node
        if char == "[":
            return self._parse_class()
        if char == "\\":
            kind, value = self._read_escape()
            if kind == "class":
                return ("class", False, _normalize_ranges(value))
            return ("char", value)
        if char == ".":
            self._pos += 1
            return ("anychar",)
        if char in "*+?{|":
            raise ValueError(f"unsupported regex operator {char!r}")
        if char == ")":
            raise ValueError("unexpected regex ')'")
        self._pos += 1
        return ("char", char)

    def _read_hex(self, digits: int) -> str:
        end = self._pos + digits
        if end > len(self._src):
            raise ValueError("truncated regex escape")
        text = self._src[self._pos : end]
        if not re.fullmatch(rf"[0-9a-fA-F]{{{digits}}}", text):
            raise ValueError(f"invalid regex hex escape \\{text!r}")
        self._pos = end
        return text

    def _read_escape(self) -> tuple[str, Any]:
        self._pos += 1  # backslash
        if self._pos >= len(self._src):
            raise ValueError("trailing regex backslash")
        char = self._src[self._pos]
        self._pos += 1
        if char == "u":
            return ("char", chr(int(self._read_hex(4), 16)))
        if char == "U":
            return ("char", chr(int(self._read_hex(8), 16)))
        if char == "x":
            return ("char", chr(int(self._read_hex(2), 16)))
        simple = {"r": "\r", "n": "\n", "t": "\t", "f": "\f", "v": "\v"}
        if char in simple:
            return ("char", simple[char])
        if char == "d":
            return ("class", [(0x30, 0x39)])
        if char == "w":
            return ("class", [(0x30, 0x39), (0x41, 0x5A), (0x5F, 0x5F), (0x61, 0x7A)])
        if char.isalnum():
            raise ValueError(f"unsupported regex escape \\{char}")
        return ("char", char)

    def _parse_class(self) -> tuple[Any, ...]:
        self._pos += 1  # '['
        negated = False
        if self._pos < len(self._src) and self._src[self._pos] == "^":
            negated = True
            self._pos += 1
        intervals: list[tuple[int, int]] = []
        while self._pos < len(self._src) and self._src[self._pos] != "]":
            kind, value = self._read_class_item()
            if kind == "class":
                intervals.extend(value)
                continue
            start = ord(value)
            if (
                self._pos + 1 < len(self._src)
                and self._src[self._pos] == "-"
                and self._src[self._pos + 1] != "]"
            ):
                self._pos += 1
                end_kind, end_value = self._read_class_item()
                if end_kind == "class":
                    raise ValueError("regex class range cannot use shorthand class")
                end = ord(end_value)
                if start > end:
                    raise ValueError("regex class range is reversed")
                intervals.append((start, end))
            else:
                intervals.append((start, start))
        if self._pos >= len(self._src) or self._src[self._pos] != "]":
            raise ValueError("unterminated regex character class")
        self._pos += 1
        if not intervals:
            raise ValueError("empty regex character class")
        return ("class", negated, _normalize_ranges(intervals))

    def _read_class_item(self) -> tuple[str, Any]:
        if self._pos >= len(self._src):
            raise ValueError("unterminated regex character class")
        if self._src[self._pos] == "\\":
            return self._read_escape()
        char = self._src[self._pos]
        self._pos += 1
        return ("char", char)


def _regex_nullable(node: tuple[Any, ...]) -> bool:
    kind = node[0]
    if kind in {"char", "class", "anychar"}:
        return False
    if kind == "empty":
        return True
    if kind == "seq":
        return all(_regex_nullable(child) for child in node[1])
    if kind == "alt":
        return any(_regex_nullable(child) for child in node[1])
    if kind == "rep":
        return node[2] == 0 or _regex_nullable(node[1])
    raise ValueError(f"unknown regex node {kind!r}")


def _make_alt(branches: list[tuple[Any, ...]]) -> tuple[Any, ...]:
    if not branches:
        return ("empty",)
    if len(branches) == 1:
        return branches[0]
    return ("alt", branches)


def _regex_require_nonempty(node: tuple[Any, ...]) -> tuple[Any, ...]:
    if not _regex_nullable(node):
        return node
    kind = node[0]
    if kind == "alt":
        branches: list[tuple[Any, ...]] = []
        for child in node[1]:
            try:
                branches.append(_regex_require_nonempty(child))
            except ValueError:
                continue
        if not branches:
            raise ValueError("pattern cannot satisfy non-empty string requirement")
        return _make_alt(branches)
    if kind == "seq":
        alternatives: list[tuple[Any, ...]] = []
        for index, child in enumerate(node[1]):
            try:
                required = _regex_require_nonempty(child)
            except ValueError:
                continue
            updated = [*node[1][:index], required, *node[1][index + 1 :]]
            nonempty = [item for item in updated if item[0] != "empty"]
            if len(nonempty) == 1:
                alternatives.append(nonempty[0])
            else:
                alternatives.append(("seq", nonempty))
        if not alternatives:
            raise ValueError("pattern cannot satisfy non-empty string requirement")
        return _make_alt(alternatives)
    if kind == "rep":
        child, minimum, maximum = node[1], node[2], node[3]
        if maximum == 0:
            raise ValueError("pattern cannot satisfy non-empty string requirement")
        if _regex_nullable(child):
            raise ValueError("non-empty repetitions of nullable regex groups are unsupported")
        return ("rep", child, max(minimum, 1), maximum)
    raise ValueError("pattern cannot satisfy non-empty string requirement")


def _render_regex(node: tuple[Any, ...]) -> str:
    kind = node[0]
    if kind == "char":
        encoded = json.dumps(node[1], ensure_ascii=False)[1:-1]
        return _literal(encoded)
    if kind == "anychar":
        return _SAFE_RAW_CLASS
    if kind == "class":
        return _render_class(node[1], node[2])
    if kind == "empty":
        return ""
    if kind == "seq":
        return " ".join(part for part in (_render_regex(child) for child in node[1]) if part)
    if kind == "alt":
        rendered = [_render_regex(child) for child in node[1]]
        nonempty = [part for part in rendered if part]
        if not nonempty:
            return ""
        joined = nonempty[0] if len(nonempty) == 1 else "( " + " | ".join(nonempty) + " )"
        if len(nonempty) != len(rendered):
            return f"( {joined} )?"
        return joined
    if kind == "rep":
        inner = _render_regex(node[1])
        if not inner:
            return ""
        minimum, maximum = node[2], node[3]
        if minimum == 0 and maximum is None:
            return f"( {inner} )*"
        if minimum == 1 and maximum is None:
            return f"( {inner} )+"
        if minimum == 0 and maximum == 1:
            return f"( {inner} )?"
        if minimum == 1 and maximum == 1:
            return inner
        if maximum is None:
            return f"( {inner} ){{{minimum},}}"
        if minimum == maximum:
            return f"( {inner} ){{{minimum}}}"
        return f"( {inner} ){{{minimum},{maximum}}}"
    raise ValueError(f"unknown regex node {kind!r}")


class _CompactSchemaCompiler:
    def __init__(self, schema: dict[str, Any]) -> None:
        self._schema = schema
        definitions = schema.get("$defs", schema.get("definitions", {}))
        if not isinstance(definitions, dict):
            raise ValueError("schema $defs must be an object")
        self._defs: dict[str, Any] = definitions
        self._rules: dict[str, str] = {}
        self._def_rules: dict[str, str] = {}
        self._building_defs: set[str] = set()
        self._alt_count = 0

    def _rule(self, name: str, body: str) -> str:
        if name in self._rules:
            raise ValueError(f"duplicate grammar rule {name}")
        self._rules[name] = body
        return name

    def _primitive_char(self) -> str:
        return self._rule("p-char", _CHAR_RULE) if "p-char" not in self._rules else "p-char"

    def _string_rule(self, *, nonempty: bool) -> str:
        self._primitive_char()
        name = "p-string1" if nonempty else "p-string"
        if name not in self._rules:
            repeat = "p-char+" if nonempty else "p-char*"
            self._rule(name, f"{_QUOTE_LITERAL} {repeat} {_QUOTE_LITERAL}")
        return name

    def _number_rules(self) -> dict[str, str]:
        if "p-number" not in self._rules:
            self._rule("p-uint", '"0" | [1-9] [0-9]*')
            self._rule("p-posint", "[1-9] [0-9]*")
            self._rule("p-int", '"-"? ("0" | [1-9] [0-9]*)')
            self._rule("p-number", '"-"? ("0" | [1-9] [0-9]*) ("." [0-9]+)?')
            self._rule("p-normalized", _NORMALIZED_RULE)
            self._rule("p-wait-ms", '"0" | [1-9] [0-9]{0,2} | [1-4] [0-9]{3} | "5000"')
            self._rule("p-bool", '"true" | "false"')
            self._rule("p-null", '"null"')
        return {
            "uint": "p-uint",
            "posint": "p-posint",
            "int": "p-int",
            "number": "p-number",
            "normalized": "p-normalized",
            "wait_ms": "p-wait-ms",
            "bool": "p-bool",
            "null": "p-null",
        }

    def _json_value_rule(self) -> str:
        if "p-json-value" not in self._rules:
            string_rule = self._string_rule(nonempty=False)
            numbers = self._number_rules()
            self._rule(
                "p-json-value",
                "p-json-object | p-json-array | "
                + string_rule
                + " | "
                + numbers["number"]
                + " | p-bool | p-null",
            )
            self._rule(
                "p-json-object",
                f"{_literal('{')} ( {string_rule} {_literal(':')} p-json-value "
                f"( {_literal(',')} {string_rule} {_literal(':')} p-json-value )* )? "
                f"{_literal('}')}",
            )
            self._rule(
                "p-json-array",
                f"{_literal('[')} ( p-json-value ( {_literal(',')} p-json-value )* )? "
                f"{_literal(']')}",
            )
        return "p-json-value"

    def _reference(self, reference: str) -> str:
        for prefix in ("#/$defs/", "#/definitions/"):
            if reference.startswith(prefix):
                name = reference[len(prefix) :]
                break
        else:
            raise ValueError(f"unsupported $ref {reference!r}")
        if name not in self._defs:
            raise ValueError(f"unknown $ref {reference!r}")
        if name in self._def_rules:
            return self._def_rules[name]
        if name in self._building_defs:
            raise ValueError(f"recursive $ref {reference!r} is unsupported")
        safe = re.sub(r"[^A-Za-z0-9-]+", "-", name).strip("-") or f"def-{len(self._def_rules)}"
        rule_name = f"d-{safe}"
        if rule_name in self._rules:
            suffix = len(self._def_rules)
            rule_name = f"{rule_name}-{suffix}"
        self._building_defs.add(name)
        try:
            expression = self._expression(self._defs[name])
        finally:
            self._building_defs.discard(name)
        self._rule(rule_name, expression)
        self._def_rules[name] = rule_name
        return rule_name

    def _const_value(self, value: Any) -> str:
        if value is True:
            return _literal("true")
        if value is False:
            return _literal("false")
        if value is None:
            return _literal("null")
        if isinstance(value, str):
            return _json_string(value)
        if isinstance(value, (int, float)):
            return _literal(str(value))
        raise ValueError(f"unsupported const value {value!r}")

    def _integer_expr(self, node: dict[str, Any]) -> str:
        rules = self._number_rules()
        minimum = node.get("minimum")
        maximum = node.get("maximum")
        if minimum == 0 and maximum == 1:
            return "[01]"
        if minimum == 1 and maximum == 2:
            return "[1-2]"
        if isinstance(minimum, int) and isinstance(maximum, int) and 0 <= minimum <= maximum <= 9:
            if minimum == maximum:
                return _literal(str(minimum))
            return f"[{minimum}-{maximum}]"
        if minimum == 0 and maximum == 5000:
            return rules["wait_ms"]
        if minimum is not None and minimum >= 1:
            return rules["posint"]
        if minimum is not None and minimum >= 0:
            return rules["uint"]
        return rules["int"]

    def _number_expr(self, node: dict[str, Any]) -> str:
        rules = self._number_rules()
        if node.get("minimum") == 0 and node.get("maximum") == 1:
            return rules["normalized"]
        return rules["number"]

    def _string_expr(self, node: dict[str, Any]) -> str:
        minimum = node.get("minLength", 0)
        nonempty = isinstance(minimum, int) and minimum >= 1
        pattern = node.get("pattern")
        if pattern is not None:
            if not isinstance(pattern, str):
                raise ValueError("pattern must be a string")
            if isinstance(minimum, int) and minimum > 1:
                raise ValueError("pattern strings with minLength > 1 are unsupported")
            regex = _RegexPattern(pattern).parse()
            if nonempty:
                regex = _regex_require_nonempty(regex)
            rendered = _render_regex(regex)
            if rendered:
                return f"{_QUOTE_LITERAL} {rendered} {_QUOTE_LITERAL}"
            return f"{_QUOTE_LITERAL} {_QUOTE_LITERAL}"
        return self._string_rule(nonempty=nonempty)

    def _array_expr(self, node: dict[str, Any]) -> str:
        items = node.get("items")
        if isinstance(items, list):
            raise ValueError("tuple-style array schemas are unsupported")
        item_expr = self._json_value_rule() if items is None else self._expression(items)
        minimum = node.get("minItems", 0)
        if not isinstance(minimum, int) or minimum < 0:
            raise ValueError("minItems must be a non-negative integer")
        maximum = node.get("maxItems")
        if maximum is not None:
            if not isinstance(maximum, int) or maximum < minimum:
                raise ValueError("maxItems must be an integer at least minItems")
            if maximum == 0:
                return f"{_literal('[')} {_literal(']')}"
            count = f"{{{max(0, minimum - 1)},{maximum - 1}}}"
        else:
            count = "*" if minimum < 2 else f"{{{minimum - 1},}}"
        repeated = f"{item_expr} ( {_literal(',')} {item_expr} ){count}"
        inner = repeated if minimum >= 1 else f"( {repeated} )?"
        return f"{_literal('[')} {inner} {_literal(']')}"

    def _optional_suffix(self, optional: list[str], need: int) -> str:
        if not optional:
            if need > 0:
                raise ValueError("object cannot satisfy minProperties")
            return ""
        if need <= 0:
            return " ".join(f"( {_literal(',')} {kv} )?" for kv in optional)
        if need > len(optional):
            raise ValueError("object cannot satisfy minProperties")
        alternatives: list[str] = []
        for index in range(len(optional) - need + 1):
            prefix = f"( {_literal(',')} {optional[index]} )"
            suffix = self._optional_suffix(optional[index + 1 :], need - 1)
            alternative = prefix + (f" {suffix}" if suffix else "")
            alternatives.append(f"( {alternative} )")
        return "( " + " | ".join(alternatives) + " )"

    def _object_expr(self, node: dict[str, Any]) -> str:
        properties = node.get("properties")
        additional = node.get("additionalProperties", True)
        if not properties:
            if additional is False:
                return _literal("{}")
            return (
                "p-json-object"
                if "p-json-object" in self._rules
                else self._json_value_rule_and_object()
            )
        if not isinstance(properties, dict):
            raise ValueError("object properties must be an object")
        required = node.get("required", [])
        if not isinstance(required, list):
            raise ValueError("required must be an array")
        required_set = set(required)
        unknown_required = required_set - set(properties)
        if unknown_required:
            raise ValueError(f"required properties missing from schema: {sorted(unknown_required)}")
        min_properties = node.get("minProperties", 0)
        if type(min_properties) is not int or min_properties < 0:
            raise ValueError("minProperties must be a non-negative integer")
        required_kvs: list[str] = []
        optional_kvs: list[str] = []
        for key, subschema in properties.items():
            if not isinstance(key, str):
                raise ValueError("property names must be strings")
            value_expr = self._expression(subschema)
            kv = f"{_json_string(key)} {_literal(':')} {value_expr}"
            if key in required_set:
                required_kvs.append(kv)
            else:
                optional_kvs.append(kv)
        need = max(0, min_properties - len(required_kvs))
        if need > len(optional_kvs):
            raise ValueError("minProperties exceeds available properties")
        if required_kvs:
            prefix = f" {_literal(',')} ".join(required_kvs)
            suffix = self._optional_suffix(optional_kvs, need)
            interior = prefix + (f" {suffix}" if suffix else "")
            return f"{_literal('{')} {interior} {_literal('}')}"
        if not optional_kvs:
            return _literal("{}")
        empty = _literal("{}") if need == 0 else None
        alternatives: list[str] = [empty] if empty is not None else []
        max_first = len(optional_kvs) - max(need, 1)
        for index in range(max_first + 1):
            suffix = self._optional_suffix(optional_kvs[index + 1 :], max(0, need - 1))
            interior = optional_kvs[index] + (f" {suffix}" if suffix else "")
            alternatives.append(f"( {_literal('{')} {interior} {_literal('}')} )")
        if len(alternatives) == 1:
            return alternatives[0].strip("() ")
        return "( " + " | ".join(alternatives) + " )"

    def _json_value_rule_and_object(self) -> str:
        self._json_value_rule()
        return "p-json-object"

    def _expression(self, node: Any) -> str:
        if node is True or node == {}:
            return self._json_value_rule()
        if node is False or not isinstance(node, dict):
            raise ValueError("schema nodes must be JSON objects")
        if "$ref" in node:
            return self._reference(node["$ref"])
        if "const" in node:
            return self._const_value(node["const"])
        if "enum" in node:
            values = node["enum"]
            if not isinstance(values, list) or not values:
                raise ValueError("enum must be a non-empty array")
            literals = [self._const_value(value) for value in values]
            return literals[0] if len(literals) == 1 else "( " + " | ".join(literals) + " )"
        for union_key in ("oneOf", "anyOf"):
            if union_key in node:
                children = node[union_key]
                if not isinstance(children, list) or not children:
                    raise ValueError(f"{union_key} must be a non-empty array")
                branches: list[str] = []
                for child in children:
                    expression = self._expression(child)
                    if _RULE_NAME_RE.fullmatch(expression):
                        branches.append(expression)
                        continue
                    self._alt_count += 1
                    name = f"alt-{self._alt_count}"
                    self._rule(name, expression)
                    branches.append(name)
                if len(branches) == 1:
                    return branches[0]
                return "( " + " | ".join(branches) + " )"
        if "allOf" in node:
            raise ValueError("allOf is unsupported")
        schema_type = node.get("type")
        if schema_type == "object":
            return self._object_expr(node)
        if schema_type == "array":
            return self._array_expr(node)
        if schema_type == "string":
            return self._string_expr(node)
        if schema_type == "integer":
            return self._integer_expr(node)
        if schema_type == "number":
            return self._number_expr(node)
        if schema_type == "boolean":
            return self._number_rules()["bool"]
        if schema_type == "null":
            return self._number_rules()["null"]
        if schema_type is None and (
            "properties" in node or "required" in node or "additionalProperties" in node
        ):
            return self._object_expr(node)
        raise ValueError(f"unsupported schema node with type {schema_type!r}")

    def compile(self) -> str:
        root_expression = self._expression(self._schema)
        self._rule("root", root_expression)
        return "".join(f"{name} ::= {body}\n" for name, body in self._rules.items())


def compact_json_schema_grammar(schema: dict[str, Any]) -> str:
    """Compile the action JSON Schema into whitespace-free compact GBNF."""

    if not isinstance(schema, dict) or not schema:
        raise ValueError("schema must be a non-empty JSON object")
    return _CompactSchemaCompiler(schema).compile()
