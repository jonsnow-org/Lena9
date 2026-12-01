"""Opt-in, allowlisted, local-only tool execution for OneCore V3 inference.

Generated payloads are untrusted data. The runtime accepts one strict JSON
object and dispatches only to the two built-in deterministic tools below. It
never evaluates Python, launches processes, reads/writes files, or accesses a
network. Execution is disabled unless the caller explicitly enables it.
"""
from __future__ import annotations

import ast
import json
import math
from decimal import Decimal, InvalidOperation, localcontext
from types import MappingProxyType
from typing import Any

MAX_TOOL_PAYLOAD_BYTES = 4096
MAX_EXPRESSION_CHARS = 256
MAX_AST_NODES = 64
MAX_AST_DEPTH = 16
MAX_ABSOLUTE_VALUE = Decimal("1000000000000")



class ToolRuntimeError(ValueError):
    """A generated tool payload failed the strict local tool contract."""


class ToolRuntimeDisabledError(PermissionError):
    """Tool execution was requested while the runtime is disabled."""


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ToolRuntimeError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ToolRuntimeError(f"non-finite JSON number is not allowed: {value}")


def _bounded_decimal(value: Decimal) -> Decimal:
    if not value.is_finite() or abs(value) > MAX_ABSOLUTE_VALUE:
        raise ToolRuntimeError("numeric value is outside the supported finite range")
    return value


