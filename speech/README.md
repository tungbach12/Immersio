# speech/ — self-hosted pronunciation engine

Drop-in replacement for the Azure Speech pronunciation-assessment call (and the
Azure TTS fallback path) that Immersio's Spring backend makes. Nothing in the
frontend changes: the backend receives the same Azure-shaped JSON it already
parses in `PronunciationAssessmentParser`.

## Stack

| Piece | Choice | Why |
| --- | --- | --- |
| Phoneme acoustic model | `OpenPronounce/wav2vec2-base-phones-en` (95M distilled wav2vec2-base, 392 espeak IPA tokens) | best accuracy/size on the 2026 table: word AUC 0.938 / Pearson 0.802 on speechocean762 vs 0.928 / 0.790 for the 316M teacher |
| Scoring | `openpronounce==1.1.0` (CTC forced alignment + GOP + models trained on speechocean762 human ratings) | phoneme-level assessment with per-word / per-phone mispronunciation probabilities |
| Transcript | `faster-whisper` `base.en` int8 (optional, `SPEECH_TRANSCRIBE=0` disables; `SPEECH_WHISPER_MODEL=tiny.en` is ~2× faster) | the 960h CTC head in OpenPronounce has WER ≈ 0.48 — too poor for display |
| Serving | FastAPI + uvicorn | exposes the same routes Azure uses, so only the endpoint env var changes |

Per request: `compare_audio_with_text(..., prosody=False, acoustic=False,
transcription=False)` — no gTTS network calls, no 1.2 GB wav2vec2-large, no
pitch extraction. Measured on the test VPS (2 vCPU Arm, CPU-loaded): compare
2.3–2.5 s, whisper `base.en` 3.3–4.5 s (`tiny.en` 1.8–2.0 s) for a ~2.8 s
utterance; peak RSS ≈ 1.3 GB with both models loaded.

## Endpoints

```
GET  /health
POST /cognitiveservices/v1
        Azure TTS: body = SSML, returns audio/mpeg (proxied to 9Router edge-tts)
POST /speech/recognition/conversation/cognitiveservices/v1?language=en-US
        Azure pronunciation assessment:
        - header Pronunciation-Assessment: base64({"ReferenceText": "..."})
        - body: raw audio (16 kHz mono wav from the SPA; anything ffmpeg reads works)
        - returns the JSON below
POST /assess   (multipart: audio, text, lang)  — same JSON, for curl tests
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
| `DisplayText` | faster-whisper transcript |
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

## Configuration

| Env | Default | Meaning |
| --- | --- | --- |
| `OPENPRONOUNCE_PHONEME_MODEL` | `OpenPronounce/wav2vec2-base-phones-en` | phone acoustic model |
| `OPENPRONOUNCE_DEVICE` | `cpu` | torch device |
| `SPEECH_THREADS` | `2` | torch/whisper CPU threads |
| `SPEECH_TRANSCRIBE` | `1` | `0` disables faster-whisper entirely |
| `SPEECH_WHISPER_MODEL` | `base.en` | faster-whisper model name (`tiny.en` for speed) |
| `SPEECH_MAX_AUDIO_SECONDS` | `60` | request guard |
| `NINE_ROUTER_BASE_URL` | `https://9routerhelios.duckdns.org/v1` | TTS proxy upstream |
| `NINE_ROUTER_API_KEY` | empty | Bearer for 9Router TTS (compose passes it from `.env`) |

## Build & run

```bash
docker build -t immersio-speech ./speech
docker run --rm -p 8080:8080 immersio-speech
curl -F audio=@sample.wav -F text="Three thin thieves thought about this." \
     http://127.0.0.1:8080/assess
```

Production: `docker-compose.yml` service `immersio-speech` (2.5 GB memory
limit, models baked into the image), image built for `linux/arm64` by the
`build-speech` job in `.github/workflows/deploy.yml`, endpoint wired through
`Azure__Speech__Endpoint` in the deploy step.

Local dev without Docker: `pip install -r speech/requirements.txt` then
`uvicorn app:app --port 8090` from inside `speech/`.

## Licence

`openpronounce` and `OpenPronounce/wav2vec2-base-phones-en` are
**AGPL-3.0-or-later**. Internal use is fine; shipping Immersio as a closed
product requires a commercial licence or an in-house GOP implementation (the
acoustic model is swappable via `OPENPRONOUNCE_PHONEME_MODEL`).
