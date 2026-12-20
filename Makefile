.PHONY: lint test build run

CONTAINER ?= podman
IMAGE ?= telegram-home-bridge:dev

lint:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy

test:
	uv run pytest

# podman drops HEALTHCHECK from OCI-format images, hence --format docker.
# `bundled` adds the Claude Code CLI; CI builds only `runtime`, which has no binary to redistribute.
build:
	$(CONTAINER) build $(if $(filter podman,$(CONTAINER)),--format docker) --target bundled -t $(IMAGE) .

run:
	mkdir -p data
	BRIDGE_DATA_DIR=./data uv run bridge
