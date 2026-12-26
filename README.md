# Outpost

Outpost manages a VPS fleet, renders Surge, Happ and Stash subscriptions, and monitors
service health and account balances. Operators use a Python CLI and a native
macOS menu bar app. GitHub Actions and a Kubernetes watchdog run scheduled work.

## Quick start

Install [uv](https://docs.astral.sh/uv/), Node.js with npm (CI uses Node 24)
and Make. Run these commands from the repository root. No credentials are
needed for the standard checks.

```sh
make setup
uv run outpost --help
make check
```

On macOS, run `make check-macos` to compile OutpostBar in a temporary directory.
See [development](docs/development.md) for individual checks and optional integrations.

## Find a guide

| Task | Guide |
| --- | --- |
| Understand the components and state files | [Architecture](docs/architecture.md) |
| Configure credentials and manage nodes | [Fleet operations](docs/operations/fleet.md) · [DNS and TLS](docs/networking/dns-tls.md) |
| Deliver subscriptions | [Worker and Node server](docs/operations/subscriptions.md) · [Fallbacks](docs/networking/fallbacks.md) |
| Show one choice per country | [Happ JSON and Stash for iPhone and TV](docs/operations/country-pools.md) |
| Configure clients | [Surge configuration and recovery](surge/README.md) · [Happ](docs/networking/happ.md) · [Second hop](docs/networking/ai-clean-network.md) |
| Qualify a pilot node | [Pilot operations](docs/operations/pilot-operations.md) · [Provider research](docs/research/happ-pilot.ru.md) |
| Monitor services and payments | [Watchdog and OutpostBar](docs/operations/watchdog.md) · [Billing and Telegram](docs/operations/billing.md) |
| Review earlier findings | [Dated fleet snapshot](docs/operations/status-2026-11-20.md) · [Research notes](docs/research/) |

## Private data

For operations, copy [the environment template](.env.example) to a local
`.env` if needed. Access to encrypted files requires SOPS and an authorized
age key. Keep private keys, reports, rendered feeds and subscription URLs out
of Git and logs. The [state table](docs/architecture.md#state-and-credentials)
lists what belongs in each branch.
