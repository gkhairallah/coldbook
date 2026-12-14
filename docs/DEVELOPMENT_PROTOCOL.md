# Development Protocol for Coldbook

This document establishes the working rules, task ordering, and quality standards for all development on Coldbook. `CONTRIBUTING.md` has the short version for outside contributors; `CLAUDE.md` has the commands.

## Working Rules

### One Workstream at a Time
- One topic per branch and per pull request (a feature, a fix, or a release bump).
- If work pauses, say in the pull request what is done and what is left.

### Document As You Go
- User-facing change: a line in the top entry of `app/release_notes.py`, and the in-app Help (`app/templates/_help.html`) where it helps.
- Architecture change: `docs/ARCHITECTURE.md`; a decision with alternatives: a new entry in `docs/DECISIONS.md`.
- Disclaimer text change: `app/legal.py` and `DISCLAIMER.md` together, and bump `TERMS_VERSION`.
- Install or update behavior change: `README.md`, `GETTING_STARTED.md` and, where it shows, `site/public/index.html`.

### Preserve Unrelated Changes
- Don't reformat or rename code you aren't changing. Mac and Windows scripts that do the same job change together (`install.sh`/`install.ps1`, `run.sh`/`run.cmd`, `phone_setup.sh`/`phone_setup.ps1`, ...).

## Work Ordering

1. **Security and data-loss bugs** (login lock, keys, anything that could move money or delete user data): first, with a test that fails before the fix.
2. **Schema changes:** user-data tables only grow (new columns in place); derived tables are rebuilt by bumping `SCHEMA_VERSION`, which also means regenerating `app/sample/demo.db`.
3. **Features:** behind the existing safety defaults; optional or third-party-dependent ones as plugins, off by default.
4. **Refactoring:** separate from features, with tests passing before and after.
5. **Website (`site/`):** deploys on merge to `main`; screenshots from demo mode only.

## Documentation Update Triggers

| Event | Update |
|---|---|
| New or changed route | Make sure it stays locked (`tests/test_auth.py`); add it to `app/demo.py` `BLOCKED` if it writes data, moves money or touches keys |
| New static JS/CSS file | `_asset_version()` in `app/api/routes.py` |
| New table or column | `app/models.py`, `app/db.py` (`init_db` list or `ALTER TABLE`), `app/demo_data.py` if the sample should show it |
| `SCHEMA_VERSION` bump | `scripts/make_demo_db.py --ship --as-of <date>` |
| New setting or OS-specific wording | `app/platform_info.py` for wording; never hard-code "Keychain" or "Finder" in templates |
| New dependency | `pyproject.toml` and `uv.lock`; mention in the release notes that the installer must be re-run (the login agent runs `.venv` directly) |
| Release | `pyproject.toml` version, `uv.lock` coldbook entry, top of `app/release_notes.py` (version, build + 1, date) |
| Architecture or decision | `docs/ARCHITECTURE.md`, `docs/DECISIONS.md` |

## Engineering Principles Compliance

- **Loopback only, no remote assets:** no CDN scripts, fonts or images; the CSP blocks them anyway.
- **Secrets:** OS keychain or `.env`; never in the database, a response, a log line or an error message.
- **Money:** crypto in integer base units or `Decimal` strings; caps, step-up and confirmation before every buy, send or move; idempotency keys on every order, send and move.
- **Failures are contained:** one coin, account or source failing marks the sync `partial` and shows the error on that card; it never stops the rest.
- **Timeouts and pacing** on every outbound HTTP client; adaptive slow-down on HTTP 429.
- **No real data** in code, tests, issues, screenshots or pull requests.

## Code Review Standards

### Before Requesting Review
- `uv run pytest -q` passes.
- For UI changes: checked in dark and light themes and at phone width, ideally with screenshots from demo mode.
- For installer changes: `bash -n` on shell scripts; the matching PowerShell script changed too.

### During Review
- Reviewers check the safety defaults above first, then behavior, then style.

### After Approval
- Squash-merge to `main`. The maintainer merges.

## Branching Strategy

GitHub Flow: short-lived branches from `main`, pull requests into `main`, squash merges. `main` is always releasable. Releases are tags `v<version>` pushed by the maintainer (see `CLAUDE.md` → Install, packaging and release).

## Commit Message Conventions

Plain-English subject saying what changes for the person using the app or for the codebase, optionally with the version in parentheses, for example `Fix deleting a tagged transaction (0.8.11)`. Pull requests are titled the same way. No ticket prefixes.

## Testing Requirements

### Coverage Expectations
- Every change to login, keys, trading, sends, moves, tax math, imports or deletion comes with tests.
- New routes are covered by the locked-route test automatically.

### Running Tests

```bash
uv run pytest -q                                   # everything
uv run pytest tests/test_trading.py -q             # one file
uv run pytest tests/test_tax.py::test_name -q      # one test
```

### Types of Tests
- Unit tests of pure logic (lot selection, schedule math, xpub derivation, import guessing).
- API tests through FastAPI's `TestClient` against an in-memory or temporary SQLite database, with fake Coinbase and chain clients (`respx` for HTTP).
- No browser end-to-end tests; UI is checked by hand and with Playwright screenshots in demo mode.

### Test Data & Isolation
- `tests/conftest.py` replaces the keychain, the login store, the disclaimer acceptance and the Tailscale CLI for every test.
- Test data uses public BIP test vectors and invented names.

## Crossover Management

Coldbook is a single repository with no sibling services. The two things that cross its boundary:

- **Installed copies:** users update by running a new release's installer over their install. Anything that changes the on-disk layout (`data/` files, launch agent, shortcuts) must keep working for an install of the previous version, and `scripts/app.conf` keeps old names so the installer can clean them up.
- **External APIs:** Coinbase, indexers and price feeds change without notice; clients fail soft and report per source.
