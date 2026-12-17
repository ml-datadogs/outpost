# Fleet accounts and balance alerts

Import an IPRoyal HTTP export with `uv run outpost proxies import-iproyal "<csv-path>"`.
The importer updates endpoints in the SOPS inventory by provider, IPv4 address and port.
These entries are available to the account audit and are excluded from subscription rendering.

The **fleet-balances** Actions workflow checks inventoried HOSTKEY, Timeweb and IPRoyal
accounts hourly. For Timeweb and IPRoyal, edit the encrypted token file locally
from the repository root:

```bash
sops edit state/billing-tokens.enc.yaml
```

Set `TIMEWEB_API_TOKEN` and `IPROYAL_API_TOKEN` in the editor, save, then commit
and push the encrypted file. The next hourly check reads the tokens. A nonempty
environment variable with the same name takes precedence. SOPS uses the operator’s existing personal age key for editing this file. Actions
uses its own `AGE_KEY` secret. Only their public recipients belong in Git.

HOSTKEY uses `HOSTKEY_BILLING_API_KEY` and `HOSTKEY_BILLING_BASE_URL` from Actions
secrets. The job uses the existing `AGE_KEY` to update the encrypted
`state/accounts.enc.yaml` on the dedicated `balance-state` branch. The public
workflow summary displays aggregate account and alert counts.

Run `uv run outpost accounts report` locally with the inventory age key to read
the latest account access, resource matches, wallet readings and notifications.
The first insufficient reading opens an alert. Funding the next renewal, or seven
days of Timeweb charges, records a recovery. A failed poll retains the last
successful reading and its timestamp. Missing renewal data leaves an open alert in place.
For an independent first local check, run
`uv run outpost accounts check --initialize --state-file state/pilot-private/accounts.enc.yaml`.
Use the same path with `accounts report --state-file` to inspect that local history.

## Telegram delivery

The hourly workflow only archives encrypted readings and events. It ignores
`OUTPOST_GHA_TELEGRAM`, including on manual workflow runs. The
[watchdog dashboard](watchdog.md) shows current balances without sending alerts.

The explicit CLI command `outpost accounts notify` can still send all pending
events from the specified encrypted state file, including historical events.
