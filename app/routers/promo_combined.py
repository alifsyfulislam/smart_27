"""Trade Promotion — Campaign Info (sm_promo_combined_*) router.

Unified multi-table campaign management:
  - Parent: sm_promo_combined_head
  - Child selections: depot, client_category, client, brand, item
  - Slabs & per-slab bonus items: sm_promo_combined_slab, sm_promo_combined_bonus_item
"""
import calendar
import json
from datetime import datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from .. import config
from ..audit import log_change
from ..ctx import client_ip, ctx, current_user, set_flash
from ..database import get_conn, q, scalar
from ..modules import STATUS_OPTIONS
from ..security import has_perm

router = APIRouter(prefix="/promo-combined")

VALID_STATUSES = tuple(v for v, _ in STATUS_OPTIONS)
VALID_TRIGGERS = ("quantity", "value")
VALID_SKUS = ("brand", "item")
VALID_CL_CAT_TYPES = ("ALL", "SELECTED")
VALID_PROMO_TYPES = ("percentage", "fixed", "flat_rate", "bonus", "c_bonus", "c_fixed")


def _gate(request: Request, action: str):
    """Check login and promo_combined.<action> permission."""
    user = current_user(request)
    if user is None:
        return None, RedirectResponse(f"/login?next={request.url.path}", status_code=303)
    if not (has_perm(user, f"promo_combined.{action}") or int(user.get("is_super") or 0)):
        if action == "view":
            set_flash(request, "danger", "You do not have permission to view Campaign Info.")
            return None, RedirectResponse("/", status_code=303)
        raise HTTPException(status_code=403)
    context = ctx(request, user)
    context["perms"] = {
        a: (has_perm(user, f"promo_combined.{a}") or int(user.get("is_super") or 0))
        for a in ("view", "create", "edit", "delete")
    }
    return user, context


def _next_program_number(cid: str) -> str:
    """Generate PR-YYMMDDHHMMSSff unique within cid."""
    now = datetime.now()
    base = f"PR-{now.strftime('%y%m%d%H%M%S')}{now.strftime('%f')[:2]}"
    candidate = base
    seq = 1
    while q("SELECT id FROM sm_promo_combined_head WHERE cid=%s AND program_number=%s LIMIT 1",
            (cid, candidate), one=True):
        candidate = f"{base}{seq}"
        seq += 1
    return candidate


def _load_children(cid: str, refrowid: str):
    """Load all child selections, slabs, and per-slab bonus items for a promotion."""
    depots = q(
        "SELECT depot_id, depot_name FROM sm_promo_combined_depot WHERE cid=%s AND refrowid=%s ORDER BY id",
        (cid, refrowid),
    )
    categories = q(
        "SELECT cl_category_id, cl_category_name FROM sm_promo_combined_client_category WHERE cid=%s AND refrowid=%s ORDER BY id",
        (cid, refrowid),
    )
    clients = q(
        "SELECT client_id, client_name FROM sm_promo_combined_client WHERE cid=%s AND refrowid=%s ORDER BY id",
        (cid, refrowid),
    )
    brands = q(
        "SELECT brand_id, brand_name FROM sm_promo_combined_brand WHERE cid=%s AND refrowid=%s ORDER BY id",
        (cid, refrowid),
    )
    items = q(
        """SELECT item_id, item_name, brand_id, brand_name, flavor_id, flavor_name, actual_tp
           FROM sm_promo_combined_item WHERE cid=%s AND refrowid=%s ORDER BY id""",
        (cid, refrowid),
    )
    slabs = q(
        """SELECT id, trigger_type, sku_type, cl_category_type, min_value, promo_type, promo_amount, status
           FROM sm_promo_combined_slab WHERE cid=%s AND refrowid=%s ORDER BY id""",
        (cid, refrowid),
    )
    bonus_rows = q(
        """SELECT slab_refrowid, item_id, item_name, brand_id, brand_name, flavor_id, flavor_name
           FROM sm_promo_combined_bonus_item WHERE cid=%s AND refrowid=%s ORDER BY id""",
        (cid, refrowid),
    )
    bonus_by_slab = {}
    for b in bonus_rows:
        bonus_by_slab.setdefault(str(b["slab_refrowid"]), []).append(b)
    for s in slabs:
        s["bonus_items"] = bonus_by_slab.get(str(s["id"]), [])
    return {
        "depots": depots,
        "categories": categories,
        "clients": clients,
        "brands": brands,
        "items": items,
        "slabs": slabs,
    }


