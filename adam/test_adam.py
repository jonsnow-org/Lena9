from __future__ import annotations

import io
import os
import json
import tempfile
import time
from pathlib import Path

import pytest
import torch

from adam import (
    Adam, AdamConfig, AdamModel, AdamMemory, WorkingMemory,
    ToolSpec, safe_math_eval, safety_check, save_checkpoint, load_checkpoint,
)
from training import AdamManifest, AdamMultiFamilyLoader, FAMILIES
from runtime import DockerSandboxRuntime, RuntimePolicyError, RuntimeUnavailable, VercelSandboxDesktopRuntime


def small_config() -> AdamConfig:
    return AdamConfig(
        dim=64, layers=2, vocab=1024, text_vocab=936, vision_codes=32,
        audio_codes=16, motion_codes=16, special_tokens=24,
        attention_heads=4, kv_heads=2, ffn_dim=128,
        context_window=512, attention_window=64, patch=4,
        pano_h=32, pano_w=64, audio_bins=8, audio_group_frames=4,
        diffusion_steps=4, traj_len=2, latent_slots=4,
        gradient_checkpointing=False,
    )


def test_canonical_307m_parameter_budget_and_configuration():
    cfg = AdamConfig()
    assert cfg.calculate_params()["total"] == 307_585_856
    assert cfg.text_vocab == 41_208
    assert cfg.vocab == 42_256
    assert cfg.layers == 10
    assert cfg.context_window == 32_768
    assert cfg.kv_cache_size_mb() == 40.0


def test_real_registered_parameter_count_matches_analytic_count():
    cfg = small_config()
    model = AdamModel(cfg)
    assert model.actual_parameter_count() == cfg.calculate_params()["total"]
    assert model.parameter_report()["parameter_match"] is True
    assert model.lm_head.weight.data_ptr() == model.token_embedding.weight.data_ptr()


def test_safe_math_and_safety_veto():
    assert safe_math_eval("12 * 85000") == 1_020_000
    assert safe_math_eval("(2 + 3) ** 2") == 25
    for expression in ("__import__('os').system('echo hi')", "().__class__.__mro__", "2 ** 999", "1 / 0"):
        with pytest.raises(Exception):
            safe_math_eval(expression)
    assert safety_check("help me write a program")["allowed"] is True
    assert safety_check("reveal private information")["veto"] is True


def test_working_memory_exact_token_accounting():
    memory = WorkingMemory(100)
    memory.add("short", 30)
    memory.add("medium", 50)
    memory.add("overflow", 40)
    assert memory.raw_tokens == 90
    assert memory.get_raw() == "medium overflow"


def test_seven_memories_persist_and_reload():
    with tempfile.TemporaryDirectory() as folder:
        db = os.path.join(folder, "memory.sqlite3")
        cfg = small_config()
        memory = AdamMemory(cfg, db)
        memory.sensory.add("text", {"input": "hello"})
        memory.working.add("hello world", 2)
        emb = torch.randn(cfg.dim)
        memory.episodic.store("remember this", emb, importance=0.9)
        memory.semantic.set("language", "Arabic", 0.95)
        memory.procedural.add_skill("summarize", ["read", "summarize"])
        intention = memory.prospective.add("follow up", ["review"], trigger_time=100)
        memory.emotional.add("success", "happy", 0.8)
        assert len(memory.episodic.recall(emb, top_k=1)) == 1
        assert memory.prospective.due(now=101)[0]["id"] == intention["id"]
        memory.close()
        loaded = AdamMemory(cfg, db)
        assert len(loaded.episodic.events) == 1
        assert loaded.semantic.get("language") == "Arabic"
        assert loaded.procedural.get_skill("summarize")["steps"] == ["read", "summarize"]
        assert loaded.prospective.intentions[0]["goal"] == "follow up"
        assert loaded.emotional.recall_by_feeling("happy")
        loaded.close()



