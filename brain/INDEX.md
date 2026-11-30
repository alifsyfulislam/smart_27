# INDEX — synced at commit f781695 · 2026-11-30

The retrieval layer. Read this + `brain/STATUS.md` first; load everything else **only** as
directed below. Re-index procedure: §4a. Anchor syntax `file :: symbol` (line-independent) — verified by
`scripts/check_context.py`.

## §1 Facts → single source of truth (value stated here once; home = code)
| Fact | Value | Canonical home |
|---|---|---|
| Hierarchy auto-code prefixes | MG=Company, BG=Brand, CG=Type, FG=Flavor | `app/hooks.py :: LEVEL_PREFIX` |
| Hierarchy max depth | 3 | `app/hooks.py :: MAX_DEPTH` |
| Master-module soft-delete value | `status='PENDING'` | `app/routers/crud.py :: status='PENDING'` |
| ACL user/role soft-delete value | `status='PENDING'` (unified with master modules 2026-11-12, see D-011) | `app/routers/acl_admin.py :: to_status` |
| Default item batch | `batch_id='1'`, expiry `2100-12-31` | `app/hooks.py :: item_after_create` |
| Default distributor stores | `{depot_id}140` Commercial / `{depot_id}170` Damage | `app/hooks.py :: depot_after_create` |
| `is_leaf` invariant | `1` iff no ACTIVE child | `app/hooks.py :: _recompute_is_leaf` |
| Item status cascade | non-active item status pushed to its batch rows | `app/hooks.py :: item_soft_delete` |
| Permission catalogue | 86 seeded | `scripts/setup_database.py :: SEED_PERMISSIONS` |
| Category-type values | 43 seeded (incl. OUTLET_CATEGORY/OUTLET_SUB_CATEGORY, EMP_DESIGNATION, EMP_USER_TYPE, WEEK_DAYS, FREQUENCY_TYPE) | `scripts/setup_database.py :: SEED_CATEGORY_TYPES` |
| Module registry | 18 master modules | `app/modules.py :: MODULES` |
| Hook registry | one entry per module | `app/hooks.py :: HOOKS` |
| Frozen schema names | incl. typo `expiary_date` | `scripts/ddl.sql` (header = change-log) |
| Run command + admin creds + DB coords | — | `AGENTS.md` (How to verify / nn5) |
| UI palette values | — | `docs/PRD.md` §2.3 |
| Jinja / Starlette / access / seed pitfalls | — | `.agents/skills/ssms/SKILL.md` |
| Legacy demo codes | existing DBs keep seeded `CG001`(company)/`TG001`(type); fresh installs use MG/CG | `scripts/setup_database.py SEED_HIERARCHY` |

