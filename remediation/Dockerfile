# ---- build stage: install dependencies into a virtualenv ----
FROM python:3.11-slim AS builder
WORKDIR /build
RUN python -m venv /venv
COPY requirements.txt .
RUN /venv/bin/pip install --no-cache-dir -r requirements.txt

# ---- runtime stage: small image, non-root user ----
FROM python:3.11-slim
ENV PATH="/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN useradd --uid 10001 --no-create-home botuser
COPY --from=builder /venv /venv
WORKDIR /app
COPY remediation_bot.py webhook_server.py ./
USER 10001

EXPOSE 9000
CMD ["uvicorn", "webhook_server:app", "--host", "0.0.0.0", "--port", "9000"]
