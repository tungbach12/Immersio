"""Immersio pronunciation engine.

Wraps `openpronounce` 1.1 (wav2vec2 phoneme CTC + GOP + models trained on human
ratings from speechocean762) running the distilled base phone model
(`OpenPronounce/wav2vec2-base-phones-en`, 95M params), adds an optional
faster-whisper transcript, and maps everything to the Azure Speech
"Pronunciation Assessment" JSON shape that Immersio's
`PronunciationAssessmentParser` already parses.

Mapping notes
-------------
OpenPronounce reports, for each expected word / phone, a *confidence* in
[0, 1]: the probability that a human rater marks that word / phone as
mispronounced.  We expose accuracy as ``round(100 * (1 - confidence))``:

* phoneme accuracy = 100 * (1 - phone.confidence)
* word accuracy    = 100 * (1 - word.confidence)   (the word model is the one
  calibrated against the human word-level ratings, threshold 0.35)
* missing word     -> ErrorType "Omission", accuracy 0
* mispronounced    -> ErrorType "Mispronunciation"
* overall PronScore = OpenPronounce "score" (human-rater scale 0-100, adult
  native reading ~72-80, clean TTS ~80-85, unrelated audio ~13)
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
import threading
import unicodedata
import wave
from typing import Any

LOG = logging.getLogger("immersio.speech")

# Must be set before openpronounce is imported (phone model is read at import).
os.environ.setdefault("OPENPRONOUNCE_PHONEME_MODEL", "OpenPronounce/wav2vec2-base-phones-en")
os.environ.setdefault("OPENPRONOUNCE_DEVICE", "cpu")

import numpy as np  # noqa: E402

SPEECH_THREADS = int(os.environ.get("SPEECH_THREADS", "2"))

import torch  # noqa: E402

torch.set_num_threads(SPEECH_THREADS)

from openpronounce import compare_audio_with_text, load_audio  # noqa: E402
from openpronounce.phones import PHONE_MODEL_NAME  # noqa: E402

TRANSCRIBE = os.environ.get("SPEECH_TRANSCRIBE", "1").strip().lower() not in (
    "", "0", "false", "no", "off",
)
# ASR backend: "tinyasr" (default, ~0.2 s per phrase, int4 TZF3 model) or "whisper".
ASR_BACKEND = os.environ.get("SPEECH_ASR", "tinyasr").strip().lower()
TINYASR_MODEL_NAME = os.environ.get("SPEECH_TINYASR_MODEL", "en-es-it-pt")
WHISPER_MODEL_NAME = os.environ.get("SPEECH_WHISPER_MODEL", "base.en")
MAX_AUDIO_SECONDS = float(os.environ.get("SPEECH_MAX_AUDIO_SECONDS", "60"))
SAMPLE_RATE = 16000

_infer_lock = threading.Lock()
_whisper_model: Any = None
_whisper_lock = threading.Lock()
_tinyasr_model: Any = None
_tinyasr_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Audio helpers
# ---------------------------------------------------------------------------

def decode_audio(audio_bytes: bytes) -> np.ndarray:
    """Decode any audio blob (wav / webm / mp3 / ogg / m4a) to a 16 kHz mono float32 array."""
    if not audio_bytes:
        raise ValueError("Empty audio payload")
    suffix = ".wav" if audio_bytes[:4] == b"RIFF" else ".bin"
    tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    try:
        tmp.write(audio_bytes)
        tmp.close()
        waveform = load_audio(tmp.name)
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
    waveform = np.asarray(waveform, dtype=np.float32)
    if waveform.size == 0:
        raise ValueError("Audio contains no samples")
    if waveform.size > MAX_AUDIO_SECONDS * SAMPLE_RATE:
        raise ValueError(f"Audio is longer than {MAX_AUDIO_SECONDS:.0f}s")
    if waveform.size < int(0.15 * SAMPLE_RATE):
        raise ValueError("Audio is too short (< 0.15s)")
    return waveform


# ---------------------------------------------------------------------------
# Transcript (TinyASR by default, faster-whisper optional)
# ---------------------------------------------------------------------------

def _get_whisper() -> Any:
    global _whisper_model
    if _whisper_model is None:
        with _whisper_lock:
            if _whisper_model is None:
                from faster_whisper import WhisperModel

                LOG.info("Loading faster-whisper model %s", WHISPER_MODEL_NAME)
                _whisper_model = WhisperModel(
                    WHISPER_MODEL_NAME,
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=SPEECH_THREADS,
                )
    return _whisper_model


def _get_tinyasr() -> Any:
    global _tinyasr_model
    if _tinyasr_model is None:
        with _tinyasr_lock:
            if _tinyasr_model is None:
                from tinyasr import Model as TinyAsrModel

                LOG.info("Loading TinyASR model %s", TINYASR_MODEL_NAME)
                _tinyasr_model = TinyAsrModel(TINYASR_MODEL_NAME, threads=SPEECH_THREADS)
    return _tinyasr_model


def _write_wav16(waveform: np.ndarray) -> str:
    """Write 16 kHz mono float32 samples to a temporary 16-bit PCM WAV; return its path."""
    pcm = (np.clip(waveform, -1.0, 1.0) * 32767.0).astype("<i2")
    tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    try:
        with wave.open(tmp, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(SAMPLE_RATE)
            wav.writeframes(pcm.tobytes())
    finally:
        tmp.close()
    return tmp.name


def _tinyasr_language(model: Any, lang: str) -> str:
    """Map an Immersio language code (en-US, vi...) to one TinyASR accepts for this model."""
    supported = tuple(getattr(model, "languages", ()) or ())
    flat = (lang or "en").split("-")[0].split("_")[0].lower()
    if flat in supported:
        return flat
    return supported[0] if supported else "en"


def transcribe(waveform: np.ndarray, lang: str = "en") -> str | None:
    """Transcript of the utterance (None when disabled/failed)."""
    if not TRANSCRIBE:
        return None
    if ASR_BACKEND == "whisper":
        try:
            model = _get_whisper()
            segments, _info = model.transcribe(
                waveform,
                language="en",
                beam_size=1,
                vad_filter=False,
                condition_on_previous_text=False,
                without_timestamps=True,
            )
            text = " ".join(segment.text.strip() for segment in segments).strip()
            return text or None
        except Exception:  # noqa: BLE001 - transcript is optional, never fail the assessment
            LOG.exception("faster-whisper transcription failed")
            return None
    try:
        model = _get_tinyasr()
        path = _write_wav16(waveform)
        try:
            result = model.transcribe(path, language=_tinyasr_language(model, lang))
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        text = " ".join((result.text or "").split()).strip()
        text = re.sub(r"\.{2,}$", ".", text)  # TinyASR ends phrases with "..."
        return text or None
    except Exception:  # noqa: BLE001 - transcript is optional, never fail the assessment
        LOG.exception("tinyasr transcription failed")
        return None


# ---------------------------------------------------------------------------
# Word alignment helpers (mirror PronunciationAssessmentParser in the Java backend)
# ---------------------------------------------------------------------------

def _is_punct(ch: str) -> bool:
    return unicodedata.category(ch).startswith("P") and ch not in ("'", "\u2019")


def normalize_words(text: str | None) -> list[str]:
    """Lowercase, turn punctuation (except apostrophes) into spaces, split."""
    if not text:
        return []
    cleaned = "".join(" " if _is_punct(ch) else ch for ch in text)
    return [w.lower().replace("\u2019", "'") for w in cleaned.split() if w]


def _levenshtein(a: str, b: str) -> int:
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(cur[j - 1] + 1, prev[j] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def align_last_spoken_index(reference_words: list[str], spoken_words: list[str]) -> int:
    """Same greedy rule as Java PronunciationAssessmentParser.alignLastSpokenIndex."""
    last = -1
    t_pointer = 0
    for r, reference in enumerate(reference_words):
        for t in range(t_pointer, len(spoken_words)):
            spoken = spoken_words[t]
            if reference == spoken or _levenshtein(reference, spoken) <= (2 if len(reference) > 4 else 1):
                last = r
                t_pointer = t + 1
                break
    return last


def _display_words(reference_text: str, words: list[dict[str, Any]]) -> list[str]:
    """Reference words with their original casing/punctuation stripped, when positions line up."""
    tokens: list[str] = []
    for raw in (reference_text or "").split():
        token = "".join(ch for ch in raw if not _is_punct(ch))
        if token:
            tokens.append(token)
    if len(tokens) == len(words):
        return tokens
    return [str(w.get("word", "")) for w in words]


# ---------------------------------------------------------------------------
# OpenPronounce -> Azure JSON
# ---------------------------------------------------------------------------

def _ticks(seconds: float | None) -> int:
    """Seconds -> Azure 100-nanosecond ticks."""
    return max(0, int(round((seconds or 0.0) * 1e7)))


def _accuracy(probability: float | None) -> int:
    """Mispronunciation probability -> 0..100 accuracy."""
    p = 0.0 if probability is None else min(1.0, max(0.0, float(probability)))
    return int(round(100.0 * (1.0 - p)))


def build_azure_response(result: dict[str, Any], reference_text: str, transcript: str | None) -> dict[str, Any]:
    """Map an OpenPronounce `compare_audio_with_text` result to Azure's short-audio JSON."""
    differences = result.get("differences") or {}
    words = differences.get("words") or []
    display_words = _display_words(reference_text, words)

    azure_words: list[dict[str, Any]] = []
    missing_count = 0
    for index, word in enumerate(words):
        missing = bool(word.get("missing"))
        mispronounced = bool(word.get("mispronounced"))
        phone_nodes: list[dict[str, Any]] = []
        for phone in word.get("phones") or []:
            conf = float(phone.get("confidence") or 0.0)
            symbol = str(phone.get("expected") or "")
            if not symbol:
                continue
            phone_nodes.append({
                "Phoneme": symbol,
                "AccuracyScore": 0 if missing else _accuracy(conf),
                "Offset": _ticks(phone.get("start")),
                "Duration": _ticks((phone.get("end") or 0.0) - (phone.get("start") or 0.0)),
            })
        if missing:
            missing_count += 1
            error_type = "Omission"
            word_accuracy = 0
        else:
            word_accuracy = _accuracy(word.get("confidence"))
            error_type = "Mispronunciation" if mispronounced else "None"

        word_text = display_words[index] if index < len(display_words) else str(word.get("word", ""))
        azure_words.append({
            "Word": word_text,
            "Offset": _ticks(word.get("start")),
            "Duration": _ticks((word.get("end") or 0.0) - (word.get("start") or 0.0)),
            "AccuracyScore": word_accuracy,
            "ErrorType": error_type,
            "PronunciationAssessment": {"AccuracyScore": word_accuracy, "ErrorType": error_type},
            "Phonemes": phone_nodes,
        })

    # The Java parser marks trailing reference words that do not appear in
    # DisplayText as omissions.  Keep the real transcript when the words the
    # transcript loses are already flagged by the engine (mispronounced or not
    # said) — otherwise the transcript probably misheard a good word, so fall
    # back to echoing the reference phrase to protect the word-level feedback.
    reference_words = normalize_words(reference_text)
    if transcript:
        last_spoken = align_last_spoken_index(reference_words, normalize_words(transcript))
        last_present = max((i for i, w in enumerate(words) if not w.get("missing")), default=-1)
        if last_spoken < last_present:
            tail_has_good_word = any(
                not words[i].get("missing") and not words[i].get("mispronounced")
                for i in range(last_spoken + 1, min(last_present, len(words) - 1) + 1)
            )
            if tail_has_good_word:
                LOG.info("transcript inconsistent with alignment (last_spoken=%s < last_present=%s); "
                         "using the reference phrase as DisplayText", last_spoken, last_present)
                transcript = None
    display_text = transcript or reference_text

    scores = result.get("scores") or {}
    total = int(round(float(result.get("score") or 0.0)))
    accuracy = int(round(float(scores.get("accuracy", total))))
    fluency = int(round(float(scores.get("fluency", total))))
    prosody = int(round(float(scores.get("prosodic", accuracy))))
    completeness = int(round(100.0 * (len(words) - missing_count) / len(words))) if words else 0

    duration_ticks = _ticks((result.get("audio_quality") or {}).get("duration"))
    word_duration_ticks = max(
        (_ticks(w.get("end") or 0.0) for w in words), default=0
    )
    if duration_ticks == 0:
        duration_ticks = word_duration_ticks

    pronunciation_assessment = {
        "AccuracyScore": accuracy,
        "FluencyScore": fluency,
        "CompletenessScore": completeness,
        "ProsodyScore": prosody,
        "PronScore": total,
    }
    n_best = {
        "Confidence": round(max(0.0, min(1.0, total / 100.0)), 3),
        "Lexical": display_text,
        "Display": display_text,
        **pronunciation_assessment,
        "PronunciationAssessment": dict(pronunciation_assessment),
        "Words": azure_words,
    }
    return {
        "RecognitionStatus": "Success",
        "DisplayText": display_text,
        "Offset": 0,
        "Duration": duration_ticks,
        "NBest": [n_best],
        "Engine": {
            "name": "openpronounce",
            "version": _engine_version(),
            "phoneModel": PHONE_MODEL_NAME,
            "reliable": bool(result.get("reliable")),
            "reasons": result.get("reasons") or [],
            "scores": scores,
        },
    }


