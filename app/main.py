"""Demo microservice with Prometheus metrics and endpoints that break it on purpose."""
import os
import random
import sys
import threading
import time

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

# If this file exists, the app exits on startup. In Kubernetes /tmp is an emptyDir:
# it survives container restarts (so the pod crash-loops) but not pod deletion
# (so deleting the pod, which is what the remediation bot does, heals it).
CRASH_FLAG = os.getenv("CRASH_FLAG_FILE", "/tmp/crash-loop")
if os.path.exists(CRASH_FLAG):
    print(f"crash flag {CRASH_FLAG} present, exiting", file=sys.stderr, flush=True)
    sys.exit(1)

app = FastAPI(title="demo-app")

REQUESTS = Counter(
    "http_requests_total", "Total HTTP requests", ["method", "path", "status"]
)
LATENCY = Histogram(
    "http_request_duration_seconds",
    "Request latency in seconds",
    ["method", "path"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10),
)
IN_PROGRESS = Gauge("http_requests_in_progress", "Requests being served")
APP_INFO = Gauge("app_info", "Build info", ["version", "commit"])
APP_INFO.labels(os.getenv("APP_VERSION", "dev"), os.getenv("GIT_COMMIT", "unknown")).set(1)

# Keeps memory allocated by /memory alive so it isn't garbage-collected.
_memory_hog: list = []


@app.middleware("http")
async def metrics_middleware(request: Request, call_next):
    path = request.url.path
    if path == "/metrics":
        return await call_next(request)
    IN_PROGRESS.inc()
    start = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        LATENCY.labels(request.method, path).observe(time.perf_counter() - start)
        REQUESTS.labels(request.method, path, str(status)).inc()
        IN_PROGRESS.dec()


@app.get("/")
def root():
    return {"service": "demo-app", "pod": os.getenv("HOSTNAME", "local")}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready")
def ready():
    return {"status": "ready"}


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ---------- Failure endpoints (for demos) ----------

@app.get("/crash")
def crash(loop: bool = False):
    """Kill the process after replying, so the container restarts.

    With loop=true, also write the crash flag so every restart crashes again
    (CrashLoopBackOff) until the pod is deleted.
    """
    if loop:
        with open(CRASH_FLAG, "w") as f:
            f.write("1")
    threading.Timer(0.5, lambda: os._exit(1)).start()
    return {"status": "crashing in 0.5s", "loop": loop}


def _burn_cpu(seconds: float) -> None:
    end = time.time() + seconds
    while time.time() < end:
        _ = sum(i * i for i in range(10_000))


@app.get("/load")
def load(seconds: int = 60, threads: int = 2):
    """Burn CPU in background threads, to trigger the HPA and the HighCPU alert."""
    seconds = min(seconds, 600)
    for _ in range(min(threads, 8)):
        threading.Thread(target=_burn_cpu, args=(seconds,), daemon=True).start()
    return {"status": "burning cpu", "seconds": seconds, "threads": threads}


@app.get("/memory")
def memory(mb: int = 50):
    """Allocate memory and keep it; call repeatedly to cause an OOM kill."""
    _memory_hog.append(bytearray(min(mb, 1024) * 1024 * 1024))
    return {"status": "allocated", "total_mb": sum(len(b) for b in _memory_hog) // (1024 * 1024)}


@app.get("/slow")
def slow(seconds: float = 3.0):
    """Respond slowly, to trigger the HighLatency alert."""
    time.sleep(min(seconds, 30))
    return {"status": "slow", "slept": seconds}


@app.get("/error")
def error(rate: float = 1.0):
    """Return 500 with the given probability, to trigger the HighErrorRate alert."""
    if random.random() < rate:
        return JSONResponse({"status": "error"}, status_code=500)
    return {"status": "ok"}
