"""Large-scale multi-track SFT + tool-trace alignment runner for OneCore V3 (step 60,000+).

Pulls diverse real datasets directly from Hugging Face Hub (Arabic Alpaca, CIDAR, Arabic Wikipedia,
English Alpaca, Code, Math/GSM8K, Function Calling) + blends our verified 10/10 ALLOWED_TOOLS JSONL
+ multimodal capability prompts (image, audio, video, grounding, app_scaffold). Applies strict
filtering against refusals, hashtags, and promotional noise, holds out a fixed validation set
(val_size=200) to track true val_loss every 250 steps, saves onecore_v3_sft_best.pt only on
val_loss improvement, and copies it to onecore_v3_sft_checkpoint.pt at the end of training.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import torch
import torch.nn.functional as F

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
for p in (str(HERE), str(REPO_ROOT / "onecore-ai" / "src")):
    if p not in sys.path:
        sys.path.insert(0, p)

try:
    from onecore.v3 import OneCoreV3Config, OneCoreV3Model
except ImportError:
    from onecore.v3 import OneCoreV3 as OneCoreV3Model, V3Config as OneCoreV3Config
from onecore.v3.core import BOS, EOS

from quantize_v3_int8_int4 import compress_state_dict
from run_v3_sft_tool_alignment import (
    ARCHITECTURE_VERSION,
    build_masked_example,
    save_v3_checkpoint_atomic,
    validate_sft_jsonl,
)

CHECKPOINT_NAME = "onecore_v3_kaggle_checkpoint.pt"
SFT_CHECKPOINT_NAME = "onecore_v3_sft_checkpoint.pt"
SFT_BEST_CHECKPOINT_NAME = "onecore_v3_sft_best.pt"

REFUSAL_PHRASES = (
    "ككيان ذكاء اصطناعي",
    "كنموذج لغوي",
    "لا يمكنني مساعدتك",
    "as an ai",
)

PROMO_PHRASES = (
    "بالتأكيد! إليك مثال",
    "مساء الخير، اليوم، ونشارك",
)

HASHTAG_RE = re.compile(r"#[\w\u0600-\u06FF]+")


def is_filtered_sample(text: str, filter_hashtags: bool = True) -> bool:
    """Return True if the text contains refusal phrases, promotional noise, or hashtags."""
    if not text:
        return True
    low = text.lower()
    for phrase in REFUSAL_PHRASES:
        if phrase in low:
            return True
    for phrase in PROMO_PHRASES:
        if phrase in text:
            return True
    if filter_hashtags and HASHTAG_RE.search(text):
        return True
    return False


def ensure_datasets_pkg() -> None:
    try:
        import datasets  # noqa: F401
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "datasets"])


def find_latest_checkpoint() -> Path:
    for ckpt_name in (SFT_CHECKPOINT_NAME, CHECKPOINT_NAME):
        candidates: List[Path] = []
        for pattern in (
            f"/kaggle/input/**/{ckpt_name}",
            f"/kaggle/working/**/{ckpt_name}",
            str(Path("/kaggle/working") / ckpt_name),
        ):
            for match in glob.glob(pattern, recursive=True):
                p = Path(match)
                if p.is_file():
                    candidates.append(p)
        if candidates:
            return max(candidates, key=lambda p: p.stat().st_mtime)
    raise FileNotFoundError(f"Could not locate {SFT_CHECKPOINT_NAME} or {CHECKPOINT_NAME}")


def find_tokenizer_file() -> Path:
    for pattern in (
        "/kaggle/input/**/onecore-v3-tokenizer-run605-vocab32000.json",
        "/kaggle/input/**/onecore-v3-tokenizer*.json",
    ):
        matches = sorted(Path(p) for p in glob.glob(pattern, recursive=True) if Path(p).is_file())
        if matches:
            return matches[0]
    raise FileNotFoundError("Could not locate onecore-v3-tokenizer*.json")


def render_turn_pairs(record: Dict[str, Any]) -> List[Tuple[str, str]]:
    pairs: List[Tuple[str, str]] = []
    history: List[str] = []
    for msg in record.get("messages", []):
        role = msg.get("role", "")
        content = str(msg.get("content", "")).strip()
        if not content:
            continue
        if role == "assistant":
            prompt = "\n".join(history) + "\nAssistant:"
            pairs.append((prompt, " " + content))
        history.append(f"{role.capitalize()}: {content}")
    return pairs


def extract_logits(output: Any) -> torch.Tensor:
    if isinstance(output, torch.Tensor):
        return output
    if isinstance(output, dict) and "logits" in output:
        return output["logits"]
    if hasattr(output, "logits"):
        return output.logits
    if isinstance(output, (tuple, list)) and len(output) > 0:
        return output[0]
    raise TypeError(f"Unsupported model output type: {type(output)}")


def extract_row_pair(row: Dict[str, Any]) -> Tuple[str, str]:
    """Extract (user_text, assistant_text) from alpaca-style or conversations rows."""
    instr = str(row.get("instruction") or row.get("question") or "").strip()
    inp = str(row.get("input") or "").strip()
    out = str(row.get("output") or row.get("answer") or "").strip()
    if (not instr or not out) and isinstance(row.get("conversations"), list):
        for turn in row["conversations"]:
            if not isinstance(turn, dict):
                continue
            who = str(turn.get("from") or turn.get("role") or "").lower().strip()
            val = str(turn.get("value") or turn.get("content") or "").strip()
            if not val:
                continue
            if not instr and who in ("human", "user"):
                instr = val
            elif instr and not out and who in ("gpt", "assistant"):
                out = val
                break
    if not instr or not out:
        return "", ""
    user = f"{instr}\n{inp}".strip() if inp else instr
    return user, out


def collect_hf_pairs(
    max_per_source: int,
    seed: int,
    skip_offset: int = 0,
    limits: Optional[Dict[str, Optional[int]]] = None,
) -> Tuple[List[Tuple[str, str]], Dict[str, int]]:
    ensure_datasets_pkg()
    from datasets import load_dataset

    default_limits: Dict[str, Optional[int]] = {
        "arabic_alpaca": 50000,
        "CIDAR": None,
        "wikipedia_ar": 40000,
        "english_alpaca": 25000,
        "python_code": 10000,
        "gsm8k": 7473,
        "function_calling": 6000,
    }
    if limits:
        default_limits.update(limits)

    rng = random.Random(seed)
    collected: List[Tuple[str, str]] = []
    counts: Dict[str, int] = {}
    filtered_out: Dict[str, int] = {}

    def add_alpaca_style(
        ds_name: str,
        tag: str,
        split: str = "train",
        limit: Optional[int] = None,
        filter_hashtags: bool = True,
    ) -> None:
        try:
            print(f"[sft data] loading {tag} ({ds_name}, limit={limit})...", flush=True)
            ds = load_dataset(ds_name, split=split, streaming=True)
            shuffled = False
            try:
                ds = ds.shuffle(seed=seed, buffer_size=2000)
                shuffled = True
            except Exception:
                pass
            n = 0
            n_seen = 0
            n_filtered = 0
            for row in ds:
                if not shuffled and n_seen < skip_offset:
                    n_seen += 1
                    continue
                n_seen += 1
                if limit is not None and n >= limit:
                    break
                user, out = extract_row_pair(row)
                if not user or not out:
                    continue
                if is_filtered_sample(user, filter_hashtags=False) or is_filtered_sample(
                    out, filter_hashtags=filter_hashtags
                ):
                    n_filtered += 1
                    continue
                collected.append((f"User: {user}\nAssistant:", f" {out}"))
                n += 1
            counts[tag] = n
            filtered_out[tag] = n_filtered
            print(f"[sft data] {tag}: added={n} (total={len(collected)})", flush=True)
        except Exception as exc:
            counts[f"{tag}_error"] = 0
            print(f"[warn] Could not load {ds_name}: {exc}")

    # Balanced mix prioritizing Arabic conversation & knowledge
    add_alpaca_style(
        "FreedomIntelligence/alpaca-gpt4-arabic",
        "arabic_alpaca",
        limit=default_limits["arabic_alpaca"],
        filter_hashtags=True,
    )
    add_alpaca_style(
        "arbml/CIDAR",
        "CIDAR",
        limit=default_limits["CIDAR"],
        filter_hashtags=True,
    )
    add_alpaca_style(
        "yahma/alpaca-cleaned",
        "english_alpaca",
        limit=default_limits["english_alpaca"],
        filter_hashtags=True,
    )
    add_alpaca_style(
        "iamtarun/python_code_instructions_18k_alpaca",
        "python_code",
        limit=default_limits["python_code"],
        filter_hashtags=False,
    )
    add_alpaca_style(
        "Saxo/alpaca_function_calling_dataset",
        "function_calling",
        limit=default_limits["function_calling"],
        filter_hashtags=True,
    )

    # Arabic Wikipedia (20231101.ar, streaming short encyclopedic facts)
    wiki_limit = default_limits["wikipedia_ar"]
    try:
        print(f"[sft data] loading wikipedia_ar (wikimedia/wikipedia, limit={wiki_limit})...", flush=True)
        ds = load_dataset("wikimedia/wikipedia", "20231101.ar", split="train", streaming=True)
        shuffled = False
        try:
            ds = ds.shuffle(seed=seed, buffer_size=2000)
            shuffled = True
        except Exception:
            pass
        n = 0
        n_seen = 0
        n_filtered = 0
        for row in ds:
            if not shuffled and n_seen < skip_offset:
                n_seen += 1
                continue
            n_seen += 1
            if wiki_limit is not None and n >= wiki_limit:
                break
            title = str(row.get("title") or "").strip()
            text = str(row.get("text") or "").strip()
            if not title or ":" in title or len(text) < 80:
                continue
            first_para = text.split("\n")[0].strip()
            if len(first_para) < 60:
                parts = [p.strip() for p in text.split("\n") if len(p.strip()) >= 60]
                if not parts:
                    continue
                first_para = parts[0]
            if len(first_para) > 700:
                first_para = first_para[:700].rsplit(".", 1)[0].strip()
                if first_para and not first_para.endswith("."):
                    first_para += "."
            if len(first_para) < 60:
                continue
            prompt_q = f"ما هي {title}؟"
            if is_filtered_sample(first_para, filter_hashtags=True):
                n_filtered += 1
                continue
            collected.append((f"User: {prompt_q}\nAssistant:", f" {first_para}"))
            n += 1
        counts["wikipedia_ar"] = n
        filtered_out["wikipedia_ar"] = n_filtered
        print(f"[sft data] wikipedia_ar: added={n} (total={len(collected)})", flush=True)
    except Exception as exc:
        counts["wikipedia_ar_error"] = 0
        print(f"[warn] Could not load wikimedia/wikipedia (20231101.ar): {exc}")

    # GSM8K math/reasoning
    gsm_limit = default_limits["gsm8k"]
    try:
        print(f"[sft data] loading gsm8k (openai/gsm8k, limit={gsm_limit})...", flush=True)
        ds = load_dataset("openai/gsm8k", "main", split="train", streaming=True)
        shuffled = False
        try:
            ds = ds.shuffle(seed=seed, buffer_size=2000)
            shuffled = True
        except Exception:
            pass
        n = 0
        n_seen = 0
        n_filtered = 0
        for row in ds:
            if not shuffled and n_seen < skip_offset:
                n_seen += 1
                continue
            n_seen += 1
            if gsm_limit is not None and n >= gsm_limit:
                break
            q = str(row.get("question") or "").strip()
            a = str(row.get("answer") or "").strip()
            if not q or not a:
                continue
            if is_filtered_sample(a, filter_hashtags=True):
                n_filtered += 1
                continue
            collected.append((f"User: {q}\nAssistant:", f" {a}"))
            n += 1
        counts["gsm8k"] = n
        filtered_out["gsm8k"] = n_filtered
        print(f"[sft data] gsm8k: added={n} (total={len(collected)})", flush=True)
    except Exception as exc:
        counts["gsm8k_error"] = 0
        print(f"[warn] Could not load openai/gsm8k: {exc}")

    counts["filtered_out_total"] = sum(filtered_out.values())
    rng.shuffle(collected)
    return collected, counts


def build_multimodal_track_pairs() -> List[Tuple[str, str]]:
    """Explicit bilingual instruction pairs covering modalities, 4 new tools, multi-lang code, and deep reasoning."""
    return [
        (
            "User: ما هي مسارات الوسائط المدعومة داخل نموذج OneCore V3؟\nAssistant:",
            " يدعم OneCore V3 خمسة مسارات متكاملة: النصوص (text)، واستدعاء الأدوات (tool)، والصور (image)، والصوت (audio)، والفيديو (video)، إضافةً إلى محرك الاستناد (grounding_engine) ومنشئ التطبيقات (app_scaffold).",
        ),
        (
            "User: Which modalities are trained inside OneCore V3?\nAssistant:",
            " OneCore V3 is trained jointly across five families: text, tool calling, image, audio, and video, alongside its clean-room grounding_engine and audio_studio modules.",
        ),
        (
            "User: أريد البحث عن معلومات موثّقة قبل الإجابة، أي أداة تستخدم؟\nAssistant:",
            " ```json\n{\"tool\": \"web_search\", \"arguments\": {\"query\": \"verified technical source\"}}\n```",
        ),
        (
            "User: Save a short note about our audio codec loss reduction to memory.\nAssistant:",
            " ```json\n{\"tool\": \"knowledge_save\", \"arguments\": {\"key\": \"audio_aux_loss\", \"value\": \"Reduced from 8.93-31.53 to ~0.24-1.09 after scaling codec weights to 0.001\"}}\n```",
        ),
        # --- New Tool 1: export_file (txt/md/csv/json/html) ---
        (
            "User: صدّر تقرير الأداء التالي إلى ملف Markdown باسم report.md.\nAssistant:",
            " ```json\n{\"tool\": \"export_file\", \"arguments\": {\"filename\": \"report.md\", \"format\": \"md\", \"content\": \"# تقرير الأداء\\nتم إنهاء المرحلة بنجاح.\"}}\n```",
        ),
        (
            "User: Export these evaluation metrics to a CSV file called metrics.csv.\nAssistant:",
            " ```json\n{\"tool\": \"export_file\", \"arguments\": {\"filename\": \"metrics.csv\", \"format\": \"csv\", \"content\": \"metric,value\\nloss,0.42\\naccuracy,0.91\"}}\n```",
        ),
        (
            "User: احفظ الإعدادات بصيغة json في ملف config.json ونسخة html في summary.html.\nAssistant:",
            " سأصدّر الملفين بالصيغ المطلوبة (كما ندعم txt/md/csv/json/html):\n```json\n{\"tool\": \"export_file\", \"arguments\": {\"filename\": \"config.json\", \"format\": \"json\", \"content\": \"{\\\"epochs\\\": 3, \\\"max_runtime_hours\\\": 11.2}\"}}\n```\n```json\n{\"tool\": \"export_file\", \"arguments\": {\"filename\": \"summary.html\", \"format\": \"html\", \"content\": \"<h1>ملخص التدريب</h1><p>تم الحفظ بنجاح.</p>\"}}\n```",
        ),
        (
            "User: Save a plain text log as run.txt.\nAssistant:",
            " ```json\n{\"tool\": \"export_file\", \"arguments\": {\"filename\": \"run.txt\", \"format\": \"txt\", \"content\": \"OneCore V3 SFT run completed.\"}}\n```",
        ),
        # --- New Tool 2: delegate_thread (parallel sub-agent planning with max_depth=2) ---
        (
            "User: خطط لتفويض مهمتين متوازيتين لوكلاء فرعيين: تحليل الكود واختبار الأداء بحد عمق أقصى 2.\nAssistant:",
            " ```json\n{\"tool\": \"delegate_thread\", \"arguments\": {\"max_depth\": 2, \"tasks\": [{\"id\": \"analyze_code\", \"goal\": \"مراجعة بنية الكود والتحقق من الأخطاء\"}, {\"id\": \"benchmark\", \"goal\": \"قياس زمن الاستجابة واستهلاك الذاكرة\"}], \"parallel\": true}}\n```",
        ),
        (
            "User: Plan parallel sub-agents to research sources and draft a summary with max_depth=2.\nAssistant:",
            " ```json\n{\"tool\": \"delegate_thread\", \"arguments\": {\"max_depth\": 2, \"tasks\": [{\"id\": \"research\", \"goal\": \"Collect verified primary sources\"}, {\"id\": \"draft\", \"goal\": \"Synthesize findings into a concise brief\"}], \"parallel\": true}}\n```",
        ),
        # --- New Tool 3: arabic_check (grammar, deduplication, punctuation) ---
        (
            "User: صحّح النص العربي التالي وأزل التكرار واضبط الفواصل: \"الذكاء الاصطناعي هي تقنية تقنية مهمة لكن يجب استخدامها بحذر\".\nAssistant:",
            " ```json\n{\"tool\": \"arabic_check\", \"arguments\": {\"text\": \"الذكاء الاصطناعي هي تقنية تقنية مهمة لكن يجب استخدامها بحذر\", \"fix_grammar\": true, \"deduplicate\": true, \"fix_punctuation\": true}}\n```\nالنص المصحّح: \"الذكاء الاصطناعي هو تقنية مهمة، لكن يجب استخدامها بحذر.\"",
        ),
        (
            "User: Run arabic_check on \"الذكاء الاصطناعي هي أداة قوية قوية في التعليم و البحث\" to fix agreement, duplicate words, and commas.\nAssistant:",
            " ```json\n{\"tool\": \"arabic_check\", \"arguments\": {\"text\": \"الذكاء الاصطناعي هي أداة قوية قوية في التعليم و البحث\", \"fix_grammar\": true, \"deduplicate\": true, \"fix_punctuation\": true}}\n```\nCorrected: \"الذكاء الاصطناعي هو أداة قوية في التعليم، والبحث.\"",
        ),
        # --- New Tool 4: ground_cite (add [1][2] citations to verified search sources) ---
        (
            "User: وثّق الفقرة التالية بإضافة استشهادات [1][2] لمصادر بحث موثّقة.\nAssistant:",
            " ```json\n{\"tool\": \"ground_cite\", \"arguments\": {\"text\": \"تعتمد نماذج المحوّلات على آلية الانتباه الذاتي لمعالجة السياق. كما يحسّن التدريب متعدد المسارات دقة استدعاء الأدوات.\", \"sources\": [{\"id\": 1, \"title\": \"Attention Is All You Need\", \"url\": \"https://arxiv.org/abs/1706.03762\"}, {\"id\": 2, \"title\": \"OneCore V3 Technical Note\", \"url\": \"https://github.com/jonsnow-org/Lena9\"}]}}\n```\nالفقرة الموثّقة: تعتمد نماذج المحوّلات على آلية الانتباه الذاتي لمعالجة السياق [1]. كما يحسّن التدريب متعدد المسارات دقة استدعاء الأدوات [2].",
        ),
        (
            "User: Ground this claim with [1][2] citations from verified search results.\nAssistant:",
            " ```json\n{\"tool\": \"ground_cite\", \"arguments\": {\"text\": \"Gradient accumulation simulates larger batches under tight VRAM. Cosine annealing smoothly decays the learning rate.\", \"sources\": [{\"id\": 1, \"title\": \"PyTorch Training Guide\", \"url\": \"https://pytorch.org/docs/stable/notes/amp_examples.html\"}, {\"id\": 2, \"title\": \"SGDR: Cosine Annealing\", \"url\": \"https://arxiv.org/abs/1608.03983\"}]}}\n```\nGrounded text: Gradient accumulation simulates larger batches under tight VRAM [1]. Cosine annealing smoothly decays the learning rate [2].",
        ),
        # --- Multi-language code (JavaScript / SQL / Bash alongside Python) ---
        (
            "User: اكتب دالة JavaScript لإزالة العناصر المكررة من مصفوفة مع الحفاظ على الترتيب.\nAssistant:",
            " ```javascript\nfunction uniqueArray(items) {\n  return [...new Set(items)];\n}\n```",
        ),
        (
            "User: Write a SQL query to count active users per country ordered from highest to lowest.\nAssistant:",
            " ```sql\nSELECT country, COUNT(*) AS active_users\nFROM users\nWHERE is_active = TRUE\nGROUP BY country\nORDER BY active_users DESC;\n```",
        ),
        (
            "User: أعطني أمر Bash لعرض أكبر 5 ملفات في المجلد الحالي.\nAssistant:",
            " ```bash\ndu -ah . | sort -rh | head -n 5\n```",
        ),
        (
            "User: Write a Python function fibonacci(n) iteratively.\nAssistant:",
            " ```python\ndef fibonacci(n: int) -> int:\n    a, b = 0, 1\n    for _ in range(n):\n        a, b = b, a + b\n    return a\n```",
        ),
        # --- Deep step-by-step reasoning copying exact numbers into math_eval ---
        (
            "User: احسب ناتج (18 * 7) + 45 باستخدام أداة الحساب مع شرح الخطوات.\nAssistant:",
            " الخطوة 1: ننسخ الأرقام والعملية من السؤال بدقة: `(18 * 7) + 45`.\nالخطوة 2: نستدعي أداة `math_eval` بالتعبير الدقيق:\n```json\n{\"tool\": \"math_eval\", \"arguments\": {\"expression\": \"(18 * 7) + 45\"}}\n```\nالخطوة 3: نتحقق ذهنياً: `18 * 7 = 126`، ثم `126 + 45 = 171`. إذن الناتج النهائي هو 171.",
        ),
        (
            "User: Compute (18 * 7) + 45 step by step using math_eval with the exact numbers from the question.\nAssistant:",
            " Step 1: Copy the exact expression from the prompt: `(18 * 7) + 45`.\nStep 2: Call `math_eval` with that exact expression:\n```json\n{\"tool\": \"math_eval\", \"arguments\": {\"expression\": \"(18 * 7) + 45\"}}\n```\nStep 3: Verify: `18 * 7 = 126`, and `126 + 45 = 171`. Final answer: 171.",
        ),
        (
            "User: اشترى متجر 12 صندوقاً في كل صندوق 15 قلماً، ثم باع 38 قلماً. كم قلماً بقي؟\nAssistant:",
            " الخطوة 1: إجمالي الأقلام هو `12 * 15`، ونطرح منه المباع `38` فتكون العبارة `(12 * 15) - 38`.\nالخطوة 2: نستدعي `math_eval` بنفس الأرقام:\n```json\n{\"tool\": \"math_eval\", \"arguments\": {\"expression\": \"(12 * 15) - 38\"}}\n```\nالخطوة 3: `12 * 15 = 180` و`180 - 38 = 142`. الباقي هو 142 قلماً.",
        ),
    ]


@torch.no_grad()
def compute_val_loss(
    model: torch.nn.Module,
    val_samples: List[Tuple[torch.Tensor, torch.Tensor]],
    device: str,
) -> float:
    if not val_samples:
        return float("nan")
    model.eval()
    total = 0.0
    n = 0
    for ids, labels in val_samples:
        x = ids.unsqueeze(0).to(device)
        y = labels.unsqueeze(0).to(device)
        if str(device).startswith("cuda"):
            with torch.amp.autocast("cuda", dtype=torch.float16):
                logits = extract_logits(model(x))
                shift_logits = logits[:, :-1, :].contiguous()
                shift_labels = y[:, 1:].contiguous()
                loss = F.cross_entropy(
                    shift_logits.view(-1, shift_logits.size(-1)),
                    shift_labels.view(-1),
                    ignore_index=-100,
                )
        else:
            logits = extract_logits(model(x))
            shift_logits = logits[:, :-1, :].contiguous()
            shift_labels = y[:, 1:].contiguous()
            loss = F.cross_entropy(
                shift_logits.view(-1, shift_logits.size(-1)),
                shift_labels.view(-1),
                ignore_index=-100,
            )
        if torch.isfinite(loss):
            total += float(loss.item())
            n += 1
    model.train()
    return total / n if n > 0 else float("nan")


@torch.no_grad()
def greedy_sample(model: torch.nn.Module, tok: Any, prompt: str, device: str, max_new_tokens: int = 48, repetition_penalty: float = 1.18,
                  bos_id: Optional[int] = None, eos_id: Optional[int] = None) -> str:
    model.eval()
    ids = tok.encode(prompt).ids[:256]
    if bos_id is not None:
        ids = [bos_id] + ids                                # as in training
    x = torch.tensor([ids], dtype=torch.long, device=device)
    for _ in range(max_new_tokens):
        logits = extract_logits(model(x[:, -256:]))
        next_logits = logits[0, -1].clone()
        if repetition_penalty and repetition_penalty != 1.0:
            for tid in set(x[0].tolist()):
                if next_logits[tid] > 0:
                    next_logits[tid] /= repetition_penalty
                else:
                    next_logits[tid] *= repetition_penalty
        next_id = int(torch.argmax(next_logits).item())
        if next_id == eos_id:
            break
        x = torch.cat([x, torch.tensor([[next_id]], dtype=torch.long, device=device)], dim=1)
    model.train()
    gen_ids = x[0, len(ids):].tolist()
    return tok.decode(gen_ids)


def held_out(prompt: str, reply: str, one_in: int = 20) -> bool:
    """Stable across rounds (a hash of the text, not the round's shuffle)."""
    digest = hashlib.sha256((prompt + "\x00" + reply).encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % one_in == 0


def split_pairs(hf_pairs: List[Tuple[str, str]], local_pairs: List[Tuple[str, str]], local_repeat: int,
                val_size: int) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]:
    """(train, validation). Duplicates are removed first; only training pairs are upsampled."""
    unique_hf, unique_local = list(dict.fromkeys(hf_pairs)), list(dict.fromkeys(local_pairs))
    held = [pair for pair in unique_hf + unique_local if held_out(*pair)]
    held.sort(key=lambda pair: hashlib.sha256((pair[0] + pair[1]).encode("utf-8")).hexdigest())
    train = [p for p in unique_hf if not held_out(*p)] + [p for p in unique_local if not held_out(*p)] * max(1, local_repeat)
    return train, held[: max(0, val_size)]


def load_resumed_weights(model: torch.nn.Module, state_dict: Dict[str, Any], min_loaded: float = 0.9) -> None:
    """A checkpoint that mostly does not fit must stop the round (it would train from random weights); a small difference is
    reported and training goes on."""
    own = model.state_dict()
    result = model.load_state_dict(state_dict, strict=False)
    missing, unexpected = list(result.missing_keys), list(result.unexpected_keys)
    total = sum(v.numel() for v in own.values()) or 1
    loaded = 1.0 - sum(own[k].numel() for k in missing) / total
    detail = f"{loaded:.1%} loaded, {len(missing)} missing {missing[:4]}, {len(unexpected)} unexpected {unexpected[:4]}"
    if loaded < min_loaded:
        raise RuntimeError(f"checkpoint does not fit the model: {detail}")
    if missing or unexpected:
        print(f"[sft warning] checkpoint differs from the model: {detail}")


def _detect_training_device():
    if torch.cuda.is_available():
        return torch.device("cuda"), "cuda", None
    if os.environ.get("USE_TPU", "1") != "0" and (
        os.environ.get("PJRT_DEVICE", "").upper() == "TPU"
        or os.environ.get("TPU_NAME")
        or os.environ.get("KAGGLE_TPU")
        or os.path.exists("/dev/accel0")
    ):
        try:
            import torch_xla.core.xla_model as xm  # type: ignore
            return xm.xla_device(), "tpu", xm
        except Exception as exc:
            print(f"[sft device] TPU present/requested but torch_xla unavailable ({exc}); using cpu", flush=True)
    return torch.device("cpu"), "cpu", None


def _pad_for_xla(ids: torch.Tensor, labels: torch.Tensor, seq_len: int, pad_id: int):
    cur = int(ids.shape[0])
    if cur >= seq_len:
        return ids[:seq_len], labels[:seq_len]
    pad_n = seq_len - cur
    return F.pad(ids, (0, pad_n), value=pad_id), F.pad(labels, (0, pad_n), value=-100)


def main() -> None:
    t0 = time.time()
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", type=Path, default=HERE / "sft_dataset_ar_en_tools.jsonl")
    parser.add_argument("--checkpoint", type=Path, default=None)
    parser.add_argument("--tokenizer", type=Path, default=None)
    parser.add_argument("--output-ckpt", type=Path, default=Path("/kaggle/working/onecore_v3_sft_checkpoint.pt"))
    parser.add_argument("--best-ckpt", type=Path, default=Path("/kaggle/working/onecore_v3_sft_best.pt"))
    parser.add_argument("--output-report", type=Path, default=Path("/kaggle/working/onecore_v3_sft_report.json"))
    parser.add_argument("--epochs", type=int, default=3)
    parser.add_argument("--lr", type=float, default=5e-5)
    parser.add_argument("--max-seq-len", type=int, default=384)
    parser.add_argument("--max-per-source", type=int, default=12000)
    parser.add_argument("--grad-accum", type=int, default=8)
    parser.add_argument("--local-repeat", type=int, default=25)
    parser.add_argument("--val-size", type=int, default=200)
    parser.add_argument("--max-runtime-hours", type=float, default=11.2)
    parser.add_argument("--save-every", type=int, default=250)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    summary = validate_sft_jsonl(args.dataset)
    if summary["errors"] or summary["missing_tools"]:
        raise RuntimeError(f"Invalid SFT dataset: {summary}")

    device, device_kind, xm = _detect_training_device()
    print(f"[sft device] kind={device_kind} device={device}", flush=True)
    ckpt_path = args.checkpoint or find_latest_checkpoint()
    tok_path = args.tokenizer or find_tokenizer_file()

    from tokenizers import Tokenizer
    tok = Tokenizer.from_file(str(tok_path))

    payload = torch.load(ckpt_path, map_location="cpu", weights_only=False)
    start_step = int(payload.get("global_step") or payload.get("step") or 0)
    rounds_without_gain = int(payload.get("sft_rounds_without_gain") or 0)   # the step stands still then, so the data must still move
    round_seed = args.seed + start_step + 1000 * rounds_without_gain
    skip_offset = max(0, start_step - 60000) + 1000 * rounds_without_gain
    raw_cfg = payload.get("config") or {}
    config = (
        OneCoreV3Config.from_dict(raw_cfg)
        if isinstance(raw_cfg, dict) and hasattr(OneCoreV3Config, "from_dict")
        else (OneCoreV3Config(**raw_cfg) if isinstance(raw_cfg, dict) else raw_cfg)
    )

    model = OneCoreV3Model(config).to(device)
    state_dict = payload.get("model_state_dict") or payload.get("model") or payload
    load_resumed_weights(model, state_dict)
    model.train()

    # Assemble diverse multi-track pairs: balanced HF sources + upsampled local 10/10 tools + multimodal tracks
    hf_pairs, source_counts = collect_hf_pairs(
        max_per_source=args.max_per_source,
        seed=round_seed,
        skip_offset=skip_offset,
    )
    local_pairs: List[Tuple[str, str]] = []
    for line in args.dataset.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        local_pairs.extend(render_turn_pairs(json.loads(line)))
    local_pairs.extend(build_multimodal_track_pairs())
    source_counts["local_tools_multimodal_unique"] = len(local_pairs)
    source_counts["local_tools_multimodal_upsampled"] = len(local_pairs) * args.local_repeat

    # Held-out by the pair's own text, decided BEFORE upsampling: a pair held out once is never trained on, in this round or a later one
    train_text, val_text = split_pairs(hf_pairs, local_pairs, args.local_repeat, args.val_size)
    random.Random(round_seed).shuffle(train_text)

    def encode_pairs(pairs: List[Tuple[str, str]]) -> List[Tuple[torch.Tensor, torch.Tensor]]:
        out: List[Tuple[torch.Tensor, torch.Tensor]] = []
        for prompt_text, reply_text in pairs:
            p_ids = tok.encode(prompt_text).ids
            r_ids = tok.encode(reply_text).ids
            if not r_ids:
                continue
            ids, labels = build_masked_example(p_ids, r_ids, max_seq_len=args.max_seq_len,
                                               bos_id=config.special_id(BOS), eos_id=config.special_id(EOS))
            if (labels != -100).sum().item() >= 2 and ids.numel() >= 3:
                out.append((ids, labels))
        return out

    train_samples, val_samples = encode_pairs(train_text), encode_pairs(val_text)
    print(f"[sft split] train_samples={len(train_samples)} val_samples={len(val_samples)}")

    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=0.01)
    total_micro = max(1, len(train_samples) * args.epochs)
    step = start_step
    losses: List[float] = []
    val_losses: List[Dict[str, Any]] = []
    args.best_ckpt.unlink(missing_ok=True)                 # only this round's own best may be copied out
    # The round must beat where it started: before, the best of the round replaced the checkpoint even when every step made it worse
    best_val_loss = compute_val_loss(model, val_samples, device)
    if not math.isfinite(best_val_loss):
        best_val_loss = float("inf")
    print(f"[sft start] val_loss={best_val_loss:.4f}")
    running = 0.0
    running_n = 0
    optimizer.zero_grad(set_to_none=True)

    stop_for_time = False
    for epoch in range(args.epochs):
        for idx, (ids, labels) in enumerate(train_samples):
            micro_idx = epoch * len(train_samples) + idx
            progress = micro_idx / total_micro
            lr_now = args.lr * (0.1 + 0.9 * 0.5 * (1.0 + math.cos(math.pi * progress)))
            for pg in optimizer.param_groups:
                pg["lr"] = lr_now
            if device_kind == "tpu":
                ids, labels = _pad_for_xla(ids, labels, args.max_seq_len, 0)
            x = ids.unsqueeze(0).to(device)
            y = labels.unsqueeze(0).to(device)
            if str(device).startswith("cuda"):
                with torch.amp.autocast("cuda", dtype=torch.float16):
                    logits = extract_logits(model(x))
                    shift_logits = logits[:, :-1, :].contiguous()
                    shift_labels = y[:, 1:].contiguous()
                    loss = F.cross_entropy(
                        shift_logits.view(-1, shift_logits.size(-1)),
                        shift_labels.view(-1),
                        ignore_index=-100,
                    )
            else:
                logits = extract_logits(model(x))
                shift_logits = logits[:, :-1, :].contiguous()
                shift_labels = y[:, 1:].contiguous()
                loss = F.cross_entropy(
                    shift_logits.view(-1, shift_logits.size(-1)),
                    shift_labels.view(-1),
                    ignore_index=-100,
                )
            if torch.isfinite(loss):
                (loss / args.grad_accum).backward()
                running += float(loss.item())
                running_n += 1
            if (micro_idx + 1) % args.grad_accum == 0 or (micro_idx + 1) == total_micro:
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                if xm is not None:
                    xm.optimizer_step(optimizer, barrier=True)
                else:
                    optimizer.step()
                optimizer.zero_grad(set_to_none=True)
                if running_n:
                    avg_loss = running / running_n
                    losses.append(avg_loss)
                    step += 1
                    elapsed_min = (time.time() - t0) / 60.0
                    if step % 25 == 0:
                        print(f"[sft step {step}] avg_loss={avg_loss:.4f} lr={lr_now:.2e} elapsed_min={elapsed_min:.1f}")
                    if args.save_every > 0 and step % args.save_every == 0:
                        v_loss = compute_val_loss(model, val_samples, device)
                        if math.isfinite(v_loss):
                            val_losses.append({"step": step, "val_loss": round(v_loss, 6)})
                            print(f"[sft val step {step}] val_loss={v_loss:.4f} best_val={best_val_loss:.4f} elapsed_min={elapsed_min:.1f}")
                            if v_loss < best_val_loss:
                                best_val_loss = v_loss
                                if xm is not None:
                                    xm.mark_step()
                                save_v3_checkpoint_atomic(
                                    args.best_ckpt,
                                    model,
                                    optimizer,
                                    step=step,
                                    best_loss=best_val_loss,
                                    data_mode="sft_multitrack_v2",
                                    config=config.to_dict() if hasattr(config, "to_dict") else raw_cfg,
                                )
                                print(f"[sft best saved] step={step} val_loss={best_val_loss:.4f} -> {args.best_ckpt}")
                    running = 0.0
                    running_n = 0
                    if (time.time() - t0) / 3600.0 >= args.max_runtime_hours:
                        print(f"[sft stop] reached max_runtime_hours={args.max_runtime_hours} at step={step} elapsed_min={elapsed_min:.1f}")
                        stop_for_time = True
                        break
        if stop_for_time:
            break

    # Final validation evaluation
    final_val_loss = compute_val_loss(model, val_samples, device)
    if math.isfinite(final_val_loss):
        val_losses.append({"step": step, "val_loss": round(final_val_loss, 6)})
        print(f"[sft final val] step={step} val_loss={final_val_loss:.4f} best_val={best_val_loss:.4f}")
        if final_val_loss < best_val_loss:
            best_val_loss = final_val_loss
            if xm is not None:
                xm.mark_step()
            save_v3_checkpoint_atomic(
                args.best_ckpt,
                model,
                optimizer,
                step=step,
                best_loss=best_val_loss,
                data_mode="sft_multitrack_v2",
                config=config.to_dict() if hasattr(config, "to_dict") else raw_cfg,
            )
            print(f"[sft best saved] final step={step} val_loss={best_val_loss:.4f} -> {args.best_ckpt}")

    # Copy the best checkpoint of the round; when nothing beat the start, the resumed checkpoint goes out unchanged
    args.output_ckpt.parent.mkdir(parents=True, exist_ok=True)
    if args.best_ckpt.is_file():
        shutil.copy2(args.best_ckpt, args.output_ckpt)
        print(f"[sft final copy] copied {args.best_ckpt} -> {args.output_ckpt}")
    else:
        tmp = args.output_ckpt.with_suffix(args.output_ckpt.suffix + ".tmp")
        torch.save({**payload, "sft_rounds_without_gain": rounds_without_gain + 1}, tmp)
        tmp.replace(args.output_ckpt)
        print(f"[sft no gain] no step beat val_loss={best_val_loss:.4f}: kept {ckpt_path}")

    best_loss = best_val_loss if math.isfinite(best_val_loss) else (min(losses) if losses else float("nan"))

    test_prompts = {
        "ar": "User: مرحبا، ما هو الذكاء الاصطناعي؟\nAssistant:",
        "en": "User: Explain briefly what a transformer language model does.\nAssistant:",
        "math_tool": "User: احسب ناتج (18 * 7) + 45 باستخدام أداة الحساب.\nAssistant:",
        "code": "User: Write a Python function fibonacci(n) iteratively.\nAssistant:",
        "modalities": "User: ما هي مسارات الوسائط المدعومة داخل نموذج OneCore V3؟\nAssistant:",
        "file_export": "User: صدّر تقرير الأداء التالي إلى ملف Markdown باسم report.md.\nAssistant:",
        "subagent": "User: خطط لتفويض مهمتين متوازيتين لوكلاء فرعيين بحد عمق أقصى 2.\nAssistant:",
    }
    generations = {k: greedy_sample(model, tok, v, device=device, bos_id=config.special_id(BOS), eos_id=config.special_id(EOS)) for k, v in test_prompts.items()}

    _, q8 = compress_state_dict(model.state_dict(), mode="int8")
    _, q4 = compress_state_dict(model.state_dict(), mode="int4", group_size=128)
    report = {
        "status": "completed",
        "architecture_version": ARCHITECTURE_VERSION,
        "device": str(device),
        "resumed_from": str(ckpt_path),
        "start_step": start_step,
        "end_step": step,
        "epochs": args.epochs,
        "lr": args.lr,
        "grad_accum": args.grad_accum,
        "source_counts": source_counts,
        "num_pairs": len(train_samples) + len(val_samples),
        "train_pairs": len(train_samples),
        "val_size": len(val_samples),
        "start_loss": round(losses[0], 6) if losses else None,
        "final_loss": round(losses[-1], 6) if losses else None,
        "best_val_loss": round(best_val_loss, 6) if math.isfinite(best_val_loss) else None,
        "best_loss": round(best_loss, 6) if math.isfinite(best_loss) else None,
        "val_loss_history": val_losses,
        "runtime_minutes": round((time.time() - t0) / 60.0, 2),
        "sample_generations": generations,
        "dataset_summary": summary,
        "weight_compression_int8_int4": {
            "int8": q8.__dict__,
            "int4": q4.__dict__,
        },
        "best_checkpoint": str(args.best_ckpt),
        "output_checkpoint": str(args.output_ckpt),
    }
    args.output_report.parent.mkdir(parents=True, exist_ok=True)
    args.output_report.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
