from pathlib import Path

from mlm.config import EssentiaConfig
from mlm.pipeline.analyze import EssentiaResult, run_essentia


def test_run_essentia_returns_empty_result_when_no_script_configured():
    # essentia.script_path == "" is the documented way to skip Essentia entirely
    # (config.py: "empty = skip"). Callers do `result.genre` / `result.embedding`, so
    # this must return an EssentiaResult, not None.
    result = run_essentia(Path("/nonexistent.m4a"), EssentiaConfig(script_path=""))
    assert result == EssentiaResult()


def test_run_essentia_returns_empty_result_when_script_missing():
    result = run_essentia(
        Path("/nonexistent.m4a"), EssentiaConfig(script_path="/no/such/tag_music.py")
    )
    assert result == EssentiaResult()