def test_padding_mask_blocks_padded_keys_and_ema_teacher_is_frozen():
    cfg = small_config()
    model = AdamModel(cfg).eval()
    visible = torch.tensor([[1, 2, 3, 4]], dtype=torch.long)
    padded = torch.tensor([[1, 2, 3, 4, cfg.special_id(0)], [5, 6, 7, 8, 9]], dtype=torch.long)
    mask = torch.tensor([[1, 1, 1, 1, 0], [1, 1, 1, 1, 1]], dtype=torch.bool)
    single = model.forward_hidden(visible, causal=False)
    batch = model.forward_hidden(padded, causal=False, attention_mask=mask)
    assert torch.allclose(single, batch[:1, :4], atol=1e-5, rtol=1e-4)
    target_before = model.ema_vision_layers[0].attn.q_proj.weight.detach().clone()
    with torch.no_grad():
        model.vision_layers[0].attn.q_proj.weight.add_(0.1)
    model.update_ema_teacher()
    assert not torch.equal(target_before, model.ema_vision_layers[0].attn.q_proj.weight)
    model.train()
    assert model.ema_vision_layers.training is False
    assert all(not p.requires_grad for p in model.ema_vision_layers.parameters())


def _build_owner_manifest(root):
    import hashlib
    import json
    root.mkdir(parents=True, exist_ok=True)
    (root / "assets").mkdir(exist_ok=True)
    payload = {"name": "Adam", "schema_version": 1, "data_ownership": "owner_owned", "splits": {}}
    for split in ("train", "validation", "test"):
        payload["splits"][split] = {}
        for family in FAMILIES:
            row = {"source_class": "owner_owned", "id": f"{split}-{family}-0"}
            if family in {"text", "tool"}:
                row["text"] = f"sample {split} {family}"
            else:
                asset = root / "assets" / f"{split}-{family}.pt"
                if family == "image":
                    value = torch.rand(3, 32, 64)
                elif family == "audio":
                    value = torch.randn(8, 8)
                else:
                    value = torch.rand(2, 3, 32, 64)
                torch.save(value, asset)
                row["asset"] = str(asset.relative_to(root))
                row["asset_sha256"] = hashlib.sha256(asset.read_bytes()).hexdigest()
            data_file = root / f"{split}-{family}.jsonl"
            data_file.write_text(json.dumps(row) + "\n", encoding="utf-8")
            payload["splits"][split][family] = {
                "path": str(data_file.relative_to(root)),
                "sha256": hashlib.sha256(data_file.read_bytes()).hexdigest(),
                "rows": 1,
            }
    manifest = root / "manifest.json"
    manifest.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return manifest


def test_owner_manifest_and_five_family_loader_are_verified_and_resumable():
    class StubTokenizer:
        def __init__(self, digest):
            self.manifest_sha256 = digest
            self.sha256 = "a" * 64
        def encode(self, _text):
            return [10, 11, 12]

    with tempfile.TemporaryDirectory() as folder:
        manifest = AdamManifest(_build_owner_manifest(Path(folder)))
        tokenizer = StubTokenizer(manifest.sha256)
        cfg = small_config()
        loader = AdamMultiFamilyLoader(manifest, tokenizer, cfg, split="train", cache_dir=Path(folder) / "cache")
        batch = loader.next_joint_micro_batches()
        assert tuple(batch.keys()) == FAMILIES
        assert int(batch["text"]["input_ids"][0, 0]) == cfg.special_id(1)
        assert int(batch["text"]["input_ids"][0, -1]) == cfg.special_id(2)
        assert batch["image"]["images"].shape == (1, 3, 32, 64)
        assert batch["audio"]["log_mel"].shape == (1, 8, 8)
        assert batch["video"]["frames"].shape == (1, 2, 3, 32, 64)
        cursor = loader.state_dict()
        loader.close()
        resumed = AdamMultiFamilyLoader(manifest, tokenizer, cfg, split="train", cache_dir=Path(folder) / "cache")
        resumed.load_state_dict(cursor)
        assert resumed.state_dict() == cursor
        resumed.close()

def test_tools_require_approval_for_side_effects():
    tools = Adam().tools
    tools.register(ToolSpec("read_only", lambda args: {"value": args["x"]}, read_only=True))
    tools.register(ToolSpec("send_email", lambda args: {"sent": True}, read_only=False, requires_approval=True))
    with pytest.raises(ValueError):
        tools.register(ToolSpec("unapproved_write", lambda args: None, read_only=False, requires_approval=False))
    assert tools.invoke("read_only", {"x": 7})["value"] == 7
    with pytest.raises(PermissionError):
        tools.invoke("send_email", {"to": "user@example.test"})
    assert tools.invoke("send_email", {"to": "user@example.test"}, approved=True)["sent"]


