"""Isolated clean-room extended capabilities for Adam (zero imports from onecore-ai).

Provides safe file export (txt/md/csv/json/html), bounded sub-agent thread planning,
offline Arabic proofreading diagnostics, and inline grounding citation formatting.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from pathlib import Path
from typing import Any, Dict, List

ADAM_EXTENDED_TOOLS = (
    "export_file",
    "delegate_thread",
    "arabic_check",
    "ground_cite",
)

_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_TEXT_FORMATS = {"txt", "md", "csv", "json", "html"}
_BINARY_FORMATS = {"pdf", "docx", "xlsx", "pptx"}
_MAX_BYTES = 2 * 1024 * 1024


def export_file(filename: str, fmt: str, content: Any, output_dir: Path | str = "/tmp/adam_exports") -> Dict[str, Any]:
    fmt_norm = str(fmt).lower().lstrip(".")
    if not _SAFE_NAME.match(filename):
        return {"ok": False, "error": "invalid_filename"}
    if fmt_norm in _BINARY_FORMATS:
        return {"ok": False, "error": "binary_backend_required", "format": fmt_norm}
    if fmt_norm not in _TEXT_FORMATS:
        return {"ok": False, "error": "unsupported_format", "format": fmt_norm}
    if fmt_norm == "json":
        text = json.dumps(content, ensure_ascii=False, indent=2)
    elif fmt_norm == "csv":
        if not isinstance(content, list) or not all(isinstance(r, dict) for r in content):
            return {"ok": False, "error": "csv_requires_list_of_dicts"}
        buf = io.StringIO()
        headers = list(content[0].keys()) if content else []
        writer = csv.DictWriter(buf, fieldnames=headers)
        if headers:
            writer.writeheader()
            writer.writerows(content)
        text = buf.getvalue()
    else:
        text = str(content)
    raw = text.encode("utf-8")
    if len(raw) > _MAX_BYTES:
        return {"ok": False, "error": "payload_too_large"}
    root = Path(output_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    target = (root / f"{Path(filename).stem}.{fmt_norm}").resolve()
    if root not in target.parents:
        return {"ok": False, "error": "path_traversal_blocked"}
    target.write_bytes(raw)
    return {"ok": True, "path": str(target), "format": fmt_norm, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def delegate_thread(goal: str, subtasks: List[Dict[str, str]], depth: int = 0, max_depth: int = 2, max_threads: int = 5) -> Dict[str, Any]:
    if depth >= max_depth:
        return {"ok": False, "error": "max_depth_exceeded"}
    if not goal or not subtasks:
        return {"ok": False, "error": "invalid_subtasks"}
    threads = [
        {"thread_id": f"adam-t{depth + 1}-{i}", "role": str(t.get("role", f"worker-{i}"))[:48], "task": str(t.get("task", "")).strip(), "depth": depth + 1}
        for i, t in enumerate(subtasks[:max_threads], start=1)
        if str(t.get("task", "")).strip()
    ]
    if not threads:
        return {"ok": False, "error": "no_valid_subtasks"}
    return {"ok": True, "goal": goal.strip(), "thread_count": len(threads), "threads": threads}


def arabic_check(text: str) -> Dict[str, Any]:
    words = text.split()
    issues = []
    if re.search(r"\s+[،.؟!]", text):
        issues.append("space_before_punctuation")
    if "الذكاء الاصطناعي هي" in text:
        issues.append("gender_agreement: الذكاء الاصطناعي هو")
    cleaned = re.sub(r"\s+([،.؟!])", r"\1", re.sub(r"\s{2,}", " ", text)).strip()
    return {"ok": True, "word_count": len(words), "issue_count": len(issues), "issues": issues, "cleaned": cleaned}


def ground_cite(claim: str, sources: List[Dict[str, str]]) -> Dict[str, Any]:
    refs = [{"id": i, "title": str(s.get("title", "")).strip() or s["url"], "url": s["url"]} for i, s in enumerate([x for x in sources if str(x.get("url", "")).startswith(("https://", "http://"))][:5], start=1)]
    if not claim.strip() or not refs:
        return {"ok": False, "error": "claim_and_valid_sources_required"}
    markers = "".join(f"[{r['id']}]" for r in refs)
    return {"ok": True, "cited_text": f"{claim.strip()} {markers}", "sources": refs}
