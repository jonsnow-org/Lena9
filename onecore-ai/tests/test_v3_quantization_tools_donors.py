import urllib.error
import urllib.request
from pathlib import Path

import pytest
import torch
import torch.nn as nn

from onecore.v3.donor_discovery import (
    CURATED_CPU_SWIGLU_DONORS,
    discover_hf_swiglu_donors,
    rank_donor_candidates,
)
from onecore.v3.quantization import (
    benchmark_cpu_quantization,
    configure_cpu_runtime,
    quantize_v3_for_cpu,
)
from onecore.v3.tool_runtime import (
    evaluate_two_step_workflow,
    execute_multi_step_workflow,
    execute_tool_call,
    json_extract,
    math_eval,
    parse_tool_call,
    text_stats,
)


def test_quantization_configure_quantize_and_benchmark() -> None:
    configure_cpu_runtime(threads=2)
    assert torch.get_num_threads() == 2

    linear = nn.Linear(16, 8)
    original_weight = linear.weight.detach().clone()
    original_bias = linear.bias.detach().clone()

    quantized = quantize_v3_for_cpu(linear)
    assert quantized is not linear
    assert linear.weight.dtype == torch.float32
    assert torch.equal(linear.weight, original_weight)
    assert torch.equal(linear.bias, original_bias)

    sample = torch.randn(2, 16)
    output = quantized(sample)
    assert output.shape == (2, 8)

    metrics = benchmark_cpu_quantization(linear, sample, num_runs=2)
    for key in (
        "fp32_size_mb",
        "quantized_size_mb",
        "fp32_latency_ms",
        "quantized_latency_ms",
    ):
        assert key in metrics
        assert metrics[key] >= 0.0


def test_tool_runtime_parsing_tools_allowlist_and_workflow() -> None:
    parsed = parse_tool_call(
        '```json\n{"tool": "math_eval", "arguments": {"expression": "2 + 3 * 4"}}\n```'
    )
    assert parsed["tool"] == "math_eval"
    assert parsed["arguments"]["expression"] == "2 + 3 * 4"

    assert math_eval("2 + 3 * 4") == 14
    with pytest.raises(ValueError):
        math_eval("__import__('os').system('echo hi')")

    payload = {"items": [{"price": 25}, {"price": 42}]}
    assert json_extract(payload, "items[1].price") == 42

    stats = text_stats("Hello world.\nSecond line!")
    assert stats["word_count"] == 4
    assert stats["line_count"] == 2
    assert stats["sentence_count"] == 2
    assert stats["char_count"] > stats["char_count_no_spaces"]

    disallowed = execute_tool_call({"tool": "shell_exec", "arguments": {"cmd": "ls"}})
    assert disallowed["ok"] is False
    assert disallowed["result"] is None
    assert "allowlist" in (disallowed["error"] or "").lower()

    workflow = evaluate_two_step_workflow(
        steps=[
            {
                "tool": "json_extract",
                "arguments": {"data": "$context", "path": "order.total"},
            },
            {
                "tool": "math_eval",
                "arguments": {"expression": "$step1.result * 2"},
            },
        ],
        initial_context={"order": {"total": 21}},
    )
    assert workflow["ok"] is True
    assert workflow["final_result"] == 42


def test_donor_discovery_curated_ranking_and_offline_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert len(CURATED_CPU_SWIGLU_DONORS) > 0
    assert all(donor.get("swiglu") is True for donor in CURATED_CPU_SWIGLU_DONORS)

    ranked = rank_donor_candidates(
        CURATED_CPU_SWIGLU_DONORS,
        target_width=1024,
        target_intermediate=2730,
    )
    assert len(ranked) == len(CURATED_CPU_SWIGLU_DONORS)
    assert ranked[0]["rank"] == 1
    assert ranked[0]["compatibility_score"] >= ranked[-1]["compatibility_score"]
    assert "estimated_cpu_ram_gb" in ranked[0]
    assert "arch_mismatch_score" in ranked[0]

    def _offline_urlopen(*args, **kwargs):
        raise urllib.error.URLError("network disabled in test")

    monkeypatch.setattr(urllib.request, "urlopen", _offline_urlopen)
    fallback = discover_hf_swiglu_donors(max_params=1_200_000_000, limit=3)
    assert 0 < len(fallback) <= 3
    assert all(item["param_count"] <= 1_200_000_000 for item in fallback)
    assert all(item.get("swiglu") is True for item in fallback)

