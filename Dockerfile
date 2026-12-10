FROM python:3.13-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

# OCR for scanned CMS-1500 forms: tesseract + poppler (pdftoppm/pdftotext)
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr poppler-utils \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./
COPY claim_status_rules ./claim_status_rules
COPY clients ./clients
COPY static ./static

# Run as a non-root user. Claim batches (PHI) live in claim_status_data (mode 700) on the container
# filesystem only: ephemeral, wiped on every deploy/restart. Do not attach a disk without a BAA.
RUN useradd --system --uid 10001 --home-dir /app app \
    && mkdir -p /app/claim_status_data /app/payer_cache \
    && chmod 700 /app/claim_status_data \
    && chown -R app:app /app

# Start as root only long enough to take ownership of a mounted persistent disk (Render mounts disks as root),
# then the entrypoint drops to the non-root app user (uid 10001) before uvicorn starts.
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod 755 /usr/local/bin/docker-entrypoint.sh


EXPOSE 8080

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${PORT:-8080} --proxy-headers --forwarded-allow-ips='*' --no-access-log"]
