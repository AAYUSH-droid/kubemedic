"""Maps Alertmanager alerts to Kubernetes fixes.

Every action checks the cluster's current state before changing it, is limited
to the namespaces in ALLOWED_NAMESPACES, and is rate-limited per target by a
cooldown, so a flapping alert can't make the bot thrash the cluster.
"""
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field

from kubernetes import client, config
from kubernetes.client.rest import ApiException
from prometheus_client import Counter

log = logging.getLogger("remediation")

ACTIONS = Counter(
    "remediation_actions_total",
    "Remediation decisions, by alert, action and result",
    ["alert", "action", "result"],
)


@dataclass
class Settings:
    dry_run: bool = False
    cooldown_seconds: int = 300
    allowed_namespaces: frozenset = frozenset({"app"})
    memory_bump_percent: int = 25
    max_memory_mi: int = 1024
    max_min_replicas: int = 6

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            dry_run=os.getenv("DRY_RUN", "false").lower() == "true",
            cooldown_seconds=int(os.getenv("COOLDOWN_SECONDS", "300")),
            allowed_namespaces=frozenset(
                ns.strip() for ns in os.getenv("ALLOWED_NAMESPACES", "app").split(",") if ns.strip()
            ),
            memory_bump_percent=int(os.getenv("MEMORY_BUMP_PERCENT", "25")),
            max_memory_mi=int(os.getenv("MAX_MEMORY_MI", "1024")),
            max_min_replicas=int(os.getenv("MAX_MIN_REPLICAS", "6")),
        )


@dataclass
class Result:
    alert: str
    action: str
    result: str          # done | dry_run | skipped | cooldown | failed | alert_only
    target: str = ""
    detail: str = ""

    def as_dict(self) -> dict:
        return self.__dict__.copy()


@dataclass
class Clients:
    core: client.CoreV1Api
    apps: client.AppsV1Api
    autoscaling: client.AutoscalingV2Api


def load_clients() -> Clients:
    """In-cluster config when running as a pod, else a kubeconfig context.

    Outside the cluster the context must be named explicitly (default
    "minikube"), so a local run can't touch whatever cluster happens to be the
    current kubectl context.
    """
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config(context=os.getenv("KUBE_CONTEXT", "minikube"))
    return Clients(client.CoreV1Api(), client.AppsV1Api(), client.AutoscalingV2Api())


# ---------- Quantity helpers ----------

_UNITS_MI = {"Ki": 1 / 1024, "Mi": 1, "Gi": 1024, "Ti": 1024 * 1024,
             "K": 1000 / 1024**2, "M": 1000**2 / 1024**2, "G": 1000**3 / 1024**2}


