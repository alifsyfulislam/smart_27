"""Generic CRUD for every master-data module in app/modules.py.

Features per module: create, view, edit, soft delete (status PENDING),
restore, template-based Excel batch upload + template download, search,
filters and pagination.
"""
import calendar
import io
import json
import os
import re
from datetime import datetime
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .. import config
from ..audit import log_change
from ..ctx import client_ip, ctx, current_user, require_perm, set_flash
from ..database import q, scalar, x
from ..hooks import HOOKS
from ..modules import (PERM2SLUG, STATUS_OPTIONS, MODULES, get, touch,
                       values_from_form)

router = APIRouter()

_GROUP_BY_MODULE = {
    "brand": "Item Info", "item": "Item Info", "item-batch": "Item Info", "rack": "Item Info",
    "distributor": "Distributor Info", "distributor-store": "Distributor Info",
    "depot-stock-balance": "Distributor Info", "depot-rack-stock-balance": "Distributor Info",
    "category-type": "Settings",
}

_COL_CACHE: dict = {}

# ------------------------------------------------------------- image uploads
_STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")
UPLOAD_DIR = os.path.join(_STATIC_DIR, "uploads")
ALLOWED_IMAGE_EXT = ("png", "jpg", "jpeg", "gif", "webp")
MAX_IMAGE_MB = 5

# hierarchy depth -> label of the level that can be added as a child
_NEXT_LEVEL = {0: "Brand", 1: "Type", 2: "Flavor"}
_NEXT_LEVEL_BY_SLUG = {
    "brand": {0: "Brand", 1: "Type", 2: "Flavor"},
    "top-level": {0: "Area", 1: "Zone", 2: "Territory"},
    "level": {0: "Town", 1: "Route", 2: "Beat"},
}


def _slugify(text):
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug or "item"


async def _collect_image_uploads(m, form, data, existing=None):
    """Read new image files from the multipart form (inputs named <col>_file).

    Returns (updates, writes, error): updates maps column -> /static/uploads
    URL, writes is [(filename, bytes)]. Files are written to disk only AFTER
    the row was created/updated successfully, so failed validations leave no
    orphan uploads behind. Naming: {table}_{slug}_image_{timestamp}.{ext}."""
    updates, writes = {}, []
    for spec in m["form_fields"]:
        if spec["type"] != "image":
            continue
        col = spec["name"]
        up = form.get(col + "_file")
        if up is None or not getattr(up, "filename", ""):
            continue
        ext = os.path.splitext(up.filename)[1].lower().lstrip(".")
        if ext not in ALLOWED_IMAGE_EXT:
            return None, None, (f"{spec['label']}: only {', '.join(ALLOWED_IMAGE_EXT)} "
                                "files are allowed.")
        blob = await up.read()
        if len(blob) > MAX_IMAGE_MB * 1024 * 1024:
            return None, None, f"{spec['label']}: file is larger than {MAX_IMAGE_MB} MB."
        slug_src = ((data.get("level_name") or "").strip()
                    or ((existing or {}).get("level_name") or "").strip()
                    or (data.get("rack_name") or "").strip()
                    or ((existing or {}).get("rack_name") or "").strip()
                    or (data.get("name") or "").strip()
                    or ((existing or {}).get("name") or "").strip())
        ts = datetime.now().strftime("%Y%m%d%H%M%S%f")[:-3]  # ms precision -> unique
        fname = f"{m['table']}_{_slugify(slug_src)}_image_{ts}.{ext}"
        updates[col] = f"/static/uploads/{fname}"
        writes.append((fname, blob))
    return updates, writes, None


def _write_image_uploads(writes):
    if not writes:
        return
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    for fname, blob in writes:
        with open(os.path.join(UPLOAD_DIR, fname), "wb") as fh:
            fh.write(blob)


def table_cols(m):
    slug = m["perm"]
    if slug not in _COL_CACHE:
        _COL_CACHE[slug] = {r["Field"] for r in q(f"SHOW COLUMNS FROM `{m['table']}`")}
    return _COL_CACHE[slug]


def _access(request, slug, action):
    """Return (module, user, context) or (None, user, RedirectResponse)."""
    user = current_user(request)
    if not user:
        return None, None, RedirectResponse("/login", status_code=303)
    m = get(slug)
    if not m:
        return None, user, RedirectResponse("/", status_code=303)
    if m.get("no_create") and action == "create":
        set_flash(request, "danger", f"Creating is not allowed for {m['title']}.")
        return None, user, RedirectResponse(f"/{slug}", status_code=303)
    if m.get("no_edit") and action == "edit":
        set_flash(request, "danger", f"Editing is not allowed for {m['title']}.")
        return None, user, RedirectResponse(f"/{slug}", status_code=303)
    if m.get("no_delete") and action == "delete":
        set_flash(request, "danger", f"Deleting is not allowed for {m['title']}.")
        return None, user, RedirectResponse(f"/{slug}", status_code=303)
    if m.get("no_import") and action == "import":
        set_flash(request, "danger", f"Importing is not allowed for {m['title']}.")
        return None, user, RedirectResponse(f"/{slug}", status_code=303)
    if not require_perm(user, f"{m['perm']}.{action}"):
        set_flash(request, "danger", "You do not have permission for this action.")
        target = "/" if action == "view" else f"/{slug}"
        return None, user, RedirectResponse(target, status_code=303)
    context = ctx(request, user)
    context["perms"] = {
        a: (
            False if (
                (a == "create" and m.get("no_create")) or
                (a == "edit" and m.get("no_edit")) or
                (a == "delete" and m.get("no_delete")) or
                (a == "import" and m.get("no_import"))
            ) else require_perm(user, f"{m['perm']}.{a}")
        )
        for a in ("view", "create", "edit", "delete", "import")
    }
    return m, user, context


# ------------------------------------------------------------------ helpers
def _insert(m, data, user):
    allowed = table_cols(m)
    data = {k: v for k, v in data.items() if k in allowed and k != "id"}
    print(data)
    if m['table'] == 'sm_visit_plan':
        # data['order_col_day'] = "-"
        # data['delivery_day'] = "-"
        data['field2'] = 2
    cols = list(data.keys())
    col_sql = ", ".join(f"`{c}`" for c in cols)
    val_sql = ", ".join("NOW()" if v == "NOW()" else "%s" for v in data.values())
    params = [v for v in data.values() if v != "NOW()"]
    rid, _ = x(f"INSERT INTO `{m['table']}` ({col_sql}) VALUES ({val_sql})", params)
    return rid


def _update(m, rid, data, user):
    allowed = table_cols(m)
    sets, params = [], []
    print(data)
    for k, v in data.items():
        if k not in allowed or k == "id":
            continue
        sets.append(f"`{k}`=%s")
        params.append(None if v == "NOW()" and False else v)  # timestamps use NOW()
    sets.append("updated_on=NOW()")
    sets.append("updated_by=%s")
    params.append(user)
    params.append(rid)
    print(f"UPDATE `{m['table']}` SET {', '.join(sets)} WHERE id=%s", params)
    x(f"UPDATE `{m['table']}` SET {', '.join(sets)} WHERE id=%s", params)


def _hierarchy_parent_opts():
    """Parent choices for the brand create form — Root (Company) or ACTIVE Company nodes
    (depth < 1); deeper levels are created as children from the edit page."""
    return [{"level_id": "0", "level_name": "- Root (Company) -"}] + list(q(
        """SELECT id, level_id, level_name, level1_name, depth FROM sm_item_hierarchy
           WHERE cid=%s AND status='ACTIVE' AND depth < 1
           ORDER BY depth, level_id""", (config.CID,)))


def _top_level_parent_opts():
    """Parent choices for National Structure — root or active nodes with depth = 0."""
    return [{"level_id": "0", "level_name": "- Root (National) -", "depth": -1}] + list(q(
        """SELECT id, level_id, level_name, depth FROM sm_top_level
           WHERE cid=%s AND status='ACTIVE' AND depth = 0
           ORDER BY depth, level_id""", (config.CID,)))


def _level_parent_opts():
    """Parent choices for Field Structure — sm_top_level depth 2 (active Zones)."""
    return [{"level_id": "", "level_name": "-- Select Parent Zone --", "depth": 2}] + list(q(
        """SELECT id, level_id, level_name, depth FROM sm_top_level
           WHERE cid=%s AND status='ACTIVE' AND depth = 2
           ORDER BY level_name""", (config.CID,)))


def _hierarchy_children(slug, level_id):
    """Direct child levels of a hierarchy node (brand / top-level / level edit page section)."""
    table = "sm_item_hierarchy"
    if slug == "top-level":
        table = "sm_top_level"
    elif slug == "level":
        table = "sm_level"
    return q(f"""SELECT id, level_id, level_name, depth, is_leaf, status
                FROM `{table}`
                WHERE cid=%s AND parent_level_id=%s
                ORDER BY level_id""", (config.CID, level_id))


