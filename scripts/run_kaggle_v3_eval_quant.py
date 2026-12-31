from __future__ import annotations

import glob
import hashlib
import json
import sys
from pathlib import Path
import time
import torch

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "onecore-ai" / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))
POST60K_ROOT = REPO_ROOT / "onecore-ai" / "post60k"
if str(POST60K_ROOT) not in sys.path:
    sys.path.insert(0, str(POST60K_ROOT))

try:
    from onecore.v3 import OneCoreV3Config, OneCoreV3Model
except ImportError:
    from onecore.v3 import OneCoreV3 as OneCoreV3Model, V3Config as OneCoreV3Config

from onecore.v3.inference import OneCoreV3Inference
from onecore.v3.quantization import (
    benchmark_cpu_quantization,
    configure_cpu_runtime,
    quantize_v3_for_cpu,
)
from onecore.v3.tool_runtime import evaluate_two_step_workflow, execute_multi_step_workflow

CHECKPOINT_NAME = "onecore_v3_kaggle_checkpoint.pt"
REPORT_PATH = Path("/kaggle/working/onecore_v3_eval_quant_report.json")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def find_latest_checkpoint() -> Path:
    names = ("onecore_v3_sft_best.pt", "onecore_v3_sft_checkpoint.pt", CHECKPOINT_NAME)
    for name in names:
        candidates: list[Path] = []
        for pattern in (f"/kaggle/input/**/{name}", f"/kaggle/working/**/{name}", str(Path("/kaggle/working") / name)):
            for match in glob.glob(pattern, recursive=True):
                p = Path(match)
                if p.is_file():
                    candidates.append(p)
        if candidates:
            return max(candidates, key=lambda p: p.stat().st_mtime)
    raise FileNotFoundError(f"Could not locate any of {names} in /kaggle/input/** or /kaggle/working")


def find_tokenizer_file() -> Path:
    for pattern in ("/kaggle/input/**/onecore-v3-tokenizer-run605-vocab32000.json", "/kaggle/input/**/onecore-v3-tokenizer*.json"):
        matches = sorted(Path(p) for p in glob.glob(pattern, recursive=True) if Path(p).is_file())
        if matches:
            return matches[0]
    raise FileNotFoundError("Could not locate onecore-v3-tokenizer*.json in /kaggle/input/**")


def find_thresholds_path() -> Path:
    for candidate in (
        REPO_ROOT / "onecore-ai" / "promotion-thresholds.json",
        REPO_ROOT / "onecore-ai" / "configs" / "promotion-thresholds.json",
    ):
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("promotion-thresholds.json not found in onecore-ai")

def _audit_tools_and_modalities() -> dict[str, object]:
    audit: dict[str, object] = {
        "expected_tool_count": 16,
        "allowed_count": 0,
        "registered_count": 0,
        "missing_tools": [],
        "offline_checks": {},
        "multimodal_imports": {},
    }
    try:
        import onecore.v3.tool_runtime as tool_runtime

        allowed = list(getattr(tool_runtime, "ALLOWED_TOOLS", ()))
        registry = getattr(tool_runtime, "TOOL_REGISTRY", None)
        execute_fn = getattr(tool_runtime, "execute_tool_call", None)
        registered = set(registry.keys()) if isinstance(registry, dict) else set()
        audit["allowed_count"] = len(allowed)
        audit["registered_count"] = len(registered)
        audit["missing_tools"] = sorted(set(allowed) - registered) if registered else []

        sample_calls = {
            "arabic_check": {"text": "مرحبا"},
            "json_extract": {"data": '{"ok": true}', "path": "ok"},
            "current_datetime": {},
            "environment_status": {},
        }
        offline_checks: dict[str, object] = {}
        for tool_name, args in sample_calls.items():
            try:
                if callable(execute_fn):
                    res = execute_fn({"tool": tool_name, "arguments": args})
                elif isinstance(registry, dict) and callable(registry.get(tool_name)):
                    res = registry[tool_name](**args)
                else:
                    offline_checks[tool_name] = {"ok": False, "error": "tool_not_available"}
                    continue
                ok = bool(res.get("ok", True)) if isinstance(res, dict) else (res is not None)
                offline_checks[tool_name] = {"ok": ok}
            except Exception as exc:
                offline_checks[tool_name] = {"ok": False, "error": str(exc)}
        audit["offline_checks"] = offline_checks
    except Exception as exc:
        audit["tool_runtime_error"] = str(exc)

    mm_imports: dict[str, str] = {}
    for mod_name in ("onecore.v3.vision", "onecore.v3.audio", "onecore.v3.video"):
        try:
            __import__(mod_name)
            mm_imports[mod_name] = "ok"
        except Exception as exc:
            mm_imports[mod_name] = f"error: {exc}"
    audit["multimodal_imports"] = mm_imports
    return audit



