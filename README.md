# kubemedic

Alert-driven auto-remediation for Kubernetes. Prometheus detects a problem, Alertmanager sends the alert to a small FastAPI bot, and the bot applies a guarded fix through the Kubernetes API: it restarts crash-looping pods, raises memory limits, raises the HPA floor and cordons bad nodes.

Everything runs locally on minikube, with a demo app you can break on purpose to watch the loop work.

```
 demo-app ──/metrics──▶ Prometheus ──rules──▶ Alertmanager ──webhook──▶ remediation-bot
    ▲                                         (platform=self-healing)          │
    └──────────────────────── Kubernetes API (delete / patch / cordon) ◀──────┘
```

## What gets fixed

| Alert | Fires when | Bot action |
|---|---|---|
| `KubePodCrashLooping` | A container is in `CrashLoopBackOff` for 15s | Deletes the pod so its controller recreates it |
| `PodOOMKilled` | A container was OOM-killed and restarted | Raises the Deployment's memory limit by 25%, up to 1024Mi |
| `HighMemoryUtilization` | Working set is over 85% of the memory limit for 2m | Same as above |
| `HighCPUUtilization` | CPU is over 80% of requests for 2m | Raises the HPA's `minReplicas` by 1, up to 6 |
| `HighLatency` | p99 latency is over 2s for 2m | Same as above |
| `NodeNotReady` | A node is NotReady for 2m | Cordons the node |
| `HighErrorRate`, `PodStuckPending`, `DeploymentReplicasMismatch`, `NodeHighCPU` | — | Logged only, no automatic fix |

## Guardrails

The bot is built so a bad alert can't make things worse:

- **Checks state before acting.** It only deletes a pod that is still in `CrashLoopBackOff` and is owned by a controller (bare pods are never deleted). It never cordons the last schedulable node.
- **Namespace allowlist.** It acts only in `ALLOWED_NAMESPACES` (default `app`). Its RBAC Role is scoped to that namespace too.
- **Cooldown per target.** It acts at most once per target every `COOLDOWN_SECONDS` (default 300), so a flapping alert can't make it thrash the cluster. If an action does nothing, the cooldown slot is released.
- **Hard caps.** Memory limits stop at `MAX_MEMORY_MI` and `minReplicas` stops at `MAX_MIN_REPLICAS` (or the HPA's `maxReplicas`, whichever is lower).
- **Dry-run mode.** With `DRY_RUN=true` the bot logs what it would do and changes nothing.
- **Least-privilege RBAC.** It gets only the verbs each action needs, and runs as non-root with a read-only root filesystem.
- **Pinned kube context.** Run outside the cluster, it uses the `minikube` context explicitly, never the current kubectl context. Every `make` target does the same.

Every decision is counted in the bot's own `remediation_actions_total{alert,action,result}` metric, which Prometheus scrapes.

## Repository layout

```
app/          Demo FastAPI service with Prometheus metrics and endpoints that break it
remediation/  The bot: webhook server, remediation logic, unit tests
k8s/          Manifests: namespace, Postgres, app Deployment/Service/HPA/PDB/Ingress, bot + RBAC
monitoring/   PrometheusRules (alert-rules.yaml) and ServiceMonitors
helm/         kube-prometheus-stack values, sized for minikube, routing alerts to the bot
Makefile      Every command you need; run `make help`
```

## Quick start

Prerequisites: Docker, [minikube](https://minikube.sigs.k8s.io/), kubectl, Helm, and Python 3.11+ (only to run the tests).

```bash
make minikube-start   # 4 CPUs, 6 GiB, with the metrics-server and ingress addons
make install-all      # build images inside minikube, deploy app + bot + monitoring
make status
```

`install-all` builds the images directly into minikube, so you don't need a registry. Installing kube-prometheus-stack can take a few minutes.

## Demos

### Crash loop, healed automatically

```bash
make watch-pods        # in one terminal
make simulate-crash    # in another
make logs-bot          # optional: watch the bot decide
```

The app writes a crash flag to an `emptyDir`, so the flag survives container restarts and the pod crash-loops. Deleting the pod clears it. Within about a minute, `KubePodCrashLooping` fires, the bot deletes the pod, and a healthy replacement comes up.

To test the bot without the monitoring stack, send it the alert yourself:

```bash
make port-bot           # in one terminal
make simulate-crash     # wait for CrashLoopBackOff
make fire-crash-alert
```

### CPU load and autoscaling

```bash
make watch-hpa
make simulate-load      # burns CPU in every pod for 5 minutes
```

The HPA scales the app up. If load stays high, `HighCPUUtilization` fires and the bot raises the HPA's floor.

### Other ways to break the app

Forward the app with `make port-app`, then:

| Endpoint | Effect |
|---|---|
| `/crash?loop=true` | Crash-loop the pod |
| `/load?seconds=60&threads=2` | Burn CPU |
| `/memory?mb=50` | Allocate memory and keep it; call repeatedly to get OOM-killed |
| `/slow?seconds=3` | Slow responses, which trigger `HighLatency` |
| `/error?rate=1.0` | Return 500s, which trigger `HighErrorRate` (alert only) |

## Dashboards

```bash
make port-prom      # Prometheus    http://localhost:9090
make port-am        # Alertmanager  http://localhost:9093
make port-grafana   # Grafana       http://localhost:3000  (admin / grafana-admin-pass)
```

Only rules labelled `platform: self-healing` are routed to the bot. The chart's default alerts still show up in the Alertmanager UI but go nowhere.

## Configuration

The bot reads these environment variables, set in [k8s/remediation-bot.yaml](k8s/remediation-bot.yaml):

| Variable | Default | Meaning |
|---|---|---|
| `DRY_RUN` | `false` | Log intended actions without making them |
| `ALLOWED_NAMESPACES` | `app` | Comma-separated namespaces the bot may act in |
| `COOLDOWN_SECONDS` | `300` | Minimum time between two actions on the same target |
| `MEMORY_BUMP_PERCENT` | `25` | How much to raise a memory limit each time |
| `MAX_MEMORY_MI` | `1024` | Upper bound for memory limits, in MiB |
| `MAX_MIN_REPLICAS` | `6` | Upper bound for an HPA's `minReplicas` |
| `KUBE_CONTEXT` | `minikube` | Kube context to use when running outside the cluster |
| `LOG_LEVEL` | `INFO` | Python log level |

The bot runs as a single replica on purpose: its cooldown is kept in memory, so it only holds if there is one instance.

### Bot API

| Endpoint | Purpose |
|---|---|
| `POST /alerts` | Alertmanager webhook (payload version 4). Returns one result per alert. |
| `GET /health` | Liveness and readiness |
| `GET /metrics` | Prometheus metrics |

## Tests

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r remediation/requirements-dev.txt
make test-bot
```

The tests mock the Kubernetes clients, so they don't need a cluster.

## Cleanup

```bash
make uninstall-monitoring
make clean-app
make minikube-delete
```
