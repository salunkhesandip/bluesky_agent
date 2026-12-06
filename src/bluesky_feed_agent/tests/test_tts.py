"""Tests for TTS helper behavior."""

import asyncio

from bluesky_feed_agent.utils import tts


class _DummyCommunicate:
    """Test double for edge_tts.Communicate."""

    last_voice = None

    def __init__(self, _summary: str, voice: str):
        self.voice = voice
        _DummyCommunicate.last_voice = voice

    async def save(self, output_path: str) -> None:
        with open(output_path, "w", encoding="utf-8") as file:
            file.write("ok")


def test_generate_summary_audio_defaults_voice_when_env_is_empty(monkeypatch, tmp_path):
    """Empty EDGE_TTS_VOICE should fall back to default voice."""
    monkeypatch.setenv("EDGE_TTS_VOICE", "")
    monkeypatch.setattr("bluesky_feed_agent.utils.tts.edge_tts.Communicate", _DummyCommunicate)

    output = tmp_path / "summary.mp3"
    asyncio.run(tts.generate_summary_audio("hello", str(output)))

    assert _DummyCommunicate.last_voice == tts.DEFAULT_TTS_VOICE


def test_generate_summary_audio_uses_custom_voice(monkeypatch, tmp_path):
    """A non-empty EDGE_TTS_VOICE should be used."""
    monkeypatch.setenv("EDGE_TTS_VOICE", "en-US-GuyNeural")
    monkeypatch.setattr("bluesky_feed_agent.utils.tts.edge_tts.Communicate", _DummyCommunicate)

    output = tmp_path / "summary.mp3"
    asyncio.run(tts.generate_summary_audio("hello", str(output)))

    assert _DummyCommunicate.last_voice == "en-US-GuyNeural"