def _build_tree(rows):
    """Nest flat hierarchy rows under their parents (brand tree view)."""
    nodes = {r["level_id"]: {**r, "children": []} for r in rows}
    roots = []
    for r in rows:
        node = nodes[r["level_id"]]
        pid = r.get("parent_level_id") or "0"
        if pid in nodes and pid != r["level_id"]:
            nodes[pid]["children"].append(node)
        else:
            roots.append(node)
    return roots


def _cat_options(type_name):
    return [(r["cat_type_id"], f"{r['cat_type_id']} | {r['cat_type_name']}" if r["cat_type_name"] and r["cat_type_name"] != r["cat_type_id"] else r["cat_type_id"])
            for r in q("""SELECT cat_type_id, cat_type_name FROM sm_category_type
                          WHERE cid=%s AND type_name=%s AND status='ACTIVE'
                          ORDER BY id ASC""", (config.CID, type_name))]


def _brand_opts_from_hierarchy():
    """Brand filter options — ACTIVE depth-1 nodes of the item hierarchy."""
    return [(r["level_id"], f"{r['level_id']} | {r['level_name']}" if r["level_name"] else r["level_id"])
            for r in q("""SELECT level_id, level_name FROM sm_item_hierarchy
                          WHERE cid=%s AND status='ACTIVE' AND depth=1
                          ORDER BY level_name""", (config.CID,))]


def _brand_opts_from_items():
    """Brand filter options — brands that actually occur on ACTIVE items."""
    return [(r["brand_id"], f"{r['brand_id']} | {r['brand_name']} | {r['weight']}" if r["brand_name"] else r["brand_id"])
            for r in q("""SELECT DISTINCT brand_id, brand_name, weight FROM sm_item
                          WHERE cid=%s AND status='ACTIVE'
                            AND brand_id IS NOT NULL AND brand_id NOT IN ('', '-')
                          ORDER BY brand_name""", (config.CID,))]


def _depot_options():
    """Distributor filter options — ACTIVE distributors."""
    return [(r["depot_id"], f"{r['depot_id']} | {r['name']}" if r["name"] else r["depot_id"])
            for r in q("""SELECT depot_id, name FROM sm_depot
                          WHERE cid=%s AND status='ACTIVE'
                          ORDER BY depot_id""", (config.CID,))]


def _item_options():
    """Item filter options — ACTIVE items."""
    return [(r["item_id"], f"{r['item_id']} | {r['name']}" if r["name"] else r["item_id"])
            for r in q("""SELECT item_id, name FROM sm_item
                          WHERE cid=%s AND status='ACTIVE'
                          ORDER BY item_id""", (config.CID,))]


def _depot_store_options():
    """Distributor store filter options — ACTIVE distributor stores."""
    return [(r["store_id"], f"{r['store_id']} | {r['store_name']}" if r["store_name"] else r["store_id"])
            for r in q("""SELECT store_id, store_name FROM sm_depot_store
                          WHERE cid=%s AND status='ACTIVE'
                          ORDER BY store_id""", (config.CID,))]


def _beat_options():
    """Beat filter options — ACTIVE depth=3 beats."""
    return [(r["level_id"], f"{r['level_id']} | {r['level_name']}" if r["level_name"] else r["level_id"])
            for r in q("""SELECT level_id, level_name FROM sm_level
                          WHERE cid=%s AND depth=3 AND status='ACTIVE'
                          ORDER BY level_id""", (config.CID,))]


def _rack_options():
    """Rack filter options — ACTIVE racks."""
    return [(r["rack_id"], f"{r['rack_id']} | {r['rack_name']}" if r["rack_name"] else r["rack_id"])
            for r in q("""SELECT rack_id, rack_name FROM sm_rack
                          WHERE cid=%s AND status='ACTIVE'
                          ORDER BY rack_id""", (config.CID,))]


def _filter_options(m):
    out = []
    for f in m["filters"]:
        name, label, kind = f[0], f[1], f[2]
        if kind == "cat":
            opts = _cat_options(f[3])
        elif kind == "hier_brand":
            opts = _brand_opts_from_hierarchy()
        elif kind == "item_brand":
            opts = _brand_opts_from_items()
        elif kind == "depot":
            opts = _depot_options()
        elif kind == "beat":
            opts = _beat_options()
        elif kind == "item":
            opts = _item_options()
        elif kind == "depot_store":
            opts = _depot_store_options()
        elif kind == "rack":
            opts = _rack_options()
        else:
            opts = STATUS_OPTIONS
        out.append({"name": name, "label": label, "options": opts})
    return out


def _select_opts_for(slug):
    """Dropdown option rows needed by create/edit forms of a module."""
    item_opts, depot_opts = [], []
    if slug in ("item-batch", "depot-stock-balance", "promo-approved-rate"):
        item_opts = q("""SELECT item_id, name, brand_name, weight, total_amt FROM sm_item
                         WHERE cid=%s AND status='ACTIVE' ORDER BY name LIMIT 300""",
                      (config.CID,))
    if slug in ("distributor-store", "outlet", "level", "rep", "depot-stock-balance", "depot-rack-stock-balance", "visit-plan", "promo-approved-rate"):
        depot_opts = q("""SELECT depot_id, name FROM sm_depot WHERE cid=%s AND status='ACTIVE'
                          ORDER BY name LIMIT 300""", (config.CID,))
    return item_opts, depot_opts


def _record_key(m, row):
    key_map = {
        "brand": "level_id", "item": "item_id", "item-batch": "batch_id",
        "rack": "rack_id", "depot-stock-balance": "id", "depot-rack-stock-balance": "id",
        "top-level": "level_id", "level": "level_id", "rep": "rep_id",
        "supervisor-level": "id", "visit-plan": "id",
        "outlet-visit-plan": "id",
        "distributor": "depot_id", "distributor-store": "store_id",
        "outlet": "client_id", "category-type": "id",
    }
    return row.get(key_map.get(next((s for s, mm in MODULES.items() if mm is m), ""), "id")) or row["id"]


def key_col_of(m):
    return {
        "brand": "level_id", "item": "item_id", "item-batch": "batch_id",
        "rack": "rack_id", "depot_stock_balance": "id", "depot_rack_stock_balance": "id",
        "top_level": "level_id", "level": "level_id", "rep": "rep_id",
        "supervisor_level": "sup_id", "visit_plan": "rep_id",
        "client_visit_plan": "client_id",
        "distributor": "depot_id", "depot_store": "store_id",
        "outlet": "client_id", "category_type": "cat_type_id",
    }.get(m["perm"], "id")


def _filter_sql(m, request, qk=""):
    """Build shared WHERE clause and params for list and export views."""
    where, params = [f"t.cid=%s"], [config.CID]

    if qk:
        likes = []
        for c in m["search_cols"]:
            likes.append(f"t.{c} LIKE %s")
            params.append(f"%{qk}%")
        where.append("(" + " OR ".join(likes) + ")")
    filt_vals = {}
    for f in m["filters"]:
        name, _label, kind = f[0], f[1], f[2]
        raw_list = request.query_params.getlist(name)
        vals = []
        for item in raw_list:
            for part in str(item).split(","):
                p = part.strip()
                if p and p not in vals:
                    vals.append(p)
        filt_vals[name] = vals
        if not vals:
            continue
        ph = ", ".join(["%s"] * len(vals))
        if kind in ("hier_brand", "item_brand"):
            # brand filter: match on the item's brand column when the module
            # table has one, otherwise through the items of that brand
            if "brand_id" in table_cols(m):
                where.append(f"t.brand_id IN ({ph})")
                params.extend(vals)
            else:
                where.append(f"t.item_id IN (SELECT item_id FROM sm_item "
                             f"WHERE cid=%s AND status='ACTIVE' AND brand_id IN ({ph}))")
                params.append(config.CID)
                params.extend(vals)
        elif kind == "cat":
            col = name if name in table_cols(m) else "status"
            # case-insensitive: legacy rows may store the display name instead of the code
            where.append(f"UPPER(t.{col}) IN ({ph})")
            params.extend([v.upper() for v in vals])
        elif kind == "depot":
            if "depot_id" in table_cols(m):
                where.append(f"t.depot_id IN ({ph})")
                params.extend(vals)
            elif "client_id" in table_cols(m):
                where.append(f"t.client_id IN (SELECT client_id FROM sm_client "
                             f"WHERE cid=%s AND depot_id IN ({ph}))")
                params.append(config.CID)
                params.extend(vals)
            elif "area_id" in table_cols(m):
                where.append(f"t.area_id IN (SELECT level_id FROM sm_level "
                             f"WHERE cid=%s AND depot_id IN ({ph}))")
                params.append(config.CID)
                params.extend(vals)
            else:
                col = name if name in table_cols(m) else "status"
                where.append(f"t.{col} IN ({ph})")
                params.extend(vals)
        else:
            # column always `name` except status filter on tables whose column name is status
            col = name if name in table_cols(m) else "status"
            where.append(f"t.{col} IN ({ph})")
            params.extend(vals)
    if m["table"] == "sm_promo_approved_rate":
        if "from_date" not in request.query_params and "to_date" not in request.query_params:
            today = datetime.today()
            last_day = calendar.monthrange(today.year, today.month)[1]
            f_from = f"{today.year:04d}-{today.month:02d}-01"
            f_to = f"{today.year:04d}-{today.month:02d}-{last_day:02d}"
        else:
            f_from = (request.query_params.get("from_date") or "").strip()
            f_to = (request.query_params.get("to_date") or "").strip()
        filt_vals["_from_date"] = f_from
        filt_vals["_to_date"] = f_to
        if f_from:
            where.append("t.to_date >= %s")
            params.append(f_from)
        if f_to:
            where.append("t.from_date <= %s")
            params.append(f_to)
    return " AND ".join(where), params, filt_vals


