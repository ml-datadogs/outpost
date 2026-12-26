# Development

Use a checkout with [uv](https://docs.astral.sh/uv/), Make and Node.js
with npm. The Python version for development is pinned in `.python-version`
and the dependency set in `uv.lock`. Keep Python 3.9 compatibility as declared
in [pyproject.toml](../pyproject.toml). The Node tests use built-in modules.

| Command | What it runs |
| --- | --- |
| `make setup` | Sync the locked development environment |
| `make check` | Ruff format check, Ruff lint, ty and both test suites |
| `make test` | pytest and `npm --prefix worker test` |
| `make check-macos` | Compile OutpostBar for Apple Silicon and macOS 14, then decode a synthetic Python payload with the Swift models |
| `make format` | Reformat Python files with Ruff |

Run `uv run --frozen pytest tests/test_watchdog.py` for a focused check.
The pilot and grouped subscription tests use `OUTPOST_XRAY` or `xray` on PATH
and skip four optional integrations when neither is available. The grouped
loopback test also uses curl and OpenSSL.

The [CI workflow](../.github/workflows/ci.yml) checks Python and Node on every
push to main and pull request. The Linux validation job compares the entire
push or the changes since the pull request branched off. GitHub allocates a
Mac for changes to OutpostBar, the desktop installer, the menu bar and
watchdog modules, the Python–Swift bridge fixtures or the Makefile.
Subscription and documentation changes alone skip the Mac. A manual run
or missing comparison history runs all checks. Keep the path list in the
`outpostbar` step in sync with the inputs to `make check-macos`.

Local Git hooks are optional. Inspect [.pre-commit-config.yaml](../.pre-commit-config.yaml)
before running `uv run pre-commit install`.

## Working with a checkout

Use `uv run outpost --help` to explore commands. Set `OUTPOST_STATE_DIR`
to a scratch directory for isolated CLI checks. Use synthetic data for tests.
The checkout provides templates and Swift sources in addition to the Python package.

The [operations guides](operations/) describe commands that affect live state.
For release details see [subscription delivery](operations/subscriptions.md).
A local Swift compilation never installs the app or creates a LaunchAgent.
