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

.PHONY: lambda
lambda:
	rm -rf aws/build
	mkdir -p aws/build/package/tests
	uv export -q --locked --no-default-groups --no-emit-project -o aws/build/requirements.txt
	uv pip install -q --target aws/build/package --python-version 3.13 \
		--python-platform aarch64-manylinux2014 --only-binary :all: \
		-r aws/build/requirements.txt
	cp -r django_sqlite_object_storage aws/handler.py aws/build/package
	cp -r tests/__init__.py tests/testapp aws/build/package/tests
	cd aws/build/package && uv run --no-project python -m zipfile -c ../lambda.zip *

# Needs the stack from aws/README.md, and credentials for its account.
.PHONY: test-aws
test-aws: lambda
	uv run pytest aws -v -s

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