def test_v3_inference_quantize_cpu_and_modality_offsets() -> None:
    import inspect
    from onecore.v3.inference import OneCoreV3Inference

    sig = inspect.signature(OneCoreV3Inference.from_checkpoint)
    assert "quantize_cpu" in sig.parameters
    assert sig.parameters["quantize_cpu"].default is False

    from_ckpt_src = inspect.getsource(OneCoreV3Inference.from_checkpoint)
    assert "configure_cpu_runtime()" in from_ckpt_src
    assert "quantize_v3_for_cpu(model)" in from_ckpt_src

    configure_cpu_runtime()
    dummy_model = nn.Sequential(nn.Linear(16, 16), nn.ReLU(), nn.Linear(16, 8))
    quantized_model = quantize_v3_for_cpu(dummy_model)
    assert quantized_model is not dummy_model
    out = quantized_model(torch.randn(1, 16))
    assert out.shape == (1, 8)


def test_execute_multi_step_workflow_three_linked_steps() -> None:
    workflow = execute_multi_step_workflow(
        steps=[
            {
                "tool": "json_extract",
                "arguments": {"data": "$context", "path": "order.subtotal"},
            },
            {
                "tool": "math_eval",
                "arguments": {"expression": "$step1.result * 2 + 5"},
            },
            {
                "tool": "text_stats",
                "arguments": {"text": "Order total is $step2.result USD."},
            },
        ],
        initial_context={"order": {"subtotal": 10}},
    )
    assert workflow["ok"] is True
    assert workflow["total_steps"] == 3
    assert workflow["completed_steps"] == 3
    assert workflow["step_results"][0]["result"] == 10
    assert workflow["step_results"][1]["result"] == 25
    assert workflow["final_result"]["word_count"] == 5
    assert len(workflow["trace"]) == 3
    assert [entry["tool"] for entry in workflow["trace"]] == [
        "json_extract",
        "math_eval",
        "text_stats",
    ]


def test_v3_inference_generate_with_tools_math_eval() -> None:
    from onecore.v3.inference import OneCoreV3Inference

    dummy = OneCoreV3Inference.__new__(OneCoreV3Inference)
    seen_prompts: list[str] = []

    def _fake_generate_text(prompt: str, **kwargs) -> str:
        seen_prompts.append(prompt)
        if len(seen_prompts) == 1:
            return '```json\n{"tool": "math_eval", "arguments": {"expression": "6 * 7"}}\n```'
        return "The answer is 42."

    dummy.generate_text = _fake_generate_text
    result = dummy.generate_with_tools("What is 6 * 7?")

    assert result["text"] == "The answer is 42."
    assert len(result["tool_trace"]) == 1
    trace_entry = result["tool_trace"][0]
    assert trace_entry["turn"] == 1
    assert trace_entry["call"] == {"tool": "math_eval", "arguments": {"expression": "6 * 7"}}
    assert trace_entry["execution"]["ok"] is True
    assert trace_entry["execution"]["result"] == 42
    assert len(seen_prompts) == 2
    assert "Observation:" in seen_prompts[1]
    assert "42" in seen_prompts[1]