def _parse_json_list(raw: str):
    if not raw:
        return []
    try:
        val = json.loads(raw)
        return val if isinstance(val, list) else []
    except Exception:
        return []


def _dedup_by(rows, key_field):
    seen = set()
    out = []
    for r in rows:
        k = str((r.get(key_field) if isinstance(r, dict) else r) or "").strip()
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(r)
    return out


def _save_campaign_tx(cid: str, user_id: str, head_id, payload: dict, is_create: bool):
    """Persist parent + all 7 child tables atomically inside one DB transaction."""
    conn = get_conn()
    conn.autocommit(False)
    try:
        with conn.cursor() as cur:
            status = payload["status"]
            if is_create:
                cur.execute(
                    """INSERT INTO sm_promo_combined_head
                       (cid, from_date, to_date, program_number, circular_number, program_title,
                        status, created_on, created_by)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(), %s)""",
                    (cid, payload["from_date"], payload["to_date"], payload["program_number"],
                     payload["circular_number"], payload["circular_number"], status, user_id),
                )
                head_id = cur.lastrowid
            else:
                cur.execute(
                    """UPDATE sm_promo_combined_head
                       SET from_date=%s, to_date=%s, circular_number=%s, program_title=%s,
                           status=%s, updated_on=NOW(), updated_by=%s
                       WHERE cid=%s AND id=%s""",
                    (payload["from_date"], payload["to_date"], payload["circular_number"],
                     payload["circular_number"], status, user_id, cid, head_id),
                )
                for tbl in (
                    "sm_promo_combined_depot",
                    "sm_promo_combined_client_category",
                    "sm_promo_combined_client",
                    "sm_promo_combined_brand",
                    "sm_promo_combined_item",
                    "sm_promo_combined_bonus_item",
                    "sm_promo_combined_slab",
                ):
                    cur.execute(f"DELETE FROM `{tbl}` WHERE cid=%s AND refrowid=%s", (cid, str(head_id)))

            refrowid = str(head_id)

            for d in payload["depots"]:
                cur.execute(
                    """INSERT INTO sm_promo_combined_depot
                       (cid, refrowid, depot_id, depot_name, status, created_on, created_by)
                       VALUES (%s, %s, %s, %s, %s, NOW(), %s)""",
                    (cid, refrowid, d["depot_id"], d["depot_name"], status, user_id),
                )

            for c in payload["categories"]:
                cur.execute(
                    """INSERT INTO sm_promo_combined_client_category
                       (cid, refrowid, cl_category_id, cl_category_name, status, created_on, created_by)
                       VALUES (%s, %s, %s, %s, %s, NOW(), %s)""",
                    (cid, refrowid, c["cl_category_id"], c["cl_category_name"], status, user_id),
                )

            for cl in payload["clients"]:
                cur.execute(
                    """INSERT INTO sm_promo_combined_client
                       (cid, refrowid, client_id, client_name, status, created_on, created_by)
                       VALUES (%s, %s, %s, %s, %s, NOW(), %s)""",
                    (cid, refrowid, cl["client_id"], cl["client_name"], status, user_id),
                )

            for br in payload["brands"]:
                cur.execute(
                    """INSERT INTO sm_promo_combined_brand
                       (cid, refrowid, brand_id, brand_name, status, created_on, created_by)
                       VALUES (%s, %s, %s, %s, %s, NOW(), %s)""",
                    (cid, refrowid, br["brand_id"], br["brand_name"], status, user_id),
                )

            for it in payload["items"]:
                cur.execute(
                    """INSERT INTO sm_promo_combined_item
                       (cid, refrowid, item_id, item_name, brand_id, brand_name,
                        flavor_id, flavor_name, actual_tp, status, created_on, created_by)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), %s)""",
                    (cid, refrowid, it["item_id"], it["item_name"], it["brand_id"], it["brand_name"],
                     it["flavor_id"], it["flavor_name"], it["actual_tp"], status, user_id),
                )

            for sl in payload["slabs"]:
                cur.execute(
                    """INSERT INTO sm_promo_combined_slab
                       (cid, refrowid, trigger_type, sku_type, cl_category_type,
                        min_value, promo_type, promo_amount, status, created_on, created_by)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), %s)""",
                    (cid, refrowid, sl["trigger_type"], sl["sku_type"], sl["cl_category_type"],
                     sl["min_value"], sl["promo_type"], sl["promo_amount"], sl["status"], user_id),
                )
                slab_id = str(cur.lastrowid)
                for bi in sl["bonus_items"]:
                    cur.execute(
                        """INSERT INTO sm_promo_combined_bonus_item
                           (cid, refrowid, slab_refrowid, item_id, item_name,
                            brand_id, brand_name, flavor_id, flavor_name, status, created_on, created_by)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), %s)""",
                        (cid, refrowid, slab_id, bi["item_id"], bi["item_name"],
                         bi["brand_id"], bi["brand_name"], bi["flavor_id"], bi["flavor_name"],
                         sl["status"], user_id),
                    )
        conn.commit()
        return head_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _validate_and_build_payload(cid: str, form, existing_head=None):
    from_date = str(form.get("from_date") or "").strip()
    to_date = str(form.get("to_date") or "").strip()
    circular_number = str(form.get("circular_number") or "").strip()
    status = str(form.get("status") or "ACTIVE").strip().upper()

    if not from_date or not to_date:
        return None, "From Date and To Date are required."
    if to_date < from_date:
        return None, "To Date cannot be earlier than From Date."
    if status not in VALID_STATUSES:
        return None, f"Invalid status '{status}'. Allowed: {', '.join(VALID_STATUSES)}."

    depots = _dedup_by(_parse_json_list(form.get("depots_json") or ""), "depot_id")
    categories = _dedup_by(_parse_json_list(form.get("categories_json") or ""), "cl_category_id")
    clients = _dedup_by(_parse_json_list(form.get("clients_json") or ""), "client_id")
    brands = _dedup_by(_parse_json_list(form.get("brands_json") or ""), "brand_id")
    items = _dedup_by(_parse_json_list(form.get("items_json") or ""), "item_id")
    raw_slabs = _parse_json_list(form.get("slabs_json") or "")

    # Enrich/validate authoritative values from source tables
    clean_depots = []
    for d in depots:
        did = str(d.get("depot_id") or "").strip()
        row = q("SELECT depot_id, name FROM sm_depot WHERE cid=%s AND depot_id=%s", (cid, did), one=True)
        if row:
            clean_depots.append({"depot_id": row["depot_id"], "depot_name": row["name"] or ""})

    clean_cats = []
    for c in categories:
        cid_val = str(c.get("cl_category_id") or "").strip()
        row = q("SELECT cat_type_id, cat_type_name FROM sm_category_type WHERE cid=%s AND type_name='OUTLET_CATEGORY' AND cat_type_id=%s",
                (cid, cid_val), one=True)
        if row:
            clean_cats.append({"cl_category_id": row["cat_type_id"], "cl_category_name": row["cat_type_name"] or ""})

    clean_clients = []
    for cl in clients:
        cl_id = str(cl.get("client_id") or "").strip()
        row = q("SELECT client_id, name FROM sm_client WHERE cid=%s AND client_id=%s", (cid, cl_id), one=True)
        if row:
            clean_clients.append({"client_id": row["client_id"], "client_name": row["name"] or ""})

    clean_brands = []
    for br in brands:
        bid = str(br.get("brand_id") or "").strip()
        row = q("SELECT DISTINCT brand_id, brand_name FROM sm_item WHERE cid=%s AND brand_id=%s LIMIT 1", (cid, bid), one=True)
        if row:
            clean_brands.append({"brand_id": row["brand_id"], "brand_name": row["brand_name"] or ""})

    clean_items = []
    for it in items:
        iid = str(it.get("item_id") or "").strip()
        row = q("SELECT item_id, name, brand_id, brand_name, flavor_id, flavor_name, price FROM sm_item WHERE cid=%s AND item_id=%s",
                (cid, iid), one=True)
        if row:
            clean_items.append({
                "item_id": row["item_id"],
                "item_name": row["name"] or "",
                "brand_id": row["brand_id"] or "",
                "brand_name": row["brand_name"] or "",
                "flavor_id": row["flavor_id"] or "",
                "flavor_name": row["flavor_name"] or "",
                "actual_tp": float(row.get("price") or 0),
            })

    clean_slabs = []
    for idx, sl in enumerate(raw_slabs, start=1):
        trig = str(sl.get("trigger_type") or "quantity").strip().lower()
        sku = str(sl.get("sku_type") or "item").strip().lower()
        cl_cat_t = str(sl.get("cl_category_type") or "ALL").strip().upper()
        ptype = str(sl.get("promo_type") or "percentage").strip().lower()
        s_status = str(sl.get("status") or status).strip().upper()
        if trig not in VALID_TRIGGERS:
            return None, f"Slab #{idx}: invalid trigger_type '{trig}'."
        if sku not in VALID_SKUS:
            return None, f"Slab #{idx}: invalid sku_type '{sku}'."
        if cl_cat_t not in VALID_CL_CAT_TYPES:
            return None, f"Slab #{idx}: invalid cl_category_type '{cl_cat_t}'."
        if ptype not in VALID_PROMO_TYPES:
            return None, f"Slab #{idx}: invalid promo_type '{ptype}'."
        if s_status not in VALID_STATUSES:
            s_status = status
        try:
            min_val = int(float(sl.get("min_value") or 0))
        except (TypeError, ValueError):
            min_val = 0
        try:
            p_amt = float(sl.get("promo_amount") or 0)
        except (TypeError, ValueError):
            p_amt = 0.0
        if min_val < 0 or p_amt < 0:
            return None, f"Slab #{idx}: min_value and promo_amount must be non-negative."

        raw_bonus = _dedup_by(sl.get("bonus_items") or [], "item_id")
        clean_bonus = []
        for bi in raw_bonus:
            biid = str(bi.get("item_id") or "").strip()
            brow = q("SELECT item_id, name, brand_id, brand_name, flavor_id, flavor_name FROM sm_item WHERE cid=%s AND item_id=%s",
                     (cid, biid), one=True)
            if brow:
                clean_bonus.append({
                    "item_id": brow["item_id"],
                    "item_name": brow["name"] or "",
                    "brand_id": brow["brand_id"] or "",
                    "brand_name": brow["brand_name"] or "",
                    "flavor_id": brow["flavor_id"] or "",
                    "flavor_name": brow["flavor_name"] or "",
                })
        clean_slabs.append({
            "trigger_type": trig,
            "sku_type": sku,
            "cl_category_type": cl_cat_t,
            "min_value": min_val,
            "promo_type": ptype,
            "promo_amount": p_amt,
            "status": s_status,
            "bonus_items": clean_bonus,
        })

    program_number = existing_head["program_number"] if existing_head else _next_program_number(cid)
    return {
        "from_date": from_date,
        "to_date": to_date,
        "program_number": program_number,
        "circular_number": circular_number,
        "status": status,
        "depots": clean_depots,
        "categories": clean_cats,
        "clients": clean_clients,
        "brands": clean_brands,
        "items": clean_items,
        "slabs": clean_slabs,
    }, None


