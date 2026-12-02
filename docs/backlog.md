# Backlog — Known Issues & Technical Debt

Code-level improvements identified during documentation/release audits but deliberately **not**
implemented at the time they were found — either because they're out of scope for the current
milestone, or because the audit that found them was documentation-only. Per `CONTRIBUTING.md`'s
scope discipline: check `docs/success-metrics.md` and `docs/prd.md` §5 before pulling any of these
into a milestone; don't fold them into an unrelated PR just because they were "already noticed."

Items are removed once fixed, not marked done — this list should always reflect open debt only.

## Security / dependencies

- **`.github/workflows/ci.yml` doesn't declare a top-level `permissions:` block.** Found during the
  pre-M6 engineering audit (2026-08-01). The workflow only lints/type-checks/tests (no releases, no
  PR comments, no pushes), so it doesn't need the default `GITHUB_TOKEN` write access most repos
  grant implicitly. Low risk to add `permissions: contents: read`, but not applied directly during
  the audit since it can only be verified by an actual push/PR run, not locally.

## Testing quality

- **`backend/tests/test_health.py` (or its fixtures) trigger a `StarletteDeprecationWarning`**: using
  `httpx` with `starlette.testclient.TestClient` is deprecated upstream in favor of `httpx2`. Not
  failing yet, but will eventually break on an httpx/starlette upgrade.
- **`DriverSelectPage.test.tsx` and `LapSelectPage.test.tsx` don't test their empty-list states**
  ("No drivers found for this session." / "No laps found for this driver."). Found during the pre-M6
  engineering audit (2026-08-01). `SessionListPage.test.tsx` and every backend repository/API test
  already cover the equivalent empty-result case; these two pages are the odd ones out. Not written
  during the audit itself (audits don't add feature tests), but a natural pickup for whoever next
  touches either file.

## Docker / deployment

- **No non-root `USER` in any of the three Dockerfiles.** Found during the pre-M6 engineering audit
  (2026-08-01). All three are explicitly labeled development images (source bind-mounted from the
  host for hot-reload), and adding a non-root user to a bind-mount-based dev image risks host/
  container UID mismatches breaking the mount — not a drop-in fix. Each Dockerfile's own header
  comment already defers "production packaging" to M7; a non-root user for any eventual production
  image belongs in that pass, not before.
