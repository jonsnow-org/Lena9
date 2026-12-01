import json

import pytest

from onecore.v3 import SafeToolRuntime as PublicSafeToolRuntime
from onecore.v3.tool_runtime import (
    SafeToolRuntime,
    TOOL_CALL_INSTRUCTIONS,
    ToolRuntimeDisabledError,
    ToolRuntimeError,
)


def _runtime():
    return SafeToolRuntime(enabled=True)


def test_safe_tool_runtime_is_disabled_by_default():
    assert PublicSafeToolRuntime is SafeToolRuntime
    runtime = SafeToolRuntime()
    assert runtime.available_tools == ("calculator", "unit_convert")
    with pytest.raises(ToolRuntimeDisabledError, match="disabled"):
        runtime.execute('{"name":"calculator","arguments":{"expression":"2+2"}}')


def test_calculator_executes_bounded_arithmetic_without_code_evaluation():
    result = _runtime().execute(
        '{"name":"calculator","arguments":{"expression":"(2 + 3) * 4 / 2"}}'
    )
    assert result == {"ok": True, "tool": "calculator", "result": "10"}
    power = _runtime().execute(
        '{"name":"calculator","arguments":{"expression":"2**8 // 4 + 3"}}'
    )
    assert power["result"] == "67"


def test_unit_converter_uses_only_known_units_and_matching_dimensions():
    result = _runtime().execute(
        '{"name":"unit_convert","arguments":{"value":1.5,"from_unit":"km","to_unit":"m"}}'
    )
    assert result == {"ok": True, "tool": "unit_convert", "value": "1500", "unit": "m"}


def test_rejects_unknown_tools_and_extra_keys():
    with pytest.raises(ToolRuntimeError, match="allowlist"):
        _runtime().execute('{"name":"shell","arguments":{"command":"id"}}')
    with pytest.raises(ToolRuntimeError, match="exactly name and arguments"):
        _runtime().execute(
            '{"name":"calculator","arguments":{"expression":"1+1"},"extra":true}'
        )
    with pytest.raises(ToolRuntimeError, match="only expression"):
        _runtime().execute(
            '{"name":"calculator","arguments":{"expression":"1+1","mode":"python"}}'
        )


def test_rejects_duplicate_keys_nonfinite_json_and_invalid_json():
    with pytest.raises(ToolRuntimeError, match="duplicate JSON key"):
        _runtime().execute(
            '{"name":"calculator","name":"unit_convert","arguments":{"expression":"1+1"}}'
        )
    with pytest.raises(ToolRuntimeError, match="non-finite"):
        _runtime().execute(
            '{"name":"unit_convert","arguments":{"value":NaN,"from_unit":"m","to_unit":"cm"}}'
        )
    with pytest.raises(ToolRuntimeError, match="valid bounded JSON"):
        _runtime().execute('{"name":"calculator",')


def test_calculator_rejects_code_names_attributes_and_function_calls():
    payload = """{"name":"calculator","arguments":{"expression":"__import__('os').system('id')"}}"""
    with pytest.raises(ToolRuntimeError, match="unsupported characters|valid arithmetic"):
        _runtime().execute(payload)


def test_calculator_rejects_undefined_large_and_unsupported_expressions():
    for expression in ("1/0", "2**13", "1e9999", "1<<4", "True+1"):
        encoded_expression = json.dumps(expression)
        payload = '{"name":"calculator","arguments":{"expression":' + encoded_expression + '}}'
        with pytest.raises(ToolRuntimeError):
            _runtime().execute(payload)


def test_unit_converter_rejects_boolean_values_unknown_units_and_dimension_mismatch():
    for payload in (
        '{"name":"unit_convert","arguments":{"value":true,"from_unit":"m","to_unit":"cm"}}',
        '{"name":"unit_convert","arguments":{"value":1,"from_unit":"m","to_unit":"kg"}}',
        '{"name":"unit_convert","arguments":{"value":1,"from_unit":"furlong","to_unit":"m"}}',
    ):
        with pytest.raises(ToolRuntimeError):
            _runtime().execute(payload)


def test_payload_size_and_type_are_bounded():
    with pytest.raises(ToolRuntimeError, match="maximum byte length"):
        _runtime().execute(" " * 4097)
    with pytest.raises(TypeError, match="JSON string"):
        _runtime().execute({"name": "calculator"})


def test_tool_generation_instructions_match_the_allowlisted_unit_catalog():
    assert "Allowed tools: calculator and unit_convert." in TOOL_CALL_INSTRUCTIONS
    assert "length: m, km, cm, mm, mi, ft, in" in TOOL_CALL_INSTRUCTIONS
    assert "mass: kg, g, mg, lb" in TOOL_CALL_INSTRUCTIONS
    assert "time: s, min, h, day" in TOOL_CALL_INSTRUCTIONS
    assert "Source and target units must be in the same dimension." in TOOL_CALL_INSTRUCTIONS
    assert "an exponent must be an integer in [-12, 12]" in TOOL_CALL_INSTRUCTIONS
