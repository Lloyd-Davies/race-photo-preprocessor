# Desktop collaboration guide

This repo owns the PySide6 Windows app, proof processing/OCR and HTTP uploader.
The sibling `race-photo-store` owns the API, schema, storage and web deployment.

- Inspect git status before editing; preserve unrelated work and operator settings.
- Use this repo's `scripts/setup.ps1`, `scripts/check.ps1` and `scripts/run.ps1`.
  Python 3.11 and `.venv-dev` are independent of the server environment.
- Use `scripts/run.ps1 -Local` for synthetic local work. It has separate QSettings,
  fixed loopback server credentials and its own output folder. Never reuse live
  operator settings or upload real photos in automated tests.
- Preserve the shared HTTP contract documented in Notion. Run the server's
  `scripts/local-smoke.py` with this repo's Python after uploader/API changes.
- New branches use descriptive `feat/`, `fix/` or `chore/` names; never include agent names; make focused PRs to dev and cross-link server PRs.
- Always use the existing Conventional Commit style: feat(scope), fix(scope),
  test(scope) or chore(scope), followed by a colon and a concise description.
- Record Notion card, commits, tests and unresolved compatibility issues at handoff.
  Do not put credentials, customer photos or live configuration in docs/Notion.
- Lloyd handles production Portainer releases. Desktop executable releases remain
  independent. Repo consolidation needs Lloyd's review; do not move code here.
