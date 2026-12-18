# AGENTS.md — AnimeWay Coding Agent Harness

Keep sessions focused, verifiable, and restartable. Detailed architecture and stage specs live in `docs/architecture.md`, `docs/agent-development.md`, and `docs/validation.md`.

## Startup Workflow

- **Before writing code**: read `feature_list.json`, `progress.md`, and `session-handoff.md` to confirm the active objective and blockers.
- **Run `./init.sh`** to establish a clean baseline across lint, static type checks, compilation, Python unit tests, and browser script checks.
- **One feature at a time**: pick a single unfinished `status: "pending"` or `"in_progress"` feature whose `dependencies` are already `"done"`.

## Scope & Architecture Invariants

- **Stay in scope**: implement only the selected feature; do not mix unrelated UI, ETL, and schema refactors in one session.
- **Layer boundary**: `core/` and `data_factory/` must never import `components/` or `streamlit`.
- **Fact & grounding boundary**: AI/LLM outputs must never invent or overwrite coordinates, transit minutes, fares, opening hours, or confirmed visit events; unknown transit/access values stay `unknown`.
- **Persistence & identity**: never persist raw browser bearer tokens (only SHA-256 owner digests in `.animeway/private.sqlite3`), never run repeated DDL write-locks on read-only Streamlit reruns, and always join business writes with idempotency receipts inside `store.atomic()`.

## Verification Commands

Run `./init.sh` (prefers `.venv/bin/*` directly so checks also work inside macOS sandboxes where `uv` system-configuration calls panic):

```bash
./init.sh
```

Individual checks executed by `./init.sh`:
- `.venv/bin/ruff check .` (lint, bugbear, and security checks)
- `.venv/bin/mypy` (strict type checks across `app.py`, `components/`, `core/`, `data_factory/`, `utils/`)
- `.venv/bin/python -m compileall -q app.py assets components core data_factory scripts utils tests`
- `.venv/bin/python -m unittest discover -s tests -q`
- `node --check assets/identity/identity.js && node --check assets/map/map.js && node --check assets/journey/journey.js`
- `node tests/journey_browser_test.cjs`

## Definition of Done

- A feature is **done only when** `./init.sh` exits `0`, new or updated tests cover the changed behavior, and **Verification Evidence** (exact command and output summary) is recorded in `progress.md` and `feature_list.json`.
- Code tests passing do **not** mark the project `release_ready`; live Qwen, rail, mobile device, and Tokyo field-validation gates in `docs/validation.md` remain explicit.

## End of Session

- **Before ending** a session, leave the workspace clean and restartable:
  1. Re-run `./init.sh` and confirm a passing state.
  2. Update `feature_list.json` (`status` and `evidence`).
  3. Update `progress.md` and `session-handoff.md` with modified files, blockers, and the recommended next step.
