"""Local Kokoro TTS (kokoro-onnx, int8) behind Azure voice names.

Maps the Azure Neural voice ids Immersio's frontend sends (``en-US-JennyNeural``
...) onto Kokoro v1.0 voices.  Locales Kokoro does not cover (vi-VN, de-DE,
ko-KR) return ``None`` from :func:`resolve` so the caller can fall back to the
9Router edge-tts route.

Output is MP3 (libmp3lame via ffmpeg) so the Spring backend, which hardcodes
``audio/mpeg`` for ``/api/practice/tts``, stays untouched.
"""
from __future__ import annotations

import logging
import os
import subprocess
import threading
from typing import Any

LOG = logging.getLogger("immersio.tts")

KOKORO_MODEL_PATH = os.environ.get("KOKORO_MODEL", "/models/kokoro-v1.0.int8.onnx")
KOKORO_VOICES_PATH = os.environ.get("KOKORO_VOICES", "/models/voices-v1.0.bin")

# Azure voice id -> (kokoro voice, espeak language code)
AZURE_TO_KOKORO: dict[str, tuple[str, str]] = {
    # English (US)
    "en-US-JennyNeural": ("af_heart", "en-us"),
    "en-US-AriaNeural": ("af_bella", "en-us"),
    "en-US-GuyNeural": ("am_michael", "en-us"),
    "en-US-DavisNeural": ("am_onyx", "en-us"),
    "en-US-JaneNeural": ("af_nicole", "en-us"),
    "en-US-TonyNeural": ("am_adam", "en-us"),
    # English (GB)
    "en-GB-SoniaNeural": ("bf_emma", "en-gb"),
    "en-GB-RyanNeural": ("bm_george", "en-gb"),
    # Spanish
    "es-ES-ElviraNeural": ("ef_dora", "es"),
    "es-ES-AlvaroNeural": ("em_alex", "es"),
    # French (female only in Kokoro v1.0)
    "fr-FR-DeniseNeural": ("ff_siwis", "fr-fr"),
    "fr-FR-HenriNeural": ("ff_siwis", "fr-fr"),
    "fr-FR-EloiseNeural": ("ff_siwis", "fr-fr"),
    # Italian
    "it-IT-ElsaNeural": ("if_sara", "it"),
    "it-IT-DiegoNeural": ("im_nicola", "it"),
    # Japanese
    "ja-JP-NanamiNeural": ("jf_alpha", "ja"),
    "ja-JP-KeitaNeural": ("jm_kumo", "ja"),
    "ja-JP-AoiNeural": ("jf_gongitsune", "ja"),
    "ja-JP-DaichiNeural": ("jm_kumo", "ja"),
    # Chinese (Mandarin)
    "zh-CN-XiaoxiaoNeural": ("zf_xiaoxiao", "cmn"),
    "zh-CN-YunxiNeural": ("zm_yunxi", "cmn"),
    "zh-CN-XiaohanNeural": ("zf_xiaoni", "cmn"),
    "zh-CN-YunyangNeural": ("zm_yunyang", "cmn"),
}

# Fallback when an unknown voice id of a supported locale arrives: (female, male, lang)
LOCALE_FALLBACK: dict[str, tuple[str, str, str]] = {
    "en-us": ("af_heart", "am_michael", "en-us"),
    "en-gb": ("bf_emma", "bm_george", "en-gb"),
    "es": ("ef_dora", "em_alex", "es"),
    "fr": ("ff_siwis", "ff_siwis", "fr-fr"),
    "it": ("if_sara", "im_nicola", "it"),
    "ja": ("jf_alpha", "jm_kumo", "ja"),
    "zh": ("zf_xiaoxiao", "zm_yunyang", "cmn"),
    "pt": ("pf_dora", "pm_alex", "pt-br"),
    "hi": ("hf_alpha", "hm_omega", "hi"),
}

