"""FastAPI wrapper exposing the Immersio pronunciation engine with Azure-compatible routes.

Routes
------
GET  /health
POST /cognitiveservices/v1
        Azure Speech text-to-speech (SSML body, ``X-Microsoft-OutputFormat``) ->
        audio/mpeg.  Proxies to the 9Router ``/audio/speech`` (edge-tts/<voice>)
        endpoint, the same path the Spring backend already prefers.

POST /speech/recognition/conversation/cognitiveservices/v1?language=en-US
        Azure Speech short-audio pronunciation assessment.  Body: raw audio
        bytes (16 kHz mono WAV from the SPA, any ffmpeg-readable format is
        accepted).  Header ``Pronunciation-Assessment``: base64 JSON with
        ``ReferenceText`` (what the backend sends).  Returns Azure-shaped JSON
        parsed by Immersio's ``PronunciationAssessmentParser``.

POST /assess
        Convenience multipart endpoint (``audio`` file + ``text`` form field)
        returning the same Azure-shaped JSON — handy for curl tests.
"""
from __future__ import annotations

import base64
import html
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response

import engine

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
LOG = logging.getLogger("immersio.speech")

NINE_ROUTER_BASE_URL = os.environ.get("NINE_ROUTER_BASE_URL", "https://9routerhelios.duckdns.org/v1").rstrip("/")
NINE_ROUTER_API_KEY = os.environ.get("NINE_ROUTER_API_KEY", "").strip()
DEFAULT_VOICE = "en-US-JennyNeural"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    started = time.time()
    try:
        engine.warmup()
    except Exception:  # noqa: BLE001
        LOG.exception("warmup failed; will load models lazily")
    LOG.info("service ready in %.1fs", time.time() - started)
    yield


app = FastAPI(title="Immersio pronunciation engine", version="1.0.0", lifespan=lifespan)


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "engine": "openpronounce",
        "engine_version": engine._engine_version(),
        "phone_model": engine.PHONE_MODEL_NAME,
        "transcribe": engine.TRANSCRIBE,
        "whisper_model": engine.WHISPER_MODEL_NAME if engine.TRANSCRIBE else None,
        "threads": engine.SPEECH_THREADS,
    }


# ---------------------------------------------------------------------------
# Azure-compatible pronunciation assessment
# ---------------------------------------------------------------------------

def _parse_assessment_header(value: str | None) -> dict:
    if not value:
        return {}
    raw = value.strip()
    # Azure sends base64(JSON); tolerate plain JSON too.
    if not raw.startswith("{"):
        try:
            raw = base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8")
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"Invalid Pronunciation-Assessment header: {exc}") from exc
    try:
        return json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Invalid Pronunciation-Assessment JSON: {exc}") from exc


@app.post("/speech/recognition/conversation/cognitiveservices/v1")
async def azure_assess(request: Request, language: str = "en-US") -> JSONResponse:
    params = _parse_assessment_header(request.headers.get("Pronunciation-Assessment"))
    reference = params.get("ReferenceText") or ""
    if not reference.strip():
        raise HTTPException(status_code=400, detail="ReferenceText is required")
    audio = await request.body()
    if not audio:
        raise HTTPException(status_code=400, detail="Audio body is empty")
    try:
        payload = engine.assess(audio, reference, lang=language)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(payload)


@app.post("/assess")
async def assess_multipart(
    audio: UploadFile = File(...),
    text: str = Form(...),
    lang: str = Form("en"),
) -> JSONResponse:
    data = await audio.read()
    try:
        payload = engine.assess(data, text, lang=lang)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(payload)


# ---------------------------------------------------------------------------
# Azure-compatible TTS (SSML -> MP3 via 9Router edge-tts)
# ---------------------------------------------------------------------------

_VOICE_RE = re.compile(r"<voice[^>]*\bname\s*=\s*['\"]([^'\"]+)['\"]", re.IGNORECASE)
_BODY_RE = re.compile(r"<voice[^>]*>(.*?)</voice>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")


def parse_ssml(ssml: str) -> tuple[str, str]:
    """Extract (voice, text) from an Azure SSML document."""
    voice_match = _VOICE_RE.search(ssml)
    voice = voice_match.group(1).strip() if voice_match else DEFAULT_VOICE
    body_match = _BODY_RE.search(ssml)
    body = body_match.group(1) if body_match else ssml
    text = html.unescape(_TAG_RE.sub("", body))
    text = " ".join(text.split()).strip()
    return voice, text


@app.post("/cognitiveservices/v1")
async def azure_tts(request: Request) -> Response:
    ssml = (await request.body()).decode("utf-8", errors="replace")
    if not ssml.strip():
        raise HTTPException(status_code=400, detail="SSML body is empty")
    voice, text = parse_ssml(ssml)
    if not text:
        raise HTTPException(status_code=400, detail="SSML contains no text")
    if not NINE_ROUTER_BASE_URL:
        raise HTTPException(status_code=503, detail="9Router TTS backend is not configured")
    body = {"model": f"edge-tts/{voice}", "input": text}
    headers = {"Content-Type": "application/json"}
    if NINE_ROUTER_API_KEY:
        headers["Authorization"] = f"Bearer {NINE_ROUTER_API_KEY}"
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            upstream = await client.post(f"{NINE_ROUTER_BASE_URL}/audio/speech", json=body, headers=headers)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"9Router TTS request failed: {exc}") from exc
    if upstream.status_code < 200 or upstream.status_code >= 300:
        raise HTTPException(status_code=upstream.status_code,
                            detail=f"9Router TTS error: {upstream.text[:300]}")
    return Response(content=upstream.content, media_type="audio/mpeg")