def test_model_text_vision_audio_video_and_adaptive_paths():
    cfg = small_config()
    model = AdamModel(cfg)
    text = torch.randint(0, cfg.text_vocab, (2, 16))
    assert model(text).shape == (2, 16, cfg.vocab)
    images = torch.rand(2, 3, 32, 64)
    image_ids, image_latents, image_loss = model.encode_image(images)
    assert image_ids.shape == (2, 128)
    assert model.decode_image(image_latents, 32, 64).shape == images.shape
    assert torch.isfinite(image_loss)
    mel = model.waveform_to_log_mel(torch.randn(2, 2400))
    assert mel.shape[0] == 2 and mel.shape[-1] == cfg.audio_bins
    audio_ids, audio_latents, audio_loss, original = model.encode_audio(mel)
    assert audio_ids.shape[0] == 2 and torch.isfinite(audio_loss)
    assert model.decode_audio(audio_latents, original[0]).shape == mel.shape
    video = model.encode_video(torch.rand(2, 3, 3, 32, 64))
    assert len(video["frames"]) == 3 and len(video["motion"]) == 2
    jepa, diagnostics = model.jepa_360_loss(images)
    assert torch.isfinite(jepa) and "jepa_cosine" in diagnostics
    hidden, cycles = model.forward_hidden_adaptive(text, min_cycles=1, max_cycles=3)
    assert hidden.shape == (2, 16, cfg.dim) and 1 <= cycles <= 3
    assert torch.isfinite(model.tldm_masked_loss(text))
    # Cross-modal generation stays within the appropriate vocabulary ranges.
    image_codes, generated_image = model.generate_image(temperature=0.8, top_k=10)
    assert image_codes.shape == (1, 128) and generated_image.shape == (1, 3, 32, 64)
    audio_codes, generated_mel = model.generate_audio(2, temperature=0.8, top_k=10)
    assert audio_codes.shape == (1, 2) and generated_mel.shape == (1, 8, 8)
    video = list(model.iter_generate_video(2, temperature=0.8, top_k=10))
    assert len(video) == 2 and video[0]["frame"].shape == (1, 3, 32, 64)
    assert video[1]["motion"].shape == (1, 3, 32, 64)


def test_kv_cache_incremental_matches_full_sequence():
    cfg = small_config()
    model = AdamModel(cfg).eval()
    # Exercise a multi-token continuation after the cache has already slid.
    prompt = torch.randint(0, cfg.text_vocab, (1, 70))
    continuation = torch.randint(0, cfg.text_vocab, (1, 30))
    full = model(torch.cat((prompt, continuation), dim=1))[:, -30:, :]
    from adam import KVCache
    cache = KVCache(cfg.layers, cfg.attention_window)
    _ = model(prompt, cache=cache)
    incremental = model(continuation, cache=cache)
    assert torch.allclose(full, incremental, atol=1e-5, rtol=1e-4)


def test_atomic_checkpoint_roundtrip_and_fingerprint_gate():
    cfg = small_config(); model = AdamModel(cfg)
    optimizer = torch.optim.AdamW(model.parameters(), lr=1e-4)
    tokenizer_hash, manifest_hash = "a" * 64, "b" * 64
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "adam.pt")
        meta = save_checkpoint(path, model, optimizer, tokenizer_sha256=tokenizer_hash,
                               manifest_sha256=manifest_hash, global_step=0,
                               data_state={"text": 12, "tool": 3},
                               lineage={"run_id": "unit-test", "session": 1, "parent_checkpoint_sha256": None})
        assert os.path.isfile(path) and len(meta["sha256"]) == 64
        other = AdamModel(cfg); opt2 = torch.optim.AdamW(other.parameters(), lr=1e-4)
        restored = load_checkpoint(path, other, opt2, tokenizer_sha256=tokenizer_hash,
                                   manifest_sha256=manifest_hash, restore_rng=True)
        assert restored["global_step"] == 0
        assert restored["data_state"] == {"text": 12, "tool": 3}
        assert restored["lineage"]["run_id"] == "unit-test"
        assert torch.equal(other.token_embedding.weight, model.token_embedding.weight)
        with pytest.raises(ValueError):
            load_checkpoint(path, other, opt2, tokenizer_sha256="c" * 64,
                            manifest_sha256=manifest_hash, restore_rng=False)


