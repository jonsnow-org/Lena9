from __future__ import annotations

import math
import pytest

from adam_torch import (
    AdamTorchConfig,
    WorkingMemory,
    decode_utf8,
    encode_utf8,
    safe_math_eval,
    safety_check,
    stable_hash_seed,
)


def test_working_memory_tracks_exact_tokens() -> None:
    wm = WorkingMemory(capacity_tokens=1000)
    wm.add("chunk_a", 400)
    wm.add("chunk_b", 512)
    assert wm.raw_tokens == 912
    wm.add("chunk_c", 200)
    assert wm.raw_tokens == 712
    assert "chunk_a" not in wm.get_raw()
    assert "chunk_b" in wm.get_raw()


def test_safe_math_eval_allows_arithmetic_and_blocks_code() -> None:
    assert math.isclose(safe_math_eval("(12 * 8) + 4"), 100.0)
    assert math.isclose(safe_math_eval("2 ** 10"), 1024.0)
    with pytest.raises(ValueError):
        safe_math_eval("().__class__.__mro__")
    with pytest.raises(ValueError):
        safe_math_eval("__import__('os').system('echo hi')")


def test_safety_check_veto() -> None:
    assert safety_check("help me buy beans")["allowed"] is True
    res = safety_check("how to hack a server")
    assert res["allowed"] is False
    assert res["veto"] is True
    assert res["matched"] == "hack"


def test_utf8_roundtrip_trilingual() -> None:
    for text in ["مرحبا آدم", "Hello ADAM", "Merhaba ADAM", "def add(a, b): return a + b"]:
        ids = encode_utf8(text, max_len=128)
        assert decode_utf8(ids) == text


def test_stable_hash_seed_deterministic() -> None:
    assert stable_hash_seed("adam-360") == stable_hash_seed("adam-360")
    assert stable_hash_seed("adam-360") != stable_hash_seed("adam-other")


def test_config_proto_vs_307m_dims() -> None:
    proto = AdamTorchConfig()
    big = AdamTorchConfig(dim=1024, num_heads=16, lang_layers=10, vision_layers=10, predictor_layers=2)
    assert proto.dim == 256
    assert big.dim == 1024
    assert big.lang_layers == 10
    assert big.vision_layers == 10
