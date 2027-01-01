FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HOME=/opt/hf-cache \
    OPENPRONOUNCE_PHONEME_MODEL=OpenPronounce/wav2vec2-base-phones-en \
    OPENPRONOUNCE_DEVICE=cpu \
    SPEECH_THREADS=2 \
    SPEECH_TRANSCRIBE=1 \
    SPEECH_WHISPER_MODEL=base.en

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libsndfile1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /srv

# CPU-only torch wheel (aarch64 wheels exist on the CPU index; PyPI's aarch64
# torch build bundles CUDA and is several GB larger).
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY engine.py app.py ./

# Bake the phone model (95M distilled wav2vec2-base) and the int8 whisper
# transcript model into the image so the container starts warm.
RUN python -c "import engine; engine.warmup()"

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=4)"

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8080"]