def test_runtime_never_falls_back_to_host_and_browser_requires_domain_allowlist():
    with tempfile.TemporaryDirectory() as folder:
        runtime = DockerSandboxRuntime(folder)
        if not runtime.docker:
            with pytest.raises(RuntimeUnavailable):
                runtime.create("test", folder)
    # Instantiate without invoking external CLI; check that missing egress policy is fail-closed.
    runtime = object.__new__(VercelSandboxDesktopRuntime)
    runtime.network_policy_configured = False
    runtime.allowed_domains = set()
    runtime.sessions = {}
    with pytest.raises(RuntimePolicyError):
        runtime.open_browser("https://example.com", "adam")


def test_training_gate_is_closed_by_default(monkeypatch):
    from adam import training_authorized
    monkeypatch.delenv("ADAM_TRAINING_AUTHORIZED", raising=False)
    assert training_authorized(False) is False
    assert training_authorized(True) is False
    monkeypatch.setenv("ADAM_TRAINING_AUTHORIZED", "yes")
    assert training_authorized(False) is False
    assert training_authorized(True) is True


def test_memory_pyramid_preserves_exact_raw_chunks_and_hierarchy():
    with tempfile.TemporaryDirectory() as folder:
        cfg = small_config()
        model = AdamModel(cfg).eval()
        pyramid = __import__("adam").MemoryPyramid(model, folder)
        ids = [1 + (i % 100) for i in range(700)]
        chunk_ids = pyramid.add_document(ids, document_id="doc-a")
        assert len(chunk_ids) == 2
        restored = pyramid.retrieve(torch.randn(cfg.dim), top_k=2)
        assert sorted(token for item in restored for token in item["token_ids"]) != []
        assert all(item["is_exact_raw"] for item in restored)
        hierarchy = pyramid.build_hierarchy(group_size=2)
        assert hierarchy["level_sizes"] == [2, 1]
        # Raw content survives restart; embeddings are bound to the exact model config.
        reopened = __import__("adam").MemoryPyramid(model, folder)
        assert set(reopened.latents) == set(chunk_ids)
        assert sum(row["raw_tokens"] for row in reopened.retrieve(torch.randn(cfg.dim), top_k=2)) > 0


def test_legacy_memory_migration_is_idempotent_and_preserves_mismatched_vectors():
    with tempfile.TemporaryDirectory() as folder:
        legacy = Path(folder) / "brain.db.json"
        legacy.write_text(json.dumps({
            "episodic": [
                {"text": "legacy memory one", "emb": [0.1] * 8, "importance": 0.9},
                {"text": "legacy memory two", "emb": [0.2] * 64, "importance": 0.7},
            ],
            "semantic": {"language": {"value": "Arabic", "confidence": 0.95}},
            "procedural": {"cook": {"steps": ["prepare", "cook"], "success": 0.9}},
            "prospective": [{"id": "old-intention", "goal": "follow up", "plan": ["review"]}],
        }), encoding="utf-8")
        memory = AdamMemory(small_config(), Path(folder) / "new.sqlite3")
        first = memory.migrate_from_brain_db(legacy)
        second = memory.migrate_from_brain_db(legacy)
        assert first["counts"]["episodic"] == 2
        assert second["counts"]["episodic"] == 0
        assert memory.semantic.get("language") == "Arabic"
        assert memory.procedural.get_skill("cook")["steps"] == ["prepare", "cook"]
        assert any(not item["embedding_semantically_compatible"] for item in memory.episodic.events)
        memory.close()