def _month_bounds():
    today = datetime.today()
    last_day = calendar.monthrange(today.year, today.month)[1]
    return f"{today.year:04d}-{today.month:02d}-01", f"{today.year:04d}-{today.month:02d}-{last_day:02d}"


@router.get("")
async def promo_combined_list(request: Request):
    user, context = _gate(request, "view")
    if isinstance(context, RedirectResponse):
        return context
    if "from_date" not in request.query_params and "to_date" not in request.query_params:
        f_from, f_to = _month_bounds()
    else:
        f_from = (request.query_params.get("from_date") or "").strip()
        f_to = (request.query_params.get("to_date") or "").strip()
    f_status = (request.query_params.get("status") or "").strip().upper()
    q_text = (request.query_params.get("q") or "").strip()
    try:
        page = max(1, int(request.query_params.get("page") or 1))
    except ValueError:
        page = 1
    per_page = 25

    where = ["cid=%s"]
    params = [config.CID]
    if f_from:
        where.append("to_date >= %s")
        params.append(f_from)
    if f_to:
        where.append("from_date <= %s")
        params.append(f_to)
    if f_status in VALID_STATUSES:
        where.append("status=%s")
        params.append(f_status)
    if q_text:
        where.append("(program_number LIKE %s OR circular_number LIKE %s)")
        like = f"%{q_text}%"
        params.extend([like, like])

    wsql = " AND ".join(where)
    total = scalar(f"SELECT COUNT(*) FROM sm_promo_combined_head WHERE {wsql}", params, 0) or 0
    rows = q(
        f"""SELECT id, program_number, circular_number, from_date, to_date, status, created_on, created_by
            FROM sm_promo_combined_head
            WHERE {wsql}
            ORDER BY id DESC
            LIMIT %s OFFSET %s""",
        params + [per_page, (page - 1) * per_page],
    )
    context.update({
        "rows": rows,
        "total": total,
        "page": page,
        "pages": max(1, (total + per_page - 1) // per_page),
        "from_date": f_from,
        "to_date": f_to,
        "status_filter": f_status,
        "q_text": q_text,
        "statuses": VALID_STATUSES,
    })
    from ..main import templates
    return templates.TemplateResponse(request, "promo_combined/list.html", context)


@router.get("/create")
async def promo_combined_create_get(request: Request):
    user, context = _gate(request, "create")
    if isinstance(context, RedirectResponse):
        return context
    today = datetime.today()
    last_day = calendar.monthrange(today.year, today.month)[1]
    head = {
        "from_date": f"{today.year:04d}-{today.month:02d}-01",
        "to_date": f"{today.year:04d}-{today.month:02d}-{last_day:02d}",
        "program_number": "(Auto-generated on save)",
        "circular_number": "",
        "status": "ACTIVE",
    }
    context.update({
        "mode": "Create",
        "head": head,
        "children": {"depots": [], "categories": [], "clients": [], "brands": [], "items": [], "slabs": []},
        "statuses": VALID_STATUSES,
        "triggers": VALID_TRIGGERS,
        "skus": VALID_SKUS,
        "cl_cat_types": VALID_CL_CAT_TYPES,
        "promo_types": VALID_PROMO_TYPES,
    })
    from ..main import templates
    return templates.TemplateResponse(request, "promo_combined/form.html", context)


@router.post("/create")
async def promo_combined_create_post(request: Request):
    user, context = _gate(request, "create")
    if isinstance(context, RedirectResponse):
        return context
    form = await request.form()
    payload, err = _validate_and_build_payload(config.CID, form)
    if err:
        context.update({
            "mode": "Create",
            "error": err,
            "head": {
                "from_date": form.get("from_date") or "",
                "to_date": form.get("to_date") or "",
                "program_number": "(Auto-generated on save)",
                "circular_number": form.get("circular_number") or "",
                "status": form.get("status") or "DRAFT",
            },
            "children": {
                "depots": _parse_json_list(form.get("depots_json") or ""),
                "categories": _parse_json_list(form.get("categories_json") or ""),
                "clients": _parse_json_list(form.get("clients_json") or ""),
                "brands": _parse_json_list(form.get("brands_json") or ""),
                "items": _parse_json_list(form.get("items_json") or ""),
                "slabs": _parse_json_list(form.get("slabs_json") or ""),
            },
            "statuses": VALID_STATUSES,
            "triggers": VALID_TRIGGERS,
            "skus": VALID_SKUS,
            "cl_cat_types": VALID_CL_CAT_TYPES,
            "promo_types": VALID_PROMO_TYPES,
        })
        from ..main import templates
        return templates.TemplateResponse(request, "promo_combined/form.html", context)

    head_id = _save_campaign_tx(config.CID, user["user_id"], None, payload, is_create=True)
    saved = q("SELECT * FROM sm_promo_combined_head WHERE id=%s", (head_id,), one=True)
    log_change(config.CID, "sm_promo_combined_head", payload["program_number"], "CREATE",
               old=None, new=saved, changed_by=user["user_id"], user_ip=client_ip(request),
               note="Trade Promotion Campaign Info create")
    set_flash(request, "success", f"Campaign '{payload['program_number']}' created successfully.")
    return RedirectResponse("/promo-combined", status_code=303)


@router.get("/view/{rid}")
async def promo_combined_view(request: Request, rid: int):
    user, context = _gate(request, "view")
    if isinstance(context, RedirectResponse):
        return context
    head = q("SELECT * FROM sm_promo_combined_head WHERE cid=%s AND id=%s", (config.CID, rid), one=True)
    if not head:
        set_flash(request, "danger", "Campaign not found.")
        return RedirectResponse("/promo-combined", status_code=303)
    context.update({
        "mode": "View",
        "head": head,
        "children": _load_children(config.CID, str(head["id"])),
        "statuses": VALID_STATUSES,
        "triggers": VALID_TRIGGERS,
        "skus": VALID_SKUS,
        "cl_cat_types": VALID_CL_CAT_TYPES,
        "promo_types": VALID_PROMO_TYPES,
    })
    from ..main import templates
    return templates.TemplateResponse(request, "promo_combined/form.html", context)


@router.get("/edit/{rid}")
async def promo_combined_edit_get(request: Request, rid: int):
    user, context = _gate(request, "edit")
    if isinstance(context, RedirectResponse):
        return context
    head = q("SELECT * FROM sm_promo_combined_head WHERE cid=%s AND id=%s", (config.CID, rid), one=True)
    if not head:
        set_flash(request, "danger", "Campaign not found.")
        return RedirectResponse("/promo-combined", status_code=303)
    context.update({
        "mode": "Edit",
        "head": head,
        "children": _load_children(config.CID, str(head["id"])),
        "statuses": VALID_STATUSES,
        "triggers": VALID_TRIGGERS,
        "skus": VALID_SKUS,
        "cl_cat_types": VALID_CL_CAT_TYPES,
        "promo_types": VALID_PROMO_TYPES,
    })
    from ..main import templates
    return templates.TemplateResponse(request, "promo_combined/form.html", context)


@router.post("/edit/{rid}")
async def promo_combined_edit_post(request: Request, rid: int):
    user, context = _gate(request, "edit")
    if isinstance(context, RedirectResponse):
        return context
    head = q("SELECT * FROM sm_promo_combined_head WHERE cid=%s AND id=%s", (config.CID, rid), one=True)
    if not head:
        set_flash(request, "danger", "Campaign not found.")
        return RedirectResponse("/promo-combined", status_code=303)
    form = await request.form()
    payload, err = _validate_and_build_payload(config.CID, form, existing_head=head)
    if err:
        context.update({
            "mode": "Edit",
            "error": err,
            "head": {
                "id": head["id"],
                "from_date": form.get("from_date") or "",
                "to_date": form.get("to_date") or "",
                "program_number": head["program_number"],
                "circular_number": form.get("circular_number") or "",
                "status": form.get("status") or head["status"],
            },
            "children": {
                "depots": _parse_json_list(form.get("depots_json") or ""),
                "categories": _parse_json_list(form.get("categories_json") or ""),
                "clients": _parse_json_list(form.get("clients_json") or ""),
                "brands": _parse_json_list(form.get("brands_json") or ""),
                "items": _parse_json_list(form.get("items_json") or ""),
                "slabs": _parse_json_list(form.get("slabs_json") or ""),
            },
            "statuses": VALID_STATUSES,
            "triggers": VALID_TRIGGERS,
            "skus": VALID_SKUS,
            "cl_cat_types": VALID_CL_CAT_TYPES,
            "promo_types": VALID_PROMO_TYPES,
        })
        from ..main import templates
        return templates.TemplateResponse(request, "promo_combined/form.html", context)

    _save_campaign_tx(config.CID, user["user_id"], head["id"], payload, is_create=False)
    updated = q("SELECT * FROM sm_promo_combined_head WHERE id=%s", (head["id"],), one=True)
    log_change(config.CID, "sm_promo_combined_head", head["program_number"], "UPDATE",
               old=head, new=updated, changed_by=user["user_id"], user_ip=client_ip(request),
               note="Trade Promotion Campaign Info edit")
    set_flash(request, "success", f"Campaign '{head['program_number']}' updated successfully.")
    return RedirectResponse("/promo-combined", status_code=303)


@router.post("/status/{rid}")
async def promo_combined_status(request: Request, rid: int):
    user, context = _gate(request, "delete")
    if isinstance(context, RedirectResponse):
        return context
    head = q("SELECT * FROM sm_promo_combined_head WHERE cid=%s AND id=%s", (config.CID, rid), one=True)
    if not head:
        set_flash(request, "danger", "Campaign not found.")
        return RedirectResponse("/promo-combined", status_code=303)
    form = await request.form()
    new_status = str(form.get("status") or "").strip().upper()
    if new_status not in VALID_STATUSES:
        set_flash(request, "danger", "Invalid target status.")
        return RedirectResponse("/promo-combined", status_code=303)

    conn = get_conn()
    conn.autocommit(False)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE sm_promo_combined_head SET status=%s, updated_on=NOW(), updated_by=%s WHERE cid=%s AND id=%s",
                (new_status, user["user_id"], config.CID, rid),
            )
            for tbl in (
                "sm_promo_combined_depot",
                "sm_promo_combined_client_category",
                "sm_promo_combined_client",
                "sm_promo_combined_brand",
                "sm_promo_combined_item",
            ):
                cur.execute(f"UPDATE `{tbl}` SET status=%s, updated_on=NOW(), updated_by=%s WHERE cid=%s AND refrowid=%s",
                            (new_status, user["user_id"], config.CID, str(rid)))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    updated = q("SELECT * FROM sm_promo_combined_head WHERE id=%s", (rid,), one=True)
    log_change(config.CID, "sm_promo_combined_head", head["program_number"], "STATUS",
               old=head, new=updated, changed_by=user["user_id"], user_ip=client_ip(request),
               note=f"Status changed to {new_status}")
    set_flash(request, "success", f"Campaign '{head['program_number']}' status set to {new_status}.")
    return RedirectResponse("/promo-combined", status_code=303)


