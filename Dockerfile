# Stage 1: Build the client (Gemini Voice Studio)
FROM node:22-slim as client
WORKDIR /app/demos/voice-studio
COPY demos/voice-studio/package*.json ./
RUN npm ci
COPY demos/voice-studio/ ./
RUN npm run build


# Stage 2: Build the server
FROM python:3.12-slim as server
WORKDIR /app

# Apply security patches and install required system-level dependencies
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    build-essential \
    libjpeg-dev \
    zlib1g-dev \
    libsndfile1-dev \
    && rm -rf /var/lib/apt/lists/*

COPY server/requirements.txt .
RUN pip install --no-cache-dir --upgrade pip setuptools wheel && \
    pip install --no-cache-dir -r requirements.txt && \
    python -m spacy download en_core_web_sm
COPY server/ .
RUN rm -f /app/*sa_key*.json /app/.env /app/*credentials*.json /app/voice_cloning_key_*.txt /app/*voicekey*.txt /app/*.wav
COPY --from=client /app/demos/voice-studio/dist ./demos/voice-studio/dist
COPY --from=client /app/demos/voice-studio/dist ./client/dist

# Bundled Apache-2.0 DPDFNet baseline model for zero-cold-start split-lane denoising.
ENV DPDFNET_MODEL_PATH="/app/assets/models/dpdfnet_baseline.onnx"

# Prevent native BLAS / ONNX / Krisp libraries from spawning thread pools per container.
ENV OPENBLAS_NUM_THREADS=1

# Optional licensed Krisp VIVA wheel (fail-open when absent; drop wheel + .kef into server/dep/).
RUN if ls /app/dep/krisp_audio-*.whl >/dev/null 2>&1; then \
      pip install --no-cache-dir /app/dep/krisp_audio-*.whl; \
    else \
      echo "krisp: no wheel in server/dep/, continuing with open-source denoiser chain"; \
    fi
ENV KRISP_VIVA_FILTER_MODEL_PATH="/app/dep/krisp-viva-vi-tel-v2.kef"

# Voice cloning keys and reference WAV samples are NOT baked into the image. Cloud Run mounts them read-only
# from gs://deep-clock-339817-v2v-demo-keys at /keys (see gemini-live SKILL.md deploy command).
ENV CLONE_TTS_VOICE_KEY_MALE="/keys/voice_cloning_key_m.txt"
ENV CLONE_TTS_VOICE_KEY_FEMALE="/keys/voice_cloning_key_f.txt"
ENV GEMINI_TTS_VOICE_KEY_MALE="/keys/gemini_3_8_voicekey_m.txt"
ENV GEMINI_LIVE_VOICE_SAMPLE_MALE="/keys/manish_reference_24k.wav"

# Expose the port the app runs on
EXPOSE 7860

# Set the entrypoint for Google Cloud Buildpacks
ENV GOOGLE_ENTRYPOINT="python server.py"

# Run the application
CMD ["python", "server.py"]
