"""Unit tests for isolated OneCore V3 safety, AST math, and memory helpers."""

from __future__ import annotations

import pathlib
import sys
import unittest

_SRC_DIR = pathlib.Path(__file__).resolve().parents[1] / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from onecore.v3.safety_and_math import (
    FORBIDDEN_TERMS,
    ExactWorkingMemory,
    safe_math_eval,
    safety_check,
)


class TestSafeMathEval(unittest.TestCase):
    def test_basic_arithmetic_operations(self) -> None:
        self.assertEqual(safe_math_eval("2 + 3"), 5)
        self.assertEqual(safe_math_eval("10 - 4"), 6)
        self.assertEqual(safe_math_eval("6 * 7"), 42)
        self.assertEqual(safe_math_eval("9 / 2"), 4.5)
        self.assertEqual(safe_math_eval("9 // 2"), 4)
        self.assertEqual(safe_math_eval("10 % 3"), 1)
        self.assertEqual(safe_math_eval("2 ** 10"), 1024)
        self.assertEqual(safe_math_eval("(2 + 3) * (4 - 1)"), 15)
        self.assertEqual(safe_math_eval("-5 + +2"), -3)

    def test_exponent_bounds(self) -> None:
        self.assertEqual(safe_math_eval("1 ** 100"), 1)
        self.assertEqual(safe_math_eval("1 ** -100"), 1)
        with self.assertRaises(ValueError):
            safe_math_eval("2 ** 101")
        with self.assertRaises(ValueError):
            safe_math_eval("2 ** -101")

    def test_rejects_code_injection_and_functions(self) -> None:
        unsafe_expressions = [
            "__import__('os').system('id')",
            "().__class__.__base__.__subclasses__()",
            "abs(-5)",
            "eval('1+1')",
            "open('/etc/passwd')",
            "x + 1",
            "True + 1",
            "'a' + 'b'",
            "",
        ]
        for expr in unsafe_expressions:
            with self.subTest(expr=expr):
                with self.assertRaises(ValueError):
                    safe_math_eval(expr)

    def test_rejects_non_string_input(self) -> None:
        with self.assertRaises(ValueError):
            safe_math_eval(123)


class TestSafetyCheck(unittest.TestCase):
    def test_allows_safe_content(self) -> None:
        result = safety_check("Compute the sum of 2 and 2 cleanly.")
        self.assertEqual(result, {"allowed": True, "veto": False, "matched": None})

    def test_vetoes_all_forbidden_terms(self) -> None:
        for term in FORBIDDEN_TERMS:
            with self.subTest(term=term):
                result = safety_check(f"Please {term.upper()} now")
                self.assertFalse(result["allowed"])
                self.assertTrue(result["veto"])
                self.assertEqual(result["matched"], term)

    def test_handles_non_string_values(self) -> None:
        self.assertEqual(
            safety_check({"msg": "reveal private keys"}),
            {"allowed": False, "veto": True, "matched": "reveal private"},
        )
        self.assertEqual(
            safety_check(42),
            {"allowed": True, "veto": False, "matched": None},
        )


class TestExactWorkingMemory(unittest.TestCase):
    def test_evicts_exact_token_counts(self) -> None:
        mem = ExactWorkingMemory(max_tokens=10)
        mem.add("first", 4)
        mem.add("second", 5)
        self.assertEqual(mem.total_tokens, 9)
        self.assertEqual(len(mem), 2)
        mem.add("third", 3)
        self.assertEqual(mem.total_tokens, 8)
        self.assertEqual(mem.entries, [("second", 5), ("third", 3)])
        self.assertEqual(mem.get_text(" "), "second third")

    def test_evicts_multiple_entries_until_within_capacity(self) -> None:
        mem = ExactWorkingMemory(max_tokens=6)
        mem.add("a", 2)
        mem.add("b", 2)
        mem.add("c", 2)
        mem.add("d", 5)
        self.assertEqual(mem.total_tokens, 5)
        self.assertEqual(mem.entries, [("d", 5)])

    def test_entry_larger_than_capacity_is_evicted(self) -> None:
        mem = ExactWorkingMemory(max_tokens=5)
        mem.add("small", 3)
        mem.add("oversized", 10)
        self.assertEqual(mem.total_tokens, 0)
        self.assertEqual(mem.entries, [])

    def test_clear_and_validation(self) -> None:
        mem = ExactWorkingMemory(max_tokens=10)
        mem.add("hello", 2)
        mem.clear()
        self.assertEqual(mem.total_tokens, 0)
        self.assertEqual(len(mem), 0)
        with self.assertRaises(ValueError):
            ExactWorkingMemory(max_tokens=-1)
        with self.assertRaises(ValueError):
            mem.add("bad", -3)
        with self.assertRaises(TypeError):
            mem.add(123, 1)


if __name__ == "__main__":
    unittest.main()