@router.get("/api/options/{kind}")
async def promo_combined_options(request: Request, kind: str, q_text: str = ""):
    user = current_user(request)
    if user is None:
        return JSONResponse({"items": []}, status_code=401)
    search = (q_text or request.query_params.get("q") or "").strip()
    like = f"%{search}%"
    cid = config.CID

    def _csv(param_name: str):
        raw = (request.query_params.get(param_name) or "").strip()
        return [p.strip() for p in raw.split(",") if p.strip()] if raw else []

    depot_ids = _csv("depot_ids")
    category_ids = _csv("category_ids")
    brand_ids = _csv("brand_ids")

    if kind == "depot":
        sql = "SELECT depot_id, name AS depot_name FROM sm_depot WHERE cid=%s AND status='ACTIVE'"
        params = [cid]
        if search:
            sql += " AND (depot_id LIKE %s OR name LIKE %s)"
            params.extend([like, like])
        sql += " ORDER BY name LIMIT 300"
        return {"items": q(sql, params)}

    if kind == "category":
        if depot_ids:
            ph = ", ".join(["%s"] * len(depot_ids))
            sql = f"""SELECT DISTINCT category_id AS cl_category_id, category_name AS cl_category_name
                      FROM sm_client
                      WHERE cid=%s AND status='ACTIVE'
                        AND depot_id IN ({ph})
                        AND category_id IS NOT NULL AND category_id NOT IN ('', '-')"""
            params = [cid] + depot_ids
            if search:
                sql += " AND (category_id LIKE %s OR category_name LIKE %s)"
                params.extend([like, like])
            sql += " ORDER BY category_name LIMIT 300"
            return {"items": q(sql, params)}
        sql = """SELECT cat_type_id AS cl_category_id, cat_type_name AS cl_category_name
                 FROM sm_category_type WHERE cid=%s AND type_name='OUTLET_CATEGORY' AND status='ACTIVE'"""
        params = [cid]
        if search:
            sql += " AND (cat_type_id LIKE %s OR cat_type_name LIKE %s)"
            params.extend([like, like])
        sql += " ORDER BY cat_type_name LIMIT 300"
        return {"items": q(sql, params)}

    if kind == "client":
        sql = "SELECT client_id, name AS client_name, area_name, category_name FROM sm_client WHERE cid=%s AND status='ACTIVE'"
        params = [cid]
        if depot_ids:
            ph = ", ".join(["%s"] * len(depot_ids))
            sql += f" AND depot_id IN ({ph})"
            params.extend(depot_ids)
        if category_ids:
            ph = ", ".join(["%s"] * len(category_ids))
            sql += f" AND category_id IN ({ph})"
            params.extend(category_ids)
        if search:
            sql += " AND (client_id LIKE %s OR name LIKE %s)"
            params.extend([like, like])
        sql += " ORDER BY name LIMIT 300"
        return {"items": q(sql, params)}

    if kind == "brand":
        sql = """SELECT DISTINCT brand_id, brand_name FROM sm_item
                 WHERE cid=%s AND status='ACTIVE' AND brand_id IS NOT NULL AND brand_id NOT IN ('', '-')"""
        params = [cid]
        if search:
            sql += " AND (brand_id LIKE %s OR brand_name LIKE %s)"
            params.extend([like, like])
        sql += " ORDER BY brand_name LIMIT 300"
        return {"items": q(sql, params)}

    if kind == "item":
        sql = """SELECT item_id, name AS item_name, brand_id, brand_name, flavor_id, flavor_name,
                        COALESCE(price, 0) AS actual_tp
                 FROM sm_item WHERE cid=%s AND status='ACTIVE'"""
        params = [cid]
        if brand_ids:
            ph = ", ".join(["%s"] * len(brand_ids))
            sql += f" AND brand_id IN ({ph})"
            params.extend(brand_ids)
        if search:
            sql += " AND (item_id LIKE %s OR name LIKE %s OR brand_name LIKE %s)"
            params.extend([like, like, like])
        sql += " ORDER BY name LIMIT 300"
        return {"items": q(sql, params)}

    return JSONResponse({"items": []}, status_code=400)
