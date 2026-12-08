TF_DIR := terraform
CLUSTER_NAME := self-healing-cluster
IMAGE_TAG ?= 0.1.0

.PHONY: infra-up infra-down gitops-apply deploy-local build-local load-kind demo test lint status

infra-up:
	terraform -chdir=$(TF_DIR) init
	terraform -chdir=$(TF_DIR) apply -auto-approve

infra-down:
	terraform -chdir=$(TF_DIR) destroy -auto-approve

build-local:
	docker build -t self-healing-backend:$(IMAGE_TAG) ./app/backend
	docker build -t self-healing-frontend:$(IMAGE_TAG) ./app/frontend
	docker build -t remediation-engine:$(IMAGE_TAG) ./remediation-engine

load-kind:
	kind load docker-image self-healing-backend:$(IMAGE_TAG) --name $(CLUSTER_NAME)
	kind load docker-image self-healing-frontend:$(IMAGE_TAG) --name $(CLUSTER_NAME)
	kind load docker-image remediation-engine:$(IMAGE_TAG) --name $(CLUSTER_NAME)

deploy-local:
	kubectl apply -k remediation-engine/k8s/ --context kind-$(CLUSTER_NAME)
	kubectl apply -f monitoring-config/ --context kind-$(CLUSTER_NAME)
	helm upgrade --install demo-app charts/demo-app -n app --create-namespace --kube-context kind-$(CLUSTER_NAME)

gitops-apply:
	kubectl apply -f gitops/ --context kind-$(CLUSTER_NAME)

demo:
	./scripts/simulate-incident.sh --scenario memory

test:
	python -m pytest app/backend -v
	python -m pytest remediation-engine -v

lint:
	ruff check app/backend remediation-engine
	terraform fmt -check -recursive $(TF_DIR)/

status:
	@echo "=== Cluster Nodes ==="
	kubectl get nodes --context kind-$(CLUSTER_NAME)
	@echo "\n=== Namespaces ==="
	kubectl get namespaces --context kind-$(CLUSTER_NAME)
	@echo "\n=== Pods (All Namespaces) ==="
	kubectl get pods -A --context kind-$(CLUSTER_NAME)
	@echo "\n=== Helm Releases ==="
	helm list -A --kube-context kind-$(CLUSTER_NAME)