# ------------------------------------------------------------------- list
@router.get("/{slug}")
async def module_list(request: Request, slug: str, page: int = 1, qk: str = "",
                      page_size: int = 25, status: str = "", sort: str = ""):
    result = _access(request, slug, "view")
    m, user, context = result[0], result[1], result[2]
    if isinstance(context, RedirectResponse):
        return context
    if m is None:
        return RedirectResponse("/", status_code=303)

    wsql, params, filt_vals = _filter_sql(m, request, qk)

    total = scalar(f"SELECT COUNT(*) c FROM `{m['table']}` t WHERE {wsql}", params, 0)
    page_size = max(5, min(page_size, 100))
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(max(1, page), pages)
    order = sort if (sort and "{" not in sort) else m["order"]

    rows = q(f"""SELECT t.* FROM `{m['table']}` t WHERE {wsql}
                 ORDER BY {order} LIMIT %s OFFSET %s""",
             params + [page_size, (page - 1) * page_size])

    # brand renders a parent->child tree (full result set, no pagination);
    # when searching/filtering, pull in the ancestor chain so matches keep
    # their tree context
    tree = None
    if slug in ("brand", "top-level", "level"):
        rows = q(f"""SELECT t.* FROM `{m['table']}` t WHERE {wsql}
                     ORDER BY depth ASC, level_id ASC""", params)
        if qk or any(filt_vals.values()):
            # ancestors of every match are already on the row as level0..level{depth-1}
            have = {r["level_id"] for r in rows}
            need = set()
            for r in rows:
                for i in range(int(r["depth"] or 0)):
                    pid = r.get(f"level{i}") or ""
                    if pid and pid not in ("-", "0"):
                        need.add(pid)
            missing = list(need - have)
            if missing:
                ph = ", ".join(["%s"] * len(missing))
                anc = q(f"""SELECT t.* FROM `{m['table']}` t
                            WHERE t.cid=%s AND t.level_id IN ({ph})""",
                        [config.CID] + missing)
                by_id = {r["id"]: r for r in rows}
                for r in anc:
                    by_id.setdefault(r["id"], r)
                rows = list(by_id.values())
        rows = sorted(rows, key=lambda r: (int(r["depth"] or 0), r["level_id"] or ""))
        total = len(rows)
        tree = _build_tree(rows)
    item_opts = None
    depot_opts = None
    if slug in ("item-batch", "distributor-store", "outlet", "level", "rep", "depot-stock-balance", "depot-rack-stock-balance", "visit-plan", "promo-approved-rate"):
        item_opts, depot_opts = _select_opts_for(slug)
    item_opts = item_opts or []
    depot_opts = depot_opts or []

    keep = {"qk": qk, "page_size": page_size}
    for k, v in filt_vals.items():
        if v:
            keep[k] = v
    query = urlencode({k: v for k, v in keep.items() if v}, doseq=True)

    has_filters = bool(qk or any(filt_vals.values()))

    context.update({
        "m": m, "slug": slug, "title": m["title"], "rows": rows, "fcols": m["list_cols"],
        "total": total, "page": page, "pages": pages, "page_size": page_size,
        "qk": qk, "filters": _filter_options(m), "filt_vals": filt_vals,
        "query": query, "has_filters": has_filters, "tree": tree,
        "item_opts": item_opts or [], "depot_opts": depot_opts or [],
    })
    from ..main import templates
    return templates.TemplateResponse(request, "generic/list.html", context)