## §2 Module map (task-context entry point: read ONLY the row's anchors for a module task)
| Module | Table | Registry | Hook(s) | Perm | Route | Depends on | Docs |
|---|---|---|---|---|---|---|---|
| brand | sm_item_hierarchy | `app/modules.py :: "brand"` | `app/hooks.py :: hierarchy_prepare` + HOOKS `hierarchy` | brand | /brand | — | PRD §2.4.1 |
| item | sm_item | `app/modules.py :: "item"` | `app/hooks.py :: item_prepare`, `item_after_create`, `item_soft_delete` | item | /item | hierarchy | PRD §2.4 |
| item-batch | sm_item_batch | `app/modules.py :: "item-batch"` | `app/hooks.py :: item_batch_prepare` | item_batch | /item-batch | item | PRD §2.4 |
| rack | sm_rack | `app/modules.py :: "rack"` | `app/hooks.py :: rack_prepare` + HOOKS `rack` | rack | /rack | — | PRD §2.4.4, SRS §2 FR4.16 |
| distributor | sm_depot | `app/modules.py :: "distributor"` | `app/hooks.py :: depot_prepare`, `depot_after_create` | distributor | /distributor | — | PRD §2.4.4, SRS §2 FR4.5 |
| distributor-store | sm_depot_store | `app/modules.py :: "distributor-store"` | `app/hooks.py :: depot_store_prepare` | depot_store | /distributor-store | distributor | PRD §2.4.4, SRS §2 FR4.6 |
| depot-stock-balance | sm_depot_stock_balance | `app/modules.py :: "depot-stock-balance"` | `app/hooks.py :: depot_stock_balance_prepare` + HOOKS `depot_stock_balance` | depot_stock_balance | /depot-stock-balance | distributor, distributor-store, item, item-batch | PRD §2.4.4, SRS §2 FR4.17 |
| depot-rack-stock-balance | sm_depot_rack_stock_balance | `app/modules.py :: "depot-rack-stock-balance"` | `app/hooks.py :: depot_rack_stock_balance_prepare` + HOOKS `depot_rack_stock_balance` | depot_rack_stock_balance | /depot-rack-stock-balance | distributor, outlet, rack | PRD §2.4.4, SRS §2 FR4.18 |
| outlet | sm_client | `app/modules.py :: "outlet"` | `app/hooks.py :: outlet_prepare` | outlet | /outlet | category-type, distributor, distributor-store | PRD §2.4, SRS §2 FR4.8 |
| category-type | sm_category_type | `app/modules.py :: "category-type"` | `app/hooks.py :: category_type_prepare` | category_type | /category-type | — | PRD §2.4 |
| promo-approved-rate | sm_promo_approved_rate | `app/modules.py :: "promo-approved-rate"` | `app/hooks.py :: promo_approved_rate_prepare` | promo_approved_rate | /promo-approved-rate | — | PRD §2.4 |
| top-level | sm_top_level | `app/modules.py :: "top-level"` | `app/hooks.py :: top_level_prepare` + HOOKS `top_level` | top_level | /top-level | — | PRD §2.4, SRS §2 FR4.9 |
| level | sm_level | `app/modules.py :: "level"` | `app/hooks.py :: level_prepare` + HOOKS `level` | level | /level | top-level, distributor | PRD §2.4, SRS §2 FR4.10 |
| rep | sm_rep | `app/modules.py :: "rep"` | `app/hooks.py :: rep_prepare` + HOOKS `rep` | rep | /rep | category-type, distributor | PRD §2.4, SRS §2 FR4.11 |
| supervisor-level | sm_supervisor_level | `app/modules.py :: "supervisor-level"` | `app/hooks.py :: supervisor_level_prepare` + HOOKS `supervisor_level` | supervisor_level | /supervisor-level | rep, top-level, level | PRD §2.4, SRS §2 FR4.12 |
| rep-area | sm_rep_area | `app/modules.py :: "rep-area"` | `app/hooks.py :: rep_area_prepare` + HOOKS `rep_area` | rep_area | /rep-area | rep, level | PRD §2.4, SRS §2 FR4.13 |
| visit-plan | sm_visit_plan | `app/modules.py :: "visit-plan"` | `app/hooks.py :: visit_plan_prepare` + HOOKS `visit_plan` | visit_plan | /visit-plan | rep, level | PRD §2.4, SRS §2 FR4.14 |
| outlet-visit-plan | sm_client_visit_plan | `app/modules.py :: "outlet-visit-plan"` | `app/hooks.py :: outlet_visit_plan_prepare` + HOOKS `client_visit_plan` | client_visit_plan | /outlet-visit-plan | outlet, level | PRD §2.4, SRS §2 FR4.15 |

ACL screens: `app/routers/acl_admin.py` (users/roles/permissions — include BEFORE crud router).
Engine: `app/routers/crud.py` (generic CRUD + Excel + `_access` gate). Sidebar/menu: `app/modules.py :: MODULE_ORDER`.

## §3 Doc map (what to read for what; skip unless §4 sends you)
| Question | File | Last-sync |
|---|---|---|
| Business needs, BR1–BR20 rules | `docs/BRD.md` | 84e6d8b |
| Page journeys, acceptance criteria | `docs/PRD.md` | 14fd314 |
| Architecture, FR1–FR6, data model | `docs/SRS.md` | 14fd314 |
| How to run, route table | `README.md` | 14fd314 |
| Operator prompt templates | `prompts/PROMPTS.md` | 14fd314 |
| Original frozen requirements (fidelity disputes ONLY) | `req.txt` | never changes |

## §4 Conditional-loading rules
| IF the task involves… | THEN read | NEVER read |
|---|---|---|
| a specific module | its §2 row anchors (line-ranges only) | whole engine files without an anchor |
| schema / DDL | `scripts/ddl.sql` header + relevant CREATE TABLE | `bll_db.sql` (368KB prod dump — query the live DB instead, targeted SELECT) |
| a fidelity dispute (is the DDL right?) | `req.txt` targeted section | — |
| a business-rule change | BRD rule (§3) → code anchor from §1 | PRD/SRS full read |
| a new master module | AGENTS.md checklist + one similar §2 row | all three docs |
| history ("why is it like this?") | `brain/DECISIONS.md` filtered by module tag | — |
| release / handover | `brain/STATUS.md` + `VERIFICATION_LOG.md` tail + `TASKS.md` | everything else |

## §4a Re-index procedure (change detection)
1. Compare INDEX `synced-at` vs HEAD: equal → trust §1–§5 wholesale, read no docs.
2. HEAD newer → `git diff --stat <synced-at>..HEAD -- app scripts docs brain`: re-verify **only** rows whose anchors/facts the diff touched; re-run `scripts/check_context.py`; update this header stamp.
3. Code vs INDEX disagree → code wins; fix the INDEX row (and the stale doc, if any), never "fix" code to match a doc.

## §5 Tasks
Open work: `brain/TASKS.md` (no open tasks; IN_PROGRESS ≤1, with handover block).
