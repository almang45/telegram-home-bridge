.PHONY: lint test build run eval

CONTAINER ?= podman
IMAGE ?= telegram-home-bridge:dev

lint:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy
	shellcheck $(shell grep -rl '^#!/usr/bin/env bash' deploy scripts)

test:
	uv run pytest

# podman drops HEALTHCHECK from OCI-format images, hence --format docker.
# `bundled` adds the Claude Code CLI; CI builds only `runtime`, which has no binary to redistribute.
build:
	$(CONTAINER) build $(if $(filter podman,$(CONTAINER)),--format docker) --target bundled -t $(IMAGE) .

run:
	mkdir -p data
	BRIDGE_DATA_DIR=./data uv run bridge

# Offline accuracy check against the real model (#25), never in CI: make eval SET=eval/<set>
# MODEL is optional: unset, the script uses the bot's default model.
eval:
	uv run python -m scripts.eval_calorie $(SET) $(if $(MODEL),--model $(MODEL))