# ---------------------------------------------------------------- create
def _form_context(m, context, action, row=None, data=None, error=None, parent_opts=None,
                  item_opts=None, depot_opts=None, children=None, next_level=None):
    field_opts = {}
    for spec in m["form_fields"]:
        if spec["cat"]:
            field_opts[spec["name"]] = _cat_options(spec["cat"])

    slug = PERM2SLUG.get(m["perm"], m["perm"])
    if slug == "supervisor-level":
        field_opts["sup_id"] = [("", "-- Select Supervisor --")] + [
            (r["rep_id"], f"{r['rep_id']} | {r['name']}")
            for r in q("SELECT rep_id, name FROM sm_rep WHERE cid=%s AND user_type='sup' AND status='ACTIVE' ORDER BY name", (config.CID,))
        ]
        max_top = q("SELECT COALESCE(MAX(depth), 3) as max_d FROM sm_top_level WHERE cid=%s", (config.CID,), one=True)
        max_top_depth = int(max_top["max_d"]) if max_top and max_top.get("max_d") is not None else 3

        top_tier_names = {0: "National", 1: "Area", 2: "Zone", 3: "Territory"}
        fld_tier_names = {0: "Territory", 1: "Town", 2: "Route", 3: "Beat"}

        top_rows = q("SELECT level_id, level_name, depth FROM sm_top_level WHERE cid=%s AND status='ACTIVE' ORDER BY depth, level_id", (config.CID,))
        fld_rows = q("SELECT level_id, level_name, depth FROM sm_level WHERE cid=%s AND status='ACTIVE' ORDER BY depth, level_id", (config.CID,))

        opts = []
        seen_ids = set()
        for r in top_rows:
            d = int(r.get("depth") or 0)
            tname = top_tier_names.get(d, f"Top-{d}")
            opts.append((
                r["level_id"],
                f"[{tname}] {r['level_id']} | {r['level_name']}",
                f"tier_top_{d}",
                d,
                f"Depth {d} ({tname})"
            ))
            seen_ids.add(r["level_id"])

        for r in fld_rows:
            d = int(r.get("depth") or 0)
            if r["level_id"] in seen_ids and d == 0:
                continue
            calc_depth = max_top_depth + d
            tname = fld_tier_names.get(d, f"Field-{d}")
            opts.append((
                r["level_id"],
                f"[{tname}] {r['level_id']} | {r['level_name']}",
                "tier_top_3" if d == 0 else f"tier_fld_{d}",
                calc_depth,
                f"Depth {calc_depth} ({tname})"
            ))

        field_opts["level_id"] = opts

    elif slug == "visit-plan":
        field_opts["rep_id"] = [("", "-- Select Representative --")] + [
            (r["rep_id"], f"{r['rep_id']} | {r['name']}")
            for r in q("SELECT rep_id, name FROM sm_rep WHERE cid=%s AND (user_type='rep' OR designation_id='PSR') ORDER BY rep_id", (config.CID,))
        ]
        route_opts = q("""SELECT level_id, level_name FROM sm_level
                          WHERE cid=%s AND depth=2 AND status='ACTIVE'
                          ORDER BY level_id""", (config.CID,))
        beat_opts = q("""SELECT level_id, level_name, parent_level_id, parent_level_name
                         FROM sm_level
                         WHERE cid=%s AND depth=3 AND status='ACTIVE'
                         ORDER BY level_id""", (config.CID,))
        context["route_opts"] = route_opts
        context["beat_opts"] = beat_opts
        context["route_map"] = {r["level_id"]: r["level_name"] for r in route_opts}
        context["beat_route_map"] = {b["level_id"]: b["parent_level_id"] for b in beat_opts}
        context["beat_map"] = {b["level_id"]: b["level_name"] for b in beat_opts}
        field_opts["area_id"] = [(b["level_id"], f"{b['level_id']} | {b['level_name']}") for b in beat_opts]

        field_opts["d_man_id"] = [("", "-- Select Delivery Man --")] + [
            (r["rep_id"], f"{r['rep_id']} | {r['name']}")
            for r in q("SELECT rep_id, name FROM sm_rep WHERE cid=%s AND (user_type='dm' OR designation_id='DM') AND status='ACTIVE' ORDER BY name", (config.CID,))
        ]

    elif slug == "outlet":
        route_opts = q("""SELECT level_id, level_name FROM sm_level
                          WHERE cid=%s AND depth=2 AND status='ACTIVE'
                          ORDER BY level_id""", (config.CID,))
        beat_opts = q("""SELECT level_id, level_name, parent_level_id, parent_level_name
                         FROM sm_level
                         WHERE cid=%s AND depth=3 AND status='ACTIVE'
                         ORDER BY level_id""", (config.CID,))
        context["route_opts"] = route_opts
        context["beat_opts"] = beat_opts
        context["route_map"] = {r["level_id"]: r["level_name"] for r in route_opts}
        context["beat_route_map"] = {b["level_id"]: b["parent_level_id"] for b in beat_opts}
        context["beat_map"] = {b["level_id"]: b["level_name"] for b in beat_opts}
        field_opts["area_id"] = [(b["level_id"], f"{b['level_id']} | {b['level_name']}") for b in beat_opts]

    elif slug == "outlet-visit-plan":
        route_opts = q("""SELECT level_id, level_name FROM sm_level
                          WHERE cid=%s AND depth=2 AND status='ACTIVE'
                          ORDER BY level_id""", (config.CID,))
        beat_opts = q("""SELECT level_id, level_name, parent_level_id, parent_level_name
                         FROM sm_level
                         WHERE cid=%s AND depth=3 AND status='ACTIVE'
                         ORDER BY level_id""", (config.CID,))
        outlet_opts = q("""SELECT client_id, name, area_id, area_name, category_id, category_name
                           FROM sm_client
                           WHERE cid=%s AND status='ACTIVE'
                           ORDER BY name""", (config.CID,))
        context["route_opts"] = route_opts
        context["beat_opts"] = beat_opts
        context["outlet_opts"] = outlet_opts
        context["route_map"] = {r["level_id"]: r["level_name"] for r in route_opts}
        context["beat_route_map"] = {b["level_id"]: b["parent_level_id"] for b in beat_opts}
        context["beat_map"] = {b["level_id"]: b["level_name"] for b in beat_opts}
        context["client_map"] = {c["client_id"]: c["name"] for c in outlet_opts}
        field_opts["client_id"] = [(c["client_id"], f"{c['client_id']} | {c['name']}") for c in outlet_opts]
        field_opts["area_id"] = [("", "-- Select Beat (Optional) --")] + [
            (b["level_id"], f"{b['level_id']} | {b['level_name']}") for b in beat_opts]

    elif slug == "promo-approved-rate":
        field_opts["cl_category_id"] = _cat_options("OUTLET_CATEGORY")
        bw_rows = q(
            """SELECT DISTINCT brand_id, brand_name, weight FROM sm_item
               WHERE cid=%s AND status='ACTIVE'
                 AND brand_id IS NOT NULL AND brand_id NOT IN ('', '-')
                 AND weight IS NOT NULL AND weight > 0
               ORDER BY brand_name, weight""", (config.CID,))
        field_opts["brand_id"] = [
            (f"{r['brand_id']}|{str(int(float(r['weight']))) if float(r['weight']).is_integer() else str(float(r['weight']))}",
             f"{r['brand_id']} | {r['brand_name'] or r['brand_id']} — {str(int(float(r['weight']))) if float(r['weight']).is_integer() else str(float(r['weight']))}")
            for r in bw_rows
        ]
        route_opts = q("""SELECT level_id, level_name FROM sm_level
                          WHERE cid=%s AND depth=2 AND status='ACTIVE'
                          ORDER BY level_id""", (config.CID,))
        beat_opts = q("""SELECT level_id, level_name, parent_level_id, parent_level_name
                         FROM sm_level
                         WHERE cid=%s AND depth=3 AND status='ACTIVE'
                         ORDER BY level_id""", (config.CID,))
        outlet_opts = q("""SELECT client_id, name, area_id, area_name, category_id, category_name
                           FROM sm_client
                           WHERE cid=%s AND status='ACTIVE'
                           ORDER BY name""", (config.CID,))
        context["route_opts"] = route_opts
        context["beat_opts"] = beat_opts
        context["outlet_opts"] = outlet_opts
        context["route_map"] = {r["level_id"]: r["level_name"] for r in route_opts}
        context["beat_route_map"] = {b["level_id"]: b["parent_level_id"] for b in beat_opts}
        context["beat_map"] = {b["level_id"]: b["level_name"] for b in beat_opts}
        context["client_map"] = {c["client_id"]: c["name"] for c in outlet_opts}
        field_opts["area_id"] = [("", "-- Select Beat (Optional) --")] + [
            (b["level_id"], f"{b['level_id']} | {b['level_name']}") for b in beat_opts]
        field_opts["client_id"] = [(c["client_id"], f"{c['client_id']} | {c['name']}") for c in outlet_opts]

    elif slug == "level":
        context["top_level_terrs"] = q(
            """SELECT level_id, level_name, parent_level_id FROM sm_top_level
               WHERE cid=%s AND depth=3 AND status='ACTIVE'
               ORDER BY level_name""", (config.CID,))

    # Ensure lookup maps for foreign key view resolution (id — name)
    depot_map = {d["depot_id"]: d["name"] for d in (depot_opts or [])}
    did = (data or {}).get("depot_id")
    if did and did != "-" and did not in depot_map:
        d_row = q("SELECT depot_id, name FROM sm_depot WHERE cid=%s AND depot_id=%s LIMIT 1", (config.CID, did), one=True)
        if d_row:
            depot_map[did] = d_row["name"]
    context["depot_map"] = depot_map

    item_map = {it["item_id"]: it["name"] for it in (item_opts or [])}
    iid = (data or {}).get("item_id")
    if iid and iid != "-" and iid not in item_map:
        it_row = q("SELECT item_id, name FROM sm_item WHERE cid=%s AND item_id=%s LIMIT 1", (config.CID, iid), one=True)
        if it_row:
            item_map[iid] = it_row["name"]
    context["item_map"] = item_map

    sup_map = {}
    sid = (data or {}).get("sup_id")
    if sid and sid != "-":
        s_row = q("SELECT rep_id, name FROM sm_rep WHERE cid=%s AND rep_id=%s LIMIT 1", (config.CID, sid), one=True)
        if s_row:
            sup_map[sid] = s_row["name"]
    context["sup_map"] = sup_map

    rep_map = {}
    rid = (data or {}).get("rep_id")
    dmid = (data or {}).get("d_man_id")
    if rid and rid != "-":
        r_row = q("SELECT rep_id, name FROM sm_rep WHERE cid=%s AND rep_id=%s LIMIT 1", (config.CID, rid), one=True)
        if r_row:
            rep_map[rid] = r_row["name"]
    if dmid and dmid != "-":
        dm_row = q("SELECT rep_id, name FROM sm_rep WHERE cid=%s AND rep_id=%s LIMIT 1", (config.CID, dmid), one=True)
        if dm_row:
            rep_map[dmid] = dm_row["name"]
    context["rep_map"] = rep_map

    aid = (data or {}).get("area_id")
    if aid and aid != "-" and ("beat_map" not in context or aid not in context["beat_map"]):
        beat_map = context.get("beat_map") or {}
        b_row = q("SELECT level_id, level_name FROM sm_level WHERE cid=%s AND level_id=%s LIMIT 1", (config.CID, aid), one=True)
        if b_row:
            beat_map[aid] = b_row["level_name"]
        context["beat_map"] = beat_map

    context.update({
        "m": m, "slug": PERM2SLUG.get(m["perm"], m["perm"]),
        "title": f"{m['title']} — {action}", "row": row, "data": data or {},
        "error": error, "a": action, "field_opts": field_opts,
        "parent_opts": parent_opts or [], "item_opts": item_opts or [], "depot_opts": depot_opts or [],
        "children": children if children is not None else [],
        "next_level": next_level or "",
    })
    return context


@router.get("/{slug}/create")
async def module_create_form(request: Request, slug: str):
    result = _access(request, slug, "create")
    m, user, context = result[0], result[1], result[2]
    if isinstance(context, RedirectResponse):
        return context
    parent_opts, item_opts, depot_opts = [], [], []
    if slug == "brand":
        parent_opts = _hierarchy_parent_opts()
    elif slug == "top-level":
        parent_opts = _top_level_parent_opts()
    elif slug == "level":
        parent_opts = _level_parent_opts()
    if slug in ("item-batch", "distributor-store", "outlet", "level", "rep", "depot-stock-balance", "depot-rack-stock-balance", "visit-plan", "promo-approved-rate"):
        item_opts, depot_opts = _select_opts_for(slug)
    if slug == "category-type":
        context["type_names"] = [r["type_name"] for r in
                                 q("SELECT DISTINCT type_name FROM sm_category_type WHERE cid=%s ORDER BY type_name",
                                   (config.CID,))]
    init_data = {s["name"]: (s["default"] if s["type"] in ("select", "int", "float", "date") else "")
                 for s in m["form_fields"]}
    if slug == "promo-approved-rate":
        today = datetime.today()
        last_day = calendar.monthrange(today.year, today.month)[1]
        init_data["from_date"] = f"{today.year:04d}-{today.month:02d}-01"
        init_data["to_date"] = f"{today.year:04d}-{today.month:02d}-{last_day:02d}"
    from ..main import templates
    return templates.TemplateResponse(
        request, "generic/form.html",
        _form_context(m, context, "Create", data=init_data,
                      parent_opts=parent_opts, item_opts=item_opts, depot_opts=depot_opts))


