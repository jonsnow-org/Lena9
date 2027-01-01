"""Safe allowlisted JSON tool runtime and two-step workflow evaluator."""

from __future__ import annotations

import ast
import json
import operator
import os
import platform
import tempfile
import re
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ALLOWED_TOOLS = frozenset({"export_file", "delegate_thread", "arabic_check", "ground_cite", "math_eval", "json_extract", "text_stats", "current_datetime", "web_search", "knowledge_save", "knowledge_recall", "environment_status", "request_capability", "app_scaffold", "browser_session", "request_user_takeover"})

_BIN_OPS: dict[type[ast.operator], Callable[[float | int, float | int], float | int]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

_UNARY_OPS: dict[type[ast.unaryop], Callable[[float | int], float | int]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}

_DEFAULT_THRESHOLD = 0.9
_MAX_EXPONENT = 1000


def _strip_code_fences(text: str) -> str:
    stripped = text.strip()
    fence_match = re.search(r"```(?:json)?\s*(.*?)\s*```", stripped, flags=re.DOTALL | re.IGNORECASE)
    if fence_match:
        return fence_match.group(1).strip()
    return stripped


def _extract_first_json_object(text: str) -> str:
    start = text.find("{")
    if start == -1:
        raise ValueError("No JSON object found in tool call text.")
    depth = 0
    in_string = False
    escaped = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : idx + 1]
    raise ValueError("Unterminated JSON object in tool call text.")


