"""CUDA library preload for local faster-whisper (HD003)."""

import sys
from types import SimpleNamespace

import pytest

from speech.transcription.local import _create_whisper_model


@pytest.mark.parametrize("device,expected", [("cuda", ["preload", "model"]), ("cpu", ["model"])])
def test_whisper_preloads_cuda_libraries_before_model(monkeypatch, device, expected):
    calls = []
    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(
        get_available_providers=lambda: ["CUDAExecutionProvider"],
        preload_dlls=lambda: calls.append("preload"),
    ))
    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(
        WhisperModel=lambda *args, **kwargs: calls.append("model"),
    ))

    _create_whisper_model("tiny", device=device, compute_type="int8")

    assert calls == expected
