from __future__ import annotations
import gc

import glob
import hashlib
import io
import base64
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
import random
from dataclasses import asdict
from typing import Any

import numpy as np
import torch
import torch.nn.functional as F
from PIL import Image
from datasets import load_dataset
from tokenizers import Tokenizer

# Ensure onecore package is importable both locally and on Kaggle
REPO_ROOT = Path(__file__).resolve().parent.parent
for candidate_src in (
    REPO_ROOT / "onecore-ai" / "src",
    Path("/kaggle/working/Lena9/onecore-ai/src"),
):
    if candidate_src.exists() and str(candidate_src) not in sys.path:
        sys.path.insert(0, str(candidate_src))

try:
    from onecore.v3 import OneCoreV3Config
except ImportError:
    from onecore.v3 import V3Config as OneCoreV3Config

from onecore.v3 import OneCoreV3Objective, train_v3_joint_step
from onecore.v3.training import V3ObjectiveWeights
from onecore.v3.donor_discovery import discover_hf_swiglu_donors, rank_donor_candidates
from onecore.v3.tool_runtime import evaluate_two_step_workflow

WORKING_CHECKPOINT = Path("/kaggle/working/onecore_v3_kaggle_checkpoint.pt")
REPORT_PATH = Path("/kaggle/working/onecore_v3_kaggle_report.json")
MAX_TOTAL_STEPS = 60000
STEPS_PER_RUN_GPU = 5000
STEPS_PER_RUN_CPU = 2000
MAX_RUN_SECONDS = 11 * 3600
SCRIPT_START_TIME = time.monotonic()
LOG_EVERY = 25
SAVE_EVERY = 500
TLDM_WEIGHT = 0.15
DATA_MODE = "real_5family_bpe_v1"
ADOPTED_TOKENIZER_NAME = "onecore-tokenizer-text32000-adopted-20261128.json"
ADOPTED_TOKENIZER_SHA256 = "569f1b61e017dcf5c8ba9fef22a8002cc48d5ea3c26504bdae83f53834d00e76"
PRIMARY_DECOMPOSITION_DONOR = "Qwen/Qwen3-0.6B-Base"
GRAFT_CANDIDATE_PATH = Path("/kaggle/working/onecore_v3_reconstructed_graft.pt")


def find_adopted_tokenizer() -> Path | None:
    """Locate ADOPTED_TOKENIZER_NAME in the repository, /kaggle/working, or /kaggle/input/**."""
    names = (ADOPTED_TOKENIZER_NAME, "onecore-v3-tokenizer-run605-vocab32000.json")
    for name in names:
        for candidate in (
            Path("/kaggle/working/Lena9") / name,
            Path("/kaggle/working/Lena9/assets") / name,
            REPO_ROOT / name,
            REPO_ROOT / "assets" / name,
            Path("/kaggle/working") / name,
        ):
            if candidate.is_file():
                return candidate
        for pattern in (
            f"/kaggle/working/Lena9/**/{name}",
            f"/kaggle/working/**/{name}",
            f"/kaggle/input/**/{name}",
        ):
            matches = sorted(glob.glob(pattern, recursive=True))
            if matches:
                return Path(matches[0])
    return None


def _is_real_bpe_checkpoint(path: Path) -> int | None:
    try:
        ckpt = torch.load(path, map_location="cpu", weights_only=False)
        return int(ckpt.get("step", 0)) if isinstance(ckpt, dict) and ckpt.get("data_mode") == DATA_MODE else None
    except Exception:
        return None


def find_resume_checkpoint() -> Path | None:
    candidates: list[tuple[int, Path]] = []
    if WORKING_CHECKPOINT.is_file() and (s := _is_real_bpe_checkpoint(WORKING_CHECKPOINT)) is not None: candidates.append((s, WORKING_CHECKPOINT))
    for pattern in (
        "/kaggle/input/**/onecore_v3_kaggle_checkpoint.pt",
        "/kaggle/working/**/onecore_v3_kaggle_checkpoint.pt",
        "/kaggle/input/**/*.pt",
    ):
        matches = sorted(glob.glob(pattern, recursive=True))
        for m in matches:
            p = Path(m)
            if p.name == "onecore_v3_reconstructed_graft.pt":
                continue
            if p.is_file() and (s := _is_real_bpe_checkpoint(p)) is not None:
                candidates.append((s, p))
    return max(candidates, key=lambda x: x[0])[1] if candidates else None


def find_graft_candidate() -> Path | None:
    if GRAFT_CANDIDATE_PATH.is_file():
        return GRAFT_CANDIDATE_PATH
    for pattern in (
        "/kaggle/input/**/onecore_v3_reconstructed_graft.pt",
        "/kaggle/working/**/onecore_v3_reconstructed_graft.pt",
    ):
        matches = sorted(glob.glob(pattern, recursive=True))
        if matches:
            return Path(matches[0])
    return None




def save_checkpoint(path: Path, step: int, model: Any, optimizer: Any, best_loss: float, cfg: Any = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".pt.tmp")
    torch.save(
        {
            "step": step,
            "global_step": step,
            "data_mode": DATA_MODE,
            "model_state_dict": model.state_dict(),
            "optimizer_state_dict": optimizer.state_dict(),
            "best_loss": best_loss,
            "architecture_version": "onecore-v3-corrected-spec-3",
            "rng_state": {"torch": torch.get_rng_state().cpu()},
            "config": asdict(cfg) if cfg is not None else {},
        },
        tmp_path,
    )
    tmp_path.replace(path)