def parse_tool_call(text: str) -> dict[str, Any]:
    """Safely parse a structured JSON tool call from text."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Tool call text must be a non-empty string.")

    candidate = _strip_code_fences(text)
    try:
        payload = json.loads(candidate)
    except json.JSONDecodeError:
        extracted = _extract_first_json_object(candidate)
        payload = json.loads(extracted)

    if not isinstance(payload, dict):
        raise ValueError("Parsed tool call must be a JSON object.")

    tool_name = payload.get("tool") or payload.get("name")
    if not isinstance(tool_name, str) or not tool_name.strip():
        raise ValueError("Tool call JSON must include a non-empty 'tool' or 'name' string.")

    raw_args = payload.get("arguments")
    if raw_args is None:
        raw_args = payload.get("args")
    if raw_args is None:
        raw_args = payload.get("params")
    if raw_args is None:
        raw_args = {}

    if isinstance(raw_args, str):
        raw_args = json.loads(raw_args)
    if not isinstance(raw_args, dict):
        raise ValueError("Tool call arguments must be a JSON object.")

    return {
        "tool": tool_name.strip(),
        "arguments": raw_args,
    }


def _eval_math_node(node: ast.AST) -> float | int:
    if isinstance(node, ast.Expression):
        return _eval_math_node(node.body)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise ValueError(f"Unsupported constant in math_eval: {node.value!r}")
        return node.value
    if isinstance(node, ast.UnaryOp):
        op_fn = _UNARY_OPS.get(type(node.op))
        if op_fn is None:
            raise ValueError(f"Unsupported unary operator: {type(node.op).__name__}")
        return op_fn(_eval_math_node(node.operand))
    if isinstance(node, ast.BinOp):
        op_fn = _BIN_OPS.get(type(node.op))
        if op_fn is None:
            raise ValueError(f"Unsupported binary operator: {type(node.op).__name__}")
        left = _eval_math_node(node.left)
        right = _eval_math_node(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > _MAX_EXPONENT:
            raise ValueError(f"Exponent magnitude exceeds safe limit ({_MAX_EXPONENT}).")
        if isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)) and right == 0:
            raise ValueError("Division by zero is not allowed.")
        return op_fn(left, right)
    raise ValueError(f"Disallowed AST node in math_eval: {type(node).__name__}")


def math_eval(expression: str) -> float | int:
    """Safely evaluate an arithmetic expression using AST only."""
    if not isinstance(expression, str) or not expression.strip():
        raise ValueError("math_eval requires a non-empty string 'expression'.")
    normalized = expression.strip().translate(str.maketrans("\u00d7\u2715\u00f7\u2212\u2013\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669\u066b", "**/--0123456789.")) 
    tree = ast.parse(normalized, mode="eval")
    return _eval_math_node(tree)


def _tokenize_path(path: str) -> list[str]:
    if not isinstance(path, str) or not path.strip():
        raise ValueError("json_extract requires a non-empty string 'path'.")
    normalized = re.sub(r"\[(\d+)\]", r".\1", path.strip())
    tokens = [tok for tok in normalized.split(".") if tok != ""]
    if not tokens:
        raise ValueError("json_extract path produced no valid tokens.")
    return tokens


def json_extract(data: Any, path: str) -> Any:
    """Safely extract a nested field from JSON data using dot/index notation."""
    current = json.loads(data) if isinstance(data, str) else data
    for token in _tokenize_path(path):
        if isinstance(current, dict):
            if token not in current:
                raise KeyError(f"Key {token!r} not found in JSON object.")
            current = current[token]
        elif isinstance(current, list):
            if not token.isdigit():
                raise KeyError(f"List index must be a non-negative integer, got {token!r}.")
            idx = int(token)
            if idx < 0 or idx >= len(current):
                raise IndexError(f"List index {idx} out of range.")
            current = current[idx]
        else:
            raise TypeError(f"Cannot traverse into {type(current).__name__} with token {token!r}.")
    return current


def text_stats(text: str) -> dict[str, int]:
    """Compute basic character, word, line, and sentence statistics for text."""
    if not isinstance(text, str):
        raise ValueError("text_stats requires a string 'text'.")
    words = re.findall(r"\S+", text)
    sentences = [s for s in re.split(r"[.!?]+", text) if s.strip()]
    lines = text.splitlines() if text else []
    return {
        "char_count": len(text),
        "char_count_no_spaces": len(re.sub(r"\s+", "", text)),
        "word_count": len(words),
        "line_count": len(lines),
        "sentence_count": len(sentences),
    }


def current_datetime(timezone: str = "UTC") -> dict[str, str]:
    """Return the current date and time in the requested IANA timezone."""
    if not isinstance(timezone, str) or not timezone.strip():
        raise ValueError("current_datetime requires a non-empty string 'timezone'.")
    tz_name = timezone.strip()
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ValueError(f"Invalid timezone: {timezone!r}") from exc
    now = datetime.now(tz)
    return {
        "iso": now.isoformat(),
        "date": now.strftime("%Y-%m-%d"),
        "time": now.strftime("%H:%M:%S"),
        "weekday": now.strftime("%A"),
        "timezone": tz_name,
    }


def web_search(query: str, max_results: int = 3) -> dict[str, Any]:
    """Search live web knowledge via Wikipedia OpenSearch or DuckDuckGo JSON API."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("web_search requires a non-empty string 'query'.")
    if isinstance(max_results, bool) or not isinstance(max_results, int) or not (1 <= max_results <= 5):
        raise ValueError("web_search requires 'max_results' to be an integer between 1 and 5.")

    cleaned_query = query.strip()
    params = urllib.parse.urlencode(
        {
            "action": "opensearch",
            "search": cleaned_query,
            "limit": max_results,
            "namespace": 0,
            "format": "json",
        }
    )
    url = f"https://en.wikipedia.org/w/api.php?{params}"
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "OneCoreAI/1.0 (https://github.com/jonsnow-org/Lena9)"},
    )
    with urllib.request.urlopen(request, timeout=8.0) as response:
        raw_payload = response.read().decode("utf-8")

    payload = json.loads(raw_payload)
    results: list[dict[str, str]] = []
    if isinstance(payload, list) and len(payload) >= 4:
        titles = payload[1] if isinstance(payload[1], list) else []
        snippets = payload[2] if isinstance(payload[2], list) else []
        urls = payload[3] if isinstance(payload[3], list) else []
        for title, snippet, item_url in zip(titles, snippets, urls):
            results.append(
                {
                    "title": str(title),
                    "snippet": str(snippet),
                    "url": str(item_url),
                }
            )
            if len(results) >= max_results:
                break
    elif isinstance(payload, dict):
        if payload.get("AbstractText") and payload.get("AbstractURL"):
            results.append(
                {
                    "title": str(payload.get("Heading") or cleaned_query),
                    "snippet": str(payload.get("AbstractText")),
                    "url": str(payload.get("AbstractURL")),
                }
            )
        for topic in payload.get("RelatedTopics", []):
            if len(results) >= max_results:
                break
            if isinstance(topic, dict) and topic.get("Text") and topic.get("FirstURL"):
                results.append(
                    {
                        "title": str(topic.get("Text")).split(" - ", 1)[0],
                        "snippet": str(topic.get("Text")),
                        "url": str(topic.get("FirstURL")),
                    }
                )

    return {
        "query": cleaned_query,
        "results": results[:max_results],
    }



