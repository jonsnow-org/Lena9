"""Authenticated CPU HTTP service for a trained, hash-pinned OneCore V3 checkpoint.

The service refuses step-zero checkpoints. It does not expose tools, execute
model output, or fall back to another model.
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping

from .inference import OneCoreV3Inference
from .app_builder import AppBuilderOutputError, build_app_config


MAX_BODY_BYTES = 32 * 1024
MAX_PROMPT_CHARS = 3000
MAX_NEW_TOKENS = 256


def validate_generate_payload(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("request JSON must be an object")
    prompt = value.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError(f"prompt must contain 1-{MAX_PROMPT_CHARS} characters")
    max_new_tokens = value.get("max_new_tokens", 128)
    if isinstance(max_new_tokens, bool) or not isinstance(max_new_tokens, int) or not 1 <= max_new_tokens <= MAX_NEW_TOKENS:
        raise ValueError(f"max_new_tokens must be an integer from 1 to {MAX_NEW_TOKENS}")
    temperature = value.get("temperature", 0.0)
    if isinstance(temperature, bool) or not isinstance(temperature, (int, float)) or not 0.0 <= float(temperature) <= 2.0:
        raise ValueError("temperature must be a number in [0, 2]")
    top_k = value.get("top_k", 40)
    if isinstance(top_k, bool) or not isinstance(top_k, int) or not 1 <= top_k <= 128:
        raise ValueError("top_k must be an integer in [1, 128]")
    seed = value.get("seed")
    if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int)):
        raise ValueError("seed must be an integer when supplied")
    return {
        "prompt": prompt.strip(),
        "max_new_tokens": max_new_tokens,
        "temperature": float(temperature),
        "top_k": top_k,
        "seed": seed,
    }


def generate_response(runtime: OneCoreV3Inference, value: Any) -> dict[str, Any]:
    request = validate_generate_payload(value)
    if runtime.global_step < 1:
        raise RuntimeError("refusing generation from an untrained OneCore checkpoint")
    text = runtime.generate_text(
        request["prompt"],
        max_new_tokens=request["max_new_tokens"],
        temperature=request["temperature"],
        top_k=request["top_k"],
        seed=request["seed"],
    )
    return {
        "model": "onecore-v3",
        "text": text,
        "checkpoint_sha256": runtime.checkpoint_sha256,
        "global_step": runtime.global_step,
        "quality_certified": False,
    }


class _OneCoreHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, runtime, api_token: str):
        super().__init__(address, handler)
        self.runtime = runtime
        self.api_token = api_token
        self.inference_lock = threading.Lock()


class _Handler(BaseHTTPRequestHandler):
    server: _OneCoreHttpServer

    def log_message(self, format: str, *args: Any) -> None:
        # Do not log prompts, bearer tokens or generated text.
        super().log_message(format, *args)

    def _reply(self, status: int, value: Mapping[str, Any]) -> None:
        body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path != "/healthz":
            self._reply(404, {"error": "not_found"})
            return
        runtime = self.server.runtime
        self._reply(200, {
            "ready": runtime.global_step >= 1,
            "model": "onecore-v3",
            "global_step": runtime.global_step,
            "checkpoint_sha256": runtime.checkpoint_sha256,
            "quality_certified": False,
        })

    def do_POST(self) -> None:
        if self.path not in {"/v1/generate", "/v1/build-app"}:
            self._reply(404, {"error": "not_found"})
            return
        authorization = self.headers.get("Authorization", "")
        expected = f"Bearer {self.server.api_token}"
        if not hmac.compare_digest(authorization.encode("utf-8"), expected.encode("utf-8")):
            self._reply(401, {"error": "unauthorized"})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._reply(400, {"error": "invalid_content_length"})
            return
        if size < 1 or size > MAX_BODY_BYTES:
            self._reply(413, {"error": "request_too_large"})
            return
        try:
            raw = self.rfile.read(size)
            payload = json.loads(raw.decode("utf-8"))
            with self.server.inference_lock:
                if self.path == "/v1/build-app":
                    result = build_app_config(self.server.runtime, payload)
                else:
                    result = generate_response(self.server.runtime, payload)
            self._reply(200, result)
        except AppBuilderOutputError as exc:
            self._reply(502, {"error": "invalid_model_output", "detail": str(exc)[:240]})
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            self._reply(400, {"error": "invalid_request", "detail": str(exc)[:240]})
        except RuntimeError as exc:
            self._reply(503, {"error": "model_not_ready", "detail": str(exc)[:240]})
        except Exception:
            self._reply(500, {"error": "inference_failed"})

    def _method_not_allowed(self) -> None:
        self._reply(405, {"error": "method_not_allowed"})

    do_PUT = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_DELETE = _method_not_allowed


def serve(
    *,
    checkpoint_path: str,
    checkpoint_sha256: str,
    api_token: str,
    host: str = "0.0.0.0",
    port: int = 8787,
) -> None:
    if not api_token or len(api_token) < 32:
        raise ValueError("ONECORE_API_TOKEN must contain at least 32 characters")
    runtime = OneCoreV3Inference.from_checkpoint(
        checkpoint_path,
        expected_checkpoint_sha256=checkpoint_sha256,
        device="cpu",
        # allow_untrained intentionally remains False.
    )
    if runtime.global_step < 1:
        raise RuntimeError("OneCore checkpoint is untrained; API startup is blocked")
    server = _OneCoreHttpServer((host, port), _Handler, runtime, api_token)
    print(json.dumps({
        "service": "onecore-v3-inference",
        "host": host,
        "port": port,
        "checkpoint_sha256": runtime.checkpoint_sha256,
        "global_step": runtime.global_step,
        "quality_certified": False,
    }), flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve authenticated OneCore V3 text inference")
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--checkpoint-sha256", required=True)
    parser.add_argument("--host", default=os.environ.get("ONECORE_API_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8787")))
    parser.add_argument("--api-token", default=os.environ.get("ONECORE_API_TOKEN", ""))
    args = parser.parse_args(argv)
    serve(
        checkpoint_path=args.checkpoint,
        checkpoint_sha256=args.checkpoint_sha256,
        api_token=args.api_token,
        host=args.host,
        port=args.port,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
