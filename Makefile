.PHONY: setup check test check-macos format

setup:
	uv sync --frozen --dev

check:
	uv run --frozen ruff format --check .
	uv run --frozen ruff check .
	uv run --frozen ty check
	$(MAKE) test

test:
	uv run --frozen pytest -ra
	npm --prefix worker test

check-macos:
	@set -e; dir=$$(mktemp -d); trap 'rm -rf "$$dir"' EXIT; \
	xcrun swiftc -parse-as-library -swift-version 5 -target arm64-apple-macosx14.0 \
		macos/OutpostBar/Sources/*.swift -o "$$dir/OutpostBar"; \
	xcrun swiftc -parse-as-library -swift-version 5 macos/OutpostBar/Sources/Models.swift \
		tests/BridgeCheck.swift -o "$$dir/BridgeCheck"; \
	python3 -S -m tests.bridge_fixture > "$$dir/status.json"; \
	"$$dir/BridgeCheck" < "$$dir/status.json"

format:
	uv run --frozen ruff format .