async def _do_create(request, slug, data, user, source="form", row_label=""):
    """Shared by form create + excel upload. Returns error string or None."""
    m = get(slug)
    hook = HOOKS.get(m["create_hook"], {})
    err = hook["prepare"](config.CID, data, None, user["user_id"]) if hook.get("prepare") else None
    if err:
        return err
    touch(data, user["user_id"], is_create=True)
    rid = _insert(m, data, user["user_id"])
    row = q(f"SELECT * FROM `{m['table']}` WHERE id=%s", (rid,), one=True)
    if hook.get("after_create"):
        hook["after_create"](config.CID, row, user["user_id"])
    log_change(config.CID, m["table"], str(row.get(key_col_of(m), rid)), "CREATE",
               old=None, new=row, changed_by=user["user_id"], user_ip=client_ip(request),
               note=source)
    return None


@router.post("/{slug}/create")
async def module_create(request: Request, slug: str):
    result = _access(request, slug, "create")
    m, user, context = result[0], result[1], result[2]
    if isinstance(context, RedirectResponse):
        return context
    form = await request.form()
    data = values_from_form(m, form, None, is_create=True)
    if slug == "item" or (m.get("create_hook") == "item"):
        for fkey in ("company_id", "brand_id", "type_id", "flavor_id"):
            data[fkey] = (form.get(fkey) or "").strip()
    elif slug == "promo-approved-rate":
        data["area_id"] = (form.get("area_id") or "").strip()
    img_updates, img_writes, img_err = await _collect_image_uploads(m, form, data)
    if img_err:
        err = img_err
    else:
        data.update(img_updates)
        err = await _do_create(request, slug, data, user, source="Manual create")
    if not err:
        _write_image_uploads(img_writes)   # persist files only after the row exists
    if err:
        context["error"] = err
        parent_opts = item_opts = depot_opts = []
        if slug == "brand":
            parent_opts = _hierarchy_parent_opts()
        elif slug == "top-level":
            parent_opts = _top_level_parent_opts()
        elif slug == "level":
            parent_opts = _level_parent_opts()
        if slug in ("item-batch", "distributor-store", "outlet", "level", "rep", "depot-stock-balance", "depot-rack-stock-balance", "visit-plan", "promo-approved-rate"):
            item_opts, depot_opts = _select_opts_for(slug)
        from ..main import templates
        return templates.TemplateResponse(
            request, "generic/form.html",
            _form_context(m, context, "Create", data={**{s["name"]: "" for s in m["form_fields"]}, **data},
                          error=err, parent_opts=parent_opts, item_opts=item_opts, depot_opts=depot_opts))
    set_flash(request, "success", f"{m['title']} created successfully.")
    return RedirectResponse(f"/{slug}", status_code=303)


# ---------------------------------------------------------------- edit
@router.get("/{slug}/view/{rid}")
async def module_view(request: Request, slug: str, rid: int):
    result = _access(request, slug, "view")
    m, user, context = result[0], result[1], result[2]
    if isinstance(context, RedirectResponse):
        return context
    row = q(f"SELECT * FROM `{m['table']}` WHERE cid=%s AND id=%s", (config.CID, rid), one=True)
    if not row:
        set_flash(request, "danger", "Record not found.")
        return RedirectResponse(f"/{slug}", status_code=303)
    children, next_level = [], ""
    if slug in ("brand", "top-level", "level"):
        children = _hierarchy_children(slug, row["level_id"])
        next_level = _NEXT_LEVEL_BY_SLUG.get(slug, {}).get(int(row["depth"] or 0), "")
    parent_opts, item_opts, depot_opts = ([], [], [])
    if slug == "brand":
        parent_opts = _hierarchy_parent_opts()
    elif slug == "top-level":
        parent_opts = _top_level_parent_opts()
    elif slug == "level":
        parent_opts = _level_parent_opts()
    if slug in ("item-batch", "distributor-store", "outlet", "level", "rep", "depot-stock-balance", "depot-rack-stock-balance", "visit-plan", "promo-approved-rate"):
        item_opts, depot_opts = _select_opts_for(slug)
    from ..main import templates
    return templates.TemplateResponse(
        request, "generic/form.html",
        _form_context(m, context, "View", row=row,
                      data={k: ("" if v is None else v) for k, v in row.items()},
                      children=children, next_level=next_level,
                      parent_opts=parent_opts,
                      item_opts=item_opts, depot_opts=depot_opts))


@router.get("/{slug}/edit/{rid}")
async def module_edit_form(request: Request, slug: str, rid: int):
    result = _access(request, slug, "edit")
    m, user, context = result[0], result[1], result[2]
    if isinstance(context, RedirectResponse):
        return context
    row = q(f"SELECT * FROM `{m['table']}` WHERE cid=%s AND id=%s", (config.CID, rid), one=True)
    if not row:
        set_flash(request, "danger", "Record not found.")
        return RedirectResponse(f"/{slug}", status_code=303)
    children, next_level = [], ""
    if slug in ("brand", "top-level", "level"):
        children = _hierarchy_children(slug, row["level_id"])
        next_level = _NEXT_LEVEL_BY_SLUG.get(slug, {}).get(int(row["depth"] or 0), "")
    parent_opts, item_opts, depot_opts = ([], [], [])
    if slug == "brand":
        parent_opts = _hierarchy_parent_opts()
    elif slug == "top-level":
        parent_opts = _top_level_parent_opts()
    elif slug == "level":
        parent_opts = _level_parent_opts()
    if slug in ("item-batch", "distributor-store", "outlet", "level", "rep", "depot-stock-balance", "depot-rack-stock-balance", "visit-plan", "promo-approved-rate"):
        item_opts, depot_opts = _select_opts_for(slug)
    from ..main import templates
    return templates.TemplateResponse(
        request, "generic/form.html",
        _form_context(m, context, "Edit", row=row,
                      data={k: ("" if v is None else v) for k, v in row.items()},
                      children=children, next_level=next_level,
                      parent_opts=parent_opts,
                      item_opts=item_opts, depot_opts=depot_opts))


@router.post("/{slug}/edit/{rid}")
async def module_edit(request: Request, slug: str, rid: int):
    # return response.json(request)
    result = _access(request, slug, "edit")
    m, user, context = result[0], result[1], result[2]
    if isinstance(context, RedirectResponse):
        return context
    row = q(f"SELECT * FROM `{m['table']}` WHERE cid=%s AND id=%s", (config.CID, rid), one=True)
    if not row:
        set_flash(request, "danger", "Record not found.")
        return RedirectResponse(f"/{slug}", status_code=303)
    form = await request.form()
    data = {k: v for k, v in row.items() if k != "id"}
    data.update(values_from_form(m, form, row, is_create=False))
    if m["create_hook"] == "item":
        for fkey in ("company_id", "brand_id", "type_id", "flavor_id"):
            data[fkey] = (form.get(fkey) or (row.get(fkey) or "-")).strip()
    img_updates, img_writes, img_err = await _collect_image_uploads(m, form, data, existing=row)
    children, next_level = [], ""
    if slug in ("brand", "top-level", "level"):
        children = _hierarchy_children(slug, row["level_id"])
        next_level = _NEXT_LEVEL_BY_SLUG.get(slug, {}).get(int(row["depth"] or 0), "")
    hook = HOOKS.get(m["create_hook"], {})
    err = img_err or (hook["prepare"](config.CID, data, row, user["user_id"]) if hook.get("prepare") else None)
    if err:
        parent_opts, item_opts, depot_opts = ([], [], [])
        if slug == "brand":
            parent_opts = _hierarchy_parent_opts()
        elif slug == "top-level":
            parent_opts = _top_level_parent_opts()
        elif slug == "level":
            parent_opts = _level_parent_opts()
        if slug in ("item-batch", "distributor-store", "outlet", "level", "rep", "depot-stock-balance", "depot-rack-stock-balance", "visit-plan", "promo-approved-rate"):
            item_opts, depot_opts = _select_opts_for(slug)
        from ..main import templates
        return templates.TemplateResponse(
            request, "generic/form.html",
            _form_context(m, context, "Edit", row=row, data={k: ("" if v is None else v) for k, v in data.items()},
                          error=err, children=children, next_level=next_level,
                          parent_opts=parent_opts,
                          item_opts=item_opts, depot_opts=depot_opts))
    if img_updates:                      # no new file -> keep the existing image_path
        data.update(img_updates)
    _update(m, rid, data, user["user_id"])
    _write_image_uploads(img_writes)     # persist files only after the update succeeded
    new = q(f"SELECT * FROM `{m['table']}` WHERE id=%s", (rid,), one=True)
    if hook.get("after_update"):
        hook["after_update"](config.CID, row, new, user["user_id"])
    log_change(config.CID, m["table"], str(new.get(key_col_of(m), rid)), "UPDATE",
               old=row, new=new, changed_by=user["user_id"], user_ip=client_ip(request))
    set_flash(request, "success", f"{m['title']} updated successfully.")
    return RedirectResponse(f"/{slug}", status_code=303)


