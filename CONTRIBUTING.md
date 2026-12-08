# Contributing

Thanks for helping. Issues and pull requests are welcome.

## Ground rules

- **No real data, ever.** Never put real addresses, xpubs, API keys, balances, names or screenshots of a real portfolio in code, tests, issues or pull requests. Use the public BIP test vectors and made-up names like "Acme LLC" or "Jane Doe".
- **Safety first for money-moving code.** Changes to buying, sending, moves, caps, the trading switch or the login lock need tests, and must keep "off by default" and "confirm before acting".
- Keep it local: no telemetry, no remote services for the UI, no CDN scripts (the Content Security Policy blocks them anyway).

## Development

```bash
uv sync                 # Python 3.12+, installs pinned dependencies
uv run pytest           # the whole suite runs offline with fakes, no keys needed
scripts/run.sh          # http://localhost:8787 (scripts\run.cmd on Windows)
```

`app/static/css/app.css` is prebuilt. Hand-written rules go in both `input.css` and `app.css`; for Tailwind class changes run `scripts/build_css.sh`.

## Pull requests

- One topic per pull request, with a short description of what changes for the person using the app.
- Add or update tests, and make sure `uv run pytest` passes.
- User-facing changes get a line in `app/release_notes.py` and, where it helps, in the in-app Help (`app/templates/_help.html`).
- If you change the disclaimer text in `app/legal.py`, update `DISCLAIMER.md` to match and bump `TERMS_VERSION`.

By contributing you agree that your contribution is licensed under the MIT License in [LICENSE](LICENSE).
