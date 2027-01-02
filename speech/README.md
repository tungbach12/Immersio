# speech/ — self-hosted pronunciation engine

Drop-in replacement for the Azure Speech pronunciation-assessment call (and the
Azure TTS path) that Immersio's Spring backend makes. Nothing in the frontend
changes: the backend receives the same Azure-shaped JSON it already parses in
`PronunciationAssessmentParser`.

## Stack

| Piece | Choice | Why |
| --- | --- | --- |
| Phoneme acoustic model | `OpenPronounce/wav2vec2-base-phones-en` (95M distilled wav2vec2-base, 392 espeak IPA tokens) | best accuracy/size on the 2026 table: word AUC 0.938 / Pearson 0.802 on speechocean762 vs 0.928 / 0.790 for the 316M teacher |
| Scoring | `openpronounce==1.1.0` (CTC forced alignment + GOP + models trained on speechocean762 human ratings) | phoneme-level assessment with per-word / per-phone mispronunciation probabilities |
| Transcript | `tinyasr==0.3.0` model `en-es-it-pt` (int4 TZF3, ~0.2 s per phrase) | replaces faster-whisper `base.en` (3–4 s); no posteriors, so GOP still comes from OpenPronounce |
| TTS | `kokoro-onnx==0.7.0` (`kokoro-v1.0.int8.onnx`, 54 voices, espeak-ng phonemizer) | local neural voices for every Azure voice Kokoro supports (en/es/fr/hi/it/ja/pt-br/zh); other locales (vi/de/ko) fall back to 9Router edge-tts |
| Serving | FastAPI + uvicorn | exposes the same routes Azure uses, so only the endpoint env var changes |

Per request: `compare_audio_with_text(..., prosody=False, acoustic=False,
transcription=False)` plus one TinyASR pass. Measured on the test VPS
(2 vCPU Arm, CPU-loaded): `/assess` 1.0–1.7 s for a ~2.8 s utterance (whisper
`base.en` added 3.3–4.5 s); Kokoro TTS 1.1–1.5 s per sentence on an idle box,
2.3–3.5 s when loaded. Peak RSS ≈ 1.6 GB with all models loaded.

## Endpoints

```
GET  /health
POST /cognitiveservices/v1
        Azure TTS: body = SSML -> audio/mpeg (Kokoro, else 9Router edge-tts)
POST /v1/audio/speech
        OpenAI-shaped TTS the Spring backend's RouterTtsClient posts
        ({"model": "edge-tts/<voice>" | "kokoro/<voice>", "input": "..."})
POST /speech/recognition/conversation/cognitiveservices/v1?language=en-US
        Azure pronunciation assessment:
        - header Pronunciation-Assessment: base64({"ReferenceText": "..."})
        - body: raw audio (16 kHz mono wav from the SPA; anything ffmpeg reads works)
        - returns the JSON below
POST /assess   (multipart: audio, text, lang)  — same JSON, for curl tests
GET  /         tiny browser test console (record/upload -> score, hear TTS)
```

`AzureSpeechClient` derives its URLs as `{endpoint}cognitiveservices/v1` (TTS)
and `{endpoint}speech/recognition/conversation/cognitiveservices/v1?language=en-US`
(assessment), so `Azure__Speech__Endpoint=http://immersio-speech:8080/` is the
only backend configuration needed.

### Response → DTO mapping

OpenPronounce gives every expected word and phone a *confidence*: the
probability that a human rater marks it mispronounced. Accuracy is
`round(100 * (1 - confidence))`.

| Azure field | Source |
| --- | --- |
| `NBest[0].PronScore` | OpenPronounce `score` (human-rater scale: clean TTS ≈ 80–85, adult native ≈ 72–80, unrelated audio ≈ 13) |
| `NBest[0].AccuracyScore / FluencyScore / ProsodyScore` | `scores.accuracy / fluency / prosodic` |
| `NBest[0].CompletenessScore` | spoken words / reference words |
| `Words[i].Word` | reference word (original casing) |
| `Words[i].AccuracyScore` | `100 * (1 - word.confidence)` — the word model is the one calibrated on the human word-level ratings (flag threshold 0.35) |
| `Words[i].ErrorType` | `Omission` when the word was not said, `Mispronunciation` when flagged, else `None` |
| `Words[i].Phonemes[j]` | expected IPA phone + `100 * (1 - phone.confidence)` |
| `DisplayText` | TinyASR transcript (reference text echoed when the transcript would drop words the engine scored OK) |
| `Engine` (extra, ignored by the Java parser) | `reliable`, `reasons`, raw `scores` |