# ---------------------------------------------------------- add child levels
@router.post("/{slug}/add-children/{rid}")
async def module_add_children(request: Request, slug: str, rid: int):
    """Brand edit page: create one or many child levels under this node in a
    single submit. Each child flows through _do_create -> hierarchy hook
    (auto-code, path fill, is_leaf) + central audit log."""
    result = _access(request, slug, "create")
    m, user, context = result[0], result[1], result[2]
    if isinstance(context, RedirectResponse):
        return context
    row = q(f"SELECT * FROM `{m['table']}` WHERE cid=%s AND id=%s", (config.CID, rid), one=True)
    if not row:
        set_flash(request, "danger", "Record not found.")
        return RedirectResponse(f"/{slug}", status_code=303)
    form = await request.form()
    names, seen = [], set()
    for raw in form.getlist("child_names"):
        n = (raw or "").strip()
        if n and n.lower() not in seen:
            names.append(n)
            seen.add(n.lower())
    if not names:
        set_flash(request, "danger", "Enter at least one child level name.")
        return RedirectResponse(f"/{slug}/edit/{rid}", status_code=303)
    ok, errors = 0, []
    for name in names:
        data = {"parent_level_id": row["level_id"], "level_name": name}
        try:
            err = await _do_create(request, slug, data, user,
                                   source=f"Child level of {row['level_id']} (edit page)")
        except Exception as e:  # malformed row
            err = str(e)[:200]
        if err:
            errors.append(f"{name}: {err}")
        else:
            ok += 1
    if ok and not errors:
        set_flash(request, "success",
                  f"{ok} child level(s) added under '{row['level_name']}' ({row['level_id']}).")
    elif ok:
        set_flash(request, "success",
                  f"{ok} child level(s) added under '{row['level_name']}' ({row['level_id']}). "
                  "Not added: " + " | ".join(errors[:5]))
    else:
        set_flash(request, "danger", "No child level added. " + " | ".join(errors[:5]))
    return RedirectResponse(f"/{slug}/edit/{rid}", status_code=303)


# ------------------------------------------------------- delete / restore
@router.post("/{slug}/delete/{rid}")
async def module_delete(request: Request, slug: str, rid: int):
    result = _access(request, slug, "delete")
    m, user, context = result[0], result[1], result[2]
    if isinstance(context, RedirectResponse):
        return context
    old = q(f"SELECT * FROM `{m['table']}` WHERE cid=%s AND id=%s", (config.CID, rid), one=True)
    if not old:
        set_flash(request, "danger", "Record not found.")
        return RedirectResponse(f"/{slug}", status_code=303)
    n, err = _soft_delete(m, config.CID, rid, user["user_id"])
    if err:
        set_flash(request, "danger", err)
    else:
        log_change(config.CID, m["table"], str(old.get(key_col_of(m), rid)), "DELETE",
                   old=old, new=None, changed_by=user["user_id"],
                   user_ip=client_ip(request), note=f"{n} row(s) affected")
        set_flash(request, "success", f"{m['title']} set to PENDING (soft deleted).")
    return RedirectResponse(f"/{slug}", status_code=303)


def _soft_delete(m, cid, rid, user_id):
    hook = HOOKS.get(m["create_hook"], {})
    if hook.get("soft_delete"):
        return hook["soft_delete"](cid, rid, user_id)
    _, n = x(f"UPDATE `{m['table']}` SET status='PENDING', updated_on=NOW(), updated_by=%s "
             f"WHERE cid=%s AND id=%s", (user_id, cid, rid))
    return n, None


@router.post("/{slug}/restore/{rid}")
async def module_restore(request: Request, slug: str, rid: int):
    result = _access(request, slug, "delete")
    m, user, context = result[0], result[1], result[2]
    if isinstance(context, RedirectResponse):
        return context
    old = q(f"SELECT * FROM `{m['table']}` WHERE cid=%s AND id=%s", (config.CID, rid), one=True)
    if not old:
        set_flash(request, "danger", "Record not found.")
        return RedirectResponse(f"/{slug}", status_code=303)
    hook = HOOKS.get(m["create_hook"], {})
    if hook.get("restore"):
        n, err = hook["restore"](config.CID, rid, user["user_id"])
        if err:
            set_flash(request, "danger", err)
            return RedirectResponse(f"/{slug}", status_code=303)
    else:
        _, _ = x(f"UPDATE `{m['table']}` SET status='ACTIVE', updated_on=NOW(), updated_by=%s "
                 f"WHERE cid=%s AND id=%s", (user["user_id"], config.CID, rid))
    log_change(config.CID, m["table"], str(old.get(key_col_of(m), rid)), "RESTORE",
               old=old, new=None, changed_by=user["user_id"], user_ip=client_ip(request))
    set_flash(request, "success", f"{m['title']} restored to ACTIVE.")
    return RedirectResponse(f"/{slug}", status_code=303)


# -------------------------------------------------- excel export (visible data & hierarchy)
def _style_worksheet(ws):
    """Apply styling, freeze panes, auto-fit columns and gridlines to an openpyxl worksheet."""
    try:
        ws.views.sheetView[0].showGridLines = True
    except Exception:
        pass
    ws.freeze_panes = "A2"

    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1877F2", end_color="1877F2", fill_type="solid")
    header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)

    data_font = Font(name="Calibri", size=10)
    zebra_fill = PatternFill(start_color="F8F9FA", end_color="F8F9FA", fill_type="solid")
    thin_border = Border(
        left=Side(style='thin', color='E0E0E0'),
        right=Side(style='thin', color='E0E0E0'),
        top=Side(style='thin', color='E0E0E0'),
        bottom=Side(style='thin', color='E0E0E0')
    )

    ws.row_dimensions[1].height = 26
    for cell in ws[1]:
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_align
        cell.border = thin_border

    for row_idx, row in enumerate(ws.iter_rows(min_row=2), start=2):
        ws.row_dimensions[row_idx].height = 20
        is_even = (row_idx % 2 == 0)
        for cell in row:
            cell.font = data_font
            cell.border = thin_border
            if is_even:
                cell.fill = zebra_fill

    for col in ws.columns:
        max_len = 0
        for cell in col:
            v = str(cell.value or "")
            if len(v) > max_len:
                max_len = len(v)
        col_letter = get_column_letter(col[0].column)
        ws.column_dimensions[col_letter].width = max(12, min(max_len + 3, 50))