def _decimal_number(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolRuntimeError(f"{field} must be a JSON number")
    if isinstance(value, float) and not math.isfinite(value):
        raise ToolRuntimeError(f"{field} must be finite")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ToolRuntimeError(f"{field} is not a valid decimal number") from exc
    return _bounded_decimal(result)


def _evaluate_expression_node(node: ast.AST, depth: int = 0) -> Decimal:
    if depth > MAX_AST_DEPTH:
        raise ToolRuntimeError("calculator expression is too deeply nested")

    if isinstance(node, ast.Expression):
        return _evaluate_expression_node(node.body, depth + 1)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise ToolRuntimeError("calculator accepts numeric literals only")
        return _decimal_number(node.value, "calculator literal")
    if isinstance(node, ast.UnaryOp):
        value = _evaluate_expression_node(node.operand, depth + 1)
        if isinstance(node.op, ast.UAdd):
            return value
        if isinstance(node.op, ast.USub):
            return _bounded_decimal(-value)
        raise ToolRuntimeError("calculator unary operator is not allowed")
    if isinstance(node, ast.BinOp):
        left = _evaluate_expression_node(node.left, depth + 1)
        right = _evaluate_expression_node(node.right, depth + 1)
        try:
            if isinstance(node.op, ast.Add):
                result = left + right
            elif isinstance(node.op, ast.Sub):
                result = left - right
            elif isinstance(node.op, ast.Mult):
                result = left * right
            elif isinstance(node.op, ast.Div):
                result = left / right
            elif isinstance(node.op, ast.FloorDiv):
                result = left // right
            elif isinstance(node.op, ast.Mod):
                result = left % right
            elif isinstance(node.op, ast.Pow):
                if right != right.to_integral_value() or abs(right) > 12:
                    raise ToolRuntimeError("calculator exponent must be an integer in [-12, 12]")
                result = left ** int(right)
            else:
                raise ToolRuntimeError("calculator operator is not allowed")
        except (ArithmeticError, InvalidOperation, OverflowError) as exc:
            raise ToolRuntimeError("calculator expression is undefined or out of range") from exc
        return _bounded_decimal(result)
    raise ToolRuntimeError("calculator expression contains a forbidden syntax node")


def _calculator(arguments: dict[str, Any]) -> dict[str, Any]:
    if set(arguments) != {"expression"}:
        raise ToolRuntimeError("calculator arguments must contain only expression")
    expression = arguments["expression"]
    if not isinstance(expression, str) or not expression.strip():
        raise ToolRuntimeError("calculator expression must be a non-empty string")
    if len(expression) > MAX_EXPRESSION_CHARS:
        raise ToolRuntimeError("calculator expression is too long")
    if any(character not in "0123456789.+-*/%() \t\r\n" for character in expression):
        raise ToolRuntimeError("calculator expression contains unsupported characters")
    try:
        parsed = ast.parse(expression, mode="eval")
    except (SyntaxError, ValueError) as exc:
        raise ToolRuntimeError("calculator expression is not valid arithmetic") from exc
    if sum(1 for _ in ast.walk(parsed)) > MAX_AST_NODES:
        raise ToolRuntimeError("calculator expression contains too many operations")
    with localcontext() as context:
        context.prec = 28
        result = _evaluate_expression_node(parsed)
    formatted = "0" if result == 0 else format(result.normalize(), "f")
    return {"ok": True, "tool": "calculator", "result": formatted}


_UNIT_FACTORS: dict[str, tuple[str, Decimal]] = {
    "m": ("length", Decimal("1")),
    "km": ("length", Decimal("1000")),
    "cm": ("length", Decimal("0.01")),
    "mm": ("length", Decimal("0.001")),
    "mi": ("length", Decimal("1609.344")),
    "ft": ("length", Decimal("0.3048")),
    "in": ("length", Decimal("0.0254")),
    "kg": ("mass", Decimal("1")),
    "g": ("mass", Decimal("0.001")),
    "mg": ("mass", Decimal("0.000001")),
    "lb": ("mass", Decimal("0.45359237")),
    "s": ("time", Decimal("1")),
    "min": ("time", Decimal("60")),
    "h": ("time", Decimal("3600")),
    "day": ("time", Decimal("86400")),
}


def _build_tool_call_instructions() -> str:
    grouped: dict[str, list[str]] = {}
    for unit, (dimension, _factor) in _UNIT_FACTORS.items():
        grouped.setdefault(dimension, []).append(unit)
    catalog = "; ".join(
        f"{dimension}: {', '.join(units)}" for dimension, units in grouped.items()
    )
    return (
        "Return one JSON object only with exactly the keys name and arguments. "
        "Allowed tools: calculator and unit_convert. "
        "calculator arguments must be {expression:string}; expression supports numeric "
        "literals, parentheses and only +, -, *, /, //, %, **; no names or function calls; "
        "an exponent must be an integer in [-12, 12]. "
        "unit_convert arguments must be {value:number,from_unit:string,to_unit:string}. "
        f"Supported unit catalog by dimension: {catalog}. "
        "Source and target units must be in the same dimension. "
        "Do not add keys, comments or Markdown."
    )


TOOL_CALL_INSTRUCTIONS = _build_tool_call_instructions()


def _unit_convert(arguments: dict[str, Any]) -> dict[str, Any]:
    if set(arguments) != {"value", "from_unit", "to_unit"}:
        raise ToolRuntimeError(
            "unit_convert arguments must contain only value, from_unit and to_unit"
        )
    value = _decimal_number(arguments["value"], "value")
    from_unit = arguments["from_unit"]
    to_unit = arguments["to_unit"]
    if not isinstance(from_unit, str) or not isinstance(to_unit, str):
        raise ToolRuntimeError("from_unit and to_unit must be strings")
    if from_unit not in _UNIT_FACTORS or to_unit not in _UNIT_FACTORS:
        raise ToolRuntimeError("unit is not in the built-in conversion allowlist")
    from_dimension, from_factor = _UNIT_FACTORS[from_unit]
    to_dimension, to_factor = _UNIT_FACTORS[to_unit]
    if from_dimension != to_dimension:
        raise ToolRuntimeError("units belong to different dimensions")
    with localcontext() as context:
        context.prec = 28
        converted = _bounded_decimal(value * from_factor / to_factor)
    formatted = "0" if converted == 0 else format(converted.normalize(), "f")
    return {"ok": True, "tool": "unit_convert", "value": formatted, "unit": to_unit}


class SafeToolRuntime:
    """Execute one validated call to a fixed local allowlist; disabled by default."""

    _HANDLERS = MappingProxyType({
        "calculator": _calculator,
        "unit_convert": _unit_convert,
    })

    def __init__(self, *, enabled: bool = False) -> None:
        if not isinstance(enabled, bool):
            raise TypeError("enabled must be a boolean")
        self.enabled = enabled

    @property
    def available_tools(self) -> tuple[str, ...]:
        return tuple(sorted(self._HANDLERS))

    def execute(self, payload: str) -> dict[str, Any]:
        if not self.enabled:
            raise ToolRuntimeDisabledError(
                "safe tool execution is disabled; explicitly enable the allowlisted runtime"
            )
        if not isinstance(payload, str):
            raise TypeError("tool payload must be a JSON string")
        try:
            payload_size = len(payload.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise ToolRuntimeError("tool payload is not valid UTF-8 text") from exc
        if payload_size > MAX_TOOL_PAYLOAD_BYTES:
            raise ToolRuntimeError("tool payload exceeds the maximum byte length")
        try:
            call = json.loads(
                payload,
                object_pairs_hook=_reject_duplicate_keys,
                parse_constant=_reject_json_constant,
            )
        except (json.JSONDecodeError, RecursionError) as exc:
            raise ToolRuntimeError("tool payload is not valid bounded JSON") from exc
        if not isinstance(call, dict) or set(call) != {"name", "arguments"}:
            raise ToolRuntimeError("tool payload must contain exactly name and arguments")
        name = call["name"]
        arguments = call["arguments"]
        if not isinstance(name, str) or name not in self._HANDLERS:
            raise ToolRuntimeError("tool name is not in the built-in allowlist")
        if not isinstance(arguments, dict):
            raise ToolRuntimeError("tool arguments must be a JSON object")
        return self._HANDLERS[name](arguments)
