import frappe

from posawesome.posawesome.api.item_processing.pending_pos_stock import (
    pending_pos_qty_supported,
)
from posawesome.posawesome.api.item_processing.stock import get_bulk_stock_availability
from posawesome.posawesome.api.offline_sync.common import (
    _build_response,
    _max_timestamp,
    _normalize_timestamp,
    _resolve_profile,
)

SYNC_SCHEMA_VERSION = "2026-04-09"


def _coerce_limit(value, default=200, maximum=2000):
    try:
        resolved = int(value or default)
    except (TypeError, ValueError):
        resolved = default
    return max(1, min(resolved, maximum))


def _resolve_warehouses(profile):
    warehouse = profile.get("warehouse")
    if not warehouse:
        return []
    is_group = 0
    if getattr(frappe, "db", None):
        is_group = frappe.db.get_value("Warehouse", warehouse, "is_group")
    if is_group and getattr(frappe.db, "get_descendants", None):
        return frappe.db.get_descendants("Warehouse", warehouse) or []
    return [warehouse]


def _collect_pos_invoice_rows(warehouses, watermark, start_after, limit):
    """Return item codes whose availability moved on an unconsolidated POS Invoice.

    A POS Invoice posts no Stock Ledger Entry, so ``Bin.modified`` never changes
    and the Bin delta below would hand an offline terminal the pre-sale quantity
    until the shift is closed.
    """

    if not warehouses or not pending_pos_qty_supported():
        return []

    conditions = ""
    params = {"warehouses": warehouses, "limit": limit}
    if watermark:
        conditions += " AND pi.modified > %(watermark)s"
        params["watermark"] = watermark
    if start_after:
        conditions += " AND pii.item_code > %(start_after)s"
        params["start_after"] = start_after

    # Cancelled invoices are included so the quantity they release is synced too.
    return (
        frappe.db.sql(
            f"""
            SELECT pii.item_code AS item_code, MAX(pi.modified) AS modified
            FROM `tabPOS Invoice Item` pii
            INNER JOIN `tabPOS Invoice` pi ON pi.name = pii.parent
            WHERE pi.docstatus IN (1, 2)
                AND IFNULL(pi.consolidated_invoice, '') = ''
                AND pii.warehouse IN %(warehouses)s
                {conditions}
            GROUP BY pii.item_code
            ORDER BY pii.item_code ASC
            LIMIT %(limit)s
            """,
            params,
            as_dict=True,
        )
        or []
    )


def _collect_stock_rows(profile, watermark, start_after, limit):
    warehouses = _resolve_warehouses(profile)
    if not warehouses:
        return []

    filters = {
        "warehouse": ["in", warehouses],
    }
    if watermark:
        filters["modified"] = [">", watermark]
    if start_after:
        filters["item_code"] = [">", start_after]

    rows = (
        frappe.get_all(
            "Bin",
            filters=filters,
            fields=["item_code", "modified"],
            order_by="item_code asc",
            limit_page_length=limit,
        )
        or []
    )

    rows = list(rows) + _collect_pos_invoice_rows(warehouses, watermark, start_after, limit)

    # Keep one row per item - the newest timestamp wins - while staying ordered
    # by item_code, which is what the caller pages on.
    latest = {}
    for row in rows:
        item_code = row.get("item_code")
        if not item_code:
            continue
        known = latest.get(item_code)
        if known is None or str(row.get("modified") or "") > str(known.get("modified") or ""):
            latest[item_code] = row
    return [latest[item_code] for item_code in sorted(latest)][:limit]


@frappe.whitelist()
def sync_stock(
    pos_profile=None,
    watermark=None,
    start_after=None,
    limit=200,
    schema_version=None,
):
    if schema_version and schema_version != SYNC_SCHEMA_VERSION:
        return _build_response(full_resync_required=True)

    profile = _resolve_profile(pos_profile)
    if not profile:
        frappe.throw("pos_profile is required")

    resolved_limit = _coerce_limit(limit)
    fetch_limit = resolved_limit + 1
    warehouse = profile.get("warehouse")
    rows = _collect_stock_rows(profile, watermark, start_after, fetch_limit)
    has_more = len(rows) > resolved_limit
    rows = rows[:resolved_limit]

    stock_rows = [
        {
            "item_code": row.get("item_code"),
            "warehouse": warehouse,
        }
        for row in rows
        if row.get("item_code") and warehouse
    ]
    stock_map = get_bulk_stock_availability(stock_rows)

    changes = []
    for row in rows:
        item_code = row.get("item_code")
        if not item_code or not warehouse:
            continue
        changes.append(
            {
                "key": f"stock::{item_code}",
                "modified": row.get("modified"),
                "data": {
                    "item_code": item_code,
                    "warehouse": warehouse,
                    "actual_qty": stock_map.get((item_code, warehouse, ""), 0.0),
                },
            }
        )

    next_watermark = _max_timestamp(
        watermark,
        [row.get("modified") for row in rows],
    )
    return _build_response(
        changes=changes,
        deleted=[],
        next_watermark=next_watermark,
        has_more=has_more,
    )