@router.get("/{slug}/export")
@router.get("/{slug}/download")
def module_export(request: Request, slug: str, page: int = 1, qk: str = "",
                  page_size: int = 25, status: str = "", sort: str = "",
                  scope: str = ""):
    result = _access(request, slug, "view")
    m, user, context = result[0], result[1], result[2]
    if isinstance(context, RedirectResponse):
        return context
    if m is None:
        return RedirectResponse("/", status_code=303)

    wsql, params, filt_vals = _filter_sql(m, request, qk)
    order = sort if (sort and "{" not in sort) else m["order"]

    wb = Workbook()

    if slug in ("brand", "top-level", "level"):
        # ------------------------------------------------------------- HIERARCHY TREE & PATHS (brand / top-level / level)
        rows = q(f"""SELECT t.* FROM `{m['table']}` t WHERE {wsql}
                     ORDER BY depth ASC, level_id ASC""", params)
        if qk or any(filt_vals.values()):
            have = {r["level_id"] for r in rows}
            need = set()
            for r in rows:
                for i in range(int(r["depth"] or 0)):
                    pid = r.get(f"level{i}") or ""
                    if pid and pid not in ("-", "0"):
                        need.add(pid)
            missing = list(need - have)
            if missing:
                ph = ", ".join(["%s"] * len(missing))
                anc = q(f"""SELECT t.* FROM `{m['table']}` t
                            WHERE t.cid=%s AND t.level_id IN ({ph})""",
                        [config.CID] + missing)
                by_id = {r["id"]: r for r in rows}
                for r in anc:
                    by_id.setdefault(r["id"], r)
                rows = list(by_id.values())
        rows = sorted(rows, key=lambda r: (int(r["depth"] or 0), r["level_id"] or ""))

        tree = _build_tree(rows)
        def _flatten_tree(tree_list, cur_depth=0):
            out = []
            for node in tree_list:
                out.append((node, cur_depth))
                if node.get("children"):
                    out.extend(_flatten_tree(node["children"], cur_depth + 1))
            return out

        flat_tree = _flatten_tree(tree)
        if slug == "brand":
            level_labels = {0: "Company", 1: "Brand", 2: "Type", 3: "Flavor"}
            t0, t1, t2, t3 = ("COMPANY", "BRAND", "TYPE", "FLAVOR")
        elif slug == "top-level":
            level_labels = {0: "National", 1: "Area", 2: "Zone", 3: "Territory"}
            t0, t1, t2, t3 = ("NATIONAL", "AREA", "ZONE", "TERRITORY")
        else:
            level_labels = {0: "Territory", 1: "Town", 2: "Route", 3: "Beat"}
            t0, t1, t2, t3 = ("TERRITORY", "TOWN", "ROUTE", "BEAT")

        # Sheet 1: Hierarchy Tree
        ws1 = wb.active
        ws1.title = "HIERARCHY_TREE"
        ws1.append([
            "LEVEL TYPE", "LEVEL ID", "LEVEL NAME (HIERARCHY)", "RAW LEVEL NAME",
            "PARENT ID", "PARENT NAME", f"{t0} (L0)", f"{t1} (L1)", f"{t2} (L2)",
            f"{t3} (L3)", "DEPTH", "IS LEAF", "STATUS", "NOTE"
        ])
        for node, d in flat_tree:
            depth_val = int(node.get("depth") or 0)
            level_label = level_labels.get(depth_val, f"Level {depth_val}")
            indent = "    " * d + ("└── " if d > 0 else "")
            hier_name = indent + (node.get("level_name") or "")
            l0 = f"{node['level0']} - {node['level0_name']}" if node.get("level0") and node["level0"] not in ("-", "0") else "-"
            l1 = f"{node['level1']} - {node['level1_name']}" if node.get("level1") and node["level1"] not in ("-", "0") else "-"
            l2 = f"{node['level2']} - {node['level2_name']}" if node.get("level2") and node["level2"] not in ("-", "0") else "-"
            l3 = f"{node['level3']} - {node['level3_name']}" if node.get("level3") and node["level3"] not in ("-", "0") else "-"
            is_leaf_str = "Yes" if str(node.get("is_leaf")) == "1" else "No"
            ws1.append([
                level_label, node.get("level_id") or "", hier_name, node.get("level_name") or "",
                node.get("parent_level_id") or "0", node.get("parent_level_name") or "-",
                l0, l1, l2, l3, depth_val, is_leaf_str, node.get("status") or "ACTIVE",
                node.get("note") or ""
            ])
        _style_worksheet(ws1)

        # Sheet 2: Hierarchy Paths (Leaf paths for lookups / analysis)
        ws2 = wb.create_sheet(title="HIERARCHY_PATHS")
        ws2.append([
            "LEAF CODE", "LEAF NAME", "LEAF TYPE", f"{t0} CODE", f"{t0} NAME",
            f"{t1} CODE", f"{t1} NAME", f"{t2} CODE", f"{t2} NAME", f"{t3} CODE",
            f"{t3} NAME", "STATUS"
        ])
        for node, d in flat_tree:
            if str(node.get("is_leaf")) == "1":
                depth_val = int(node.get("depth") or 0)
                level_label = level_labels.get(depth_val, f"Level {depth_val}")
                ws2.append([
                    node.get("level_id") or "", node.get("level_name") or "", level_label,
                    node.get("level0") or "-", node.get("level0_name") or "-",
                    node.get("level1") or "-", node.get("level1_name") or "-",
                    node.get("level2") or "-", node.get("level2_name") or "-",
                    node.get("level3") or "-", node.get("level3_name") or "-",
                    node.get("status") or "ACTIVE"
                ])
        _style_worksheet(ws2)

        filename = f"{slug.replace('-', '_')}_hierarchy_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"

    else:
        # Non-brand modules: paginate or all
        if scope == "all" or page <= 0:
            rows = q(f"SELECT t.* FROM `{m['table']}` t WHERE {wsql} ORDER BY {order}", params)
        else:
            page_size = max(5, min(page_size or 25, 100))
            offset = (max(1, page) - 1) * page_size
            rows = q(f"SELECT t.* FROM `{m['table']}` t WHERE {wsql} ORDER BY {order} LIMIT %s OFFSET %s",
                     params + [page_size, offset])

        ws = wb.active

        if slug == "item":
            # --------------------------------------------------------- ITEM (with synced hierarchy)
            ws.title = "ITEMS"
            ws.append([
                "ITEM ID", "ITEM NAME", "COMPANY CODE", "COMPANY NAME",
                "BRAND CODE", "BRAND NAME", "TYPE CODE", "TYPE NAME",
                "FLAVOR CODE", "FLAVOR NAME", "ITEM CATEGORY", "PACK SIZE",
                "UNIT", "CTN PCS RATIO", "WEIGHT", "INVOICE PRICE", "PRICE",
                "VAT AMOUNT", "TOTAL AMOUNT", "MRP", "STATUS", "NOTE"
            ])
            for r in rows:
                ws.append([
                    r.get("item_id") or "", r.get("name") or "",
                    r.get("company_id") or "-", r.get("company_name") or "-",
                    r.get("brand_id") or "-", r.get("brand_name") or "-",
                    r.get("type_id") or "-", r.get("type_name") or "-",
                    r.get("flavor_id") or "-", r.get("flavor_name") or "-",
                    r.get("item_category") or "", r.get("pack_size") or "",
                    r.get("unit_type") or "", r.get("ctn_pcs_ratio") or 1,
                    r.get("weight") or 0.0, r.get("invoice_price") or 0.0,
                    r.get("price") or 0.0, r.get("vat_amt") or 0.0,
                    r.get("total_amt") or 0.0, r.get("mrp") or 0.0,
                    r.get("status") or "", r.get("note") or ""
                ])
            _style_worksheet(ws)
            filename = f"item_hierarchy_data_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"

        elif slug == "item-batch":
            ws.title = "ITEM_BATCHES"
            ws.append(["ITEM ID", "BATCH ID", "BATCH NAME", "EXPIARY DATE", "STATUS", "NOTE"])
            for r in rows:
                ws.append([
                    r.get("item_id") or "", r.get("batch_id") or "", r.get("name") or "",
                    str(r.get("expiary_date") or ""), r.get("status") or "", r.get("note") or ""
                ])
            _style_worksheet(ws)
            filename = f"item_batch_data_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"

        elif slug == "distributor":
            ws.title = "DISTRIBUTORS"
            ws.append([
                "DISTRIBUTOR ID", "NAME", "CATEGORY", "OWNER NAME", "CONTACT",
                "CONTACT 2", "EMAIL", "TOWN NAME", "ADDRESS", "TIN", "BIN", "STATUS", "NOTE"
            ])
            for r in rows:
                ws.append([
                    r.get("depot_id") or "", r.get("name") or "", r.get("depot_category") or "",
                    r.get("owner_name") or "", r.get("contact") or "", r.get("contact_2") or "",
                    r.get("email") or "", r.get("town_name") or "", r.get("address") or "",
                    r.get("tin") or "", r.get("bin") or "", r.get("status") or "", r.get("note") or ""
                ])
            _style_worksheet(ws)
            filename = f"distributor_data_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"

        elif slug == "distributor-store":
            ws.title = "DISTRIBUTOR_STORES"
            ws.append(["DISTRIBUTOR ID", "STORE ID", "STORE NAME", "STORE TYPE", "STATUS", "NOTE"])
            for r in rows:
                ws.append([
                    r.get("depot_id") or "", r.get("store_id") or "", r.get("store_name") or "",
                    r.get("store_type") or "", r.get("status") or "", r.get("note") or ""
                ])
            _style_worksheet(ws)
            filename = f"distributor_store_data_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"

        elif slug == "outlet":
            ws.title = "OUTLETS"
            ws.append([
                "OUTLET ID", "OLD OUTLET ID", "OUTLET NAME", "CATEGORY", "SUB CATEGORY",
                "CUSTOMER TYPE", "DISTRIBUTOR ID", "STORE ID", "STORE NAME", "OWNER NAME",
                "CONTACT 1", "CONTACT 2", "ADDRESS", "STATUS", "NOTE"
            ])
            for r in rows:
                ws.append([
                    r.get("client_id") or "", r.get("client_old_id") or "", r.get("name") or "",
                    r.get("category_name") or "", r.get("sub_category_name") or "",
                    r.get("customer_type") or "", r.get("depot_id") or "", r.get("store_id") or "",
                    r.get("store_name") or "", r.get("owner_name") or "", r.get("contact_no1") or "",
                    r.get("contact_no2") or "", r.get("address") or "", r.get("status") or "",
                    r.get("note") or ""
                ])
            _style_worksheet(ws)
            filename = f"outlet_data_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"

        elif slug == "category-type":
            ws.title = "MODULE_CATEGORIES"
            ws.append(["TYPE NAME", "CATEGORY ID", "CATEGORY NAME", "STATUS", "NOTE"])
            for r in rows:
                ws.append([
                    r.get("type_name") or "", r.get("cat_type_id") or "",
                    r.get("cat_type_name") or "", r.get("status") or "", r.get("note") or ""
                ])
            _style_worksheet(ws)
            filename = f"category_type_data_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"

        else:
            ws.title = "DATA"
            ws.append([clabel.upper() for cname, clabel in m["list_cols"]])
            for r in rows:
                ws.append([r.get(cname, "") for cname, clabel in m["list_cols"]])
            _style_worksheet(ws)
            filename = f"{slug}_data_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"

    buf = io.BytesIO()
    wb.save(buf)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