def encode_bpe_batch(
    tokenizer: Tokenizer,
    texts: list[str],
    seq_len: int,
    vocab_size: int,
    device: torch.device,
) -> torch.Tensor:
    rows: list[list[int]] = []
    for txt in texts:
        enc = tokenizer.encode(txt if txt else " ")
        ids = [tid % vocab_size for tid in enc.ids]
        if not ids:
            ids = [0]
        if len(ids) < seq_len:
            ids = ids + [0] * (seq_len - len(ids))
        else:
            ids = ids[:seq_len]
        rows.append(ids)
    return torch.tensor(rows, dtype=torch.long, device=device)


try:
    from onecore.v3.donor_discovery import inspect_and_try_decompose_donors
except ImportError:
    def inspect_and_try_decompose_donors(cfg: Any) -> dict[str, Any]:
        donors = discover_hf_swiglu_donors()
        ranked = rank_donor_candidates(donors)
        graft = find_graft_candidate()
        return {
            "primary_donor": PRIMARY_DECOMPOSITION_DONOR,
            "candidate_count": len(ranked),
            "graft_candidate_path": str(graft) if graft is not None else None,
            "primary_merge_applied": bool(GRAFT_CANDIDATE_PATH.is_file()),
        }


def _format_text_row(source_key: str, row: dict[str, Any]) -> str:
    if source_key == "fineweb-2":
        txt = row.get("text") or ""
        return txt.strip() if isinstance(txt, str) else ""
    if source_key == "python_code":
        instr = str(row.get("instruction") or "").strip()
        inp = str(row.get("input") or "").strip()
        out = str(row.get("output") or "").strip()
        user_msg = f"{instr}\n{inp}".strip() if inp else instr
        if not user_msg and row.get("prompt"):
            user_msg = str(row.get("prompt") or "").strip()
        if user_msg and out:
            return f"User: {user_msg}\nAssistant: {out}"
        return (user_msg or out).strip()
    if source_key == "gsm8k":
        q = str(row.get("question") or "").strip()
        a = str(row.get("answer") or "").strip()
        if q and a:
            return f"User: {q}\nAssistant: {a}"
        return (q or a).strip()
    if source_key in ("arabic_chat", "english_chat"):
        conv = row.get("conversations")
        if isinstance(conv, list) and conv:
            turns: list[str] = []
            for turn in conv:
               if isinstance(turn, dict):
                   role = str(turn.get("from") or turn.get("role") or "").strip().lower()
                   val = str(turn.get("value") or turn.get("content") or "").strip()
                   if val:
                       prefix = "Assistant" if role in ("gpt", "assistant", "model") else "User"
                       turns.append(f"{prefix}: {val}")
            if turns:
               return "\n".join(turns)
        instr = str(row.get("instruction") or row.get("prompt") or "").strip()
        inp = str(row.get("input") or "").strip()
        out = str(row.get("output") or row.get("response") or "").strip()
        user_msg = f"{instr}\n{inp}".strip() if inp else instr
        if user_msg and out:
            return f"User: {user_msg}\nAssistant: {out}"
        return (user_msg or out).strip()
    return str(row.get("text") or "").strip()

def build_text_stream() -> tuple[Any, str]:
    primary_name = "HuggingFaceFW/fineweb-2"
    primary_ds = load_dataset(primary_name, "arb_Arab", split="train", streaming=True)

    sources: list[dict[str, Any]] = [
        {"key": "fineweb-2", "label": f"{primary_name} (arb_Arab)", "ds": primary_ds, "is_primary": True}
    ]
    for key, name, cfg_name, split in (
        ("python_code", "iamtarun/python_code_instructions_18k_alpaca", None, "train"),
        ("gsm8k", "openai/gsm8k", "main", "train"),
        ("arabic_chat", "FreedomIntelligence/alpaca-gpt4-arabic", None, "train"),
        ("english_chat", "yahma/alpaca-cleaned", None, "train"),
    ):
        try:
            ds = load_dataset(name, cfg_name, split=split, streaming=True) if cfg_name else load_dataset(name, split=split, streaming=True)
            label = f"{name} ({cfg_name})" if cfg_name else name
            sources.append({"key": key, "label": label, "ds": ds, "is_primary": False})
        except Exception as exc:
            print(f"[text_stream] failed {name}, falling back to FineWeb-2: {exc}")

    used_label = " + ".join(src["label"] for src in sources)

    def _gen():
        active = [{"key": s["key"], "ds": s["ds"], "it": iter(s["ds"]), "is_primary": s["is_primary"]} for s in sources]
        while True:
            idx = 0
            while idx < len(active):
                entry = active[idx]
                repeat_count = 1 if entry["is_primary"] else 3
                removed = False
                for _ in range(repeat_count):
                    try:
                        row = next(entry["it"])
                        txt = _format_text_row(entry["key"], row)
                        if txt:
                            yield txt
                    except StopIteration:
                        entry["it"] = iter(entry["ds"])
                    except Exception as exc:
                        print(f"[text_stream] runtime error on {entry['key']}, falling back to FineWeb-2: {exc}")
                        if entry["is_primary"]:
                            entry["it"] = iter(entry["ds"])
                        else:
                            active.pop(idx)
                            removed = True
                            break
                if not removed:
                    idx += 1

    return _gen(), used_label


