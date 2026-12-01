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


def test_creator_app_builder_generates_valid_store_config_with_model_provenance():
    from onecore.v3.app_builder import build_app_config

    class FakeTokenizer:
        def encode(self, text, add_special_tokens=False):
            return type("Encoding", (), {"ids": text.split()})()
        def decode(self, ids):
            return " ".join(ids)

    class CreatorRuntime(FakeRuntime):
        config = type("Config", (), {"max_sequence_length": 512})()
        tokenizer = FakeTokenizer()
        def generate_text(self, prompt, **kwargs):
            self.calls.append((prompt, kwargs))
            return '{"title":"متجر ريحان","tagline":"منتجات طبيعية","items":[{"title":"عود","price":"30$"}]}'

    runtime = CreatorRuntime()
    result = build_app_config(runtime, {"template":"store","description":"متجر عطور اسمه ريحان ويبيع عود بسعر 30$"})
    assert result["model"] == "onecore-v3"
    assert result["template"] == "store"
    assert result["config"]["title"] == "متجر ريحان"
    assert result["config"]["items"][0]["price"] == "30$"
    assert result["quality_certified"] is False
    assert result["description_truncated"] is False
    assert runtime.calls[0][1]["max_new_tokens"] == 192


def test_creator_app_builder_refuses_untrained_runtime():
    from onecore.v3.app_builder import build_app_config

    class UntrainedCreatorRuntime(FakeRuntime):
        global_step = 0
        config = type("Config", (), {"max_sequence_length": 512})()

    with pytest.raises(RuntimeError, match="untrained"):
        build_app_config(UntrainedCreatorRuntime(), {"template":"store","description":"متجر عطور اسمه ريحان"})


@pytest.mark.parametrize("case", [
    None,
    {"template":"casino","description":"build a casino"},
    {"template":"store","description":" "},
    {"template":"store","description":"x" * 1501},
])
def test_creator_app_builder_rejects_invalid_requests(case):
    from onecore.v3.app_builder import validate_app_builder_request
    with pytest.raises(ValueError):
        validate_app_builder_request(case)


@pytest.mark.parametrize("template,payload", [
    ("store", {"title":"X","items":[{"title":"Item","url":"javascript:alert(1)"}]}),
    ("links", {"title":"Links","items":[{"title":"Site","url":"http://example.com"}]}),
    ("quiz", {"title":"Quiz","items":[{"title":"Question","options":["A","B"],"answer":4}]}),
    ("store", {"title":"Store","items":[{"title":"x","extra":"bad"}]}),
    ("store", {"title":"Store","items":[]}),
])
def test_creator_app_builder_rejects_unsafe_or_invalid_model_json(template,payload):
    from onecore.v3.app_builder import validate_app_builder_output
    from onecore.v3.app_builder import AppBuilderOutputError
    with pytest.raises(AppBuilderOutputError):
        validate_app_builder_output(payload, template=template)



def test_creator_app_builder_reserves_output_tokens_inside_context_window():
    from onecore.v3.app_builder import build_app_config

    class FakeTokenizer:
        def encode(self, text, add_special_tokens=False):
            return type("Encoding", (), {"ids": text.split()})()
        def decode(self, ids):
            return " ".join(ids)

    class LongDescriptionRuntime(FakeRuntime):
        # A smaller synthetic context forces the prompt-budget branch deterministically.
        config = type("Config", (), {"max_sequence_length": 400})()
        tokenizer = FakeTokenizer()
        def generate_text(self, prompt, **kwargs):
            self.calls.append((prompt, kwargs))
            assert len(self.tokenizer.encode(prompt, add_special_tokens=False).ids) + 1 + kwargs["max_new_tokens"] <= 400
            return '{"title":"Long app","items":[{"title":"Item"}]}'

    runtime = LongDescriptionRuntime()
    result = build_app_config(runtime, {
        "template": "store",
        "description": "تفاصيل طويلة " * 100,
    })
    assert result["model"] == "onecore-v3"
    assert result["description_truncated"] is True
    assert runtime.calls[0][1]["max_context_tokens"] == 400


def test_creator_app_builder_accepts_only_exact_user_supplied_https_urls():
    from onecore.v3.app_builder import build_app_config, _extract_user_supplied_https_urls

    supplied = "اعرض منتجاتنا هنا: https://shop.example/products?ref=owner"
    urls = _extract_user_supplied_https_urls(supplied + "،")
    assert urls == frozenset({"https://shop.example/products?ref=owner"})

    class UrlTokenizer:
        def encode(self, text, add_special_tokens=False):
            return type("Encoding", (), {"ids": text.split()})()
        def decode(self, ids):
            return " ".join(ids)

    class UrlRuntime(FakeRuntime):
        config = type("Config", (), {"max_sequence_length": 512})()
        tokenizer = UrlTokenizer()
        def generate_text(self, prompt, **kwargs):
            return '{"title":"روابط المتجر","items":[{"title":"المنتجات","url":"https://shop.example/products?ref=owner"}]}'

    runtime = UrlRuntime()
    result = build_app_config(runtime, {"template":"links","description":supplied})
    assert result["config"]["items"][0]["url"] == "https://shop.example/products?ref=owner"


def test_creator_app_builder_rejects_a_model_invented_https_url():
    from onecore.v3.app_builder import AppBuilderOutputError, build_app_config

    class UrlTokenizer:
        def encode(self, text, add_special_tokens=False):
            return type("Encoding", (), {"ids": text.split()})()
        def decode(self, ids):
            return " ".join(ids)

    class InventedUrlRuntime(FakeRuntime):
        config = type("Config", (), {"max_sequence_length": 512})()
        tokenizer = UrlTokenizer()
        def generate_text(self, prompt, **kwargs):
            return '{"title":"متجر","items":[{"title":"الموقع","url":"https://invented.example/"}]}'

    with pytest.raises(AppBuilderOutputError, match="not supplied by the user"):
        build_app_config(
            InventedUrlRuntime(),
            {"template":"store","description":"متجر عطور باسم ريحان بدون روابط"},
        )
