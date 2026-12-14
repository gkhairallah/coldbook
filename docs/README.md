# Coldbook Documentation

This directory holds the project documentation for contributors. The user guide is the repository's `README.md` and `GETTING_STARTED.md`; the in-app Help covers the same ground for people using the app.

## Canonical Docs (Source of Truth)

- **[ARCHITECTURE.md](./ARCHITECTURE.md)** — System design, components, data flow, and tech stack
- **[DECISIONS.md](./DECISIONS.md)** — Architectural and technical decision log (append-only)
- **[DEVELOPMENT_PROTOCOL.md](./DEVELOPMENT_PROTOCOL.md)** — Workflow, branching, documentation triggers, testing
- **[ROADMAP.md](./ROADMAP.md)** — Direction and candidates for upcoming versions

## Elsewhere in the repository

- **[../CLAUDE.md](../CLAUDE.md)** — Commands and conventions for AI coding agents (and a good quick reference for people)
- **[../CONTRIBUTING.md](../CONTRIBUTING.md)** — Ground rules and pull request process
- **[../SECURITY.md](../SECURITY.md)** — How to report a security problem
- **[../DISCLAIMER.md](../DISCLAIMER.md)** — The disclaimer accepted on first run (kept in step with `app/legal.py`)
- **[../site/README.md](../site/README.md)** — The coldbook.app website and how it deploys
- **`../app/release_notes.py`** — What changed in each version (shown in Help → What's New)
- **[screenshots/](./screenshots/)** — README screenshots, taken from demo mode

## Archive

Superseded documents move to `docs/archive/` with a note saying why. They are kept for history and not maintained.

## Update Policy

- **ARCHITECTURE.md** — when a component, data flow, integration or security mechanism changes.
- **DECISIONS.md** — append an entry when a decision with real alternatives is taken; never edit old entries except to mark them superseded.
- **DEVELOPMENT_PROTOCOL.md** — when the workflow, checks or release steps change.
- **ROADMAP.md** — when direction changes or a candidate ships.

All updates go through a pull request.
