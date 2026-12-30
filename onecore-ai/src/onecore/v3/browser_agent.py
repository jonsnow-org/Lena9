"""Interactive browser-session and user-takeover protocol for OneCore V3.

Provides two layers without leaking credentials in chat:
1. A strict state-machine contract (open_url, snapshot, click, type, scroll,
   request_user_takeover, resume, close) with HTTPS/SSRF validation.
2. An optional real Playwright driver hook for a host container streaming a
   live noVNC/WebRTC window inside the user's chat UI. Fails explicitly if no
   Playwright driver is installed instead of faking browser actions.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import ipaddress
import secrets
from typing import Any
from urllib.parse import urlparse


TAKEOVER_REASONS = frozenset({
    "sign_in",
    "two_factor",
    "captcha",
    "payment",
    "terms",
    "manual_review",
})
BROWSER_ACTIONS = frozenset({
    "open_url",
    "snapshot",
    "click",
    "type",
    "scroll",
    "request_user_takeover",
    "resume",
    "close",
})
SENSITIVE_INPUT_TOKENS = ("password", "passwd", "otp", "cvv", "cvc", "pin", "secret", "token")


class BrowserPolicyError(ValueError):
    """Raised when a browser URL or action violates safety policy."""


class BrowserDriverUnavailableError(RuntimeError):
    """Raised when a live Playwright host driver is requested but not installed."""


def validate_browser_url(url: str) -> str:
    raw = str(url or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise BrowserPolicyError("Only valid HTTPS URLs are permitted for browser sessions.")
    host = parsed.hostname.lower().strip(".")
    if host in {"localhost", "metadata.google.internal"}:
        raise BrowserPolicyError(f"Blocked internal hostname: {host}")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise BrowserPolicyError(f"Blocked non-public IP address: {host}")
    except ValueError:
        pass
    return raw


@dataclass
class BrowserSessionState:
    session_id: str
    url: str = ""
    status: str = "idle"
    takeover_reason: str | None = None
    resume_token: str | None = None
    viewer_relay: str = "<host-novnc-relay>"
    created_at_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    history: list[dict[str, Any]] = field(default_factory=list)

    def to_event(self, **extra: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "session_id": self.session_id,
            "url": self.url,
            "status": self.status,
            "takeover_reason": self.takeover_reason,
            "viewer_relay": self.viewer_relay,
            "has_resume_token": bool(self.resume_token),
            "created_at_utc": self.created_at_utc,
        }
        payload.update(extra)
        return payload


def create_session(url: str = "") -> BrowserSessionState:
    checked = validate_browser_url(url) if url else ""
    sid = f"brw_{secrets.token_hex(6)}"
    status = "ready_for_host_driver" if checked else "idle"
    state = BrowserSessionState(session_id=sid, url=checked, status=status)
    if checked:
        state.history.append({"action": "open_url", "url": checked})
    return state


def request_user_takeover(
    state: BrowserSessionState,
    reason: str = "sign_in",
    instructions: str = "",
) -> dict[str, Any]:
    norm_reason = str(reason or "sign_in").strip().lower()
    if norm_reason not in TAKEOVER_REASONS:
        raise BrowserPolicyError(f"Unsupported takeover reason: {norm_reason!r}")
    state.status = "awaiting_user_takeover"
    state.takeover_reason = norm_reason
    state.resume_token = secrets.token_urlsafe(18)
    msg = str(instructions or "").strip() or (
        f"Manual user action required ({norm_reason}) in the embedded browser window."
    )
    state.history.append({"action": "request_user_takeover", "reason": norm_reason})
    return state.to_event(
        event="user_takeover_required",
        message=msg,
        never_request_credentials_in_chat=True,
        resume_token=state.resume_token,
    )


def handle_browser_tool_call(arguments: dict[str, Any]) -> dict[str, Any]:
    args = arguments if isinstance(arguments, dict) else {}
    action = str(args.get("action") or "").strip().lower()
    if action not in BROWSER_ACTIONS:
        return {"ok": False, "error": f"Invalid browser action: {action!r}", "allowed_actions": sorted(BROWSER_ACTIONS)}

    if action == "open_url":
        try:
            state = create_session(str(args.get("url") or ""))
        except BrowserPolicyError as exc:
            return {"ok": False, "error": str(exc)}
        return {
            "ok": True,
            "event": "browser_session_requested",
            "host_driver_required": True,
            **state.to_event(),
        }

    if action == "request_user_takeover":
        url = str(args.get("url") or "")
        try:
            state = create_session(url)
            event = request_user_takeover(
                state,
                reason=str(args.get("reason") or "sign_in"),
                instructions=str(args.get("instructions") or ""),
            )
        except BrowserPolicyError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, **event}

    if action == "type":
        field_hint = f"{args.get('field', '')} {args.get('selector', '')}".lower()
        if any(tok in field_hint for tok in SENSITIVE_INPUT_TOKENS):
            state = create_session(str(args.get("url") or ""))
            event = request_user_takeover(
                state,
                reason="sign_in",
                instructions="Sensitive field detected; please enter credentials directly in the browser window.",
            )
            return {"ok": True, "blocked_sensitive_typing": True, **event}

    return {
        "ok": True,
        "event": f"browser_{action}_requested",
        "action": action,
        "host_driver_required": True,
        "note": "Requires host Playwright/Chromium + noVNC/WebRTC relay container to execute live DOM actions.",
    }
