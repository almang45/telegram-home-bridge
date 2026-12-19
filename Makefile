.PHONY: lint test build run

CONTAINER ?= podman
IMAGE ?= telegram-home-bridge:dev

lint:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy

test:
	uv run pytest

# podman drops HEALTHCHECK from OCI-format images, hence --format docker
build:
	$(CONTAINER) build $(if $(filter podman,$(CONTAINER)),--format docker) -t $(IMAGE) .

run:
	mkdir -p data
	BRIDGE_DATA_DIR=./data uv run bridge
