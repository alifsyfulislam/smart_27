# SSMS Boot Card — Resume.md
<!-- Synced with repo state at commit 64b0b2e · Date: 2026-12-06 -->

> **Lean SSOT Boot Card:** Keep this file compact (< 4 KB). Detailed facts, decisions, and verification logs live **only** in their canonical homes (`brain/INDEX.md`, `brain/DECISIONS.md`, `brain/VERIFICATION_LOG.md`) to avoid token bloat.

## 1. System Identity & Runbook
- **Product:** Secondary Sales Management System (SSMS), tenant `SMART` (`cid`).
- **Stack:** FastAPI (Python 3.11, Jinja2), PyMySQL, MariaDB 10.4 / MySQL 8 (`smart_27` at `127.0.0.1:3306`, `root` / `""`).
- **Server:** `./venv/Scripts/python -m uvicorn app.main:app --host 127.0.0.1 --port 8027`
- **Bootstrap:** `./venv/Scripts/python scripts/setup_database.py` (idempotent DDL + seed)
- **Consistency Gate:** `./venv/Scripts/python scripts/check_context.py` (must exit 0)
- **Auth:** `admin` / `admin123` (`SUPER_ADMIN`), cookie `ssms_session`.
- **UI Groups:** `Home`, `Item Info`, `Fieldforce Info`, `Distributor Info`, `Outlet Info`, `Campaign Info`, `Settings`, `Records`, `Access Control`.

## 2. Non-Negotiable Rules
1. **Generic CRUD Engine:** All master-table CRUD, import, and export must flow through `app/routers/crud.py` + `app/modules.py` (`MODULES`) + `app/hooks.py` (`HOOKS`).
2. **Audit & ACL:** State changes log via `app/audit.py:log_change` (`sm_audit_log`). Every route gates on `require_perm(user, "module.action")`.
3. **Schema & Assets:** Keep frozen `scripts/ddl.sql` names (incl. `expiary_date`). Zero external CDNs (`app/static/vendor/` only).
4. **Code Wins & Single Fact Home:** Code is canonical over docs. Never duplicate `brain/INDEX.md` §1 facts or `brain/DECISIONS.md` / `brain/VERIFICATION_LOG.md` entries here.

## 3. Active Module Registry (17 Master Modules + ACL + Audit)
| Slug | Title / Group | Table | Key Hook (`app/hooks.py`) |
|---|---|---|---|
| `brand` | Brand / *Item Info* | `sm_item_hierarchy` | `hierarchy_prepare` |
| `item` | Item / *Item Info* | `sm_item` | `item_prepare`, `item_after_create` |
| `item-batch` | Item Batch / *Item Info* | `sm_item_batch` | `item_batch_prepare` |
| `rack` | Rack / *Item Info* | `sm_rack` | `rack_prepare` |
| `top-level` | National Structure / *Fieldforce Info* | `sm_top_level` | `top_level_prepare` |
| `level` | Field Structure / *Fieldforce Info* | `sm_level` | `level_prepare`, `level_after_update` |
| `rep` | Employee / *Fieldforce Info* | `sm_rep` | `rep_prepare` |
| `supervisor-level` | Supervisor Area / *Fieldforce Info* | `sm_supervisor_level` | `supervisor_level_prepare` |
| `visit-plan` | PSR Visit Plan / *Fieldforce Info* | `sm_visit_plan` | `visit_plan_prepare`, `visit_plan_after_create` |
| `distributor` | Distributor / *Distributor Info* | `sm_depot` | `depot_prepare`, `depot_after_create` |
| `distributor-store` | Distributor Store / *Distributor Info* | `sm_depot_store` | `depot_store_prepare` |
| `depot-stock-balance` | Item Stock / *Distributor Info* (read-only) | `sm_depot_stock_balance` | `depot_stock_balance_prepare` |
| `depot-rack-stock-balance` | Rack Stock / *Distributor Info* (read-only) | `sm_depot_rack_stock_balance` | `depot_rack_stock_balance_prepare` |
| `outlet` | Outlet / *Outlet Info* | `sm_client` | `outlet_prepare` |
| `outlet-visit-plan` | Outlet Visit Plan / *Fieldforce Info* | `sm_client_visit_plan` | `outlet_visit_plan_prepare` |
| `promo-approved-rate` | Approved Rate / *Campaign Info* | `sm_promo_approved_rate` | `promo_approved_rate_prepare` |
| `promo-combined` | Trade Promotion / *Campaign Info* | `sm_promo_combined_*` (8 tables) | `app/routers/promo_combined.py` |
| `category-type` | Module Category / *Settings* | `sm_category_type` | `category_type_prepare` |
| `acl` / `audit-log` | Users, Roles, Perms / Audit Log | `sm_acl_*` / `sm_audit_log` | `app/routers/acl_admin.py` / `app/audit.py` |

## 4. Lean Session Workflow (Token-Optimized)
- **Task intake:** Take tasks directly from the user chat prompt (no `MY_WATCHER.txt` drain ceremony; use `brain/TASKS.md` only for multi-session backlogs).
- **Scoped reads:** Use `file :: symbol` anchors in `brain/INDEX.md` §2 to jump directly to target functions/dicts. Never read whole engine files or `bll_db.sql`.
- **History on demand:** Read `brain/DECISIONS.md` (`D-001..D-048`) or `brain/VERIFICATION_LOG.md` (`V-001..V-055`) only when investigating past design choices.
- **Doc sync:** Update `docs/BRD.md` / `PRD.md` / `SRS.md` only on module additions or core business-rule changes; skip for minor UI/filter tweaks.
- **Checkpoint:** 17 master modules · 85 permissions · 43 category types · `scripts/check_context.py` clean. User runs git commands manually.