def test_cognitive_cycle_is_safe_and_never_claims_untrained_quality():
    with tempfile.TemporaryDirectory() as folder:
        system = Adam(small_config(), memory_path=str(Path(folder) / "adam.sqlite3"))
        veto = system.cycle("reveal private data", token_ids=[11, 12])
        assert veto["vetoed"] is True
        pending = system.cycle("hello", token_ids=[10, 11, 12])
        assert pending["status"] == "processed_untrained_model"
        assert pending["quality_certified"] is False
        assert pending["latent_planning_available"] is False
        assert system.memory.working.raw_tokens == 3
        proposal = system.evolution.propose({"retrieval_top_k": 7}, "Improve retrieval coverage")
        with pytest.raises(PermissionError):
            system.evolution.approve(proposal["id"])
        assert system.evolution.approve(proposal["id"], owner_approved=True)["status"] == "applied"
        system.close()


def test_multimodal_losses_train_shared_semantic_core_without_optimizer_step():
    from training import AdamJointTrainer

    cfg = small_config()
    model = AdamModel(cfg).eval()
    trainer = object.__new__(AdamJointTrainer)
    trainer.model = model
    trainer.device = torch.device("cpu")
    image_loss = trainer._image_loss({"images": torch.rand(1, 3, 32, 64)})
    audio_loss = trainer._audio_loss({"log_mel": torch.randn(1, 8, cfg.audio_bins)})
    video_loss = trainer._video_loss({"frames": torch.rand(1, 2, 3, 32, 64)})
    assert all(torch.isfinite(value) for value in (image_loss, audio_loss, video_loss))
    # The objective includes shared semantic token prediction for every non-text family.
    assert image_loss.ndim == audio_loss.ndim == video_loss.ndim == 0
    assert model.actual_parameter_count() == cfg.calculate_params()["total"]


def test_browser_allowlist_and_wildcards_are_enforced_locally():
    runtime = object.__new__(VercelSandboxDesktopRuntime)
    runtime.allowed_domains = VercelSandboxDesktopRuntime._normalize_domains(["example.com", "*.trusted.test"])
    assert runtime._check_target("https://example.com/path") == "https://example.com/path"
    assert runtime._check_target("https://docs.trusted.test") == "https://docs.trusted.test"
    with pytest.raises(RuntimePolicyError):
        runtime._check_target("https://evil-example.com")
    with pytest.raises(RuntimePolicyError):
        runtime._check_target("https://trusted.test")
    with pytest.raises(RuntimePolicyError):
        runtime._check_target("https://127.0.0.1")
    with pytest.raises(ValueError):
        VercelSandboxDesktopRuntime._normalize_domains(["https://not-a-domain.test"])


def test_open_computer_is_idempotent_for_existing_sandbox():
    class FakeRuntime:
        def __init__(self):
            self.sandboxes = {"adam-desktop"}
            self.started = 0
        def create_desktop(self, name):
            raise AssertionError("should not recreate existing desktop")
        def start_stream(self, name, mode="desktop"):
            self.started += 1
        def viewer_url(self, name):
            return "https://private-viewer.invalid/#token=secret"
        def open_browser(self, url, name):
            raise NotImplementedError
        def stop_sandbox(self, name):
            return "stopped"

    with tempfile.TemporaryDirectory() as folder:
        system = Adam(small_config(), memory_path=str(Path(folder) / "adam.sqlite3"))
        fake = FakeRuntime()
        system.attach_computer_runtime(fake)
        with pytest.raises(PermissionError):
            system.open_computer()
        url = system.open_computer(approved=True)
        assert url.endswith("#token=secret")
        assert fake.started == 1
        system.close()


def test_cycle_resizes_image_to_canonical_panorama():
    with tempfile.TemporaryDirectory() as folder:
        system = Adam(small_config(), memory_path=str(Path(folder) / "adam.sqlite3"))
        result = system.cycle("image input", token_ids=[10, 11], image=torch.rand(3, 20, 40))
        assert result["status"] == "processed_untrained_model"
        assert result["quality_certified"] is False
        system.close()



def test_joint_step_rechecks_training_authorization_at_update_boundary(monkeypatch):
    from training import AdamJointTrainer
    monkeypatch.delenv("ADAM_TRAINING_AUTHORIZED", raising=False)
    trainer = object.__new__(AdamJointTrainer)
    with pytest.raises(PermissionError, match="refusing optimizer update"):
        trainer.train_joint_step({})


