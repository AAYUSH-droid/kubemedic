APP_IMAGE := demo-app
BOT_IMAGE := remediation-bot
TAG       := latest
# Every kubectl call targets minikube explicitly, never the current kubectl context.
KUBE_CONTEXT := minikube

.PHONY: help
help:
	@echo "make minikube-start   Start minikube with enough resources"
	@echo "make build            Build the app image on your machine"
	@echo "make run-local        Run the app image on localhost:8000"
	@echo "make build-minikube   Build images inside minikube (no registry needed)"
	@echo "make deploy-app       Apply namespace, postgres, app, service, HPA, PDB, ingress"
	@echo "make status           Show pods, HPA and services in the app namespace"
	@echo "make watch-pods       Watch pods live"
	@echo "make watch-hpa        Watch the autoscaler live"
	@echo "make port-app         Forward the app to localhost:8000"
	@echo "make logs-app         Stream app logs"
	@echo "make simulate-crash   Put one pod into CrashLoopBackOff"
	@echo "make heal-crash       Heal it by hand (what the bot will do): delete the pod"
	@echo "make simulate-load    Burn CPU in every pod for 5 minutes (HPA scales up)"
	@echo "make test-bot         Run the remediation bot unit tests"
	@echo "make deploy-bot       Apply the remediation bot (namespace, RBAC, deployment, service)"
	@echo "make logs-bot         Stream remediation bot logs"
	@echo "make port-bot         Forward the bot to localhost:9000"
	@echo "make fire-crash-alert Send a fake crash-loop alert to the bot (needs make port-bot)"
	@echo "make install-monitoring  Install Prometheus, Alertmanager, Grafana + our alert rules"
	@echo "make port-prom        Forward Prometheus to localhost:9090"
	@echo "make port-am          Forward Alertmanager to localhost:9093"
	@echo "make port-grafana     Forward Grafana to localhost:3000 (admin / grafana-admin-pass)"
	@echo "make install-all      Build images, deploy app + bot + monitoring"
	@echo "make uninstall-monitoring  Remove the monitoring stack"
	@echo "make clean-app        Delete the app namespace"
	@echo "make minikube-stop    Stop minikube"
	@echo "make minikube-delete  Delete the minikube cluster"

# ---------- Cluster ----------
.PHONY: minikube-start
minikube-start:
	minikube start --keep-context --cpus=4 --memory=6144 --disk-size=20g --driver=docker
	minikube addons enable metrics-server
	minikube addons enable ingress

.PHONY: minikube-stop
minikube-stop:
	minikube stop

.PHONY: minikube-delete
minikube-delete:
	minikube delete

# ---------- App ----------
.PHONY: build
build:
	docker build --build-arg GIT_COMMIT=$$(git rev-parse --short HEAD 2>/dev/null || echo unknown) \
		-t $(APP_IMAGE):$(TAG) ./app

.PHONY: run-local
run-local: build
	docker run --rm -p 8000:8000 --name demo-app $(APP_IMAGE):$(TAG)

.PHONY: build-minikube
build-minikube:
	# Builds straight into minikube's image store. minikube runs containerd, so the
	# build-arg goes through buildctl's "opt=build-arg:KEY=VALUE" syntax.
	minikube image build --build-opt="opt=build-arg:GIT_COMMIT=$$(git rev-parse --short HEAD 2>/dev/null || echo unknown)" \
		-t $(APP_IMAGE):$(TAG) ./app
	minikube image build -t $(BOT_IMAGE):$(TAG) ./remediation

# ---------- Deploy ----------
NS := app
# Runs a GET against the app from inside a pod (the image has Python but no curl).
pod_get = kubectl --context=$(KUBE_CONTEXT) exec -n $(NS) $(1) -- python -c "import urllib.request as u; print(u.urlopen('http://localhost:8000$(2)', timeout=5).read().decode())"

.PHONY: deploy-app
deploy-app:
	kubectl --context=$(KUBE_CONTEXT) apply -f k8s/namespace.yaml
	kubectl --context=$(KUBE_CONTEXT) apply -f k8s/postgres.yaml
	kubectl --context=$(KUBE_CONTEXT) apply -f k8s/deployment.yaml -f k8s/service.yaml -f k8s/hpa.yaml -f k8s/pdb.yaml -f k8s/ingress.yaml
	kubectl --context=$(KUBE_CONTEXT) rollout status -n $(NS) deployment/postgres --timeout=180s
	kubectl --context=$(KUBE_CONTEXT) rollout status -n $(NS) deployment/demo-app --timeout=180s

.PHONY: status
status:
	kubectl --context=$(KUBE_CONTEXT) get pods,hpa,svc,ingress -n $(NS) -o wide

.PHONY: watch-pods
watch-pods:
	kubectl --context=$(KUBE_CONTEXT) get pods -n $(NS) -w

.PHONY: watch-hpa
watch-hpa:
	kubectl --context=$(KUBE_CONTEXT) get hpa -n $(NS) -w

.PHONY: port-app
port-app:
	kubectl --context=$(KUBE_CONTEXT) port-forward -n $(NS) svc/demo-app 8000:80