def test_tool_runtime_live_knowledge_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    dt_res = execute_tool_call({"tool": "current_datetime", "arguments": {"timezone": "UTC"}})
    assert dt_res["ok"] is True
    assert dt_res["tool"] == "current_datetime"
    assert dt_res["error"] is None
    assert dt_res["result"]["timezone"] == "UTC"
    for key in ("iso", "date", "time", "weekday", "timezone"):
        assert isinstance(dt_res["result"][key], str)
        assert dt_res["result"][key]

    bad_tz = execute_tool_call(
        {"tool": "current_datetime", "arguments": {"timezone": "Invalid/Timezone"}}
    )
    assert bad_tz["ok"] is False
    assert bad_tz["tool"] == "current_datetime"
    assert bad_tz["result"] is None
    assert bad_tz["error"] is not None

    class _FakeResponse:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        def read(self) -> bytes:
            return self._payload

        def __enter__(self) -> "_FakeResponse":
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

    seen_requests: list[tuple[str, float | None]] = []

    def _fake_urlopen(request, timeout=None):
        url = request.full_url if hasattr(request, "full_url") else str(request)
        seen_requests.append((url, timeout))
        body = json.dumps(
            [
                "Python",
                ["Python (programming language)", "Pythonidae"],
                ["High-level programming language", "Family of snakes"],
                [
                    "https://en.wikipedia.org/wiki/Python_(programming_language)",
                    "https://en.wikipedia.org/wiki/Pythonidae",
                ],
            ]
        ).encode("utf-8")
        return _FakeResponse(body)

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    ws_res = execute_tool_call(
        {"tool": "web_search", "arguments": {"query": "Python", "max_results": 2}}
    )
    assert ws_res["ok"] is True
    assert ws_res["tool"] == "web_search"
    assert ws_res["error"] is None
    assert ws_res["result"]["query"] == "Python"
    assert len(ws_res["result"]["results"]) == 2
    assert ws_res["result"]["results"][0] == {
        "title": "Python (programming language)",
        "snippet": "High-level programming language",
        "url": "https://en.wikipedia.org/wiki/Python_(programming_language)",
    }
    assert len(seen_requests) == 1
    assert seen_requests[0][1] == 8.0

    bad_ws = execute_tool_call(
        {"tool": "web_search", "arguments": {"query": "", "max_results": 10}}
    )
    assert bad_ws["ok"] is False
    assert bad_ws["result"] is None
    assert bad_ws["error"] is not None

def test_tool_runtime_memory_environment_and_capability_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    monkeypatch.setenv("ONECORE_V3_MEMORY_DIR", str(tmp_path))

    save_first = execute_tool_call(
        {
            "tool": "knowledge_save",
            "arguments": {
                "topic": "quantization",
                "content": "INT4 calibration improved perplexity on validation set.",
                "source": "self",
            },
        }
    )
    assert save_first["ok"] is True
    assert save_first["tool"] == "knowledge_save"
    assert save_first["error"] is None
    assert save_first["result"]["saved"] is True
    assert save_first["result"]["entry"]["topic"] == "quantization"
    assert save_first["result"]["entry"]["timestamp"]

    save_second = execute_tool_call(
        {
            "tool": "knowledge_save",
            "arguments": {
                "topic": "quantization_v2",
                "content": "INT8 fallback kept latency low on CPU.",
                "source": "trainer",
            },
        }
    )
    assert save_second["ok"] is True
    memory_file = tmp_path / "knowledge.jsonl"
    assert memory_file.is_file()
    assert len(memory_file.read_text(encoding="utf-8").splitlines()) == 2

    recall_res = execute_tool_call(
        {
            "tool": "knowledge_recall",
            "arguments": {"query": "quantization", "limit": 5},
        }
    )
    assert recall_res["ok"] is True
    assert recall_res["tool"] == "knowledge_recall"
    assert recall_res["error"] is None
    assert recall_res["result"]["count"] == 2
    assert recall_res["result"]["results"][0]["topic"] == "quantization_v2"
    assert recall_res["result"]["results"][1]["topic"] == "quantization"

    env_res = execute_tool_call({"tool": "environment_status", "arguments": {}})
    assert env_res["ok"] is True
    assert env_res["tool"] == "environment_status"
    assert env_res["error"] is None
    assert isinstance(env_res["result"]["cpu_count"], int)
    assert env_res["result"]["cpu_count"] >= 1
    assert isinstance(env_res["result"]["platform"], str)
    assert env_res["result"]["platform"]
    assert isinstance(env_res["result"]["cuda_available"], bool)
    for expected_tool in (
        "math_eval",
        "json_extract",
        "text_stats",
        "current_datetime",
        "web_search",
        "knowledge_save",
        "knowledge_recall",
        "environment_status",
        "request_capability",
    ):
        assert expected_tool in env_res["result"]["allowed_tools"]

    req_res = execute_tool_call(
        {
            "tool": "request_capability",
            "arguments": {
                "name": "pdf_reader",
                "reason": "Need structured PDF extraction for technical papers.",
                "kind": "tool",
            },
        }
    )
    assert req_res["ok"] is True
    assert req_res["tool"] == "request_capability"
    assert req_res["error"] is None
    assert req_res["result"]["requested"] is True
    req_file = tmp_path / "capability_requests.jsonl"
    assert req_file.is_file()
    saved_req = json.loads(req_file.read_text(encoding="utf-8").splitlines()[0])
    assert saved_req["name"] == "pdf_reader"
    assert saved_req["kind"] == "tool"
    assert saved_req["status"] == "pending"

    bad_req = execute_tool_call(
        {
            "tool": "request_capability",
            "arguments": {"name": "gpu", "reason": "More VRAM", "kind": "invalid_kind"},
        }
    )
    assert bad_req["ok"] is False
    assert bad_req["error"] is not None


