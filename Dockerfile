# ---- Build a small, self-contained OCR service image ----
FROM python:3.11-slim

# Keep Python chatty in logs and avoid .pyc files
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Install Tesseract (with English) and curl for the HEALTHCHECK
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      tesseract-ocr \
      tesseract-ocr-eng \
      curl \
    && rm -rf /var/lib/apt/lists/*

# (Optional) Add more languages at build-time by uncommenting and editing below
# RUN apt-get update && apt-get install -y --no-install-recommends \
#       tesseract-ocr-spa tesseract-ocr-deu tesseract-ocr-por \
#     && rm -rf /var/lib/apt/lists/*

# App setup
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py ./

# Run as non-root for safety
RUN useradd -ms /bin/bash appuser && chown -R appuser:appuser /app
USER appuser

EXPOSE 5001

# Health check hits FastAPI /health and checks for "ok": true
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD curl -sf http://localhost:5001/health | grep -q '"ok": true' || exit 1

# Start the API
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "5001"]