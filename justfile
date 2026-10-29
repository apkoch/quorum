# `just check` is what CI runs.

set shell := ["bash", "-euo", "pipefail", "-c"]

check: lint test demo

lint:
    uv run --locked ruff check .
    uv run --locked ruff format --check .

test:
    uv run --locked pytest

# A full scripted run against a sample repository: no API keys, no network.
demo:
    uv run --locked quorum demo
