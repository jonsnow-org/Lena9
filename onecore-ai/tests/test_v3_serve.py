import pytest

from onecore.v3.serve import generate_response, validate_generate_payload


class FakeRuntime:
    global_step = 5
    checkpoint_sha256 = "a" * 64

    def __init__(self):
        self.calls = []

    def generate_text(self, prompt, **kwargs):
        self.calls.append((prompt, kwargs))
        return "مرحبا"

def test_onecore_service_validates_and_generates_only_from_trained_runtime():
    runtime = FakeRuntime()
    result = generate_response(runtime, {
        "prompt": "  مرحبا  ",
        "max_new_tokens": 12,
        "temperature": 0.0,
        "top_k": 20,
    })
    assert result == {
        "model": "onecore-v3",
        "text": "مرحبا",
        "checkpoint_sha256": "a" * 64,
        "global_step": 5,
        "quality_certified": False,
    }
    assert runtime.calls[0][0] == "مرحبا"
    assert runtime.calls[0][1]["max_new_tokens"] == 12

def test_onecore_service_rejects_untrained_runtime():
    class UntrainedRuntime(FakeRuntime):
        global_step = 0
    with pytest.raises(RuntimeError, match="untrained"):
        generate_response(UntrainedRuntime(), {"prompt": "اختبار"})

@pytest.mark.parametrize("payload", [
    None,
    {},
    {"prompt": " "},
    {"prompt": "a" * 3001},
    {"prompt": "hello", "max_new_tokens": 0},
    {"prompt": "hello", "max_new_tokens": 257},
    {"prompt": "hello", "temperature": 2.1},
    {"prompt": "hello", "temperature": True},
    {"prompt": "hello", "top_k": 0},
    {"prompt": "hello", "seed": False},
])
def test_onecore_service_rejects_invalid_requests(payload):
    with pytest.raises(ValueError):
        validate_generate_payload(payload)
