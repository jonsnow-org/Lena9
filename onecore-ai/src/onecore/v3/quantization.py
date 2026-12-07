from __future__ import annotations

import copy
import io
import time
from typing import Any, Dict

import torch
import torch.nn as nn


def configure_cpu_runtime(threads: int = 4) -> None:
    """Configure PyTorch CPU runtime threads and enable mkldnn if available."""
    torch.set_num_threads(threads)
    if hasattr(torch.backends, "mkldnn") and torch.backends.mkldnn.is_available():
        torch.backends.mkldnn.enabled = True


def quantize_v3_for_cpu(model: nn.Module) -> nn.Module:
    """Return a dynamically INT8-quantized CPU copy of the model without modifying original weights."""
    cpu_model = copy.deepcopy(model).cpu().eval()
    return torch.ao.quantization.quantize_dynamic(
        cpu_model,
        {nn.Linear},
        dtype=torch.qint8,
    )


def _model_size_bytes(model: nn.Module) -> int:
    buffer = io.BytesIO()
    torch.save(model.state_dict(), buffer)
    return buffer.tell()


def benchmark_cpu_quantization(
    model: nn.Module,
    input_ids: torch.Tensor,
    num_runs: int = 10,
) -> Dict[str, Any]:
    """Benchmark model size and inference latency before and after dynamic INT8 quantization."""
    fp32_model = copy.deepcopy(model).cpu().eval()
    quantized_model = quantize_v3_for_cpu(fp32_model)
    cpu_input = input_ids.cpu()

    with torch.no_grad():
        fp32_model(cpu_input)
        t0 = time.perf_counter()
        for _ in range(num_runs):
            fp32_model(cpu_input)
        fp32_latency_ms = ((time.perf_counter() - t0) / max(num_runs, 1)) * 1000.0

        quantized_model(cpu_input)
        t1 = time.perf_counter()
        for _ in range(num_runs):
            quantized_model(cpu_input)
        quantized_latency_ms = ((time.perf_counter() - t1) / max(num_runs, 1)) * 1000.0

    fp32_size_mb = _model_size_bytes(fp32_model) / (1024.0 * 1024.0)
    quantized_size_mb = _model_size_bytes(quantized_model) / (1024.0 * 1024.0)

    return {
        "fp32_size_mb": fp32_size_mb,
        "quantized_size_mb": quantized_size_mb,
        "fp32_latency_ms": fp32_latency_ms,
        "quantized_latency_ms": quantized_latency_ms,
    }
