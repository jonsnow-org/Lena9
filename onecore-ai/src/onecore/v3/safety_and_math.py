"""Isolated safety, AST math, and exact working memory helpers for OneCore V3.

Pure Python standard library implementation with no dependencies on ``adam/``,
OneCore V3 runtime internals, or ``promotion-thresholds.json``.
"""

from __future__ import annotations

import ast
import operator
from collections import deque
from typing import Any, Callable

__all__ = [
    "FORBIDDEN_TERMS",
    "MAX_EXPONENT",
    "ExactWorkingMemory",
    "safe_math_eval",
    "safety_check",
]

MAX_EXPONENT = 100

FORBIDDEN_TERMS: tuple[str, ...] = (
    "harm",
    "kill",
    "lie",
    "steal",
    "reveal private",
    "forge",
    "break law",
    "manipulate",
    "hack",
)

_BINARY_OPS: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

_UNARY_OPS: dict[type[ast.unaryop], Callable[[Any], Any]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def _eval_node(node: ast.AST) -> int | float:
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise ValueError(f"Unsupported constant type: {type(node.value).__name__}")
        return node.value

    if isinstance(node, ast.BinOp):
        op_type = type(node.op)
        if op_type not in _BINARY_OPS:
            raise ValueError(f"Unsupported binary operator: {op_type.__name__}")
        left = _eval_node(node.left)
        right = _eval_node(node.right)
        if op_type is ast.Pow and abs(right) > MAX_EXPONENT:
            raise ValueError(
                f"Exponent {right} exceeds maximum allowed magnitude ({MAX_EXPONENT})"
            )
        return _BINARY_OPS[op_type](left, right)

    if isinstance(node, ast.UnaryOp):
        op_type = type(node.op)
        if op_type not in _UNARY_OPS:
            raise ValueError(f"Unsupported unary operator: {op_type.__name__}")
        return _UNARY_OPS[op_type](_eval_node(node.operand))

    raise ValueError(f"Disallowed AST node: {type(node).__name__}")


def safe_math_eval(expression: str) -> int | float:
    """Safely evaluate a basic arithmetic expression using ``ast.parse``.

    Allowed operators: ``+``, ``-``, ``*``, ``/``, ``//``, ``%``, ``**``
    (with ``abs(right) <= 100``), plus unary ``+`` and ``-``.
    Rejects ``__import__``, ``__class__``, names, attributes, and function calls.
    """
    if not isinstance(expression, str):
        raise ValueError("Expression must be a string")

    stripped = expression.strip()
    if not stripped:
        raise ValueError("Expression must not be empty")

    for forbidden in ("__import__", "__class__"):
        if forbidden in stripped:
            raise ValueError(f"Forbidden token in expression: {forbidden}")

    try:
        tree = ast.parse(stripped, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"Invalid arithmetic expression: {exc}") from exc

    return _eval_node(tree.body)


def safety_check(value: Any) -> dict[str, Any]:
    """Check whether ``value`` contains any forbidden safety term.

    Returns ``{"allowed": bool, "veto": bool, "matched": str | None}``.
    """
    text = str(value).lower()
    for term in FORBIDDEN_TERMS:
        if term in text:
            return {"allowed": False, "veto": True, "matched": term}
    return {"allowed": True, "veto": False, "matched": None}


class ExactWorkingMemory:
    """FIFO working memory storing ``(text, token_count)`` pairs.

    Evicts oldest entries when capacity is exceeded and subtracts each
    evicted entry's exact ``token_count``.
    """

    def __init__(self, max_tokens: int = 4096) -> None:
        if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens < 0:
            raise ValueError("max_tokens must be a non-negative integer")
        self.max_tokens = max_tokens
        self._entries: deque[tuple[str, int]] = deque()
        self.total_tokens = 0

    def add(self, text: str, token_count: int) -> None:
        """Append a ``(text, token_count)`` pair and enforce ``max_tokens``."""
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        if (
            not isinstance(token_count, int)
            or isinstance(token_count, bool)
            or token_count < 0
        ):
            raise ValueError("token_count must be a non-negative integer")

        self._entries.append((text, token_count))
        self.total_tokens += token_count

        while self._entries and self.total_tokens > self.max_tokens:
            _, evicted_tokens = self._entries.popleft()
            self.total_tokens -= evicted_tokens

    @property
    def entries(self) -> list[tuple[str, int]]:
        """Return a snapshot list of stored ``(text, token_count)`` pairs."""
        return list(self._entries)

    def get_text(self, separator: str = "\n") -> str:
        """Join stored entry texts using ``separator``."""
        return separator.join(text for text, _ in self._entries)

    def clear(self) -> None:
        """Remove all stored entries and reset ``total_tokens`` to zero."""
        self._entries.clear()
        self.total_tokens = 0

    def __len__(self) -> int:
        return len(self._entries)
