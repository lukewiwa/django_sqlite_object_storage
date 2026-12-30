-include .env
export

.PHONY: s3
s3:
	docker compose up --wait s3

.PHONY: test
test: s3
	uv run pytest

.PHONY: test-all
test-all: s3
	uv run tox run-parallel

.PHONY: format
format:
	uv run ruff format .
	uv run ruff check --fix .

.PHONY: build
build:
	rm -rf dist
	uv build

.PHONY: deploy
deploy: build
	uv publish
