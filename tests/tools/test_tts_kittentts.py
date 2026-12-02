"""Tests for the KittenTTS local provider in tools/tts_tool.py."""

import json
import sys
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in ("HERMES_SESSION_PLATFORM",):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def clear_kittentts_cache():
    """Reset the module-level model cache between tests."""
    from speech.synthesis import local as _tt
    _tt._kittentts_model_cache.clear()
    yield
    _tt._kittentts_model_cache.clear()


@pytest.fixture
def mock_kittentts_module():
    """Inject a fake kittentts + soundfile module that return stub objects."""
    fake_model = MagicMock()
    # 24kHz float32 PCM at ~2s of silence
    fake_model.generate.return_value = [0.0] * 48000
    fake_cls = MagicMock(return_value=fake_model)
    fake_kittentts = MagicMock()
    fake_kittentts.KittenTTS = fake_cls

    # Stub soundfile — the real package isn't installed in CI venv, and
    # _generate_kittentts does `import soundfile as sf` at runtime.
    fake_sf = MagicMock()
    def _fake_write(path, audio, samplerate):
        # Emulate writing a real file so downstream path checks succeed.
        import pathlib
        pathlib.Path(path).write_bytes(b"RIFF\x00\x00\x00\x00WAVEfmt fake")
    fake_sf.write = _fake_write

    with patch.dict(
        "sys.modules",
        {"kittentts": fake_kittentts, "soundfile": fake_sf},
    ):
        yield fake_model, fake_cls


class TestGenerateKittenTts:
    def test_model_cache_reuses_backend_and_isolates_other_backends(self, mock_kittentts_module, monkeypatch):
        from speech.synthesis import local
        from speech.synthesis.local import _load_kittentts_model_for_config

        _, factory = mock_kittentts_module
        factory.side_effect = [object(), object()]
        moved = []
        monkeypatch.setattr(local, "_use_cuda_session", moved.append)
        cpu, _ = _load_kittentts_model_for_config({"kittentts": {"backend": "cpu"}})
        default, _ = _load_kittentts_model_for_config({})
        cuda, _ = _load_kittentts_model_for_config({"kittentts": {"backend": "cuda"}})
        cuda_again, _ = _load_kittentts_model_for_config({"kittentts": {"backend": "cuda"}})

        assert cpu is default
        assert cuda is cuda_again
        assert cpu is not cuda
        assert factory.call_count == 2
        assert moved == [cuda]

    def test_successful_wav_generation(self, tmp_path, mock_kittentts_module):
        from tools.tts_tool import _generate_kittentts

        fake_model, fake_cls = mock_kittentts_module
        output_path = str(tmp_path / "test.wav")
        result = _generate_kittentts("Hello world", output_path, {})

        assert result == output_path
        assert (tmp_path / "test.wav").exists()
        fake_cls.assert_called_once()
        fake_model.generate.assert_called_once()

    def test_config_passes_voice_speed_cleantext(self, tmp_path, mock_kittentts_module, monkeypatch):
        from speech.synthesis import local
        from tools.tts_tool import _generate_kittentts

        moved = []
        monkeypatch.setattr(local, "_use_cuda_session", moved.append)

        fake_model, fake_cls = mock_kittentts_module
        config = {
            "kittentts": {
                "model": "KittenML/kitten-tts-mini-0.8",
                "voice": "Luna",
                "backend": "cuda",
                "speed": 1.25,
                "clean_text": False,
            }
        }
        _generate_kittentts("Hi there", str(tmp_path / "out.wav"), config)

        call_kwargs = fake_model.generate.call_args.kwargs
        assert call_kwargs["voice"] == "Luna"
        assert call_kwargs["speed"] == 1.25
        assert call_kwargs["clean_text"] is False
        fake_cls.assert_called_once_with("KittenML/kitten-tts-mini-0.8")
        assert moved == [fake_cls.return_value]

    def test_cuda_backend_refuses_cpu_only_onnxruntime(self, monkeypatch):
        from types import SimpleNamespace
        from speech.synthesis.local import _use_cuda_session

        ort = SimpleNamespace(get_available_providers=lambda: ["CPUExecutionProvider"])
        monkeypatch.setitem(sys.modules, "onnxruntime", ort)
        with pytest.raises(RuntimeError, match="onnx-cuda"):
            _use_cuda_session(SimpleNamespace(model=SimpleNamespace(model_path="m.onnx")))

    def test_cuda_session_preloads_libraries_and_rebuilds_session(self, monkeypatch):
        from types import SimpleNamespace
        from speech.synthesis.local import _use_cuda_session

        calls = []
        session = SimpleNamespace(get_providers=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"])
        ort = SimpleNamespace(
            get_available_providers=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"],
            preload_dlls=lambda: calls.append("preload"),
            InferenceSession=lambda path, providers: calls.append((path, providers)) or session,
        )
        monkeypatch.setitem(sys.modules, "onnxruntime", ort)
        model = SimpleNamespace(model=SimpleNamespace(model_path="m.onnx"))

        _use_cuda_session(model)

        assert calls == ["preload", ("m.onnx", ["CUDAExecutionProvider"])]
        assert model.model.session is session

    def test_cuda_session_rejects_cpu_fallback(self, monkeypatch):
        from types import SimpleNamespace
        from speech.synthesis.local import _use_cuda_session

        ort = SimpleNamespace(
            get_available_providers=lambda: ["CUDAExecutionProvider"],
            InferenceSession=lambda *args, **kwargs: SimpleNamespace(
                get_providers=lambda: ["CPUExecutionProvider"]),
        )
        monkeypatch.setitem(sys.modules, "onnxruntime", ort)
        with pytest.raises(RuntimeError, match="fell back to CPU"):
            _use_cuda_session(SimpleNamespace(model=SimpleNamespace(model_path="m.onnx")))

class TestDispatcherBranch:
    def test_kittentts_not_installed_returns_helpful_error(self, monkeypatch, tmp_path):
        """When provider=kittentts but package missing, return JSON error with setup hint."""
        import sys
        monkeypatch.setitem(sys.modules, "kittentts", None)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))

        from tools.tts_tool import text_to_speech_tool

        # Write a config telling it to use kittentts
        import hermes_yaml as yaml
        (tmp_path / "config.yaml").write_text(
            yaml.safe_dump({"tts": {"provider": "kittentts"}})
        )

        result = json.loads(text_to_speech_tool(text="Hello"))
        assert result["success"] is False
        assert "kittentts" in result["error"].lower()
