from __future__ import annotations

import glob
import hashlib
import importlib
import inspect
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import torch

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "onecore-ai" / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

try:
    from onecore.v3 import OneCoreV3Config, OneCoreV3Model
except ImportError:
    from onecore.v3 import OneCoreV3 as OneCoreV3Model, V3Config as OneCoreV3Config

from onecore.v3.inference import OneCoreV3Inference
from onecore.v3.quantization import configure_cpu_runtime
from onecore.v3.tool_runtime import execute_tool_call

CHECKPOINT_NAME = "onecore_v3_kaggle_checkpoint.pt"
INFERENCE_CKPT_PATH = Path("/kaggle/working/onecore_v3_inference_checkpoint.pt")


def ensure_gradio():
    try:
        import gradio as gr
        return gr
    except ImportError:
        print("Installing gradio...", flush=True)
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", "gradio"])
        import gradio as gr
        return gr


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def find_highest_checkpoint() -> Path:
    priority_names = ("onecore_v3_sft_best.pt", "onecore_v3_sft_checkpoint.pt", "onecore_v3_kaggle_checkpoint.pt")
    for name in priority_names:
        candidates: list[Path] = []
        for pattern in (f"/kaggle/input/**/{name}", f"/kaggle/working/**/{name}", str(Path("/kaggle/working") / name)):
            for match in glob.glob(pattern, recursive=True):
                p = Path(match)
                if p.is_file() and p not in candidates:
                    candidates.append(p)
        if candidates:
            return max(candidates, key=lambda p: p.stat().st_mtime)
    raise FileNotFoundError(f"Could not locate any of {priority_names} in /kaggle/input/** or /kaggle/working")


def find_tokenizer_file() -> Path:
    patterns = (
        "/kaggle/input/onecore-v3-tokenizer/onecore-v3-tokenizer-run605-vocab32000.json",
        "/kaggle/input/onecore-v3-tokenizer/*.json",
        "/kaggle/input/onecore-v3-tokenizer/**/*.json",
        "/kaggle/input/**/onecore-v3-tokenizer-run605-vocab32000.json",
        "/kaggle/input/**/onecore-v3-tokenizer*.json",
    )
    for pattern in patterns:
        matches = sorted(Path(p) for p in glob.glob(pattern, recursive=True) if Path(p).is_file())
        if matches:
            return matches[0]
    raise FileNotFoundError("Could not locate tokenizer JSON in /kaggle/input/onecore-v3-tokenizer/ or /kaggle/input/**")


def load_inference_engine() -> tuple[OneCoreV3Inference, dict[str, Any]]:
    configure_cpu_runtime()
    ckpt_path = find_highest_checkpoint()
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

    global_step = int(payload.get("global_step") or payload.get("step") or 0)
    tokenizer_path = find_tokenizer_file()
    tokenizer_json = tokenizer_path.read_bytes()
    tokenizer_sha256 = hashlib.sha256(tokenizer_json).hexdigest()
    vocab_size = int(getattr(config, "text_vocab_size", getattr(config, "vocab_size", 32000)))

    INFERENCE_CKPT_PATH.parent.mkdir(parents=True, exist_ok=True)
    inference_payload = {
        "format_version": 1,
        "architecture_family": "onecore-v3",
        "config": config.to_dict(),
        "config_sha256": config.fingerprint,
        "global_step": global_step,
        "tokenizer_json": tokenizer_json,
        "tokenizer_sha256": tokenizer_sha256,
        "tokenizer_vocab_size": vocab_size,
        "model_state_dict": model.state_dict(),
    }
    torch.save(inference_payload, INFERENCE_CKPT_PATH)
    inference_ckpt_sha256 = sha256_file(INFERENCE_CKPT_PATH)

    inference = OneCoreV3Inference.from_checkpoint(
        INFERENCE_CKPT_PATH,
        expected_checkpoint_sha256=inference_ckpt_sha256,
        device="cpu",
        quantize_cpu=True,
        allow_untrained=(global_step == 0),
    )

    info = {
        "global_step": global_step,
        "checkpoint_path": str(ckpt_path),
        "checkpoint_sha256": ckpt_sha256,
        "tokenizer_path": str(tokenizer_path),
        "tokenizer_sha256": tokenizer_sha256,
        "inference_checkpoint_path": str(INFERENCE_CKPT_PATH),
        "inference_checkpoint_sha256": inference_ckpt_sha256,
        "architecture_family": "onecore-v3",
        "vocab_size": vocab_size,
        "device": "cpu",
        "quantize_cpu": True,
    }
    return inference, info


