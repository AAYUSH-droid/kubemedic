from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest
from kubernetes.client.rest import ApiException

from remediation_bot import Clients, Remediator, Settings, memory_to_mi


# ---------- Fakes ----------

def make_pod(waiting_reason="CrashLoopBackOff", owned=True):
    state = NS(waiting=NS(reason=waiting_reason) if waiting_reason else None)
    owners = [NS(kind="ReplicaSet", name="demo-app-abc")] if owned else None
    return NS(metadata=NS(owner_references=owners),
              status=NS(container_statuses=[NS(state=state)]))


def make_deployment(memory_limit="256Mi"):
    limits = {"cpu": "500m", "memory": memory_limit} if memory_limit else {"cpu": "500m"}
    container = NS(name="demo-app", resources=NS(limits=limits))
    return NS(spec=NS(template=NS(spec=NS(containers=[container]))))


def make_hpa(min_replicas=2, max_replicas=10, target="demo-app"):
    return NS(metadata=NS(name="demo-app"),
              spec=NS(min_replicas=min_replicas, max_replicas=max_replicas,
                      scale_target_ref=NS(kind="Deployment", name=target)))


def make_node(name, unschedulable=False):
    return NS(metadata=NS(name=name), spec=NS(unschedulable=unschedulable))


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clients():
    c = Clients(core=MagicMock(), apps=MagicMock(), autoscaling=MagicMock())
    c.core.read_namespaced_pod.return_value = make_pod()
    c.apps.read_namespaced_replica_set.return_value = NS(
        metadata=NS(owner_references=[NS(kind="Deployment", name="demo-app")]))
    c.apps.read_namespaced_deployment.return_value = make_deployment()
    c.autoscaling.list_namespaced_horizontal_pod_autoscaler.return_value = NS(items=[make_hpa()])
    c.core.list_node.return_value = NS(items=[make_node("n1"), make_node("n2")])
    return c


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def bot(clients, clock):
    return Remediator(clients, Settings(), clock=clock)


def alert(name, status="firing", **labels):
    return {"status": status, "labels": {"alertname": name, **labels}}


CRASH = alert("KubePodCrashLooping", namespace="app", pod="demo-app-abc-1")


# ---------- Crash loop ----------

def test_crash_loop_deletes_pod(bot, clients):
    r = bot.handle(CRASH)
    assert r.result == "done"
    clients.core.delete_namespaced_pod.assert_called_once_with(
        "demo-app-abc-1", "app", grace_period_seconds=0)


def test_crash_loop_skips_recovered_pod(bot, clients):
    clients.core.read_namespaced_pod.return_value = make_pod(waiting_reason=None)
    assert bot.handle(CRASH).result == "skipped"
    clients.core.delete_namespaced_pod.assert_not_called()


def test_crash_loop_skips_bare_pod(bot, clients):
    clients.core.read_namespaced_pod.return_value = make_pod(owned=False)
    assert bot.handle(CRASH).result == "skipped"
    clients.core.delete_namespaced_pod.assert_not_called()


def test_crash_loop_pod_already_gone(bot, clients):
    clients.core.read_namespaced_pod.side_effect = ApiException(status=404)
    assert bot.handle(CRASH).result == "skipped"


def test_dry_run_changes_nothing(clients, clock):
    bot = Remediator(clients, Settings(dry_run=True), clock=clock)
    assert bot.handle(CRASH).result == "dry_run"
    clients.core.delete_namespaced_pod.assert_not_called()


# ---------- Guardrails ----------

def test_disallowed_namespace_is_skipped(bot, clients):
    r = bot.handle(alert("KubePodCrashLooping", namespace="kube-system", pod="coredns-1"))
    assert r.result == "skipped"
    clients.core.read_namespaced_pod.assert_not_called()


def test_resolved_alert_is_skipped(bot, clients):
    r = bot.handle(alert("KubePodCrashLooping", status="resolved", namespace="app", pod="p"))
    assert r.result == "skipped"
    clients.core.delete_namespaced_pod.assert_not_called()


def test_unknown_alert_is_alert_only(bot):
    assert bot.handle(alert("HighErrorRate", namespace="app")).result == "alert_only"


def test_missing_labels_are_skipped(bot):
    assert bot.handle(alert("KubePodCrashLooping", namespace="app")).result == "skipped"


def test_cooldown_blocks_repeat_then_expires(bot, clients, clock):
    assert bot.handle(CRASH).result == "done"
    clock.now += 60
    assert bot.handle(CRASH).result == "cooldown"
    clock.now += 300
    assert bot.handle(CRASH).result == "done"
    assert clients.core.delete_namespaced_pod.call_count == 2


def test_cooldown_is_per_target(bot):
    assert bot.handle(CRASH).result == "done"
    other = alert("KubePodCrashLooping", namespace="app", pod="demo-app-abc-2")
    assert bot.handle(other).result == "done"