def test_chat_reply_and_app_scaffold_tool() -> None:
    from types import SimpleNamespace
    from onecore.v3.inference import OneCoreV3Inference

    runtime = object.__new__(OneCoreV3Inference)
    runtime.device = torch.device("cpu")
    runtime.special_ids = {"[UNK]": 0, "[BOS]": 1, "[EOS]": 2, "[PAD]": 3}
    runtime.config = SimpleNamespace(
        max_sequence_length=64,
        vocab_size=32,
        text_vocab_size=28,
        special_id=lambda _: 2,
    )
    captured_prompts: list[str] = []

    def fake_prompt_ids(prompt: str, append_eos: bool = False) -> list[int]:
        captured_prompts.append(prompt)
        return [1, 4, 5]

    runtime._prompt_ids = fake_prompt_ids
    token_stream = [10, 11, 12, 13]
    step = {"idx": 0}

    class DummyModel:
        def forward_text(self, input_ids: torch.Tensor) -> torch.Tensor:
            logits = torch.full((1, input_ids.shape[1], 32), -100.0)
            tok = token_stream[min(step["idx"], len(token_stream) - 1)]
            logits[0, -1, tok] = 10.0
            step["idx"] += 1
            return logits

    class DummyTokenizer:
        def decode(self, ids: list[int], skip_special_tokens: bool = True) -> str:
            mapping = {10: "Hello", 11: " world", 12: "\nUser:", 13: " extra"}
            return "".join(mapping.get(i, "") for i in ids)

    runtime.model = DummyModel()
    runtime.tokenizer = DummyTokenizer()

    captured_calls: list[dict[str, object]] = []
    orig_generate_with_tools = OneCoreV3Inference.generate_with_tools

    def spy_generate_with_tools(self: OneCoreV3Inference, prompt: str, **kwargs: object) -> dict[str, object]:
        captured_calls.append({"prompt": prompt, **kwargs})
        return orig_generate_with_tools(self, prompt, **kwargs)

    runtime.generate_with_tools = spy_generate_with_tools.__get__(runtime, OneCoreV3Inference)
    reply = runtime.chat_reply("Hello there", auto_tools=True, max_new_tokens=16)
    assert reply == {"text": "Hello world", "tool_trace": []}
    assert captured_calls[0]["prompt"] == "User: Hello there\nAssistant:"
    assert captured_calls[0]["temperature"] == 0.25
    assert captured_calls[0]["top_k"] == 40
    assert captured_calls[0]["repetition_penalty"] == 1.2
    assert captured_calls[0]["no_repeat_ngram_size"] == 3
    assert captured_calls[0]["stop_sequences"] == ("\nUser:", "\nالمستخدم:")

    step["idx"] = 0
    plain = runtime.chat_reply("User: Already wrapped\nAssistant:", auto_tools=False, max_new_tokens=16)
    assert plain == {"text": "Hello world", "tool_trace": []}
    assert captured_prompts[-1] == "User: Already wrapped\nAssistant:"

    scaffold_res = execute_tool_call(
        {
            "tool": "app_scaffold",
            "arguments": {
                "template": "store",
                "title": "Lena Coffee",
                "tagline": "Fresh roast",
                "items": [{"title": "Espresso", "price": "$3"}],
            },
        }
    )
    assert scaffold_res["ok"] is True
    assert scaffold_res["tool"] == "app_scaffold"
    assert scaffold_res["result"] == {
        "template": "store",
        "title": "Lena Coffee",
        "tagline": "Fresh roast",
        "items": [{"title": "Espresso", "price": "$3"}],
    }

    bad_template = execute_tool_call(
        {
            "tool": "app_scaffold",
            "arguments": {"template": "unknown", "title": "Bad", "tagline": "Nope"},
        }
    )
    assert bad_template["ok"] is False
    assert bad_template["error"] is not None