_TOOL_JSON_PATHS: tuple[str, ...] = (
    "order.subtotal",
    "metrics.latency_ms",
    "summary.body",
    "invoice.discount_rate",
    "user.profile.score",
    "inventory.stock_count",
    "report.title",
    "billing.tax_amount",
    "analytics.daily_active_users",
    "shipment.weight_kg",
)

_TOOL_MATH_OPS: tuple[tuple[str, str], ...] = (
    ("+", "12.5"),
    ("-", "7.5"),
    ("*", "1.15"),
    ("/", "2"),
    ("*", "0.85"),
    ("+", "100"),
    ("-", "25"),
    ("/", "4"),
)

_TOOL_TEXT_SAMPLES: tuple[str, ...] = (
    "Final invoice total is $step2.result USD.",
    "Average latency reported as $step2.result ms.",
    "Evaluating multilingual reasoning and structured tool execution.",
    "Discounted unit price computed as $step2.result.",
    "تم حساب الإجمالي النهائي بنجاح وبلغت القيمة $step2.result وحدة.",
    "ملخص التقرير اليومي للأداء في النظام العربي الموحد.",
    "تقييم جودة المحادثة والاستدلال باللغة العربية بدقة عالية.",
    "تحليل النصوص العربية واستخراج الإحصائيات اللغوية.",
)