_MALE_HINTS = ("guy", "davis", "tony", "ryan", "alvaro", "henri", "diego", "keita",
               "daichi", "yunxi", "yunyang", "male", "namminh", "injoon", "conrad")

# Kokoro voice prefix -> espeak language code (for direct kokoro voice names)
_VOICE_LANG = {
    "af": "en-us", "am": "en-us",
    "bf": "en-gb", "bm": "en-gb",
    "ef": "es", "em": "es",
    "ff": "fr-fr",
    "hf": "hi", "hm": "hi",
    "if": "it", "im": "it",
    "jf": "ja", "jm": "ja",
    "pf": "pt-br", "pm": "pt-br",
    "zf": "cmn", "zm": "cmn",
}


def clean_voice(voice: str | None) -> str:
    """Strip provider prefixes (``edge-tts/``, ``kokoro/``) from a voice id."""
    name = (voice or "").strip()
    if "/" in name:
        name = name.split("/", 1)[1].strip()
    return name or "en-US-JennyNeural"


def resolve(voice: str | None) -> tuple[str, str] | None:
    """Return ``(kokoro_voice, lang)`` for an Azure voice id, or ``None`` if Kokoro cannot speak it."""
    name = clean_voice(voice)
    if name in AZURE_TO_KOKORO:
        return AZURE_TO_KOKORO[name]
    # Kokoro voice name passed directly (e.g. "kokoro/af_heart")
    prefix, _, suffix = name.partition("_")
    if suffix and prefix in _VOICE_LANG:
        return name, _VOICE_LANG[prefix]
    parts = name.split("-")
    locale = (parts[0] + "-" + parts[1]).lower() if len(parts) >= 2 else (name or "en").lower()
    lang_key = locale.split("-")[0]
    entry = LOCALE_FALLBACK.get(locale) or LOCALE_FALLBACK.get(lang_key)
    if not entry:
        return None
    female, male, lang = entry
    lowered = name.lower()
    if any(hint in lowered for hint in _MALE_HINTS):
        return male, lang
    return female, lang


def wav_to_mp3(samples: Any, sample_rate: int, bitrate: str = "64k") -> bytes:
    """Encode mono float32 samples to MP3 with ffmpeg."""
    import numpy as np

    pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    proc = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "s16le", "-ar", str(sample_rate), "-ac", "1", "-i", "pipe:0",
            "-codec:a", "libmp3lame", "-b:a", bitrate, "-f", "mp3", "pipe:1",
        ],
        input=pcm, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg mp3 encode failed: {proc.stderr.decode(errors='replace')[-300:]}")
    return proc.stdout


class KokoroTts:
    """Thread-safe lazily-loaded Kokoro v1.0 ONNX synthesizer."""

    def __init__(self) -> None:
        self._engine: Any = None
        self._lock = threading.Lock()

    def available(self) -> bool:
        return os.path.isfile(KOKORO_MODEL_PATH) and os.path.isfile(KOKORO_VOICES_PATH)

    def _load(self) -> Any:
        if self._engine is None:
            with self._lock:
                if self._engine is None:
                    from kokoro_onnx import Kokoro

                    LOG.info("Loading Kokoro TTS %s", KOKORO_MODEL_PATH)
                    self._engine = Kokoro(KOKORO_MODEL_PATH, KOKORO_VOICES_PATH)
        return self._engine

    def warmup(self) -> None:
        if self.available():
            self._load()
        else:
            LOG.warning("Kokoro model files not found (%s, %s)", KOKORO_MODEL_PATH, KOKORO_VOICES_PATH)

    def synthesize_mp3(self, text: str, voice: str | None, speed: float = 1.0) -> bytes | None:
        """Synthesize `text`; returns MP3 bytes, or ``None`` when the locale is not supported."""
        resolved = resolve(voice)
        if resolved is None:
            return None
        kokoro_voice, lang = resolved
        engine = self._load()
        samples, sample_rate = engine.create(text, voice=kokoro_voice, speed=speed, lang=lang)
        return wav_to_mp3(samples, sample_rate)
