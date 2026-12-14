FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENV FASTEMBED_CACHE_PATH=/var/lib/fastembed
ENV HF_HOME=/var/lib/fastembed/huggingface
ENV XDG_CACHE_HOME=/var/lib/fastembed
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --uid 10001 --no-create-home api \
    && install -d -o api -g api /var/lib/fastembed

COPY app ./app
COPY docker/opencode/opencode.jsonc ./docker/opencode/opencode.jsonc
ADD --checksum=sha256:48304cd12df6acc37f06fd9ba49b8c7099f1cc37663fa2c0be2c510413fd6537 \
    https://cdn.jsdelivr.net/npm/@scalar/api-reference@1.88.0/dist/browser/standalone.js ./scalar.js
RUN chmod 0644 scalar.js
USER api
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
