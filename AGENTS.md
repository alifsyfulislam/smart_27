# AGENTS.md — SSMS (Secondary Sales Management System)

Guidance for AI agents / contributors working in this repository.

## What this project is
FastAPI web app managing secondary-sales master data on MariaDB/MySQL `smart_27`.
Core concepts: **item hierarchy** (Company → Brand → Type → Flavor, auto-coded per
`app/hooks.py LEVEL_PREFIX`), **items** (auto default batch, see BR3), **distributors**
(auto default stores, see BR5), **category types** (value definitions),
**ACL** (user/role/permission + 3 mapping tables), **central audit log** (`sm_audit_log`, app-written only).
Fact values live in one home each — never restate them here; `brain/INDEX.md` §1 maps every fact to its home.

## Non-negotiables
1. Keep the exact table/column names from `scripts/ddl.sql` — including the historical typo `expiary_date`. Migrations only via attested DDL changes there + comments.
2. All master-table changes MUST flow through the generic CRUD engine (`app/routers/crud.py` + hooks in `app/hooks.py`) so audit logging stays complete. Never hand-roll inserts in new routes.
3. Permission checks: every new route must gate on `require_perm(user, "module.action")`; view actions redirect without permission (see `_access` in crud.py).
4. No CDN links. Vendor any asset locally under `app/static/vendor/`.
5. Run in `./venv` only; DB is `localhost`, user `root`, empty password, schema `smart_27` unless env vars say otherwise.
6. **Sync contract** — after a module addition or core business-rule change, update only what the change touched: `brain/INDEX.md` (only if new modules/facts were added), `brain/STATUS.md` counts if changed, the **one** affected rule doc (`docs/BRD.md` / `docs/PRD.md` / `docs/SRS.md`), and `README.md`/`prompts/PROMPTS.md` only if operations changed. Skip heavy doc updates for minor UI/filter tweaks. `scripts/check_context.py` must pass before handoff. Never restate a fact — point at its home (rule 8).
7. **Code wins over docs** when they disagree — verify against the code symbol before editing either.
8. **Every fact lives in exactly one file.** `brain/INDEX.md` §1 is the fact→home map; restating a mapped fact elsewhere is a defect.

## Session protocol
**Start (in order):**
1. Read `Resume.md` (Boot Card) + `brain/INDEX.md` + `brain/STATUS.md`.
2. Take the task directly from the user's chat prompt (or check `brain/TASKS.md` if an `IN_PROGRESS` task is open).
3. Load task context using the `file :: symbol` anchors in `brain/INDEX.md` §2 — never read whole engine files or `bll_db.sql`.
**During:** Non-negotiables apply; on code-vs-doc conflicts code wins (rule 7) — fix the stale row/doc, never the code to match a doc.
**End (task closing ritual):**
1. Update `brain/STATUS.md` counts only if modules/perms/category-types changed; update `brain/INDEX.md` only if new modules/facts were added.
2. New architectural decision → append `brain/DECISIONS.md` (never rewrite old entries). Milestone verified → append `brain/VERIFICATION_LOG.md`.
3. Run `./venv/Scripts/python scripts/check_context.py` — must exit 0. User handles git commands manually.

## How to verify changes
- Start server: `./venv/Scripts/python -m uvicorn app.main:app --host 127.0.0.1 --port 8027`
- Login with `admin/admin123`, then exercise the affected module(s) over HTTP (curl) — check list 200, create/update flows, and the `sm_audit_log` rows in DB.
- Schema changes: re-run `./venv/Scripts/python scripts/setup_database.py`.

## Adding a new master module (checklist)
1. Column spec dict in `app/modules.py` (`MODULES`, incl. `list_cols`, `search_cols`, `filters`, `form_fields`, `excel_cols`, `perm`) and add to `MODULE_ORDER`/`PERM2SLUG` if needed.
2. Business rules (duplicates, auto-codes, defaults) as a hook in `app/hooks.py` registered under `HOOKS`.
3. Table in `scripts/ddl.sql` (with `status` column if soft-delete is wanted) and seed permissions in `setup_database.py`.
4. Update docs (PRD §journeys + SRS §FR) and the brain file.
