.PHONY: install install-hooks test coverage schema lint sast fuzz format demo merge-pr release release-image clean backlog-check backlog-render

# The coverage floor lives here, not in a second literal in ci.yml: the
# `coverage` job runs this target, so a local reading and the gate cannot
# disagree about what "covered enough" means (#674).
COVERAGE_MIN ?= 50

install:
	uv sync --locked --extra dev
	@if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then \
		./scripts/install-hooks.sh; \
	else \
		echo "install: not a git checkout; skipped the pre-push hook"; \
	fi

install-hooks:
	./scripts/install-hooks.sh

merge-pr:
	./scripts/merge-pr.sh $(PR)

test:
	uv run pytest

coverage:
	uv run pytest --cov=janus --cov-report=term-missing --cov-fail-under=$(COVERAGE_MIN)

schema:
	uv run janus schema check

lint:
	uv run ruff check .
	uv run mypy core/janus --ignore-missing-imports

sast:
	uvx ruff==0.17.6 check --select S --no-fix core/janus scripts

# A larger example count for the generated-input checks; the same file the
# suite runs, so a counterexample found here is reproducible by `pytest`.
fuzz:
	JANUS_FUZZ_EXAMPLES=500 uv run pytest tests/test_mcp_fuzz.py -q

format:
	uv run ruff format .
	uv run ruff check --fix .

demo:
	uv run janus demo

backlog-check:
	python3 scripts/backlog_fragments.py --check

backlog-render:
	python3 scripts/backlog_fragments.py --write

release:
	python3 scripts/release.py --root .
	uv build
	cd dsh-plugin && npm pack --pack-destination ../dist
	python3 scripts/generate_sbom.py --python-lock uv.lock --output dist/SBOM.json
	uv run janus release manifest --dist dist --out dist/MANIFEST.json

release-image:
	docker build -t janus:local .

clean:
	rm -rf .pytest_cache .ruff_cache .mypy_cache dist build *.egg-info
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