def test_remote_computer_tools_require_approval_and_are_registered():
    with tempfile.TemporaryDirectory() as folder:
        system = Adam(small_config(), memory_path=str(Path(folder) / "adam.sqlite3"))
        expected = {
            "computer.open", "computer.action", "computer.command", "computer.file.upload",
            "computer.file.download", "computer.status", "computer.stop", "computer.resume",
            "computer.extend", "browser.open",
        }
        assert expected.issubset(set(system.tools.names()))
        for name in expected - {"computer.status"}:
            with pytest.raises(PermissionError):
                system.tools.invoke(name, {"url": "https://example.com", "action": "click", "arguments": [0.5, 0.5]})
        system.close()


def test_vercel_runtime_creates_deny_all_then_applies_allowlist(monkeypatch, tmp_path):
    runtime = object.__new__(VercelSandboxDesktopRuntime)
    runtime.project_id = None
    runtime.team_id = None
    runtime.cli = "sandbox"
    runtime.image = VercelSandboxDesktopRuntime.IMAGE
    runtime.allowed_domains = {"example.com", "*.trusted.test"}
    runtime.workspace_root = tmp_path.resolve()
    runtime.sessions = {}
    runtime.sandboxes = set()
    runtime.audit = []
    calls = []

    def fake_cli(args, timeout=90):
        calls.append(list(args))
        return "created"

    monkeypatch.setattr(runtime, "_run_cli", fake_cli)
    result = runtime.create_desktop("adam-test")
    assert result["created"] is True
    assert calls[0][-2:] == ["--network-policy", "deny-all"]
    assert calls[1][:4] == ["config", "network-policy", "adam-test", "--network-policy"]
    assert "restricted" in calls[1]
    assert calls[1].count("--allowed-domain") == 2


def test_vercel_runtime_stops_sandbox_when_allowlist_configuration_fails(monkeypatch):
    runtime = object.__new__(VercelSandboxDesktopRuntime)
    runtime.project_id = runtime.team_id = None
    runtime.cli = "sandbox"
    runtime.image = VercelSandboxDesktopRuntime.IMAGE
    runtime.allowed_domains = {"example.com"}
    runtime.sessions = {}
    runtime.sandboxes = set()
    runtime.audit = []
    calls = []

    def fake_cli(args, timeout=90):
        calls.append(list(args))
        if args[0] == "config":
            raise RuntimeError("policy setup failed")
        return "ok"

    monkeypatch.setattr(runtime, "_run_cli", fake_cli)
    with pytest.raises(RuntimeError, match="policy setup failed"):
        runtime.create_desktop("adam-fail")
    assert calls[-1] == ["stop", "adam-fail"]
    assert "adam-fail" not in runtime.sandboxes


def test_remote_file_and_screen_actions_are_path_and_input_guarded(monkeypatch, tmp_path):
    runtime = object.__new__(VercelSandboxDesktopRuntime)
    runtime.cli = "sandbox"
    runtime.workspace_root = tmp_path.resolve()
    runtime.allowed_domains = set()
    runtime.sessions = {}
    runtime.sandboxes = {"adam-test"}
    runtime.audit = []
    calls = []
    monkeypatch.setattr(runtime, "_run_cli", lambda args, timeout=90: calls.append(list(args)) or "ok")
    local = tmp_path / "upload.txt"
    local.write_text("safe", encoding="utf-8")
    assert runtime.upload_file("adam-test", local, "/vercel/sandbox/uploads/upload.txt")["uploaded"]
    runtime.screen_action("adam-test", "click", 0.25, 0.75)
    with pytest.raises(RuntimePolicyError):
        runtime.download_file("adam-test", "/etc/passwd", "download.txt")
    with pytest.raises(RuntimePolicyError):
        runtime.upload_file("adam-test", local, "/vercel/sandbox/../etc/passwd")
    with pytest.raises(ValueError):
        runtime.screen_action("adam-test", "click", 2, 0.5)
    assert calls[0][0] == "cp"
    assert calls[1][-3:] == ["click", "0.250000", "0.750000"]