.PHONY: logs-app
logs-app:
	kubectl --context=$(KUBE_CONTEXT) logs -n $(NS) -l app=demo-app -f --prefix --max-log-requests=10

# ---------- Demos ----------
.PHONY: simulate-crash
simulate-crash:
	@POD=$$(kubectl --context=$(KUBE_CONTEXT) get pod -n $(NS) -l app=demo-app -o jsonpath='{.items[0].metadata.name}'); \
	echo "Crash-looping $$POD"; \
	$(call pod_get,$$POD,/crash?loop=true); \
	echo "Watch it with: make watch-pods  (RESTARTS climbs, STATUS goes to CrashLoopBackOff)"

.PHONY: heal-crash
heal-crash:
	@for POD in $$(kubectl --context=$(KUBE_CONTEXT) get pod -n $(NS) -l app=demo-app -o jsonpath='{range .items[?(@.status.containerStatuses[0].state.waiting.reason=="CrashLoopBackOff")]}{.metadata.name}{" "}{end}'); do \
		echo "Deleting $$POD"; kubectl --context=$(KUBE_CONTEXT) delete pod -n $(NS) $$POD --grace-period=0; \
	done

.PHONY: simulate-load
simulate-load:
	@for POD in $$(kubectl --context=$(KUBE_CONTEXT) get pod -n $(NS) -l app=demo-app --field-selector=status.phase=Running -o jsonpath='{.items[*].metadata.name}'); do \
		echo "Loading $$POD"; $(call pod_get,$$POD,/load?seconds=300&threads=2); \
	done
	@echo "Watch it with: make watch-hpa"

# ---------- Remediation bot ----------
.PHONY: test-bot
test-bot:
	cd remediation && python -m pytest tests -q

.PHONY: deploy-bot
deploy-bot:
	kubectl --context=$(KUBE_CONTEXT) apply -f k8s/remediation-bot.yaml
	kubectl --context=$(KUBE_CONTEXT) rollout status -n monitoring deployment/remediation-bot --timeout=120s

.PHONY: logs-bot
logs-bot:
	kubectl --context=$(KUBE_CONTEXT) logs -n monitoring -l app=remediation-bot -f

.PHONY: port-bot
port-bot:
	kubectl --context=$(KUBE_CONTEXT) port-forward -n monitoring svc/remediation-bot 9000:9000

# Stands in for Alertmanager until the monitoring stack exists: run simulate-crash,
# wait for CrashLoopBackOff, then send the alert Prometheus would send.
.PHONY: fire-crash-alert
fire-crash-alert:
	@POD=$$(kubectl --context=$(KUBE_CONTEXT) get pod -n $(NS) -l app=demo-app -o jsonpath='{range .items[?(@.status.containerStatuses[0].state.waiting.reason=="CrashLoopBackOff")]}{.metadata.name}{end}'); \
	if [ -z "$$POD" ]; then echo "No pod in CrashLoopBackOff; run make simulate-crash and wait"; exit 1; fi; \
	echo "Alerting on $$POD"; \
	curl -s -X POST localhost:9000/alerts -H 'Content-Type: application/json' \
		-d "{\"alerts\":[{\"status\":\"firing\",\"labels\":{\"alertname\":\"KubePodCrashLooping\",\"namespace\":\"$(NS)\",\"pod\":\"$$POD\"}}]}"; echo

# ---------- Monitoring ----------
PROM_CHART   := prometheus-community/kube-prometheus-stack
PROM_VERSION := 94.7.1
PROM_RELEASE := monitoring

.PHONY: install-monitoring
install-monitoring:
	helm repo add prometheus-community https://prometheus-community.github.io/helm-charts --force-update
	helm upgrade --install $(PROM_RELEASE) $(PROM_CHART) --version $(PROM_VERSION) \
		--kube-context $(KUBE_CONTEXT) --namespace monitoring --create-namespace \
		-f helm/prometheus-values.yaml --wait --timeout 10m
	kubectl --context=$(KUBE_CONTEXT) apply -f monitoring/servicemonitors.yaml -f monitoring/alert-rules.yaml

.PHONY: uninstall-monitoring
uninstall-monitoring:
	helm uninstall $(PROM_RELEASE) --kube-context $(KUBE_CONTEXT) --namespace monitoring --ignore-not-found
	kubectl --context=$(KUBE_CONTEXT) delete -f monitoring/servicemonitors.yaml -f monitoring/alert-rules.yaml --ignore-not-found

.PHONY: port-prom
port-prom:
	kubectl --context=$(KUBE_CONTEXT) port-forward -n monitoring svc/$(PROM_RELEASE)-kube-prometheus-prometheus 9090:9090

.PHONY: port-am
port-am:
	kubectl --context=$(KUBE_CONTEXT) port-forward -n monitoring svc/$(PROM_RELEASE)-kube-prometheus-alertmanager 9093:9093

.PHONY: port-grafana
port-grafana:
	kubectl --context=$(KUBE_CONTEXT) port-forward -n monitoring svc/$(PROM_RELEASE)-grafana 3000:80

.PHONY: install-all
install-all: build-minikube deploy-app deploy-bot install-monitoring

.PHONY: clean-app
clean-app:
	kubectl --context=$(KUBE_CONTEXT) delete namespace $(NS) --ignore-not-found
