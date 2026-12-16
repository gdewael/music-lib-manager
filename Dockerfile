FROM python:3.12-slim-trixie

# --- System dependencies -----------------------------------------------------
# build-essential + lib*-dev: required by essentia-tensorflow at import time
# ffmpeg: M4A->Opus transcode, thumbnail embedding, in-place transcode
# libchromaprint-tools: provides the `fpcalc` binary used for fingerprint dedup
# rsgain: ReplayGain tagging
# wget: fetches Essentia's ML models at build time (see download_models.sh)
# git: clones Essentia-to-Metadata at build time
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        libfftw3-dev \
        libavcodec-dev \
        libavformat-dev \
        libavutil-dev \
        libswresample-dev \
        libsamplerate0-dev \
        libtag1-dev \
        libchromaprint-dev \
        libyaml-dev \
        wget \
        git \
        ffmpeg \
        libchromaprint-tools \
        rsgain \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# --- Essentia (mood/genre tagging) -------------------------------------------
ARG ESSENTIA_REPO=https://github.com/gdewael/Essentia-to-Metadata.git
ARG ESSENTIA_REF=51094d230ce6b6c2444e868fdc536736411deb97

WORKDIR /app/essentia

RUN uv pip install --system --no-cache essentia-tensorflow

RUN git clone "${ESSENTIA_REPO}" src \
    && git -C src checkout "${ESSENTIA_REF}" \
    && rm -rf src/.git

RUN uv pip install --system --no-cache mutagen numpy

ENV HOME=/app/essentia
RUN sed -i 's/\r$//' src/download_models.sh && bash src/download_models.sh

RUN mv src/tag_music.py . && rm -rf src

# Suppress noisy TensorFlow logs (INFO + WARNING) when analyze.py shells out to tag_music.py
ENV TF_CPP_MIN_LOG_LEVEL=3

# --- mlm itself ----------------------------------------------------------------
WORKDIR /app
COPY pyproject.toml .
COPY src src
RUN uv pip install --system --no-cache .

# Deno: the JS runtime yt-dlp needs to solve YouTube's signature/n challenges. Without it
# the default web clients get 403 on stream URLs, and the android client (the old
# workaround) went SABR-only in Dec 2026 and returns no audio at all.
RUN uv pip install --system --no-cache deno && deno --version

ENV PYTHONUNBUFFERED=1

CMD ["python", "-m", "mlm.main"]