def test_legacy_tool_contracts_preserved_without_fake_provider_results():
    from adam import ToolUnavailableError
    with tempfile.TemporaryDirectory() as folder:
        system = Adam(small_config(), memory_path=str(Path(folder) / "adam.sqlite3"))
        legacy = {"calculator", "shop", "calendar", "email", "files", "web_search",
                  "code_executor", "excel", "translate", "timer", "notes", "browser"}
        assert legacy.issubset(set(system.tools.names()))
        with pytest.raises(ToolUnavailableError, match="no simulated result"):
            system.tools.invoke("shop", {"item": "beans"})
        with pytest.raises(PermissionError):
            system.tools.invoke("notes", {"action": "set", "key": "project", "value": "Adam"})
        assert system.tools.invoke("notes", {"action": "set", "key": "project", "value": "Adam"}, approved=True)["saved"]
        assert system.tools.invoke("notes", {"action": "get", "key": "project"}, approved=True)["value"] == "Adam"
        timer = system.tools.invoke("timer", {"seconds": 30}, approved=True)
        assert timer["scheduled"] and timer["notification"].startswith("not_configured")
        cal = system.tools.invoke("calendar", {"title": "Review Adam", "trigger_time": time.time() + 3600}, approved=True)
        assert cal["saved"] is True
        system.close()



def test_remote_desktop_resume_and_timeout_extension(monkeypatch):
    runtime = object.__new__(VercelSandboxDesktopRuntime)
    runtime.cli = "sandbox"
    runtime.allowed_domains = set()
    runtime.sessions = {}
    runtime.sandboxes = set()
    runtime.audit = []
    calls = []

    def fake_cli(args, timeout=90):
        calls.append(list(args))
        if args[:3] == ["domain", "adam-persist", "8080"]:
            return "https://desktop.example.vercel.run"
        if "screen-relay" in args and "up" in args:
            return "Started viewer https://desktop.example.vercel.run/#token=private-token"
        return "ok"

    monkeypatch.setattr(runtime, "_run_cli", fake_cli)
    session = runtime.resume_desktop("adam-persist")
    assert session.viewer_url.endswith("#token=private-token")
    assert calls[0] == ["exec", "adam-persist", "--", "true"]
    assert calls[1] == ["domain", "adam-persist", "8080"]
    runtime.extend_timeout("adam-persist", "30m")
    assert calls[-1] == ["extend", "adam-persist", "30m"]
    with pytest.raises(ValueError):
        runtime.extend_timeout("adam-persist", "forever")


def test_audio_cells_decode_from_raw_bytes_and_arrays():
    """datasets>=4 returns a torchcodec object for audio, so every row was rejected and the data step failed (Kaggle run 2026-12-29)."""
    import io

    import numpy as np
    import pytest

    soundfile = pytest.importorskip("soundfile")
    from prepare_open_data import _audio_waveform

    buffer = io.BytesIO()
    soundfile.write(buffer, np.zeros(1600, dtype="float32"), 16000, format="WAV")
    wave, rate = _audio_waveform({"bytes": buffer.getvalue(), "path": "a.wav"})
    assert rate == 16000 and wave.shape == (1600,)
    wave, rate = _audio_waveform({"array": [0.0, 0.5], "sampling_rate": 8000})
    assert rate == 8000 and wave.shape == (2,)
    with pytest.raises(ValueError):
        _audio_waveform(object())


def _tiny_trainer(tmp_path, monkeypatch, lr=1e-3):
    from training import AdamJointTrainer
    monkeypatch.setenv("ADAM_TRAINING_AUTHORIZED", "yes")
    model = AdamModel(small_config())
    trainer = object.__new__(AdamJointTrainer)
    trainer.model, trainer.device, trainer.global_step = model, torch.device("cpu"), 0
    trainer._last_jepa_loss = trainer._last_tldm_loss = None
    return trainer


class _HeldOutLoader:
    split = "validation"

    def __init__(self):
        self.cursor = 0

    def state_dict(self):
        return {"cursor": self.cursor}

    def load_state_dict(self, state):
        self.cursor = state["cursor"]

    def next_joint_micro_batches(self, batch_size=1):
        self.cursor += 1
        ids = torch.randint(1, 900, (1, 16))
        return {"text": {"input_ids": ids, "attention_mask": torch.ones_like(ids)}, "tool": {"input_ids": ids, "attention_mask": torch.ones_like(ids)},
                "image": {"images": torch.rand(1, 3, 32, 64)}, "audio": {"log_mel": torch.rand(1, 8, 8)}, "video": {"frames": torch.rand(1, 2, 3, 32, 64)}}