def _get_memory_dir() -> Path:
    raw_dir = os.environ.get("ONECORE_V3_MEMORY_DIR", "").strip()
    memory_dir = Path(raw_dir) if raw_dir else Path(tempfile.gettempdir()) / "onecore_v3_memory"
    memory_dir.mkdir(parents=True, exist_ok=True)
    return memory_dir


def knowledge_save(topic: str, content: str, source: str = "self") -> dict[str, Any]:
    """Save new knowledge or experience with a UTC timestamp to a JSONL file."""
    if not isinstance(topic, str) or not topic.strip():
        raise ValueError("knowledge_save requires a non-empty string 'topic'.")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("knowledge_save requires a non-empty string 'content'.")
    if not isinstance(source, str) or not source.strip():
        raise ValueError("knowledge_save requires a non-empty string 'source'.")

    memory_dir = _get_memory_dir()
    file_path = memory_dir / "knowledge.jsonl"
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "topic": topic.strip(),
        "content": content.strip(),
        "source": source.strip(),
    }
    with file_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    return {
        "saved": True,
        "path": str(file_path),
        "entry": record,
    }


def knowledge_recall(query: str, limit: int = 5) -> dict[str, Any]:
    """Search saved knowledge and return the latest matching entries."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("knowledge_recall requires a non-empty string 'query'.")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("knowledge_recall requires 'limit' to be a positive integer.")

    cleaned_query = query.strip()
    needle = cleaned_query.lower()
    file_path = _get_memory_dir() / "knowledge.jsonl"
    if not file_path.is_file():
        return {
            "query": cleaned_query,
            "count": 0,
            "results": [],
        }

    matches: list[dict[str, Any]] = []
    with file_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                entry = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            haystack = " ".join(
                str(entry.get(field, "")) for field in ("topic", "content", "source")
            ).lower()
            if needle in haystack:
                matches.append(entry)

    latest = list(reversed(matches))[:limit]
    return {
        "query": cleaned_query,
        "count": len(latest),
        "results": latest,
    }


def environment_status() -> dict[str, Any]:
    """Return the current environment and compute resources available to the model."""
    torch_available = False
    cuda_available = False
    try:
        import torch  # type: ignore[import-not-found]

        torch_available = True
        cuda_available = bool(torch.cuda.is_available())
    except Exception:
        torch_available = False
        cuda_available = False

    return {
        "cpu_count": os.cpu_count(),
        "platform": platform.platform(),
        "system": platform.system(),
        "machine": platform.machine(),
        "python_version": platform.python_version(),
        "allowed_tools": sorted(ALLOWED_TOOLS),
        "torch_available": torch_available,
        "cuda_available": cuda_available,
    }


def request_capability(name: str, reason: str, kind: str = "tool") -> dict[str, Any]:
    """Record a structured request for a missing tool, package, or compute capability."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("request_capability requires a non-empty string 'name'.")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("request_capability requires a non-empty string 'reason'.")
    if not isinstance(kind, str) or kind.strip() not in {"tool", "package", "compute"}:
        raise ValueError("request_capability requires 'kind' to be 'tool', 'package', or 'compute'.")

    memory_dir = _get_memory_dir()
    file_path = memory_dir / "capability_requests.jsonl"
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "name": name.strip(),
        "reason": reason.strip(),
        "kind": kind.strip(),
        "status": "pending",
    }
    with file_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    return {
        "requested": True,
        "path": str(file_path),
        "request": record,
    }


