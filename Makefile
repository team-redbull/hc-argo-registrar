# Local equivalents of the CI jobs (.github/workflows/ci.yml).
SHELL := /bin/bash
HELM ?= helm
PYTHON ?= .venv/bin/python
IMG ?= hc-argo-registrar:dev
VERSION ?= dev
COMMIT ?= $(shell git rev-parse --short HEAD 2>/dev/null || echo unknown)
CONTAINER ?= $(shell command -v docker 2>/dev/null || command -v podman 2>/dev/null)

.PHONY: help venv lint test helm-lint ci docker-build image-smoke

help: ## This list.
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-14s %s\n", $$1, $$2}'

venv: ## Test dependencies into .venv.
	python3 -m venv .venv && .venv/bin/pip install -q -r requirements-dev.txt

lint: ## shellcheck on the hook, ruff on the tests.
	shellcheck -x hooks/register.sh
	$(PYTHON) -m ruff check tests

test: ## Hook tests (fake kubectl) and chart tests.
	$(PYTHON) -m pytest -q

helm-lint: ## Strict lint with every example in hack/chart.
	@for values in hack/chart/*-values.yaml; do $(HELM) lint --strict charts/hc-argo-registrar -f "$$values" || exit 1; done

ci: lint helm-lint test ## Everything CI checks except the image.

docker-build: ## Build the image (IMG, VERSION, COMMIT).
	$(CONTAINER) build --build-arg VERSION=$(VERSION) --build-arg COMMIT=$(COMMIT) -t $(IMG) .

image-smoke: ## The hook runs inside the image: prints its configuration.
	$(CONTAINER) run --rm -e ARGO_NAMESPACE=openshift-gitops --entrypoint /hooks/register.sh $(IMG) --config \
		| jq -e '.kubernetes | length == 2' >/dev/null && echo "image OK: the hook runs with the image's bash, jq and kubectl"