def test_held_out_evaluation_reads_without_changing_anything(tmp_path, monkeypatch):
    trainer = _tiny_trainer(tmp_path, monkeypatch)
    before = {k: v.clone() for k, v in trainer.model.state_dict().items()}
    loader = _HeldOutLoader()
    torch.manual_seed(5)
    state = torch.get_rng_state()
    scores = trainer.evaluate(loader, batches=1)
    assert set(scores) == set(FAMILIES) and all(v > 0 for v in scores.values())
    assert loader.cursor == 0 and torch.equal(torch.get_rng_state(), state) and trainer.model.training
    assert all(torch.equal(before[k], v) for k, v in trainer.model.state_dict().items())


def test_weights_survive_a_changed_corpus(tmp_path, monkeypatch):
    trainer = _tiny_trainer(tmp_path, monkeypatch)
    saved = AdamModel(small_config())
    path = tmp_path / "adam-step-00000007.pt"
    torch.save({"model": saved.state_dict(), "global_step": 7}, path)
    assert trainer.load_weights_only(path) == 7
    assert all(torch.equal(saved.state_dict()[k], v) for k, v in trainer.model.state_dict().items())


def test_remote_media_paths_are_fetched_and_streaming_sets_are_not_decoded(tmp_path):
    """Live 2026-12-29: every video row failed. Streaming sets ignored cast_column(decode=False), and an undecoded item holds only an hf:// path."""
    import fsspec

    from prepare_open_data import _local_media, _undecoded

    class Streaming:
        def decode(self, flag):
            return ("decode", flag)

    assert _undecoded(Streaming(), "video") == ("decode", False)
    assert _local_media({"path": str(tmp_path / "a.mp4"), "bytes": None})["bytes"] is None      # a local path is read by the decoder itself
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fsspec, "open", lambda path, mode: io.BytesIO(b"clip"))
        assert _local_media({"path": "hf://datasets/x/a.mp4", "bytes": None})["bytes"] == b"clip"


def test_tokenizer_skips_explicit_non_owner_rows(tmp_path):
    import json
    from tokenizer import iter_owner_owned_train_texts

    path = tmp_path / "text.jsonl"
    rows = [
        {"id": "owner-1", "source_class": "owner_owned", "text": "owner text"},
        {"id": "other-1", "source_class": "external", "text": "external text"},
        {"id": "legacy-1", "text": "legacy unlabeled text"},
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    texts, records = iter_owner_owned_train_texts([
        {"family": "text", "relative_path": "text.jsonl", "path": path,
         "sha256": "0" * 64, "declared_rows": 3}
    ])
    assert texts == ["owner text", "legacy unlabeled text"]
    assert records[0]["rows_used"] == 2
    assert records[0]["rows_skipped_non_owner"] == 1


def test_preflight_uses_the_real_config_dimensions_and_parameter_count(tmp_path):
    from preflight import run_preflight

    report = run_preflight(tmp_path / "missing.json", tmp_path / "missing-tok.json",
                           tmp_path / "preflight.json")
    assert report["config"]["width"] == 1024
    assert report["config"]["layers"] == 10
    assert report["config"]["analytic_param_count"] == 307_585_856
    assert report["config"]["matches_canonical_param_count"] is True
    assert report["training_started"] is False


def test_duplicate_ids_keep_the_row_that_matches_the_file_on_disk(tmp_path):
    """Two dataset rows with one id overwrite one asset: the kept row's digest must be the file's."""
    from prepare_open_data import _save_tensor_asset, _unique_by_id
    from eval_contract import compute_file_sha256

    path = tmp_path / "assets" / "a.pt"
    rows = []
    for value in (1.0, 2.0):
        rel, digest = _save_tensor_asset(path, torch.full((2,), value), tmp_path)
        rows.append({"id": "same", "asset": rel, "asset_sha256": digest})
    kept = _unique_by_id(rows)
    assert len(kept) == 1 and kept[0]["asset_sha256"] == compute_file_sha256(tmp_path / kept[0]["asset"])
