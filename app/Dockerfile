# ---- build stage: install dependencies into a virtualenv ----
FROM python:3.11-slim AS builder
WORKDIR /build
RUN python -m venv /venv
COPY requirements.txt .
RUN /venv/bin/pip install --no-cache-dir -r requirements.txt

# ---- runtime stage: small image, non-root user ----
FROM python:3.11-slim
ARG GIT_COMMIT=unknown
ARG APP_VERSION=dev
ENV PATH="/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    GIT_COMMIT=$GIT_COMMIT \
    APP_VERSION=$APP_VERSION

RUN useradd --uid 10001 --no-create-home appuser
COPY --from=builder /venv /venv
WORKDIR /app
COPY main.py .
USER 10001

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')" || exit 1
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