def _engine_version() -> str:
    try:
        import openpronounce

        return str(getattr(openpronounce, "__version__", "unknown"))
    except Exception:  # noqa: BLE001
        return "unknown"


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------

def assess(audio_bytes: bytes, reference_text: str, lang: str = "en") -> dict[str, Any]:
    """Assess `audio_bytes` against `reference_text`, returning Azure-shaped JSON."""
    if not reference_text or not reference_text.strip():
        raise ValueError("Reference text is required")
    waveform = decode_audio(audio_bytes)
    flat_lang = (lang or "en").split("-")[0].split("_")[0].lower()
    with _infer_lock:
        result = compare_audio_with_text(
            waveform,
            reference_text,
            lang=flat_lang,
            prosody=False,
            acoustic=False,
            transcription=False,
        )
    transcript = transcribe(waveform, lang=flat_lang)
    return build_azure_response(result, reference_text, transcript)


def warmup() -> None:
    """Load the phone model (and whisper when enabled) so the first request is fast."""
    with _infer_lock:
        silence = np.zeros(SAMPLE_RATE // 2, dtype=np.float32)
        try:
            compare_audio_with_text(silence, "hello", lang="en", prosody=False, acoustic=False, transcription=False)
        except Exception:  # noqa: BLE001 - warmup must never prevent startup
            LOG.exception("phone model warmup failed (will load lazily)")
    if TRANSCRIBE:
        if ASR_BACKEND == "whisper":
            try:
                _get_whisper()
            except Exception:  # noqa: BLE001
                LOG.exception("whisper warmup failed (transcript disabled)")
        else:
            try:
                _get_tinyasr()
            except Exception:  # noqa: BLE001
                LOG.exception("tinyasr warmup failed (transcript disabled)")
    LOG.info("warmup done: phone_model=%s asr=%s transcribe=%s model=%s threads=%s",
             PHONE_MODEL_NAME, ASR_BACKEND, TRANSCRIBE,
             WHISPER_MODEL_NAME if ASR_BACKEND == "whisper" else TINYASR_MODEL_NAME, SPEECH_THREADS)
