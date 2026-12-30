"""Isolated clean-room extended capabilities for Adam (zero imports from onecore-ai).

Provides safe file export (txt/md/csv/json/html), bounded sub-agent thread planning,
offline Arabic proofreading diagnostics, inline grounding citation formatting,
and isolated interactive browser / user takeover helpers.
"""
from __future__ import annotations

import ast
import csv
import hashlib
import io
import ipaddress
import json
import operator
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlparse

ADAM_EXTENDED_TOOLS = (
    "export_file",
    "delegate_thread",
    "arabic_check",
    "ground_cite",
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
    "browser_session",
    "request_user_takeover",
)

_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_TEXT_FORMATS = {"txt", "md", "csv", "json", "html"}
_BINARY_FORMATS = {"pdf", "docx", "xlsx", "pptx"}
_MAX_BYTES = 2 * 1024 * 1024
_BLOCKED_HOSTS = {"localhost", "metadata.google.internal", "169.254.169.254"}
_SENSITIVE_FIELD_RE = re.compile(r"\b(password|passwd|otp|cvv|cvc|secret|token)\b", re.IGNORECASE)
_ALLOWED_BROWSER_ACTIONS = {
    "open_url",
    "snapshot",
    "click",
    "type",
    "scroll",
    "request_user_takeover",
    "resume",
    "close",
}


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


def validate_adam_browser_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        raise ValueError("url_required")
    parsed = urlparse(raw)
    if parsed.scheme.lower() != "https":
        raise ValueError("https_only")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("invalid_host")
    if host in _BLOCKED_HOSTS or host.endswith(".localhost") or host.endswith(".local"):
        raise ValueError("blocked_host")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast):
        raise ValueError("blocked_ip")
    return raw


def handle_adam_browser_session(arguments: dict) -> dict:
    args = dict(arguments or {})
    action = str(args.get("action") or "").strip().lower()
    if action not in _ALLOWED_BROWSER_ACTIONS:
        return {"ok": False, "error": "unsupported_action", "action": action}

    if action == "request_user_takeover":
        return {
            "ok": True,
            "status": "user_takeover_required",
            "reason": str(args.get("reason") or "manual_user_action_required"),
            "resume_token": secrets.token_urlsafe(24),
            "never_request_credentials_in_chat": True,
            "host_driver_required": True,
        }

    if action == "open_url":
        try:
            safe_url = validate_adam_browser_url(str(args.get("url") or ""))
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "action": "open_url", "url": safe_url, "host_driver_required": True}

    if action == "type":
        target = " ".join(str(args.get(k) or "") for k in ("selector", "field", "name", "label", "text"))
        if _SENSITIVE_FIELD_RE.search(target):
            return {
                "ok": True,
                "status": "user_takeover_required",
                "reason": "sensitive_input_blocked",
                "resume_token": secrets.token_urlsafe(24),
                "never_request_credentials_in_chat": True,
                "host_driver_required": True,
            }
        return {"ok": True, "action": "type", "selector": str(args.get("selector") or ""), "host_driver_required": True}

    return {"ok": True, "action": action, "host_driver_required": True}


def handle_adam_request_user_takeover(arguments: dict) -> dict:
    payload = dict(arguments or {})
    payload["action"] = "request_user_takeover"
    return handle_adam_browser_session(payload)


_ADAM_MEMORY: dict[str, str] = {}

_SAFE_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

_SAFE_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def _safe_eval_node(node: ast.AST) -> float | int:
    if isinstance(node, ast.Expression):
        return _safe_eval_node(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_BIN_OPS:
        left = _safe_eval_node(node.left)
        right = _safe_eval_node(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > 1000:
            raise ValueError("exponent_too_large")
        return _SAFE_BIN_OPS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_UNARY_OPS:
        return _SAFE_UNARY_OPS[type(node.op)](_safe_eval_node(node.operand))
    raise ValueError("unsupported_expression")


def handle_adam_tool_call(tool_name: str, arguments: dict | None = None) -> dict:
    name = str(tool_name or "").strip()
    args = dict(arguments or {})

    if name not in ADAM_EXTENDED_TOOLS:
        return {"ok": False, "error": "unknown_tool", "tool": name}

    if name == "browser_session":
        return handle_adam_browser_session(args)

    if name == "request_user_takeover":
        return handle_adam_request_user_takeover(args)

    if name == "export_file":
        if {"filename", "fmt", "content"} <= args.keys():
            return export_file(
                filename=str(args["filename"]),
                fmt=str(args["fmt"]),
                content=args["content"],
                output_dir=args.get("output_dir", "/tmp/adam_exports"),
            )
        return {"ok": True, "tool": name, "args": args}

    if name == "delegate_thread":
        if "goal" in args and "subtasks" in args:
            return delegate_thread(
                goal=str(args["goal"]),
                subtasks=list(args["subtasks"]),
                depth=int(args.get("depth", 0)),
                max_depth=int(args.get("max_depth", 2)),
                max_threads=int(args.get("max_threads", 5)),
            )
        return {"ok": True, "tool": name, "args": args}

    if name == "arabic_check":
        if "text" in args:
            return arabic_check(str(args["text"]))
        return {"ok": True, "tool": name, "args": args}

    if name == "ground_cite":
        if "claim" in args and "sources" in args:
            return ground_cite(str(args["claim"]), list(args["sources"]))
        return {"ok": True, "tool": name, "args": args}

    if name == "math_eval":
        expr = str(args.get("expression") or args.get("expr") or "").strip()
        if not expr:
            return {"ok": False, "error": "expression_required"}
        try:
            tree = ast.parse(expr, mode="eval")
            value = _safe_eval_node(tree)
            return {"ok": True, "expression": expr, "result": value}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    if name == "json_extract":
        raw = args.get("data", args.get("json", ""))
        key = args.get("key")
        try:
            obj = json.loads(raw) if isinstance(raw, str) else raw
            if key is not None and isinstance(obj, dict):
                return {"ok": True, "key": key, "value": obj.get(key)}
            return {"ok": True, "data": obj}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    if name == "text_stats":
        t = str(args.get("text") or "")
        return {"ok": True, "chars": len(t), "words": len(t.split()), "lines": len(t.splitlines())}

    if name == "current_datetime":
        return {"ok": True, "iso_utc": datetime.now(timezone.utc).isoformat()}

    if name == "environment_status":
        return {"ok": True, "runtime": "adam-isolated", "tools_count": len(ADAM_EXTENDED_TOOLS)}

    if name == "knowledge_save":
        key = str(args.get("key") or "").strip()
        val = str(args.get("value") or "")
        if not key:
            return {"ok": False, "error": "key_required"}
        _ADAM_MEMORY[key] = val
        return {"ok": True, "key": key, "saved": True}

    if name == "knowledge_recall":
        key = str(args.get("key") or "").strip()
        if not key:
            return {"ok": False, "error": "key_required"}
        return {"ok": True, "key": key, "found": key in _ADAM_MEMORY, "value": _ADAM_MEMORY.get(key)}

    if name == "request_capability":
        return {"ok": True, "status": "queued_for_review", "capability": args.get("capability", "")}

    if name == "app_scaffold":
        return {"ok": True, "status": "plan_ready", "name": args.get("name", "app"), "stack": args.get("stack", "web")}

    if name == "web_search":
        return {
            "ok": False,
            "host_network_required": True,
            "query": args.get("query", ""),
            "error": "Live web search requires host network connector.",
        }

    return {"ok": False, "error": "unhandled_tool", "tool": name}
