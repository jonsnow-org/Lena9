"""OneCore-native JSON app-builder capability for the isolated Creator Hub transport."""
from __future__ import annotations

import json
import re
from typing import Any, Mapping
from urllib.parse import urlsplit

from .inference import OneCoreV3Inference

APP_TEMPLATES = frozenset({"store", "booking", "menu", "portfolio", "links", "quiz"})
MAX_DESCRIPTION_CHARS = 1500
MAX_ITEMS = 30
MAX_APP_OUTPUT_TOKENS = 192


class AppBuilderOutputError(ValueError):
    """The model did not return a valid app-builder object."""


def validate_app_builder_request(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise ValueError("request JSON must be an object")
    description = value.get("description")
    template = value.get("template")
    if not isinstance(description, str) or not 5 <= len(description.strip()) <= MAX_DESCRIPTION_CHARS:
        raise ValueError(f"description must contain 5-{MAX_DESCRIPTION_CHARS} characters")
    if not isinstance(template, str) or template not in APP_TEMPLATES:
        raise ValueError("template must be one of: store, booking, menu, portfolio, links, quiz")
    return {"description": description.strip(), "template": template}




def _extract_user_supplied_https_urls(description: str) -> frozenset[str]:
    """Return exact HTTPS URLs present in the user's full description."""
    urls: set[str] = set()
    for match in re.finditer(r"https://[^\s<>{}\[\]\"']+", description, flags=re.IGNORECASE):
        candidate = match.group(0).rstrip(".,;:!?،؛)]}»›")
        if not candidate:
            continue
        parsed = urlsplit(candidate)
        if (
            parsed.scheme.lower() == "https"
            and parsed.hostname
            and parsed.username is None
            and parsed.password is None
        ):
            urls.add(candidate)
    return frozenset(urls)

def _parse_model_json(text: str) -> dict[str, Any]:
    candidate = text.strip()
    if candidate.startswith("```"):
        candidate = candidate.removeprefix("```json").removeprefix("```").strip()
        if candidate.endswith("```"):
            candidate = candidate[:-3].strip()
    try:
        value = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise AppBuilderOutputError("OneCore did not return valid JSON for the app configuration") from exc
    if not isinstance(value, dict):
        raise AppBuilderOutputError("OneCore app configuration must be a JSON object")
    return value


def validate_app_builder_output(
    value: Any,
    *,
    template: str,
    allowed_urls: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise AppBuilderOutputError("OneCore app configuration must be a JSON object")
    allowed_top = {"title", "tagline", "items"}
    if set(value) - allowed_top:
        raise AppBuilderOutputError("OneCore app configuration contains unsupported top-level fields")
    title = value.get("title")
    tagline = value.get("tagline")
    items = value.get("items")
    if not isinstance(title, str) or not 2 <= len(title.strip()) <= 60:
        raise AppBuilderOutputError("OneCore app title must contain 2-60 characters")
    if tagline is not None and (not isinstance(tagline, str) or len(tagline) > 120):
        raise AppBuilderOutputError("OneCore tagline must contain at most 120 characters")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        raise AppBuilderOutputError(f"OneCore must return 1-{MAX_ITEMS} app items")

    safe_items: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise AppBuilderOutputError(f"app item {index} must be an object")
        allowed_item = {"title", "desc", "price", "url", "options", "answer"}
        if set(item) - allowed_item:
            raise AppBuilderOutputError(f"app item {index} contains unsupported fields")
        name = item.get("title")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
            raise AppBuilderOutputError(f"app item {index} title is invalid")
        safe: dict[str, Any] = {"title": name.strip()}
        for key, max_len in (("desc", 240), ("price", 20)):
            raw = item.get(key)
            if raw is not None:
                if not isinstance(raw, str) or len(raw) > max_len:
                    raise AppBuilderOutputError(f"app item {index} {key} is invalid")
                if raw.strip():
                    safe[key] = raw.strip()
        url = item.get("url")
        if url is not None:
            if not isinstance(url, str) or len(url) > 500:
                raise AppBuilderOutputError(f"app item {index} URL is invalid")
            parsed = urlsplit(url.strip())
            if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
                raise AppBuilderOutputError(f"app item {index} URL must be a safe HTTPS URL")
            supplied_url = url.strip()
            if allowed_urls is not None and supplied_url not in allowed_urls:
                raise AppBuilderOutputError(f"app item {index} URL was not supplied by the user")
            safe["url"] = supplied_url
        if template == "links" and "url" not in safe:
            raise AppBuilderOutputError(f"app item {index} requires a valid HTTPS URL")
        if template == "quiz":
            options = item.get("options")
            answer = item.get("answer")
            if (
                not isinstance(options, list)
                or not 2 <= len(options) <= 4
                or any(not isinstance(option, str) or not option.strip() or len(option) > 60 for option in options)
                or isinstance(answer, bool)
                or not isinstance(answer, int)
                or not 0 <= answer < len(options)
            ):
                raise AppBuilderOutputError(f"quiz item {index} requires 2-4 options and a valid answer index")
            safe["options"] = [option.strip() for option in options]
            safe["answer"] = answer
        elif "options" in item or "answer" in item:
            raise AppBuilderOutputError(f"app item {index} may use options/answer only in quiz templates")
        safe_items.append(safe)

    result: dict[str, Any] = {"title": title.strip(), "items": safe_items}
    if isinstance(tagline, str) and tagline.strip():
        result["tagline"] = tagline.strip()
    return result


def build_app_config(runtime: OneCoreV3Inference, value: Any) -> dict[str, Any]:
    request = validate_app_builder_request(value)
    if runtime.global_step < 1:
        raise RuntimeError("refusing app generation from an untrained OneCore checkpoint")
    template = request["template"]
    system = (
        "Build a Telegram Mini App config. Return one JSON object only with title, optional tagline, and items. "
        "Use only facts the user supplied; never invent prices, phone numbers, addresses, or links. "
        "Each item has title and optional desc/price. Links use only supplied HTTPS URLs. "
        "Quiz items require 2-4 options and a zero-based answer index. No extra keys. Use concise Arabic. "
        f"Template: {template}."
    )
    prefix = f"{system}\n\nUser app description:\n"
    suffix = "\n\nJSON:"
    context_limit = int(runtime.config.max_sequence_length)
    fixed_tokens = len(runtime.tokenizer.encode(prefix + suffix, add_special_tokens=False).ids) + 1
    available_description_tokens = context_limit - fixed_tokens - MAX_APP_OUTPUT_TOKENS
    if available_description_tokens < 8:
        raise RuntimeError("OneCore context is too small for the Creator Hub JSON task")
    full_description_ids = runtime.tokenizer.encode(
        request["description"], add_special_tokens=False
    ).ids
    description_ids = full_description_ids[:available_description_tokens]
    description_text = runtime.tokenizer.decode(description_ids)
    prompt = f"{prefix}{description_text}{suffix}"
    prompt_tokens = len(runtime.tokenizer.encode(prompt, add_special_tokens=False).ids) + 1
    while prompt_tokens + MAX_APP_OUTPUT_TOKENS > context_limit and description_ids:
        description_ids = description_ids[:-8]
        description_text = runtime.tokenizer.decode(description_ids)
        prompt = f"{prefix}{description_text}{suffix}"
        prompt_tokens = len(runtime.tokenizer.encode(prompt, add_special_tokens=False).ids) + 1
    if prompt_tokens + MAX_APP_OUTPUT_TOKENS > context_limit:
        raise RuntimeError("could not fit Creator Hub instructions and output reserve in OneCore context")
    generated = runtime.generate_text(
        prompt,
        max_new_tokens=MAX_APP_OUTPUT_TOKENS,
        temperature=0.0,
        top_k=1,
        max_context_tokens=context_limit,
    )
    parsed = _parse_model_json(generated)
    config = validate_app_builder_output(
        parsed,
        template=template,
        allowed_urls=_extract_user_supplied_https_urls(request["description"]),
    )
    return {
        "model": "onecore-v3",
        "template": template,
        "config": config,
        "checkpoint_sha256": runtime.checkpoint_sha256,
        "global_step": runtime.global_step,
        "quality_certified": False,
        "description_truncated": len(description_ids) < len(full_description_ids),
    }