Two quirks worth knowing:

* Phoneme confidences are stricter than word confidences — a native TTS voice
  often gets a high-confidence flag on a final `/z/` while the word model keeps
  the word at ~100. Per-phone accuracy is shown as detail; the word colour comes
  from the word model.
* `PronunciationAssessmentParser` force-marks trailing reference words missing
  from `DisplayText` as omissions. The shim keeps the transcript only when the
  words it loses are already flagged by the engine (mispronounced / not said);
  otherwise it echoes the reference phrase so the word-level feedback stays
  correct.

### TTS voice mapping

`tts.py` maps the 29 Azure voices the SPA offers onto Kokoro voices by locale
(`en-US`, `en-GB`, `es`, `fr`, `it`, `ja`, `pt-BR`, `zh`) keeping the gender.
`vi-VN`, `de-DE` and `ko-KR` have no Kokoro voice, so `resolve()` returns
`None` and the request falls back to 9Router edge-tts (needs
`NINE_ROUTER_API_KEY`). Kokoro audio is converted to MP3 via ffmpeg
(`libmp3lame`) because the Java client hardcodes `audio/mpeg`.

## Configuration

| Env | Default | Meaning |
| --- | --- | --- |
| `OPENPRONOUNCE_PHONEME_MODEL` | `OpenPronounce/wav2vec2-base-phones-en` | phone acoustic model |
| `OPENPRONOUNCE_DEVICE` | `cpu` | torch device |
| `SPEECH_THREADS` | `2` | torch / TinyASR CPU threads |
| `SPEECH_TRANSCRIBE` | `1` | `0` disables the transcript step entirely |
| `SPEECH_ASR` | `tinyasr` | `tinyasr` or `whisper` (needs `faster-whisper` installed) |
| `SPEECH_TINYASR_MODEL` | `en-es-it-pt` | TinyASR model id (see `tinyasr models`) |
| `SPEECH_TTS` | `kokoro` | `edge` forces the 9Router edge-tts path |
| `KOKORO_MODEL` | `/models/kokoro-v1.0.int8.onnx` | Kokoro ONNX weights |
| `KOKORO_VOICES` | `/models/voices-v1.0.bin` | Kokoro voice pack |
| `SPEECH_MAX_AUDIO_SECONDS` | `60` | request guard |
| `NINE_ROUTER_BASE_URL` | `https://9routerhelios.duckdns.org/v1` | edge-tts fallback upstream |
| `NINE_ROUTER_API_KEY` | empty | Bearer for 9Router TTS (compose passes it from `.env`) |
| `XDG_CACHE_HOME` | `/opt/cache` | TinyASR model cache (baked at build) |

## Build & run

```bash
docker build -t immersio-speech ./speech
docker run --rm -p 8080:8080 immersio-speech
curl -F audio=@sample.wav -F text="Three thin thieves thought about this." \
     http://127.0.0.1:8080/assess
```

The build compiles `tinyasr` from its sdist in a Rust builder stage (PyPI has
no aarch64 wheel), downloads the Kokoro int8 model + voice pack (142 MB), and
warms every model so the container starts hot.

Production: `docker-compose.yml` service `immersio-speech` (2.5 GB memory
limit, models baked into the image), image built for `linux/arm64` by the
`build-speech` job in `.github/workflows/deploy.yml`, endpoint wired through
`Azure__Speech__Endpoint` in the deploy step.

Local dev without Docker: `pip install -r speech/requirements.txt`, install
`tinyasr` from source if on arm64, then `uvicorn app:app --port 8090` from
inside `speech/`.

## Licence

`openpronounce` and `OpenPronounce/wav2vec2-base-phones-en` are
**AGPL-3.0-or-later**. Internal use is fine; shipping Immersio as a closed
product requires a commercial licence or an in-house GOP implementation (the
acoustic model is swappable via `OPENPRONOUNCE_PHONEME_MODEL`). TinyASR and
Kokoro are Apache-2.0; kokoro-onnx is MIT.