def main() -> None:
    configure_cpu_runtime()
    ckpt_path = find_latest_checkpoint()
    ckpt_sha256 = sha256_file(ckpt_path)

    payload = torch.load(ckpt_path, map_location="cpu", weights_only=False)
    raw_cfg = payload.get("config") or {}
    if isinstance(raw_cfg, dict):
        config = OneCoreV3Config.from_dict(raw_cfg) if hasattr(OneCoreV3Config, "from_dict") else OneCoreV3Config(**raw_cfg)
    else:
        config = raw_cfg

    model = OneCoreV3Model(config).to("cpu")
    state_dict = payload.get("model_state_dict") or payload.get("model") or payload
    model.load_state_dict(state_dict, strict=False)
    model.eval()

    sample_ids = torch.randint(0, int(getattr(config, "vocab_size", 32000)), (1, 16), dtype=torch.long)
    quant_benchmark = benchmark_cpu_quantization(model, sample_ids)
    quantized_model = quantize_v3_for_cpu(model)

    weight_compression_int8_int4: dict[str, object] | None = None
    try:
        from quantize_v3_int8_int4 import compress_state_dict

        fp32_sd = model.state_dict()
        _, rep_int8 = compress_state_dict(fp32_sd, mode="int8")
        _, rep_int4 = compress_state_dict(fp32_sd, mode="int4", group_size=128)
        weight_compression_int8_int4 = {
            "int8": {
                "fp32_size_mb": rep_int8.fp32_size_mb,
                "quantized_size_mb": rep_int8.quantized_size_mb,
                "compression_ratio": rep_int8.compression_ratio,
                "mean_abs_error": rep_int8.mean_abs_error,
                "max_abs_error": rep_int8.max_abs_error,
            },
            "int4": {
                "fp32_size_mb": rep_int4.fp32_size_mb,
                "quantized_size_mb": rep_int4.quantized_size_mb,
                "compression_ratio": rep_int4.compression_ratio,
                "mean_abs_error": rep_int4.mean_abs_error,
                "max_abs_error": rep_int4.max_abs_error,
            },
        }
    except Exception as exc:
        print(f"[warn] weight_compression_int8_int4 skipped: {exc}")
        weight_compression_int8_int4 = {"error": str(exc)}

    global_step = int(payload.get("global_step") or payload.get("step") or 0)
    tokenizer_path = find_tokenizer_file()
    tokenizer_json = tokenizer_path.read_bytes()
    tokenizer_sha256 = hashlib.sha256(tokenizer_json).hexdigest()
    inference_ckpt_path = Path("/kaggle/working/onecore_v3_inference_checkpoint.pt")
    inference_ckpt_path.parent.mkdir(parents=True, exist_ok=True)
    inference_payload = {"format_version": 1, "architecture_family": "onecore-v3", "config": config.to_dict(), "config_sha256": config.fingerprint, "global_step": global_step, "tokenizer_json": tokenizer_json, "tokenizer_sha256": tokenizer_sha256, "tokenizer_vocab_size": config.text_vocab_size, "model_state_dict": model.state_dict()}
    torch.save(inference_payload, inference_ckpt_path)
    inference_ckpt_sha256 = sha256_file(inference_ckpt_path)
    infer = OneCoreV3Inference.from_checkpoint(inference_ckpt_path, expected_checkpoint_sha256=inference_ckpt_sha256, device="cpu", quantize_cpu=True, allow_untrained=(global_step == 0))
    test_prompts = [
        ("ar", "\u0645\u0631\u062d\u0628\u0627\u060c \u0645\u0627 \u0647\u0648 \u0627\u0644\u0630\u0643\u0627\u0621 \u0627\u0644\u0627\u0635\u0637\u0646\u0627\u0639\u064a\u061f"),
        ("en", "Explain briefly what a transformer language model does."),
        ("math_tool", "Calculate 27 * 14 + 58 step by step."),
        ("code", "Write a Python function `fibonacci(n)` that returns the n-th Fibonacci number iteratively."),
        ("reasoning", "If all bloops are razzies and all razzies are lazzies, are all bloops definitely lazzies? Explain your reasoning step by step."),
    ]
    sample_generations = []
    for name, prompt in test_prompts:
        t0 = time.perf_counter()
        result = infer.chat_reply(prompt, auto_tools=(name == "math_tool"), max_new_tokens=64)
        sample_generations.append({"label": name, "prompt": prompt, "output": result.get("text", ""), "tool_trace": list(result.get("tool_trace") or []), "generation_time_sec": round(time.perf_counter() - t0, 4)})
        print(f"[sample:{name}] prompt={prompt!r} -> output={result.get('text', '')!r} tool_trace={list(result.get('tool_trace') or [])!r}")

    thresholds_path = find_thresholds_path()
    thresholds = json.loads(thresholds_path.read_text(encoding="utf-8"))
    workflow_eval = evaluate_two_step_workflow(
        [{"tool": "math_eval", "args": {"expression": "2 + 2"}}, {"tool": "math_eval", "args": {"expression": "4 * 3"}}],
        thresholds_path=thresholds_path,
    )
    multi_step_workflow_eval = execute_multi_step_workflow(
        [
            {"tool": "math_eval", "args": {"expression": "15 * 4"}},
            {"tool": "math_eval", "args": {"expression": "100 + 25"}},
            {"tool": "text_stats", "args": {"text": "OneCore v3 multi-step workflow check"}},
        ],
        initial_context={"source": "kaggle_v3_eval_quant"},
    )

    tool_trace_calls = sum(len(item.get("tool_trace") or []) for item in sample_generations)
    tool_schema_valid = all(
        isinstance(item.get("tool_trace"), list)
        and all(
            isinstance(call, dict) and bool(call.get("tool") or call.get("name"))
            for call in (item.get("tool_trace") or [])
        )
        for item in sample_generations
    )
    report = {
        "coverage_audit": _audit_tools_and_modalities(),
        "tool_trace_calls": tool_trace_calls,
        "tool_schema_valid": tool_schema_valid,
        "checkpoint_path": str(ckpt_path),
        "checkpoint_sha256": ckpt_sha256,
        "global_step": global_step,
        "tokenizer_path": str(tokenizer_path),
        "tokenizer_sha256": tokenizer_sha256,
        "inference_checkpoint_path": str(inference_ckpt_path),
        "inference_checkpoint_sha256": inference_ckpt_sha256,
        "sample_generations": sample_generations,
        "quantized_inference_ready": infer is not None,
        "quantization_benchmark": quant_benchmark,
        "weight_compression_int8_int4": weight_compression_int8_int4,
        "promotion_thresholds": thresholds,
        "two_step_workflow_eval": workflow_eval,
        "multi_step_workflow_eval": multi_step_workflow_eval,
    }
    report_bytes = json.dumps(report, indent=2, sort_keys=True, default=str).encode("utf-8")
    report["report_sha256"] = hashlib.sha256(report_bytes).hexdigest()

    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, indent=2, sort_keys=True, default=str), encoding="utf-8")
    print(f"Saved report to {REPORT_PATH} (sha256={report['report_sha256']})")

    history_path = Path("/kaggle/working/onecore_v3_checkpoint_history.json")
    history_records = []
    candidate_history_paths = []
    input_root = Path("/kaggle/input")
    if input_root.exists():
        candidate_history_paths.extend(sorted(input_root.rglob("onecore_v3_checkpoint_history.json")))
    if history_path.exists():
        candidate_history_paths.append(history_path)
    for hist_candidate in candidate_history_paths:
        try:
            loaded = json.loads(hist_candidate.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                history_records = loaded
                break
        except Exception:
            continue

    history_entry = {
        "global_step": global_step,
        "quantized_latency_ms": (quant_benchmark.get("quantized_latency_ms") or quant_benchmark.get("latency_ms")) if isinstance(quant_benchmark, dict) else None,
        "multi_step_ok": bool(multi_step_workflow_eval.get("ok")) if isinstance(multi_step_workflow_eval, dict) else bool(multi_step_workflow_eval),
        "sample_count": len(sample_generations),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    history_records.append(history_entry)
    history_path.parent.mkdir(parents=True, exist_ok=True)
    history_path.write_text(json.dumps(history_records, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved checkpoint history to {history_path} (entries={len(history_records)})")


if __name__ == "__main__":
    main()