# -------------------------------------------------- excel template + upload
@router.get("/{slug}/template")
async def module_template(request: Request, slug: str):
    result = _access(request, slug, "import")
    m, user, context = result[0], result[1], result[2]
    if isinstance(context, RedirectResponse):
        return context
    wb = Workbook()
    ws = wb.active
    ws.title = "TEMPLATE"
    ws.append([s.replace("_", " ").upper() for s in m["excel_cols"]])
    # ws.append([s.upper() for s in m["excel_cols"]])
    for col in range(1, len(m["excel_cols"]) + 1):
        ws.cell(row=1, column=col).font = ws.cell(row=1, column=col).font.copy(bold=True)
    # example row
    example = {"item": {"item_id": "1101", "name": "Sample Item", "unit_type": "PCS",
                        "pack_size": "10x50g", "weight": 50,
                        "company_id": "CG001", "brand_id": "BG001", "type_id": "TG001",
                        "flavor_id": "-"},
               "brand": {"parent_level_id": "0", "level_name": "TCPL Products"},
               "item-batch": {"item_id": "1101", "batch_id": "1", "expiary_date": "2100-12-31"},
               "distributor": {"depot_id": "131313", "name": "Sample Distributor"},
               "distributor-store": {"depot_id": "131313", "store_id": "131313140",
                                     "store_name": "Commercial", "store_type": "COMMERCIAL"},
               "outlet": {"name": "Sample Outlet", "area_id": "B0001", "category_id": "OC001",
                          "sub_category_id": "OSC001", "contact_no1": "017000000000"},
               "rep": {"user_type": "rep", "designation_id": "PSR", "rep_username": "psr001",
                       "name": "Sample PSR", "mobile_no": "01700000000"},
               "visit-plan": {"rep_id": "PSR0001", "area_id": "B0001", "d_man_id": "", "seq_no": 1},
               "outlet-visit-plan": {"area_id": "B0001", "client_id": "1000001", "frequency": "WEEKLY",
                                     "w1": "1", "sat": "1"},
               "promo-approved-rate": {"circular_number": "CIR-001",
                                       "from_date": f"{datetime.today().year:04d}-{datetime.today().month:02d}-01",
                                       "to_date": f"{datetime.today().year:04d}-{datetime.today().month:02d}-{calendar.monthrange(datetime.today().year, datetime.today().month)[1]:02d}",
                                       "cl_category_id": "ALL", "area_id": "B0001", "client_id": "ALL",
                                       "brand_id": "BG001", "item_id": "ALL", "weight": 100,
                                       "bonus_type": "Fixed", "fixed_percent_rate": 10},
               "category-type": {"type_name": "STORE_TYPE", "cat_type_id": "EXAMPLE",
                                 "cat_type_name": "Example"}}
    ws.append([example.get(slug, {}).get(c, "") for c in m["excel_cols"]])
    buf = io.BytesIO()
    wb.save(buf)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{slug}_template.xlsx"'})


@router.post("/{slug}/upload")
async def module_upload(request: Request, slug: str):
    result = _access(request, slug, "import")
    m, user, context = result[0], result[1], result[2]
    if isinstance(context, RedirectResponse):
        return context
    form = await request.form()
    upload = form.get("file")
    if upload is None or not upload.filename:
        set_flash(request, "danger", "Choose an .xlsx file first.")
        return RedirectResponse(f"/{slug}", status_code=303)
    try:
        wb = load_workbook(io.BytesIO(await upload.read()), data_only=True, read_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
    finally:
        try:
            wb.close()
        except Exception:
            pass
    if not rows:
        set_flash(request, "danger", "The uploaded file is empty.")
        return RedirectResponse(f"/{slug}", status_code=303)
    header = [str(h or "").strip().lower().replace(" ", "_") for h in rows[0]]
    idx = {c: header.index(c) for c in m["excel_cols"] if c in header}
    missing = [c for c in m["excel_cols"] if c not in idx]
    if missing:
        set_flash(request, "danger", f"Template mismatch — missing column(s): {', '.join(missing)}. Download the template again.")
        return RedirectResponse(f"/{slug}", status_code=303)

    ok, fail, errors = 0, 0, []
    for i, raw in enumerate(rows[1:], start=2):
        if raw is None or all(v is None or str(v).strip() == "" for v in raw):
            continue
        data = {}
        for col, ci in idx.items():
            val = raw[ci]
            spec = next((s for s in m["form_fields"] if s["name"] == col), None)
            if spec and spec["type"] == "int":
                try:
                    val = int(float(val)) if val not in (None, "") else (spec["default"] if spec.get("default") is not None else 0)
                except (TypeError, ValueError):
                    val = spec["default"] if spec.get("default") is not None else 0
            elif spec and spec["type"] == "float":
                try:
                    val = float(val) if val not in (None, "") else (spec["default"] if spec.get("default") is not None else 0.0)
                except (TypeError, ValueError):
                    val = spec["default"] if spec.get("default") is not None else 0.0
            else:
                val = "" if val is None else str(val).strip()
                if not val and spec and spec["type"] == "select" and spec.get("default") is not None:
                    val = str(spec["default"])
            data[col] = val
            if col == "status" and not val:
                data[col] = "ACTIVE"
        # some hooks need extra keys even outside the template
        if slug in ("brand", "top-level", "level"):
            data.setdefault("parent_level_id", "0")
        try:
            err = await _do_create(request, slug, data, user, source=f"Excel upload row {i}")
        except Exception as e:  # malformed row
            err = str(e)[:200]
        if err:
            fail += 1
            if len(errors) < 15:
                errors.append(f"Row {i}: {err}")
        else:
            ok += 1
    if ok:
        set_flash(request, "success", f"Import finished: {ok} row(s) created, {fail} failed.")
        if errors:
            set_flash(request, "danger", "Errors: " + " | ".join(errors))
    else:
        set_flash(request, "danger", "No row was imported." + (" " + " | ".join(errors) if errors else ""))
    return RedirectResponse(f"/{slug}", status_code=303)


# --------------------------------------------------------- tiny JSON API
@router.get("/api/hierarchy/children")
async def hierarchy_children(request: Request, parent: str = "0"):
    user = current_user(request)
    if not user:
        return {"items": []}
    rows = q("""SELECT level_id, level_name, depth, is_leaf,
                   (SELECT COUNT(*) FROM sm_item_hierarchy s2
                     WHERE s2.cid=h.cid AND s2.parent_level_id=h.level_id AND s2.status='ACTIVE') nchild
                FROM sm_item_hierarchy h
                WHERE cid=%s AND status='ACTIVE' AND parent_level_id=%s""",
             (config.CID, parent or "0"))
    return {"items": rows}


@router.get("/api/depot/stores")
async def depot_stores(request: Request, depot_id: str = ""):
    """Active stores of one distributor — feeds the dependent Outlet store dropdown."""
    user = current_user(request)
    if not user:
        return {"items": []}
    rows = q("""SELECT store_id, store_name FROM sm_depot_store
                WHERE cid=%s AND status='ACTIVE' AND depot_id=%s
                ORDER BY store_id""", (config.CID, (depot_id or "").strip()))
    return {"items": rows}


@router.get("/api/item/batches")
async def item_batches(request: Request, item_id: str = ""):
    """Active batches of one item — feeds the dependent Stock Balance batch dropdown."""
    user = current_user(request)
    if not user:
        return {"items": []}
    rows = q("""SELECT batch_id, name, expiary_date FROM sm_item_batch
                WHERE cid=%s AND status='ACTIVE' AND item_id=%s
                ORDER BY batch_id""", (config.CID, (item_id or "").strip()))
    return {"items": rows}