def app_scaffold(
    template: str,
    title: str,
    tagline: str,
    items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate and return a structured Mini App scaffold without nested inference."""
    from onecore.v3.app_builder import APP_TEMPLATES, validate_app_builder_output

    if not isinstance(template, str) or template.strip().lower() not in APP_TEMPLATES:
        allowed = ", ".join(sorted(APP_TEMPLATES))
        raise ValueError(f"app_scaffold template must be one of: {allowed}")
    normalized_template = template.strip().lower()
    if not isinstance(title, str) or not title.strip():
        raise ValueError("app_scaffold requires a non-empty string 'title'")
    if not isinstance(tagline, str):
        raise ValueError("app_scaffold requires a string 'tagline'")
    candidate_items: list[dict[str, Any]]
    if items is None:
        default_item: dict[str, Any] = {"title": title.strip()}
        if tagline.strip():
            default_item["desc"] = tagline.strip()
        candidate_items = [default_item]
    else:
        candidate_items = items
    validated = validate_app_builder_output(
        {"title": title, "tagline": tagline, "items": candidate_items},
        template=normalized_template,
    )
    return {
        "template": normalized_template,
        **validated,
    }


def export_file(filename: str, content: Any, fmt: str | None = None) -> dict[str, Any]:
    """Safely export a file (md/txt/json/csv) inside the memory directory."""
    if not isinstance(filename, str) or not filename.strip():
        raise ValueError("export_file requires a non-empty string 'filename'.")
    cleaned = filename.strip()
    if "/" in cleaned or "\\" in cleaned or ".." in cleaned or Path(cleaned).is_absolute():
        raise ValueError("Invalid filename: path traversal is not allowed.")
    if Path(cleaned).name != cleaned:
        raise ValueError("Invalid filename: subdirectories are not allowed.")
    allowed = {"md", "txt", "json", "csv"}
    ext = (fmt.strip().lower().lstrip(".") if isinstance(fmt, str) and fmt.strip() else Path(cleaned).suffix.lower().lstrip("."))
    if ext not in allowed:
        raise ValueError(f"Unsupported format {ext!r}. Allowed: {', '.join(sorted(allowed))}.")
    if not cleaned.lower().endswith(f".{ext}"):
        cleaned = f"{cleaned}.{ext}"
    export_dir = (_get_memory_dir() / "exports").resolve()
    export_dir.mkdir(parents=True, exist_ok=True)
    target = (export_dir / cleaned).resolve()
    if target.parent != export_dir:
        raise ValueError("Invalid filename: resolved path escapes memory directory.")
    if ext == "json":
        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, indent=2)
    elif ext == "csv":
        if isinstance(content, str):
            text = content
        else:
            import csv
            import io
            buf = io.StringIO()
            writer = csv.writer(buf)
            if isinstance(content, list) and content and isinstance(content[0], dict):
                keys = list(content[0].keys())
                writer.writerow(keys)
                for row in content:
                    writer.writerow([row.get(k, "") for k in keys])
            elif isinstance(content, list):
                for row in content:
                    writer.writerow(row if isinstance(row, (list, tuple)) else [row])
            else:
                writer.writerow([content])
            text = buf.getvalue()
    else:
        text = str(content)
    target.write_text(text, encoding="utf-8")
    return {"exported": True, "path": str(target), "filename": target.name, "format": ext, "size_bytes": target.stat().st_size}


def delegate_thread(role: str, task: str, context: str = "") -> dict[str, Any]:
    """Queue a delegated sub-agent task in delegated_threads.jsonl with UTC timestamp."""
    if not isinstance(role, str) or not role.strip():
        raise ValueError("delegate_thread requires a non-empty string 'role'.")
    if not isinstance(task, str) or not task.strip():
        raise ValueError("delegate_thread requires a non-empty string 'task'.")
    if not isinstance(context, str):
        raise ValueError("delegate_thread requires 'context' to be a string.")
    file_path = _get_memory_dir() / "delegated_threads.jsonl"
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "role": role.strip(),
        "task": task.strip(),
        "context": context.strip(),
        "status": "queued",
    }
    with file_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return {"queued": True, "path": str(file_path), "thread": record}


def ground_cite(text: str, sources: list[dict[str, Any] | str]) -> dict[str, Any]:
    """Ground text with validated citation references (URL structure check)."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("ground_cite requires a non-empty string 'text'.")
    if not isinstance(sources, list) or not sources:
        raise ValueError("ground_cite requires a non-empty list 'sources'.")
    validated: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    for idx, src in enumerate(sources, start=1):
        if isinstance(src, str):
            raw_url, title = src.strip(), ""
        elif isinstance(src, dict):
            raw_url = str(src.get("url", "")).strip()
            title = str(src.get("title", "")).strip()
        else:
            invalid.append({"index": idx, "source": src, "reason": "Source must be a URL string or dict."})
            continue
        parsed = urllib.parse.urlparse(raw_url)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            entry = {"index": idx, "url": raw_url, "title": title, "domain": parsed.netloc, "valid": True}
            validated.append(entry)
        else:
            invalid.append({"index": idx, "url": raw_url, "reason": "URL must use http/https with a valid host."})
    citations = " ".join(f"[{s['index']}]" for s in validated)
    cited_text = f"{text.strip()} {citations}".strip() if citations else text.strip()
    return {
        "grounded": len(invalid) == 0 and len(validated) > 0,
        "text": text.strip(),
        "cited_text": cited_text,
        "source_count": len(sources),
        "valid_count": len(validated),
        "sources": validated,
        "invalid_sources": invalid,
    }


def arabic_check(text: str) -> dict[str, Any]:
    """Offline basic Arabic spell and grammar check (spaces, punctuation, hamza, ila confusion)."""
    if not isinstance(text, str):
        raise ValueError("arabic_check requires a string 'text'.")
    issues: list[dict[str, Any]] = []
    for m in re.finditer(r"[ \t]{2,}", text):
        issues.append({"type": "duplicate_space", "span": [m.start(), m.end()], "found": m.group(0), "suggestion": " "})
    for m in re.finditer(r"[ \t]+([,\u060c;\u061b:\u061f!.])", text):
        issues.append({"type": "punctuation_space_before", "span": [m.start(), m.end()], "found": m.group(0), "suggestion": m.group(1)})
    for m in re.finditer(r"([,\u060c;\u061b:\u061f!])([^\s\d\"'\)\]])", text):
        issues.append({"type": "punctuation_space_after", "span": [m.start(), m.end()], "found": m.group(0), "suggestion": f"{m.group(1)} {m.group(2)}"})
    hamza_map = {
        "\u0627\u0644\u0649": "\u0625\u0644\u0649",
        "\u0627\u0630\u0627": "\u0625\u0630\u0627",
        "\u0627\u0648": "\u0623\u0648",
        "\u0627\u064a\u0636\u0627": "\u0623\u064a\u0636\u0627",
        "\u0627\u0646\u0634\u0627\u0621": "\u0625\u0646\u0634\u0627\u0621",
        "\u0627\u0643\u062b\u0631": "\u0623\u0643\u062b\u0631",
        "\u0627\u0644\u0627": "\u0625\u0644\u0627",
        "\u0627\u0646\u062a": "\u0623\u0646\u062a",
        "\u0627\u0646\u0627": "\u0623\u0646\u0627",
        "\u0627\u062d\u062f": "\u0623\u062d\u062f",
    }
    for m in re.finditer(r"[\u0621-\u064a]+", text):
        word = m.group(0)
        if word in hamza_map:
            issues.append({"type": "hamza", "span": [m.start(), m.end()], "found": word, "suggestion": hamza_map[word]})
    # Common ila (to) vs illa (except) confusion patterns
    prep_verbs = r"(?:\u0630\u0647\u0628|\u0648\u0635\u0644|\u0639\u0627\u062f|\u0627\u0646\u062a\u0642\u0644|\u0623\u0634\u0627\u0631|\u064a\u0624\u062f\u064a|\u064a\u0647\u062f\u0641|\u0623\u0631\u0633\u0644|\u0623\u0636\u0627\u0641)"
    for m in re.finditer(rf"({prep_verbs})\s+(\u0625\u0644\u0627)\b", text):
        issues.append({"type": "ila_confusion", "span": [m.start(), m.end()], "found": m.group(0), "suggestion": f"{m.group(1)} \u0625\u0644\u0649"})
    for m in re.finditer(r"(\u0644\u0627|\u0645\u0627|\u063a\u064a\u0631)\s+[\u0621-\u064a]+\s+(\u0625\u0644\u0649)\s+(?:\u0627\u0644\u0644\u0647|\u0648\u0627\u062d\u062f|\u0642\u0644\u064a\u0644)", text):
        issues.append({"type": "ila_confusion", "span": [m.start(), m.end()], "found": m.group(0), "suggestion": m.group(0).replace("\u0625\u0644\u0649", "\u0625\u0644\u0627", 1)})
    return {"ok": len(issues) == 0, "issue_count": len(issues), "issues": issues}


def _tool_browser_session(args: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    from onecore.v3.browser_agent import handle_browser_tool_call

    payload = dict(args) if isinstance(args, dict) else {}
    payload.update(kwargs)
    return handle_browser_tool_call(payload)


def _tool_request_user_takeover(args: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    from onecore.v3.browser_agent import handle_browser_tool_call

    payload = dict(args) if isinstance(args, dict) else {}
    payload.update(kwargs)
    payload["action"] = "request_user_takeover"
    return handle_browser_tool_call(payload)


TOOL_REGISTRY: dict[str, Callable[..., Any]] = {
    "math_eval": math_eval,
    "json_extract": json_extract,
    "text_stats": text_stats,
    "current_datetime": current_datetime,
    "web_search": web_search,
"knowledge_save": knowledge_save,
"knowledge_recall": knowledge_recall,
"environment_status": environment_status,
"request_capability": request_capability,
    "app_scaffold": app_scaffold,
    "export_file": export_file,
    "delegate_thread": delegate_thread,
    "arabic_check": arabic_check,
    "ground_cite": ground_cite,
    "browser_session": _tool_browser_session,
    "request_user_takeover": _tool_request_user_takeover,
}


def execute_tool_call(call: dict[str, Any] | str) -> dict[str, Any]:
    """Execute an allowlisted tool call safely and return a structured result."""
    tool_name: str | None = None
    try:
        parsed = parse_tool_call(call) if isinstance(call, str) else call
        if not isinstance(parsed, dict):
            raise ValueError("Tool call must be a dict or JSON string.")

        tool_name = parsed.get("tool") or parsed.get("name")
        if not isinstance(tool_name, str) or not tool_name.strip():
            raise ValueError("Tool call must specify a valid tool name.")
        tool_name = tool_name.strip()

        if tool_name not in ALLOWED_TOOLS or tool_name not in TOOL_REGISTRY:
            raise PermissionError(f"Tool {tool_name!r} is not in the allowlist.")

        raw_args = parsed.get("arguments")
        if raw_args is None:
            raw_args = parsed.get("args")
        if raw_args is None:
            raw_args = {}
        if not isinstance(raw_args, dict):
            raise ValueError("Tool call arguments must be a dictionary.")

        result = TOOL_REGISTRY[tool_name](**raw_args)
        return {
            "ok": True,
            "tool": tool_name,
            "result": result,
            "error": None,
        }
    except Exception as exc:
        return {
            "ok": False,
            "tool": tool_name,
            "result": None,
            "error": str(exc),
        }


def load_tool_behavior_threshold(thresholds_path: Path | str | None = None) -> float:
    """Load tool_behavior_regression_floor from promotion-thresholds.json."""
    candidate_path = (
        Path(thresholds_path)
        if thresholds_path is not None
        else Path(__file__).resolve().parents[3] / "configs" / "promotion-thresholds.json"
    )
    if not candidate_path.is_file():
        return _DEFAULT_THRESHOLD
    data = json.loads(candidate_path.read_text(encoding="utf-8"))
    thresholds = data.get("thresholds", {})
    value = thresholds.get("tool_behavior_regression_floor", _DEFAULT_THRESHOLD)
    return float(value)


def _normalize_workflows(steps: Sequence[Any]) -> list[list[Any]]:
    if not steps:
        return []
    first = steps[0]
    if isinstance(first, (list, tuple)):
        return [list(item) for item in steps]
    if isinstance(first, dict) and ("steps" in first or "calls" in first):
        workflows: list[list[Any]] = []
        for item in steps:
            seq = item.get("steps") if "steps" in item else item.get("calls")
            workflows.append(list(seq) if isinstance(seq, Sequence) and not isinstance(seq, str) else [])
        return workflows
    if isinstance(first, dict) and ("step1" in first and "step2" in first):
        return [[item["step1"], item["step2"]] for item in steps]
    if len(steps) == 2:
        return [list(steps)]
    return [list(steps[i : i + 2]) for i in range(0, len(steps), 2)]

def _resolve_step_references(value: Any, context: dict[str, Any] | None, step_results: Sequence[dict[str, Any]] | None) -> Any:
    if isinstance(value, dict):
        return {k: _resolve_step_references(v, context, step_results) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_step_references(item, context, step_results) for item in value]
    if isinstance(value, str):
        if value == "$context":
            return dict(context) if context is not None else {}
        if step_results:
            exact_match = re.fullmatch(r"\$step(\d+)\.result", value)
            if exact_match:
                step_idx = int(exact_match.group(1)) - 1
                if 0 <= step_idx < len(step_results):
                    return step_results[step_idx].get("result")
            def _replace_step_ref(match: re.Match[str]) -> str:
                step_idx = int(match.group(1)) - 1
                if 0 <= step_idx < len(step_results):
                    res = step_results[step_idx].get("result")
                    return json.dumps(res) if isinstance(res, (dict, list)) else str(res)
                return match.group(0)
            return re.sub(r"\$step(\d+)\.result", _replace_step_ref, value)
    return value
    
def _run_step(step: Any, context: dict[str, Any] | None = None, step_results: Sequence[dict[str, Any]] | None = None) -> dict[str, Any]:
    if isinstance(step, dict) and "ok" in step and "tool" not in step and "name" not in step:
        return {
            "ok": bool(step["ok"]),
            "tool": step.get("tool"),
            "result": step.get("result"),
            "error": step.get("error"),
        }
    if context and isinstance(step, dict):
        step = {**step, "context": {**context, **step["context"]}} if isinstance(step.get("context"), dict) else {**step, "context": dict(context)}
    if isinstance(step, dict):
        step = dict(step)
        if "arguments" in step:
            step["arguments"] = _resolve_step_references(step["arguments"], context, step_results)
        elif "args" in step:
            step["args"] = _resolve_step_references(step["args"], context, step_results)
    return execute_tool_call(step)


def evaluate_two_step_workflow(
    steps: Sequence[Any],
    thresholds_path: Path | str | None = None,
    initial_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate two-step tool-behavior success rate against promotion-thresholds.json."""
    workflows = _normalize_workflows(steps)
    threshold = load_tool_behavior_threshold(thresholds_path=thresholds_path)

    details: list[dict[str, Any]] = []
    successful_workflows = 0
    final_result: Any = None
    for idx, workflow in enumerate(workflows):
        if len(workflow) != 2:
            details.append(
                {
                    "workflow_index": idx,
                    "ok": False,
                    "error": f"Expected exactly 2 steps, got {len(workflow)}.",
                    "step_results": [],
                }
            )
            continue

        
        workflow_context = dict(initial_context) if initial_context is not None else None
        first_result = _run_step(workflow[0], context=workflow_context)
        if workflow_context is not None and first_result.get("ok") and isinstance(first_result.get("result"), dict):
            workflow_context.update(first_result["result"])
        second_result = _run_step(workflow[1], context=workflow_context, step_results=[first_result])
        final_result = second_result.get("result")
        step_results = [first_result, second_result]
        workflow_ok = all(res["ok"] for res in step_results)
        if workflow_ok:
            successful_workflows += 1
        details.append(
            {
                "workflow_index": idx,
                "ok": workflow_ok,
                "error": None if workflow_ok else "One or more workflow steps failed.",
                "step_results": step_results,
            }
        )

    total_workflows = len(workflows)
    success_rate = (successful_workflows / total_workflows) if total_workflows > 0 else 0.0
    return {
        "total_workflows": total_workflows,
        "successful_workflows": successful_workflows,
        "success_rate": success_rate,
        "threshold": threshold,
        "threshold_key": "tool_behavior_regression_floor",
        "passed": total_workflows > 0 and success_rate >= threshold,
        "ok": total_workflows > 0 and successful_workflows == total_workflows and success_rate >= threshold,
        "final_result": final_result,
        "details": details,
    }


def execute_multi_step_workflow(
    steps: Sequence[Any],
    initial_context: dict[str, Any] | None = None,
    max_steps: int = 8,
) -> dict[str, Any]:
    """Execute a multi-step agent workflow (1..max_steps) with context and step-result passing."""
    if max_steps < 1:
        raise ValueError("max_steps must be at least 1.")

    workflow_context: dict[str, Any] = dict(initial_context) if initial_context is not None else {}
    if not isinstance(steps, Sequence) or isinstance(steps, (str, bytes)):
        return {
            "ok": False,
            "total_steps": 0,
            "completed_steps": 0,
            "final_result": None,
            "step_results": [],
            "trace": [],
            "context": workflow_context,
            "error": "steps must be a sequence of tool call steps.",
        }

    step_list = list(steps)
    if not step_list or len(step_list) > max_steps:
        return {
            "ok": False,
            "total_steps": len(step_list),
            "completed_steps": 0,
            "final_result": None,
            "step_results": [],
            "trace": [],
            "context": workflow_context,
            "error": f"Expected between 1 and {max_steps} steps, got {len(step_list)}.",
        }

    step_results: list[dict[str, Any]] = []
    trace: list[dict[str, Any]] = []
    for idx, raw_step in enumerate(step_list, start=1):
        step_obj = parse_tool_call(raw_step) if isinstance(raw_step, str) else raw_step
        res = _run_step(step_obj, context=workflow_context, step_results=step_results)
        step_results.append(res)
        trace.append(
            {
                "step_index": idx,
                "tool": res.get("tool"),
                "ok": bool(res.get("ok")),
                "result": res.get("result"),
                "error": res.get("error"),
            }
        )
        if not res.get("ok"):
            return {
                "ok": False,
                "total_steps": len(step_list),
                "completed_steps": len(step_results),
                "final_result": None,
                "step_results": step_results,
                "trace": trace,
                "context": workflow_context,
                "error": res.get("error") or f"Step {idx} failed.",
            }
        if isinstance(res.get("result"), dict):
            workflow_context.update(res["result"])

    return {
        "ok": True,
        "total_steps": len(step_list),
        "completed_steps": len(step_results),
        "final_result": step_results[-1].get("result"),
        "step_results": step_results,
        "trace": trace,
        "context": workflow_context,
        "error": None,
    }