def memory_to_mi(quantity: str) -> float:
    """Convert a Kubernetes memory quantity ("256Mi", "1Gi", "500M", "1048576") to MiB."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGT]i?)?", quantity.strip())
    if not m:
        raise ValueError(f"unsupported memory quantity: {quantity!r}")
    number, unit = float(m.group(1)), m.group(2)
    return number / 1024**2 if unit is None else number * _UNITS_MI[unit]


# ---------- Remediator ----------

@dataclass
class Remediator:
    clients: Clients
    settings: Settings = field(default_factory=Settings)
    clock: callable = time.monotonic
    _last_action: dict = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    # alertname -> handler method name; anything else is logged only
    HANDLERS = {
        "KubePodCrashLooping": "restart_pod",
        "PodOOMKilled": "bump_memory",
        "HighMemoryUtilization": "bump_memory",
        "HighCPUUtilization": "bump_min_replicas",
        "HighLatency": "bump_min_replicas",
        "NodeNotReady": "cordon_node",
    }

    def handle(self, alert: dict) -> Result:
        labels = alert.get("labels", {})
        name = labels.get("alertname", "unknown")
        result = self._handle(name, labels, alert.get("status", "firing"))
        ACTIONS.labels(name, result.action, result.result).inc()
        log.info("alert=%s action=%s result=%s target=%s %s",
                 name, result.action, result.result, result.target, result.detail)
        return result

    def _handle(self, name: str, labels: dict, status: str) -> Result:
        handler = self.HANDLERS.get(name)
        if handler is None:
            return Result(name, "none", "alert_only", detail="no automatic fix for this alert")
        if status != "firing":
            return Result(name, handler, "skipped", detail=f"status is {status}")

        if handler != "cordon_node":
            ns = labels.get("namespace", "")
            if ns not in self.settings.allowed_namespaces:
                return Result(name, handler, "skipped", detail=f"namespace {ns!r} not allowed")

        try:
            target = self._target(handler, labels)
        except LookupError as e:
            return Result(name, handler, "skipped", detail=str(e))

        # Claim the cooldown slot before acting, so concurrent duplicate alerts act once.
        key = (handler, target)
        with self._lock:
            last = self._last_action.get(key)
            if last is not None and self.clock() - last < self.settings.cooldown_seconds:
                return Result(name, handler, "cooldown", target,
                              f"acted {int(self.clock() - last)}s ago")
            self._last_action[key] = self.clock()

        try:
            result = getattr(self, handler)(name, labels, target)
        except ApiException as e:
            result = Result(name, handler, "failed", target, f"API {e.status}: {e.reason}")
        if result.result not in ("done", "dry_run"):
            with self._lock:   # nothing changed, so don't block the next attempt
                self._last_action.pop(key, None)
        return result

    def _target(self, handler: str, labels: dict) -> str:
        ns = labels.get("namespace", "")
        if handler == "restart_pod":
            if not labels.get("pod"):
                raise LookupError("alert has no pod label")
            return f"{ns}/pod/{labels['pod']}"
        if handler == "cordon_node":
            if not labels.get("node"):
                raise LookupError("alert has no node label")
            return f"node/{labels['node']}"
        return f"{ns}/deployment/{self._deployment_for(labels)}"

    def _deployment_for(self, labels: dict) -> str:
        """Find the Deployment an alert refers to, via its deployment label or pod owner chain."""
        if labels.get("deployment"):
            return labels["deployment"]
        pod_name, ns = labels.get("pod"), labels.get("namespace")
        if not pod_name:
            raise LookupError("alert has neither a deployment nor a pod label")
        try:
            pod = self.clients.core.read_namespaced_pod(pod_name, ns)
        except ApiException as e:
            raise LookupError(f"pod {ns}/{pod_name} not found ({e.status})") from e
        for owner in pod.metadata.owner_references or []:
            if owner.kind == "ReplicaSet":
                rs = self.clients.apps.read_namespaced_replica_set(owner.name, ns)
                for rs_owner in rs.metadata.owner_references or []:
                    if rs_owner.kind == "Deployment":
                        return rs_owner.name
        raise LookupError(f"pod {ns}/{pod_name} is not owned by a Deployment")

    # ---------- Actions ----------

    def restart_pod(self, name: str, labels: dict, target: str) -> Result:
        """Delete a crash-looping pod; its controller creates a fresh one."""
        ns, pod_name = labels["namespace"], labels["pod"]
        try:
            pod = self.clients.core.read_namespaced_pod(pod_name, ns)
        except ApiException as e:
            if e.status == 404:
                return Result(name, "restart_pod", "skipped", target, "pod already gone")
            raise
        waiting = [
            cs.state.waiting.reason
            for cs in (pod.status.container_statuses or [])
            if cs.state and cs.state.waiting
        ]
        if "CrashLoopBackOff" not in waiting:
            return Result(name, "restart_pod", "skipped", target, "pod is no longer crash-looping")
        if not pod.metadata.owner_references:
            return Result(name, "restart_pod", "skipped", target,
                          "bare pod with no controller; deleting it would lose it")
        if self.settings.dry_run:
            return Result(name, "restart_pod", "dry_run", target, "would delete pod")
        self.clients.core.delete_namespaced_pod(pod_name, ns, grace_period_seconds=0)
        return Result(name, "restart_pod", "done", target, "deleted pod")

    def bump_memory(self, name: str, labels: dict, target: str) -> Result:
        """Raise the container's memory limit by MEMORY_BUMP_PERCENT, up to MAX_MEMORY_MI."""
        ns = labels["namespace"]
        deployment = target.rsplit("/", 1)[1]
        dep = self.clients.apps.read_namespaced_deployment(deployment, ns)
        containers = dep.spec.template.spec.containers
        wanted = labels.get("container")
        container = next((c for c in containers if c.name == wanted), None) if wanted else containers[0]
        if container is None:
            return Result(name, "bump_memory", "skipped", target, f"no container {wanted!r}")

        limits = (container.resources.limits or {}) if container.resources else {}
        if "memory" not in limits:
            return Result(name, "bump_memory", "skipped", target, "container has no memory limit")
        current = memory_to_mi(limits["memory"])
        new = min(int(current * (100 + self.settings.memory_bump_percent) / 100),
                  self.settings.max_memory_mi)
        if new <= current:
            return Result(name, "bump_memory", "skipped", target,
                          f"limit {int(current)}Mi already at cap {self.settings.max_memory_mi}Mi")

        detail = f"{container.name} memory limit {int(current)}Mi -> {new}Mi"
        if self.settings.dry_run:
            return Result(name, "bump_memory", "dry_run", target, "would set " + detail)
        # Strategic merge patch: containers merge by name, so only this limit changes.
        patch = {"spec": {"template": {"spec": {"containers": [
            {"name": container.name, "resources": {"limits": {"memory": f"{new}Mi"}}}
        ]}}}}
        self.clients.apps.patch_namespaced_deployment(deployment, ns, patch)
        return Result(name, "bump_memory", "done", target, detail)

    def bump_min_replicas(self, name: str, labels: dict, target: str) -> Result:
        """Raise the HPA's minReplicas by one.

        Patching the Deployment's replicas directly would be undone by the HPA,
        so the floor is raised on the HPA instead.
        """
        ns = labels["namespace"]
        deployment = target.rsplit("/", 1)[1]
        hpas = self.clients.autoscaling.list_namespaced_horizontal_pod_autoscaler(ns).items
        hpa = next((h for h in hpas
                    if h.spec.scale_target_ref.kind == "Deployment"
                    and h.spec.scale_target_ref.name == deployment), None)
        if hpa is None:
            return Result(name, "bump_min_replicas", "skipped", target, "no HPA targets this deployment")

        current = hpa.spec.min_replicas or 1
        new = min(current + 1, hpa.spec.max_replicas, self.settings.max_min_replicas)
        if new <= current:
            return Result(name, "bump_min_replicas", "skipped", target,
                          f"minReplicas {current} already at cap")
        detail = f"HPA {hpa.metadata.name} minReplicas {current} -> {new}"
        if self.settings.dry_run:
            return Result(name, "bump_min_replicas", "dry_run", target, "would set " + detail)
        self.clients.autoscaling.patch_namespaced_horizontal_pod_autoscaler(
            hpa.metadata.name, ns, {"spec": {"minReplicas": new}})
        return Result(name, "bump_min_replicas", "done", target, detail)

    def cordon_node(self, name: str, labels: dict, target: str) -> Result:
        """Mark a NotReady node unschedulable, unless it's the last schedulable node."""
        node_name = labels["node"]
        nodes = self.clients.core.list_node().items
        node = next((n for n in nodes if n.metadata.name == node_name), None)
        if node is None:
            return Result(name, "cordon_node", "skipped", target, "node not found")
        if node.spec.unschedulable:
            return Result(name, "cordon_node", "skipped", target, "already cordoned")
        others = [n for n in nodes if n.metadata.name != node_name and not n.spec.unschedulable]
        if not others:
            return Result(name, "cordon_node", "skipped", target,
                          "last schedulable node; cordoning would block all scheduling")
        if self.settings.dry_run:
            return Result(name, "cordon_node", "dry_run", target, "would cordon node")
        self.clients.core.patch_node(node_name, {"spec": {"unschedulable": True}})
        return Result(name, "cordon_node", "done", target, "cordoned node")
