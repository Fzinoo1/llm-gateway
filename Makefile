.PHONY: install test lint image up loadtest kind-up kind-deploy kind-down

install:        ## dev install
	pip install -e ".[dev]"
lint:
	ruff check . && ruff format --check .
test:
	pytest -q
image:          ## build the container
	docker build -t llm-gateway:local .
up:             ## run locally with docker compose (needs .env)
	docker compose up --build
loadtest:       ## two replicas with mock providers; needs GATEWAY_DATABASE_URL and GATEWAY_REDIS_URL
	pip install -q -e ".[loadtest]" && loadtest/all.sh
kind-up:        ## create a local cluster and load the image
	kind create cluster --config kind.yaml
	kind load docker-image llm-gateway:local --name llm-gateway
kind-deploy:    ## apply manifests (expects k8s/secret.yaml or a pre-created secret)
	kubectl apply -k k8s/
	kubectl -n llm-gateway rollout status deploy/llm-gateway --timeout=90s
	kubectl -n llm-gateway port-forward svc/llm-gateway 8080:80
kind-down:
	kind delete cluster --name llm-gateway
