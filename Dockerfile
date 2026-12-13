FROM python:3.13-slim

WORKDIR /app

# Install system libraries needed by OCR, PDF/image processing, and healthcheck
RUN apt-get update && apt-get install -y --no-install-recommends \
    libxcb1 \
    libgl1 \
    libglib2.0-0 \
    libsm6 \
    libxext6 \
    libxrender1 \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

# Copy project source code and assets
COPY backend ./backend
COPY graph ./graph
COPY rag ./rag
COPY utils ./utils
COPY knowledge_base ./knowledge_base
COPY sample_contracts ./sample_contracts
COPY static ./static
COPY run.py .

ENV PYTHONUNBUFFERED=1
ENV TOKENIZERS_PARALLELISM=false

# Pre-warm OCR models at build time and ensure writable directories
RUN mkdir -p uploads vector_store \
    && python -c "from rapidocr_onnxruntime import RapidOCR; RapidOCR()" \
    && chmod -R 777 /app

# Cloud platforms (Render injects PORT; fallback 7860)
ENV PORT=7860
ENV HOST=0.0.0.0
ENV NO_BROWSER=1

EXPOSE 7860

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD curl -f http://127.0.0.1:${PORT:-7860}/health || exit 1

# Start FastAPI server + built-in static web UI
CMD ["python", "run.py"]