def _generate_dynamic_tool_example(ex_idx: int) -> str:
    path = _TOOL_JSON_PATHS[ex_idx % len(_TOOL_JSON_PATHS)]
    op, rhs = _TOOL_MATH_OPS[(ex_idx // len(_TOOL_JSON_PATHS)) % len(_TOOL_MATH_OPS)]
    text_sample = _TOOL_TEXT_SAMPLES[(ex_idx // 3) % len(_TOOL_TEXT_SAMPLES)]
    a = 10 + (ex_idx * 7) % 90
    b = 2 + (ex_idx * 3) % 18
    mode = ex_idx % 18

    if mode == 0:
        payload: dict[str, Any] = {
            "workflow": [
                {"tool": "json_extract", "arguments": {"data": "$context", "path": path}},
                {"tool": "math_eval", "arguments": {"expression": f"$step1.result {op} {rhs}"}},
                {"tool": "text_stats", "arguments": {"text": text_sample}},
            ]
        }
    elif mode == 1:
        payload = {
            "workflow": [
                {"tool": "math_eval", "arguments": {"expression": f"({a} + {b}) {op} {rhs}"}},
                {"tool": "math_eval", "arguments": {"expression": "$step1.result * 2"}},
                {"tool": "text_stats", "arguments": {"text": "Result: $step2.result | القيمة: $step1.result"}},
            ]
        }
    elif mode == 2:
        payload = {
            "workflow": [
                {"tool": "json_extract", "arguments": {"data": "$context", "path": path}},
                {"tool": "text_stats", "arguments": {"text": "$step1.result"}},
                {"tool": "math_eval", "arguments": {"expression": f"{a} {op} {b}"}},
            ]
        }
    elif mode == 3:
        payload = {
            "tool": "math_eval",
            "arguments": {"expression": f"({a} * {b}) {op} {rhs}"},
        }
    elif mode == 4:
        payload = {
            "tool": "json_extract",
            "arguments": {"data": "$context", "path": path},
        }
    elif mode == 5:
        standalone_texts = (
            "تحليل جودة النصوص العربية والإنجليزية في نموذج OneCore.",
            "Measuring token count and character statistics for bilingual input.",
            "استخراج المؤشرات الإحصائية من فقرة عربية متكاملة.",
            "Structured evaluation of English and Arabic text segments.",
        )
        payload = {
            "tool": "text_stats",
            "arguments": {"text": standalone_texts[ex_idx % len(standalone_texts)]},
        }
    elif mode == 6:
        timezones = ("UTC", "Asia/Riyadh", "Africa/Cairo", "Asia/Dubai", "Europe/London", "America/New_York")
        dt_prompts = ("كم تاريخ اليوم وما الوقت الحالي؟", "What is today's date and the current time?", "أخبرني بالتاريخ والوقت الآن.", "Check the current date, weekday, and time.")
        payload = {"prompt": dt_prompts[ex_idx % len(dt_prompts)], "tool": "current_datetime", "arguments": {"timezone": timezones[ex_idx % len(timezones)]}}
    elif mode == 7:
        search_queries = ("أحدث تطورات الذكاء الاصطناعي", "latest artificial intelligence breakthroughs", "أحدث المعلومات والأخبار التقنية اليوم", "recent developments in space exploration", "البحث عن موضوعات حديثة في الحوسبة السحابية", "current trends in renewable energy research")
        payload = {"tool": "web_search", "arguments": {"query": search_queries[ex_idx % len(search_queries)], "max_results": 2 + (ex_idx % 3)}}
    elif mode == 8:
        timezones = ("UTC", "Asia/Riyadh", "Africa/Cairo", "Europe/London")
        topics = ("تاريخ اليوم وأحدث المعلومات التقنية", "today's date and latest technology news", "أحدث الاكتشافات العلمية بتاريخ", "latest scientific discoveries")
        payload = {"workflow": [{"tool": "current_datetime", "arguments": {"timezone": timezones[ex_idx % len(timezones)]}}, {"tool": "web_search", "arguments": {"query": f"{topics[ex_idx % len(topics)]} $step1.date", "max_results": 3}}]}
    elif mode == 9:
        summaries = ("تاريخ اليوم $step1.date والوقت الحالي $step1.time وأحدث المعلومات: $step2.results.", "Today's date is $step1.date, current time is $step1.time, latest info: $step2.results.")
        payload = {"workflow": [{"tool": "current_datetime", "arguments": {"timezone": "UTC"}}, {"tool": "web_search", "arguments": {"query": "أحدث الأخبار العالمية $step1.date" if ex_idx % 2 == 0 else "latest global news $step1.date", "max_results": 3}}, {"tool": "text_stats", "arguments": {"text": summaries[ex_idx % len(summaries)]}}]}        
    elif mode == 10:
        save_samples = (
            ("تعلم الآلة", "تم التحقق من استقرار تدريب نموذج OneCore-v3 باستخدام أوزان متوازنة.", "training"),
            ("machine_learning", "Verified OneCore-v3 training stability with balanced loss weights.", "training"),
            ("تفضيلات المستخدم", "يفضل المستخدم الردود التقنية الدقيقة باللغة العربية مع أمثلة عملية.", "user"),
            ("user_preference", "User prefers concise technical explanations with reproducible commands.", "user"),
        )
        topic, content, source = save_samples[ex_idx % len(save_samples)]
        payload = {"tool": "knowledge_save", "arguments": {"topic": topic, "content": content, "source": source}}
    elif mode == 11:
        recall_queries = ("تفضيلات المستخدم", "user_preference", "استقرار تدريب نموذج OneCore", "OneCore-v3 training stability")
        payload = {"tool": "knowledge_recall", "arguments": {"query": recall_queries[ex_idx % len(recall_queries)], "limit": 3 + (ex_idx % 3)}}
    elif mode == 12:
        env_prompts = (
            "ما هي حالة البيئة والموارد الحاسوبية المتاحة حالياً؟",
            "What is the current environment status and available compute resources?",
            "تحقق من توفر CUDA والأدوات المسموح بها في بيئة التشغيل.",
            "Check CUDA availability and allowed tools in the runtime environment.",
        )
        payload = {"prompt": env_prompts[ex_idx % len(env_prompts)], "tool": "environment_status", "arguments": {}}
    elif mode == 13:
        cap_samples = (
            ("scipy", "نحتاج إلى مكتبة scipy لإجراء التحليلات الإحصائية المتقدمة.", "package"),
            ("matplotlib", "Need matplotlib package to generate training loss plots.", "package"),
            ("gpu_a100", "تسريع تدريب النماذج الكبيرة وتقليل زمن الاستدلال.", "compute"),
            ("code_interpreter", "Execute Python snippets in a sandboxed environment for verification.", "tool"),
        )
        cap_name, cap_reason, cap_kind = cap_samples[ex_idx % len(cap_samples)]
        payload = {"tool": "request_capability", "arguments": {"name": cap_name, "reason": cap_reason, "kind": cap_kind}}
    elif mode == 14:
        recovery_samples = (
            (
                "ابحث عن مواصفات بروتوكول OneCore-v4 في الوثائق المحلية.",
                "knowledge_recall",
                {"query": "OneCore-v4 protocol specs"},
                'Observation: {"ok": false, "error": "not_found", "message": "No matching records for OneCore-v4"}',
                "knowledge_recall",
                {"query": "OneCore protocol"},
                "لم يتم العثور على سجل خاص بـ OneCore-v4؛ بعد توسيع صياغة البحث تبين أن أحدث إصدار موثق حالياً هو OneCore-v3.",
            ),
            (
                "Read live metrics from /kaggle/working/missing_metrics.json.",
                "read_json",
                {"path": "/kaggle/working/missing_metrics.json"},
                'Observation: {"ok": false, "error": "FileNotFoundError", "message": "Path does not exist"}',
                "environment_status",
                {},
                "Could not read /kaggle/working/missing_metrics.json because the file does not exist (FileNotFoundError). Please verify the path or run evaluation first.",
            ),
        )
        r_prompt, t1, a1, obs, t2, a2, r_final = recovery_samples[ex_idx % len(recovery_samples)]
        payload = {
            "prompt": r_prompt,
            "initial_call": {"tool": t1, "arguments": a1},
            "observation": obs,
            "recovery_call": {"tool": t2, "arguments": a2},
            "final_answer": r_final,
        }
    elif mode == 15:
        reasoning_samples = (
            (
                f"خادم تدريب يحتوي على 4 بطاقات معالجة، تستهلك كل بطاقة {a} جيجابايت من الذاكرة، ونحتاج إلى هامش أمان إضافي بنسبة 10%. ما إجمالي الذاكرة المطلوبة؟",
                [
                    f"الخطوة 1: حساب استهلاك البطاقات الأربع: 4 * {a} = {4 * a} جيجابايت.",
                    f"الخطوة 2: حساب هامش الأمان (10%): {4 * a} * 0.10 = {round(4 * a * 0.1, 2)} جيجابايت.",
                    f"الخطوة 3: جمع القيمتين للحصول على الإجمالي: {round(4 * a * 1.1, 2)} جيجابايت.",
                ],
                f"إجمالي الذاكرة المطلوبة هو {round(4 * a * 1.1, 2)} جيجابايت.",
            ),
            (
                f"A training pipeline processes {a} samples per second. How many seconds are needed for {a * b} samples?",
                [
                    f"Step 1: Identify throughput = {a} samples/sec and total workload = {a * b} samples.",
                    f"Step 2: Divide total samples by throughput: {a * b} / {a} = {b} seconds.",
                ],
                f"The pipeline requires {b} seconds.",
            ),
        )
        q_text, steps_list, ans_text = reasoning_samples[ex_idx % len(reasoning_samples)]
        payload = {
            "mode": "step_by_step",
            "prompt": q_text,
            "reasoning_steps": steps_list,
            "final_answer": ans_text,
        }
    elif mode == 16:
        debug_samples = (
            (
                "Traceback (most recent call last): File 'eval.py', line 42, in <module> latency = report['quantized_latency_ms'] -> KeyError: 'quantized_latency_ms'",
                "السبب الجذري: المفتاح 'quantized_latency_ms' غير موجود في قاموس report لأن مرحلة القياس الكمي لم تُكتب في القاموس أو فشل استخراجها.",
                "latency = report.get('quantized_latency_ms', 0.0)",
            ),
            (
                "Traceback (most recent call last): File 'train.py', line 18, in <module> total = steps + '10' -> TypeError: unsupported operand type(s) for +: 'int' and 'str'",
                "Root cause: attempting to add an integer variable (steps) to a string literal ('10') without explicit integer conversion.",
                "total = int(steps) + 10",
            ),
        )
        tb_text, root_cause, fix_code = debug_samples[ex_idx % len(debug_samples)]
        payload = {
            "mode": "python_traceback_debugging",
            "traceback": tb_text,
            "root_cause": root_cause,
            "fix": fix_code,
        }
    else:
        ambig_samples = (
            (
                "أنشئ لي تطبيق ويب بسيط لإدارة المهام.",
                "يمكنني إنشاء هيكل تطبيق ويب لإدارة المهام بواجهة حديثة وخدمة خلفية سريعة.",
                "هل تفضل استخدام قاعدة بيانات SQLite محلية أم تخزيناً مؤقتاً في الذاكرة للبدء؟",
                {"name": "task-manager", "stack": "fastapi-react", "features": ["tasks", "auth"]},
            ),
            (
                "Build me a dashboard app for model metrics.",
                "I can scaffold a lightweight metrics dashboard with chart views and JSON history loading.",
                "Should the dashboard read from a local JSON file or a live REST endpoint?",
                {"name": "metrics-dashboard", "stack": "nextjs-tailwind", "features": ["charts", "history"]},
            ),
        )
        u_prompt, init_ans, clar_q, scaffold_args = ambig_samples[ex_idx % len(ambig_samples)]
        payload = {
            "mode": "ambiguous_clarify_and_scaffold",
            "prompt": u_prompt,
            "initial_answer": init_ans,
            "clarifying_question": clar_q,
            "tool": "app_scaffold",
            "arguments": scaffold_args,
        }
    return json.dumps(payload, ensure_ascii=False)


def build_tool_stream() -> tuple[Any, str]:
    ds = None
    ds_name = ""
    for candidate, cfg_name, split in (("Saxo/alpaca_function_calling_dataset", None, "train"), ("NousResearch/hermes-function-calling-v1", None, "train")):
        try:
            ds = load_dataset(candidate, cfg_name, split=split, streaming=True) if cfg_name else load_dataset(candidate, split=split, streaming=True)
            ds_name = candidate
            break
        except Exception as e:
            print(f"[tool_stream] failed {candidate}: {e}")
            continue
    if ds is None:
        raise RuntimeError("Failed to load any tool dataset")

    def _gen():
        ex_idx = 0
        row_count = 0
        while True:
            for row in ds:
                parts: list[str] = []
                for key in ("instruction", "input", "output", "text", "prompt", "response", "conversations"):
                    val = row.get(key)
                    if val:
                        parts.append(val if isinstance(val, str) else json.dumps(val, ensure_ascii=False))
                txt = "\n".join(parts).strip()
                if txt:
                    yield txt
                    row_count += 1
                    if row_count % 2 == 0:
                        yield _generate_dynamic_tool_example(ex_idx)
                        ex_idx += 1

    return _gen(), f"{ds_name} + onecore_multi_step_tools"


def _decode_pil_to_tensor(val: Any) -> torch.Tensor | None:
    img: Image.Image | None = None
    if isinstance(val, Image.Image):
        img = val.convert("RGB")
    elif isinstance(val, dict):
        if val.get("bytes"):
            img = Image.open(io.BytesIO(val["bytes"])).convert("RGB")
        elif val.get("path"):
            img = Image.open(val["path"]).convert("RGB")
    elif isinstance(val, str):
        img = Image.open(io.BytesIO(base64.b64decode(val.split(",", 1)[-1])))
    elif isinstance(val, bytes):
        img = Image.open(io.BytesIO(val)).convert("RGB")
    if img is None:
        return None
    img = img.resize((64, 64), Image.BILINEAR)
    arr = np.asarray(img, dtype=np.float32) / 255.0
    return torch.from_numpy(arr).permute(2, 0, 1).contiguous()


def build_image_stream() -> tuple[Any, str]:
    ds = None
    used_name = ""
    for candidate, cfg_name, split in (("zh-plus/tiny-imagenet", None, "train"), ("uoft-cs/cifar100", None, "train")):
        try:
            ds = load_dataset(candidate, cfg_name, split=split, streaming=True) if cfg_name else load_dataset(candidate, split=split, streaming=True)
            used_name = candidate
            break
        except Exception as e:
            print(f"[image_stream] failed {candidate}: {e}")
            continue
    if ds is None:
        raise RuntimeError("Failed to load any image dataset (zh-plus/tiny-imagenet or uoft-cs/cifar100)")

    def _gen():
        while True:
            for row in ds:
                for key in ("image", "img", "image_base64", "jpg", "png"):
                    if key in row and row[key] is not None:
                        t = _decode_pil_to_tensor(row[key])
                        if t is not None:
                            yield t
                            break

    return _gen(), used_name


def _extract_waveform(val: Any, target_len: int) -> torch.Tensor | None:
    arr = None
    if isinstance(val, dict) and "array" in val:
        arr = np.asarray(val["array"], dtype=np.float32)
    elif hasattr(val, "get_all_samples"):
        try:
            samples = val.get_all_samples()
            arr = samples.data.detach().cpu().float().numpy()
        except Exception:
            return None
    if arr is None or arr.size == 0:
        return None
    if arr.ndim > 1:
        axis = 0 if arr.shape[0] <= 8 else -1
        arr = arr.mean(axis=axis)
    wav = torch.from_numpy(arr.reshape(-1)).float()
    if wav.numel() >= target_len:
        wav = wav[:target_len]
    else:
        wav = F.pad(wav, (0, target_len - wav.numel()))
    return wav.unsqueeze(0)


def build_audio_stream(audio_len: int) -> tuple[Any, str]:
    ds = None
    used_name = ""
    for name, cfg_name in (("google/fleurs", "ar_eg"), ("tunis-ai/arabic_speech_corpus", None)):
        try:
            if cfg_name:
                ds = load_dataset(name, cfg_name, split="train", streaming=True)
                used_name = f"{name} ({cfg_name})"
            else:
                ds = load_dataset(name, split="train", streaming=True)
                used_name = name
            break
        except Exception:
            continue
    if ds is None:
        raise RuntimeError("Failed to load any audio dataset (google/fleurs or tunis-ai/arabic_speech_corpus)")

    def _gen():
        while True:
            for row in ds:
                val = row.get("audio")
                if val is not None:
                    wav = _extract_waveform(val, audio_len)
                    if wav is not None:
                        yield wav

    return _gen(), used_name


def _frame_to_tensor(frame_rgb: np.ndarray) -> torch.Tensor:
    img = Image.fromarray(frame_rgb).convert("RGB").resize((64, 64), Image.BILINEAR)
    arr = np.asarray(img, dtype=np.float32) / 255.0
    return torch.from_numpy(arr).permute(2, 0, 1).contiguous()


def _extract_video_frames(val: Any) -> torch.Tensor | None:
    if hasattr(val, "get_frames_at"):
        try:
            frames = val.get_frames_at(indices=[0, 1]).data
            if frames.shape[0] == 1:
                frames = frames.repeat(2, 1, 1, 1)
            frames = F.interpolate(frames[:2].float() / 255.0, size=(64, 64), mode="bilinear", align_corners=False)
            return frames
        except Exception:
            pass

    raw_bytes: bytes | None = None
    video_path: str | None = None
    if isinstance(val, bytes):
        raw_bytes = val
    elif isinstance(val, str):
        video_path = val
    elif isinstance(val, dict):
        raw_bytes = val.get("bytes")
        video_path = val.get("path")

    frames_out: list[torch.Tensor] = []
    try:
        import av
        source = io.BytesIO(raw_bytes) if raw_bytes is not None else video_path
        if source is not None:
            with av.open(source) as container:
                for frame in container.decode(video=0):
                    frames_out.append(_frame_to_tensor(frame.to_ndarray(format="rgb24")))
                    if len(frames_out) >= 2:
                        break
    except Exception:
        frames_out = []

    if not frames_out:
        try:
            import cv2
            tmp_file = None
            path_to_open = video_path
            if raw_bytes is not None:
                tmp_file = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
                tmp_file.write(raw_bytes)
                tmp_file.close()
                path_to_open = tmp_file.name
            if path_to_open is not None:
                cap = cv2.VideoCapture(path_to_open)
                while len(frames_out) < 2 and cap.isOpened():
                    ok, bgr = cap.read()
                    if not ok:
                        break
                    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                    frames_out.append(_frame_to_tensor(rgb))
                cap.release()
            if tmp_file is not None and os.path.exists(tmp_file.name):
                os.unlink(tmp_file.name)
        except Exception:
            frames_out = []

    if not frames_out:
        return None
    if len(frames_out) == 1:
        frames_out.append(frames_out[0].clone())
    return torch.stack(frames_out[:2], dim=0)


def build_video_stream() -> tuple[Any, str]:
    ds = None
    used_name = ""
    for candidate, cfg_name, split in (("syCen/Videos4CameraBench", None, "train"),):
        try:
            ds = load_dataset(candidate, cfg_name, split=split, streaming=True) if cfg_name else load_dataset(candidate, split=split, streaming=True)
            used_name = candidate
            break
        except Exception as e:
            print(f"[video_stream] failed {candidate}: {e}")
            continue
    if ds is None:
        raise RuntimeError("Failed to load any video dataset (syCen/Videos4CameraBench)")

    def _gen():
        while True:
            for row in ds:
                for key in ("video", "mp4", "clip"):
                    if key in row and row[key] is not None:
                        frames = _extract_video_frames(row[key])
                        if frames is not None:
                            yield frames
                            break

    return _gen(), used_name


def main() -> None:
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    global SAVE_EVERY
    SAVE_EVERY = 100 if device.type == "cpu" else 500
    print(f"Using device: {device}")

    tok_path = find_adopted_tokenizer()
    if tok_path is None:
        raise FileNotFoundError(
            f"Could not locate adopted tokenizer ({ADOPTED_TOKENIZER_NAME})"
        )
    tok_sha = hashlib.sha256(tok_path.read_bytes()).hexdigest()
    print(f"Adopted tokenizer: {tok_path} (sha256={tok_sha[:16]}...)")
    tokenizer = Tokenizer.from_file(str(tok_path))

    donors = discover_hf_swiglu_donors()
    ranked = rank_donor_candidates(donors)
    print(f"Discovered {len(ranked)} SwiGLU donor candidates; primary={PRIMARY_DECOMPOSITION_DONOR}")

    width = int(os.environ.get("ONECORE_WIDTH", "1024"))
    num_blocks = int(os.environ.get("ONECORE_BLOCKS", "4"))
    num_cycles = int(os.environ.get("ONECORE_CYCLES", "3"))
    seq_len = int(os.environ.get("ONECORE_SEQ_LEN", "512"))

    cfg = OneCoreV3Config(
        width=width,
        unique_blocks=num_blocks,
        recurrent_cycles=num_cycles,
        max_sequence_length=seq_len,
    )
    if hasattr(cfg, "is_extensible_v3"):
        assert cfg.is_extensible_v3, "OneCoreV3Config must have is_extensible_v3=True"

    from onecore.v3.core import OneCoreV3
    model = OneCoreV3(cfg).to(device)

    donor_info = inspect_and_try_decompose_donors(cfg)
    print(f"[OneCore v3] Donor inspection: {json.dumps(donor_info)}")

    graft_path = GRAFT_CANDIDATE_PATH if donor_info.get("primary_merge_applied") and GRAFT_CANDIDATE_PATH.is_file() else find_graft_candidate()
    if graft_path is not None:
        print(f"Found reconstructed graft candidate: {graft_path}")
        graft_state = torch.load(graft_path, map_location=device, weights_only=False)
        if isinstance(graft_state, dict) and "model_state_dict" in graft_state:
            graft_state = graft_state["model_state_dict"]
        model.load_state_dict(graft_state, strict=False)
        del graft_state
        gc.collect()

    optimizer = torch.optim.AdamW(model.parameters(), lr=2e-4, weight_decay=0.01)
    weights = V3ObjectiveWeights(text=3.5, tool=3.5, tldm_diffusion=0.10, codec_reconstruction=0.001, codec_commitment=0.001)
    objective = OneCoreV3Objective(model, weights=weights).to(device)
    
    start_step = 0
    best_loss = float("inf")
    resume_ckpt = find_resume_checkpoint()
    if resume_ckpt is not None:
        ckpt = torch.load(resume_ckpt, map_location=device, weights_only=False)
        if ckpt.get("data_mode") == DATA_MODE:
            start_step = int(ckpt.get("step", 0))
            model.load_state_dict(ckpt["model_state_dict"], strict=False)
            if "optimizer_state_dict" in ckpt:
                try:
                    optimizer.load_state_dict(ckpt["optimizer_state_dict"])
                except Exception as exc:
                    print(f"Optimizer state skipped: {exc}")
            if start_step >= 15000:
                for pg in optimizer.param_groups:
                    pg["lr"] = 1e-4
            best_loss = float(ckpt.get("best_loss", best_loss))
            print(f"Resumed from {resume_ckpt} at step {start_step} (best_loss={best_loss:.4f})")
        else:
            print(f"Ignoring checkpoint {resume_ckpt} (data_mode={ckpt.get('data_mode')})")

    steps_this_run = STEPS_PER_RUN_GPU if device.type == "cuda" else STEPS_PER_RUN_CPU
    end_step = min(MAX_TOTAL_STEPS, start_step + steps_this_run)
    text_batch_size = 8 if device.type == "cuda" else 2
    media_batch_size = 4 if device.type == "cuda" else 2
    audio_len = max(256, seq_len * 4)

    text_stream, text_ds_name = build_text_stream()
    tool_stream, tool_ds_name = build_tool_stream()
    image_stream, image_ds_name = build_image_stream()
    audio_stream, audio_ds_name = build_audio_stream(audio_len)
    video_stream, video_ds_name = build_video_stream()
    data_sources = {
        "text": text_ds_name,
        "tool": tool_ds_name,
        "image": image_ds_name,
        "audio": audio_ds_name,
        "video": video_ds_name,
    }
    print(f"Real 5-family data sources: {data_sources}")

    model.train()
    last_metrics: dict[str, float] = {}
    cache_pools: dict[str, list[torch.Tensor]] = {"image": [], "audio": [], "video": []}
    CACHE_POOL_SIZE = 32
    audio_sr = int(getattr(cfg, "audio_sample_rate", 24000))
    def sample_cached_batch(name: str, stream: Any, count: int, step_idx: int) -> torch.Tensor:
        pool = cache_pools[name]
        if len(pool) < CACHE_POOL_SIZE:
            items = []
            for _ in range(count):
                item = next(stream)
                if len(pool) < CACHE_POOL_SIZE:
                    pool.append(item)
                items.append(item)
            return torch.stack(items, dim=0).to(device)
        if step_idx % 2 == 0:
            pool[(step_idx // 2) % CACHE_POOL_SIZE] = next(stream)
        return torch.stack([random.choice(pool) for _ in range(count)], dim=0).to(device)
    completed_step = start_step
    for step in range(start_step + 1, end_step + 1):
        if time.monotonic() - SCRIPT_START_TIME >= MAX_RUN_SECONDS:
            print(f"[step {completed_step}] Reached 11-hour limit ({MAX_RUN_SECONDS}s). Stopping gracefully.", flush=True)
            break
        text_batch = [next(text_stream) for _ in range(text_batch_size)]
        tool_batch = [next(tool_stream) for _ in range(text_batch_size)]
        text_ids = encode_bpe_batch(tokenizer, text_batch, seq_len, getattr(cfg, "vocab_size", cfg.text_vocab_size), device)
        tool_ids = encode_bpe_batch(tokenizer, tool_batch, seq_len, getattr(cfg, "vocab_size", cfg.text_vocab_size), device)
        image_tensor = sample_cached_batch("image", image_stream, media_batch_size, step)
        audio_tensor = sample_cached_batch("audio", audio_stream, media_batch_size, step)
        video_tensor = sample_cached_batch("video", video_stream, media_batch_size, step)
    
        micro_batches = [
            SimpleNamespace(family="text", batch={"text": text_ids if isinstance(text_ids, dict) else {"input_ids": text_ids}}),
            SimpleNamespace(family="tool", batch={"tool": tool_ids if isinstance(tool_ids, dict) else {"input_ids": tool_ids}}),
            SimpleNamespace(family="image", batch={"image": image_tensor if isinstance(image_tensor, dict) else {"images": image_tensor}}),
            SimpleNamespace(family="audio", batch={"audio": audio_tensor if isinstance(audio_tensor, dict) else {"waveform": audio_tensor, "sample_rate": audio_sr}}),
            SimpleNamespace(family="video", batch={"video": video_tensor if isinstance(video_tensor, dict) else {"frames": video_tensor}}),
            ]
        metrics = train_v3_joint_step(model, optimizer, micro_batches, objective=objective)
        completed_step = step
        last_metrics = {k: float(v) for k, v in metrics.items()}
        total_loss = last_metrics.get("total", last_metrics.get("total_loss", float("inf")))
        if total_loss < best_loss:
            best_loss = total_loss
        if step == start_step or step == start_step + 1 or step % LOG_EVERY == 0 or step == end_step:
            print(f"[step {step}/{end_step}] loss={total_loss:.4f} best={best_loss:.4f} metrics={last_metrics}", flush=True)
        if step % SAVE_EVERY == 0 or step == end_step:
            save_checkpoint(WORKING_CHECKPOINT, step, model, optimizer, best_loss, cfg)
        if time.monotonic() - SCRIPT_START_TIME >= MAX_RUN_SECONDS:
            print(f"[step {step}] Reached 11-hour limit ({MAX_RUN_SECONDS}s). Stopping gracefully.", flush=True)
            break

    save_checkpoint(WORKING_CHECKPOINT, completed_step, model, optimizer, best_loss, cfg=cfg)
    workflow_steps = [
        {"tool": "math_eval", "arguments": {"expression": "10 + 5"}},
        {"tool": "math_eval", "arguments": {"expression": "$step1.result * 2"}},
    ]
    tool_eval = evaluate_two_step_workflow(workflow_steps)
    report = {
        "status": "completed" if completed_step >= MAX_TOTAL_STEPS else "partial",
        "data_mode": DATA_MODE,
        "data_sources": data_sources,
        "step": completed_step,
        "max_total_steps": MAX_TOTAL_STEPS,
        "best_loss": best_loss,
            "architecture_version": "onecore-v3-corrected-spec-3",
        "last_metrics": last_metrics,
        "tool_eval": tool_eval,
        "tokenizer_path": str(tok_path),
        "tokenizer_sha256": tok_sha,
        "primary_donor": PRIMARY_DECOMPOSITION_DONOR,
        "config": {
            "vocab_size": getattr(cfg, "vocab_size", cfg.text_vocab_size),
            "width": cfg.width,
            "num_blocks": cfg.unique_blocks,
            "num_cycles": cfg.recurrent_cycles,
            "seq_len": getattr(cfg, "seq_len", cfg.max_sequence_length),
            "is_extensible_v3": getattr(cfg, "is_extensible_v3", None),
        },
        "checkpoint": str(WORKING_CHECKPOINT),
    }
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Saved report to {REPORT_PATH}")
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


if __name__ == "__main__":
   try:
       main()
   except Exception:
       import traceback
       traceback.print_exc()
       sys.stdout.flush()
       sys.stderr.flush()
       os._exit(1)
