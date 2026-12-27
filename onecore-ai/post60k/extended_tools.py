"""Clean-room extended tools for OneCore V3 (zero external dependencies).

Adds the missing capabilities verified by code audit without breaking backward
compatibility of onecore/v3/tool_runtime.py's original 10 ALLOWED_TOOLS:
- export_file: safe sandboxed export (txt, md, csv, json, html) with SHA-256 receipt
- delegate_thread: bounded sub-agent/thread task decomposition (max_depth=2, max_threads=5)
- arabic_check: offline Arabic proofreading & repetition/punctuation diagnostics
- ground_cite: inline [1]/[2] citation formatter for verified search snippets
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from pathlib import Path
from typing import Any, Dict, List

BASE_ALLOWED_TOOLS = (
    "math_eval",
    "json_extract",
    "text_stats",
    "current_datetime",
    "web_search",
    "knowledge_save",
    "knowledge_recall",
    "environment_status",
    "request_capability",
    "app_scaffold",
)

NEW_EXTENDED_TOOLS = (
    "export_file",
    "delegate_thread",
    "arabic_check",
    "ground_cite",
)

EXTENDED_ALLOWED_TOOLS = BASE_ALLOWED_TOOLS + NEW_EXTENDED_TOOLS

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_TEXT_FORMATS = {"txt", "md", "csv", "json", "html"}
_BINARY_FORMATS = {"pdf", "docx", "xlsx", "pptx"}
_MAX_EXPORT_BYTES = 2 * 1024 * 1024  # 2 MB cap


def export_file(
    filename: str,
    fmt: str,
    content: Any,
    output_dir: Path | str = "/tmp/onecore_exports",
) -> Dict[str, Any]:
    """Safely export text/structured files inside a sandboxed directory."""
    fmt_norm = str(fmt).lower().lstrip(".")
    if not _SAFE_NAME_RE.match(filename):
        return {"ok": False, "error": "invalid_filename"}
    if fmt_norm in _BINARY_FORMATS:
        return {
            "ok": False,
            "error": "binary_backend_required",
            "format": fmt_norm,
            "hint": "Use sandbox worker with reportlab/python-docx/openpyxl/python-pptx.",
        }
    if fmt_norm not in _TEXT_FORMATS:
        return {"ok": False, "error": "unsupported_format", "format": fmt_norm}

    if fmt_norm == "json":
        data_str = json.dumps(content, ensure_ascii=False, indent=2)
    elif fmt_norm == "csv":
        if not isinstance(content, list) or not all(isinstance(r, dict) for r in content):
            return {"ok": False, "error": "csv_requires_list_of_dicts"}
        buf = io.StringIO()
        headers = list(content[0].keys()) if content else []
        writer = csv.DictWriter(buf, fieldnames=headers)
        if headers:
            writer.writeheader()
            writer.writerows(content)
        data_str = buf.getvalue()
    else:
        data_str = str(content)

    raw = data_str.encode("utf-8")
    if len(raw) > _MAX_EXPORT_BYTES:
        return {"ok": False, "error": "payload_too_large", "max_bytes": _MAX_EXPORT_BYTES}

    out_root = Path(output_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    stem = Path(filename).stem
    target = (out_root / f"{stem}.{fmt_norm}").resolve()
    if out_root not in target.parents:
        return {"ok": False, "error": "path_traversal_blocked"}

    target.write_bytes(raw)
    return {
        "ok": True,
        "path": str(target),
        "format": fmt_norm,
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def delegate_thread(
    goal: str,
    subtasks: List[Dict[str, str]],
    depth: int = 0,
    max_depth: int = 2,
    max_threads: int = 5,
) -> Dict[str, Any]:
    """Build a bounded, cycle-safe parallel sub-agent execution plan."""
    if depth >= max_depth:
        return {"ok": False, "error": "max_depth_exceeded", "max_depth": max_depth}
    if not goal or not isinstance(subtasks, list) or len(subtasks) == 0:
        return {"ok": False, "error": "invalid_subtasks"}
    capped = subtasks[:max_threads]
    threads = []
    for i, task in enumerate(capped, start=1):
        role = str(task.get("role", f"worker-{i}")).strip()[:48]
        prompt = str(task.get("task", "")).strip()
        if not prompt:
            continue
        threads.append({"thread_id": f"t-{depth + 1}-{i}", "role": role, "task": prompt, "depth": depth + 1, "status": "planned"})
    if not threads:
        return {"ok": False, "error": "no_valid_subtasks"}
    return {
        "ok": True,
        "goal": goal.strip(),
        "thread_count": len(threads),
        "truncated": len(subtasks) > max_threads,
        "threads": threads,
    }


def arabic_check(text: str) -> Dict[str, Any]:
    """Lightweight offline Arabic proofreading & agreement/repetition diagnostics."""
    words = text.split()
    repeated = []
    for i in range(1, len(words)):
        if words[i] == words[i - 1] and len(words[i]) > 1:
            repeated.append(words[i])
    issues = []
    if repeated:
        issues.append({"type": "consecutive_repetition", "tokens": sorted(set(repeated))})
    if re.search(r"\s+[،.؟!]", text):
        issues.append({"type": "space_before_punctuation"})
    if re.search(r"[،؟!][^\s\d]", text):
        issues.append({"type": "missing_space_after_punctuation"})
    if "الذكاء الاصطناعي هي" in text:
        issues.append({"type": "gender_agreement", "suggestion": "الذكاء الاصطناعي هو"})
    cleaned = re.sub(r"\s+([،.؟!])", r"\1", text)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return {
        "ok": True,
        "word_count": len(words),
        "issue_count": len(issues),
        "issues": issues,
        "cleaned": cleaned,
    }


def ground_cite(claim: str, sources: List[Dict[str, str]]) -> Dict[str, Any]:
    """Attach inline [1]/[2] citation markers to a claim backed by verified sources."""
    if not claim.strip() or not sources:
        return {"ok": False, "error": "claim_and_sources_required"}
    refs = []
    markers = []
    for idx, src in enumerate(sources[:5], start=1):
        url = str(src.get("url", "")).strip()
        title = str(src.get("title", "")).strip()
        if not url.startswith(("https://", "http://")):
            continue
        markers.append(f"[{idx}]")
        refs.append({"id": idx, "title": title or url, "url": url})
    if not refs:
        return {"ok": False, "error": "no_valid_http_sources"}
    return {
        "ok": True,
        "cited_text": f"{claim.strip()} {''.join(markers)}",
        "sources": refs,
    }
