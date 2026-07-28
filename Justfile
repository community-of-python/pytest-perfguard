default: lint test

install:
    uv sync

test *args:
    uv run pytest {{args}}

lint:
    .venv/bin/ruff format
    .venv/bin/ruff check
    .venv/bin/mypy src tests

lint-ci:
    .venv/bin/ruff format --check
    .venv/bin/ruff check
    .venv/bin/mypy src tests

publish:
    rm -rf dist
    uv version $GITHUB_REF_NAME
    uv build
    uv publish --token $PYPI_TOKEN