def build_ui(gr, inference: OneCoreV3Inference, info: dict[str, Any]):
    chatbot_params = inspect.signature(gr.Chatbot.__init__).parameters
    supports_messages_type = "type" in chatbot_params
    gradio_major = int(str(getattr(gr, "__version__", "0")).split(".")[0] or 0)
    use_messages_format = supports_messages_type or gradio_major >= 6

    model_info_md = (
        f"### معلومات النموذج | Model Information\n"
        f"- **الخطوة الحالية | Current Step:** `{info['global_step']}`\n"
        f"- **المعمارية | Architecture:** `{info['architecture_family']}` (`device={info['device']}`, `quantize_cpu={info['quantize_cpu']}`)\n"
        f"- **حجم المفردات | Vocab Size:** `{info['vocab_size']}`\n"
        f"- **نقطة التفتيش | Checkpoint:** `{info['checkpoint_path']}`\n"
        f"- **SHA256:** `{info['checkpoint_sha256'][:16]}...`\n"
        f"- **المحوّل اللغوي | Tokenizer:** `{info['tokenizer_path']}`"
    )

    def chat_respond(message, history, max_new_tokens, temperature, repetition_penalty, no_repeat_ngram_size, auto_tools):
        history = list(history or [])
        if not message or not str(message).strip():
            return "", history
        t0 = time.perf_counter()
        prompt = f"User: {str(message).strip()}\nAssistant:"
        tool_trace: list[dict[str, Any]] = []
        use_default_auto = abs(float(temperature) - 0.25) < 1e-6 and abs(float(repetition_penalty) - 1.2) < 1e-6 and int(no_repeat_ngram_size) == 3
        if use_default_auto:
            result = inference.chat_reply(message, auto_tools=bool(auto_tools), max_new_tokens=int(max_new_tokens))
            if isinstance(result, dict):
                reply = str(result.get("reply") or result.get("text") or "")
                tool_trace = list(result.get("tool_trace") or [])
            else:
                reply = str(result)
        elif auto_tools:
            result = inference.generate_with_tools(
                prompt,
                max_new_tokens=int(max_new_tokens),
                temperature=float(temperature),
                top_k=40,
                repetition_penalty=float(repetition_penalty),
                no_repeat_ngram_size=int(no_repeat_ngram_size),
            )
            reply = str(result.get("text", ""))
            tool_trace = list(result.get("tool_trace") or [])
        else:
            reply = inference.generate_text(
                prompt,
                max_new_tokens=int(max_new_tokens),
                temperature=float(temperature),
                top_k=40,
                repetition_penalty=float(repetition_penalty),
                no_repeat_ngram_size=int(no_repeat_ngram_size),
            )
        if "\nUser:" in reply:
            reply = reply.split("\nUser:", 1)[0].rstrip()
        elapsed = time.perf_counter() - t0
        trace_block = ""
        if tool_trace:
            trace_lines = []
            for idx, step in enumerate(tool_trace, start=1):
                if isinstance(step, dict):
                    tool_name = step.get("tool") or step.get("name") or "tool"
                    raw_res = step.get("result") if "result" in step else step.get("output", step)
                    brief = json.dumps(raw_res, ensure_ascii=False) if isinstance(raw_res, (dict, list)) else str(raw_res)
                    brief = brief[:157] + "..." if len(brief) > 160 else brief
                    trace_lines.append(f"- **{idx}. `{tool_name}`**: {brief}")
                else:
                    trace_lines.append(f"- **{idx}.** {str(step)[:160]}")
                trace_block = "\n\n**خطوات استخدام الأدوات | Tool Trace:**\n" + "\n".join(trace_lines)
        formatted_reply = f"{reply}{trace_block}\n\n_(step={info['global_step']} | {elapsed:.2f}s)_"
        if use_messages_format:
            history.append({"role": "user", "content": str(message)})
            history.append({"role": "assistant", "content": formatted_reply})
        else:
            history.append([str(message), formatted_reply])
        return "", history

    def run_math_eval(expression: str) -> str:
        res = execute_tool_call({"tool": "math_eval", "arguments": {"expression": expression}})
        return json.dumps(res, ensure_ascii=False, indent=2)

    def run_text_stats(text: str) -> str:
        res = execute_tool_call({"tool": "text_stats", "arguments": {"text": text}})
        return json.dumps(res, ensure_ascii=False, indent=2)

    def run_multimodal_probe(modality: str) -> dict[str, Any]:
        target_map = {
            "vision": "onecore.v3.vision",
            "audio": "onecore.v3.audio",
            "video": "onecore.v3.video",
        }

        def probe_one(mod_key: str) -> dict[str, Any]:
            module_name = target_map[mod_key]
            loaded_in_checkpoint: Any = "unknown"
            model_obj = getattr(inference, "model", None)
            if model_obj is not None:
                component_attrs = [
                    attr for attr in dir(model_obj)
                    if not attr.startswith("_") and mod_key in attr.lower()
                ]
                if component_attrs:
                    loaded_in_checkpoint = any(getattr(model_obj, attr, None) is not None for attr in component_attrs)
                else:
                    loaded_in_checkpoint = "unknown"

            try:
                mod = importlib.import_module(module_name)
                available_symbols = [name for name in dir(mod) if not name.startswith("_")][:12]
                return {
                    "ok": True,
                    "modality": mod_key,
                    "module": module_name,
                    "available_symbols": available_symbols,
                    "loaded_in_checkpoint": loaded_in_checkpoint,
                    "error": None,
                }
            except Exception as exc:
                return {
                    "ok": False,
                    "modality": mod_key,
                    "module": module_name,
                    "available_symbols": [],
                    "loaded_in_checkpoint": loaded_in_checkpoint,
                    "error": f"{type(exc).__name__}: {exc}",
                }

        selected = (modality or "all").strip().lower()
        if selected == "all":
            results = {key: probe_one(key) for key in ("vision", "audio", "video")}
            return {
                "ok": all(item["ok"] for item in results.values()),
                "modality": "all",
                "results": results,
            }
        if selected not in target_map:
            return {
                "ok": False,
                "modality": selected,
                "module": None,
                "available_symbols": [],
                "loaded_in_checkpoint": "unknown",
                "error": f"Unsupported modality: {selected}",
            }
        return probe_one(selected)

    def run_multimodal_prompt(prompt: str, modality: str) -> tuple[Any, dict[str, Any]]:
        selected = (modality or "image").strip().lower()
        clean_prompt = (prompt or "").strip()
        if selected == "probe_all":
            return None, run_multimodal_probe("all")

        model = getattr(inference, "model", None)

        def _find_codec(attr_names, class_hints):
            if model is None:
                return None, None
            for attr in attr_names:
                obj = getattr(model, attr, None)
                if obj is not None:
                    return attr, obj
            for name, module in model.named_modules():
                cls_name = type(module).__name__
                if any(hint.lower() in cls_name.lower() for hint in class_hints):
                    return name or cls_name, module
            return None, None

        def _codec_methods(codec):
            if codec is None:
                return []
            return sorted(m for m in ("encode", "decode", "forward", "generate", "decode_tokens") if callable(getattr(codec, m, None)))

        if selected == "image":
            codec_name, codec = _find_codec(("image_codec", "vision_codec"), ("VariableResolutionImageCodec", "ImageCodec", "VisionCodec"))
            codec_class = type(codec).__name__ if codec is not None else None
            methods = _codec_methods(codec)
            if codec is None:
                return None, {"ok": False, "modality": "image", "codec_class": None, "methods": [], "prompt": clean_prompt, "shape": None, "error": "No image_codec, vision_codec, or VariableResolutionImageCodec found on inference.model"}
            has_decode = callable(getattr(codec, "decode", None))
            if has_decode and clean_prompt:
                try:
                    import numpy as np
                    tok = getattr(inference, "tokenizer", None)
                    token_ids = None
                    if tok is not None and callable(getattr(tok, "encode", None)):
                        encoded = tok.encode(clean_prompt)
                        token_ids = encoded.ids if hasattr(encoded, "ids") else list(encoded)
                    if token_ids is not None:
                        prompt_tensor = torch.tensor([token_ids], dtype=torch.long)
                        gen_out = None
                        for fn_name in ("generate_image", "text_to_image", "encode_text"):
                            fn = getattr(model, fn_name, None)
                            if callable(fn):
                                with torch.no_grad():
                                    gen_out = fn(prompt_tensor)
                                break
                        if gen_out is not None:
                            with torch.no_grad():
                                decoded = codec.decode(gen_out)
                            if isinstance(decoded, (tuple, list)):
                                decoded = decoded[0]
                            arr = decoded.detach().cpu().float().numpy() if torch.is_tensor(decoded) else np.asarray(decoded, dtype=np.float32)
                            if arr.ndim == 4:
                                arr = arr[0]
                            if arr.ndim == 3 and arr.shape[0] in (1, 3, 4) and arr.shape[-1] not in (1, 3, 4):
                                arr = np.transpose(arr, (1, 2, 0))
                            if arr.ndim == 3 and arr.shape[-1] == 1:
                                arr = np.repeat(arr, 3, axis=-1)
                            if arr.ndim == 3 and arr.shape[-1] == 4:
                                arr = arr[..., :3]
                            if arr.max() <= 1.0 and arr.min() >= 0.0:
                                arr = arr * 255.0
                            elif arr.min() < 0.0:
                                arr = (arr + 1.0) * 127.5
                            img_u8 = np.clip(arr, 0, 255).astype(np.uint8)
                            return img_u8, {"ok": True, "modality": "image", "codec_name": codec_name, "codec_class": codec_class, "methods": methods, "prompt": clean_prompt, "shape": list(img_u8.shape), "note": "Decoded image tensor from live model codec."}
                except Exception as exc:
                    return None, {"ok": False, "modality": "image", "codec_name": codec_name, "codec_class": codec_class, "methods": methods, "prompt": clean_prompt, "shape": None, "error": f"{type(exc).__name__}: {exc}"}
            missing = []
            if not has_decode:
                missing.append("codec.decode method")
            if not clean_prompt:
                missing.append("non-empty prompt")
            if has_decode and clean_prompt:
                missing.append("direct text-to-image/latent bridge method on inference.model")
            return None, {"ok": False, "modality": "image", "codec_name": codec_name, "codec_class": codec_class, "methods": methods, "prompt": clean_prompt, "shape": None, "note": f"Direct text-to-image decoding is not yet wired. Missing: {', '.join(missing)}."}

        if selected in ("audio", "video"):
            probe = run_multimodal_probe(selected)
            if selected == "audio":
                codec_name, codec = _find_codec(("audio_codec",), ("NeuralAudioCodec", "AudioCodec"))
            else:
                codec_name, codec = _find_codec(("video_codec",), ("TemporalVideoCodec", "VideoCodec"))
            return None, {**(probe if isinstance(probe, dict) else {"probe": probe}), "prompt": clean_prompt, "codec_name": codec_name, "codec_class": type(codec).__name__ if codec is not None else None, "codec_methods": _codec_methods(codec)}

        return None, {"ok": False, "modality": selected, "prompt": clean_prompt, "error": f"Unsupported modality: {selected}"}

    with gr.Blocks(title="OneCore V3 Chat | محادثة OneCore V3") as demo:
        gr.Markdown("# OneCore V3 Chat | واجهة محادثة OneCore V3")
        gr.Markdown(model_info_md)

        with gr.Tabs():
            with gr.Tab("المحادثة | Chat"):
                with gr.Row():
                    with gr.Column(scale=3):
                        chatbot = gr.Chatbot(label="المحادثة | Conversation", height=420, **({"type": "messages"} if supports_messages_type else {}))
                        msg_box = gr.Textbox(
                            label="رسالتك | Your Message",
                            placeholder="اكتب رسالتك بالعربية أو الإنجليزية... | Type your message in Arabic or English...",
                            lines=2,
                        )
                        with gr.Row():
                            send_btn = gr.Button("إرسال | Send", variant="primary")
                            clear_btn = gr.Button("مسح | Clear")
                    with gr.Column(scale=1):
                        with gr.Accordion("إعدادات متقدمة (اختياري) | Advanced Settings", open=False):
                            max_new_tokens = gr.Slider(16, 256, value=64, step=8, label="max_new_tokens")
                            temperature = gr.Slider(0.0, 1.5, value=0.25, step=0.05, label="temperature")
                            repetition_penalty = gr.Slider(1.0, 2.0, value=1.2, step=0.05, label="repetition_penalty")
                            no_repeat_ngram_size = gr.Slider(0, 6, value=3, step=1, label="no_repeat_ngram_size")
                        auto_tools = gr.Checkbox(value=True, label="تفعيل الأدوات تلقائياً | Auto Tools")

                inputs = [msg_box, chatbot, max_new_tokens, temperature, repetition_penalty, no_repeat_ngram_size, auto_tools]
                outputs = [msg_box, chatbot]
                send_btn.click(chat_respond, inputs=inputs, outputs=outputs)
                msg_box.submit(chat_respond, inputs=inputs, outputs=outputs)
                clear_btn.click(lambda: ("", []), outputs=outputs)

            with gr.Tab("اختبار الأدوات | Tools Test"):
                with gr.Row():
                    with gr.Column():
                        gr.Markdown("### أداة الحساب | `math_eval`")
                        math_expr = gr.Textbox(label="التعبير الرياضي | Expression", placeholder="27 * 14 + 58")
                        math_btn = gr.Button("تنفيذ math_eval | Run math_eval")
                        math_out = gr.Code(label="النتيجة | Result", language="json")
                        math_btn.click(run_math_eval, inputs=[math_expr], outputs=[math_out])

                    with gr.Column():
                        gr.Markdown("### إحصائيات النص | `text_stats`")
                        stats_text = gr.Textbox(label="النص | Text", placeholder="أدخل نصاً هنا... | Enter text here...", lines=3)
                        stats_btn = gr.Button("تنفيذ text_stats | Run text_stats")
                        stats_out = gr.Code(label="النتيجة | Result", language="json")
                        stats_btn.click(run_text_stats, inputs=[stats_text], outputs=[stats_out])

            with gr.Tab("اختبار الوسائط | Multimodal Test"):
                gr.Markdown(
                    "يختبر هذا الفحص جاهزية وحدات `vision` و`audio` و`video` الفعلية داخل النموذج (`OneCore V3`)."
                )
                mm_prompt = gr.Textbox(label="وصف الصورة / الطلب | Prompt", placeholder="مثال: أرنب أبيض | A white rabbit", lines=2)
                mm_modality = gr.Dropdown(choices=["image", "audio", "video", "probe_all"], value="image", label="الوسيط | Modality")
                mm_btn = gr.Button("اختبار / توليد الوسيط | Run Multimodal Test")
                mm_img = gr.Image(label="الصورة الناتجة من الكودك | Decoded Image Output", type="numpy")
                mm_out = gr.JSON(label="تفاصيل التنفيذ | Result")
                mm_btn.click(fn=run_multimodal_prompt, inputs=[mm_prompt, mm_modality], outputs=[mm_img, mm_out])

    return demo


def main() -> None:
    gr = ensure_gradio()
    inference, info = load_inference_engine()
    print(f"Loaded OneCore V3 inference (step={info['global_step']}, ckpt={info['checkpoint_path']})", flush=True)
    demo = build_ui(gr, inference, info)
    launch_result = demo.launch(share=True, prevent_thread_lock=True, server_name="0.0.0.0")
    local_url = launch_result[1] if isinstance(launch_result, tuple) and len(launch_result) > 1 else None
    share_url = launch_result[2] if isinstance(launch_result, tuple) and len(launch_result) > 2 else None
    print("=" * 60, flush=True)
    print(f"GRADIO_LOCAL_URL: {local_url}", flush=True)
    print(f"GRADIO_SHARE_URL: {share_url}", flush=True)
    print("=" * 60, flush=True)
    if hasattr(demo, "block_thread"):
        demo.block_thread()
    else:
        while True:
            time.sleep(60)


if __name__ == "__main__":
    main()