def test_skipped_action_does_not_start_cooldown(bot, clients):
    clients.core.read_namespaced_pod.return_value = make_pod(waiting_reason=None)
    assert bot.handle(CRASH).result == "skipped"
    clients.core.read_namespaced_pod.return_value = make_pod()
    assert bot.handle(CRASH).result == "done"


def test_api_error_is_reported_as_failed(bot, clients):
    clients.core.delete_namespaced_pod.side_effect = ApiException(status=403, reason="Forbidden")
    r = bot.handle(CRASH)
    assert r.result == "failed"
    assert "403" in r.detail


# ---------- Memory ----------

OOM = alert("PodOOMKilled", namespace="app", pod="demo-app-abc-1", container="demo-app")


def test_oom_bumps_memory_25_percent(bot, clients):
    r = bot.handle(OOM)
    assert r.result == "done"
    assert r.target == "app/deployment/demo-app"   # resolved through pod -> RS -> Deployment
    name, ns, patch = clients.apps.patch_namespaced_deployment.call_args.args
    assert (name, ns) == ("demo-app", "app")
    container = patch["spec"]["template"]["spec"]["containers"][0]
    assert container == {"name": "demo-app", "resources": {"limits": {"memory": "320Mi"}}}


def test_memory_bump_is_capped(clients, clock):
    clients.apps.read_namespaced_deployment.return_value = make_deployment("1Gi")
    bot = Remediator(clients, Settings(max_memory_mi=1024), clock=clock)
    assert bot.handle(OOM).result == "skipped"
    clients.apps.patch_namespaced_deployment.assert_not_called()


def test_memory_bump_needs_a_limit(bot, clients):
    clients.apps.read_namespaced_deployment.return_value = make_deployment(memory_limit=None)
    assert bot.handle(OOM).result == "skipped"


def test_deployment_label_skips_owner_lookup(bot, clients):
    bot.handle(alert("HighMemoryUtilization", namespace="app", deployment="demo-app"))
    clients.core.read_namespaced_pod.assert_not_called()
    clients.apps.patch_namespaced_deployment.assert_called_once()


@pytest.mark.parametrize("quantity,mi", [
    ("256Mi", 256), ("1Gi", 1024), ("512Ki", 0.5), ("1048576", 1), ("1.5Gi", 1536),
])
def test_memory_to_mi(quantity, mi):
    assert memory_to_mi(quantity) == pytest.approx(mi)


def test_memory_to_mi_rejects_garbage():
    with pytest.raises(ValueError):
        memory_to_mi("lots")


# ---------- CPU / latency ----------

CPU = alert("HighCPUUtilization", namespace="app", deployment="demo-app")


def test_high_cpu_bumps_hpa_min_replicas(bot, clients):
    r = bot.handle(CPU)
    assert r.result == "done"
    clients.autoscaling.patch_namespaced_horizontal_pod_autoscaler.assert_called_once_with(
        "demo-app", "app", {"spec": {"minReplicas": 3}})
    clients.apps.patch_namespaced_deployment.assert_not_called()   # never fight the HPA


def test_min_replicas_capped_by_setting(clients, clock):
    clients.autoscaling.list_namespaced_horizontal_pod_autoscaler.return_value = NS(
        items=[make_hpa(min_replicas=6)])
    bot = Remediator(clients, Settings(max_min_replicas=6), clock=clock)
    assert bot.handle(CPU).result == "skipped"


def test_min_replicas_capped_by_hpa_max(bot, clients):
    clients.autoscaling.list_namespaced_horizontal_pod_autoscaler.return_value = NS(
        items=[make_hpa(min_replicas=3, max_replicas=3)])
    assert bot.handle(CPU).result == "skipped"


def test_no_hpa_for_deployment(bot, clients):
    clients.autoscaling.list_namespaced_horizontal_pod_autoscaler.return_value = NS(
        items=[make_hpa(target="other")])
    assert bot.handle(CPU).result == "skipped"


# ---------- Nodes ----------

def test_not_ready_node_is_cordoned(bot, clients):
    assert bot.handle(alert("NodeNotReady", node="n1")).result == "done"
    clients.core.patch_node.assert_called_once_with("n1", {"spec": {"unschedulable": True}})


def test_last_schedulable_node_is_not_cordoned(bot, clients):
    clients.core.list_node.return_value = NS(items=[make_node("minikube")])
    assert bot.handle(alert("NodeNotReady", node="minikube")).result == "skipped"
    clients.core.patch_node.assert_not_called()


def test_already_cordoned_node(bot, clients):
    clients.core.list_node.return_value = NS(
        items=[make_node("n1", unschedulable=True), make_node("n2")])
    assert bot.handle(alert("NodeNotReady", node="n1")).result == "skipped"
