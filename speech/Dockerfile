# syntax=docker/dockerfile:1

# TinyASR ships only an x86_64 wheel on PyPI; on arm64 it is compiled from the
# sdist, so the Rust toolchain lives in a builder stage and only the wheel is
# copied into the runtime image.
FROM python:3.12-slim AS tinyasr-wheel
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain stable
ENV PATH=/root/.cargo/bin:$PATH
RUN pip wheel --no-cache-dir --wheel-dir /wheels tinyasr==0.3.0

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HOME=/opt/hf-cache \
    XDG_CACHE_HOME=/opt/cache \
    OPENPRONOUNCE_PHONEME_MODEL=OpenPronounce/wav2vec2-base-phones-en \
    OPENPRONOUNCE_DEVICE=cpu \
    SPEECH_THREADS=2 \
    SPEECH_TRANSCRIBE=1 \
    SPEECH_ASR=tinyasr \
    SPEECH_TINYASR_MODEL=en-es-it-pt \
    SPEECH_TTS=kokoro \
    KOKORO_MODEL=/models/kokoro-v1.0.int8.onnx \
    KOKORO_VOICES=/models/voices-v1.0.bin

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libsndfile1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /srv

# CPU-only torch wheel (aarch64 wheels exist on the CPU index; PyPI's aarch64
# torch build bundles CUDA and is several GB larger).
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch

COPY requirements.txt ./
COPY --from=tinyasr-wheel /wheels /wheels
RUN pip install --no-cache-dir -r requirements.txt /wheels/tinyasr-*.whl && rm -rf /wheels

# Kokoro int8 ONNX model (114 MB) and the 54-voice pack (28 MB), from the
# kokoro-onnx model-files-v1.1 release.
RUN mkdir -p /models \
    && python -c "import urllib.request as u; b='https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/'; [u.urlretrieve(b + n, '/models/' + n) for n in ('kokoro-v1.0.int8.onnx', 'voices-v1.0.bin')]"

COPY engine.py app.py tts.py test_console.html ./

# Bake the model weights into the image: phone model (95 MB wav2vec2),
# TinyASR en-es-it-pt + VAD, Kokoro voices (espeak-ng ships with kokoro-onnx).
RUN python -c "import engine, tts; engine.warmup(); tts.KokoroTts().warmup()"

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=4)"

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8080"]
