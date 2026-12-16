# Working in Outpost

- Read [the component map](docs/architecture.md) and the relevant guide in
  [operations](docs/operations/) before changing a workflow or state format.
- Use `make setup` and `make check` from the checkout. Run `make check-macos`
  for Swift changes on macOS. Report skipped integration tests.
- Keep the watchdog daemon and core runnable together with only the Python
  standard library. Test shared billing rules against both polling paths.
- Keep `python -m outpost.menubar --json` compatible with the Swift decoder.
  Preserve CLI command names and subscription formats when moving modules.
- Use synthetic fixtures and temporary state for tests. Keep private keys,
  decrypted inventory, tokens, reports and subscription bodies out of commits
  and logs. Stage state files individually and check the staged diff.
- Provisioning, rotation, GitOps synchronization, app installation and sending
  notifications have external effects. Run them only for requested operations.
