"""Stock already committed by submitted POS Invoices that are not consolidated yet.

ERPNext POS Invoices do not post Stock Ledger Entries when they are submitted.
Stock only moves when the shift is closed and the invoices are merged into a
consolidated Sales Invoice, so ``Bin.actual_qty`` keeps showing the pre-shift
quantity while a cashier is selling - and that is the number both the POS screen
and the stock validation read.

These helpers return the *net* quantity already committed by submitted,
non-consolidated POS Invoices (sales positive, returns negative) so availability
can be reported as ``bin qty - pending qty``.

Nothing is counted twice at shift close: the merge log posts the stock movement
and stamps ``consolidated_invoice`` on the POS Invoices in the same transaction,
so the pending figure drops to zero exactly as the Bin drops.
"""

from typing import Dict, Iterable, List, Sequence, Tuple

import frappe
from frappe.utils import cstr, flt

PENDING_POS_QTY_FLAG = "_posa_pending_pos_qty_supported"


def pending_pos_qty_supported() -> bool:
    """Return True when unconsolidated POS Invoice quantities can be queried.

    Sites that never enable ``create_pos_invoice_instead_of_sales_invoice`` still
    have the doctype installed, so this only guards against missing tables or
    columns on partially migrated sites.
    """

    cached = getattr(frappe.local, PENDING_POS_QTY_FLAG, None)
    if cached is not None:
        return cached

    try:
        supported = bool(
            frappe.db.has_column("POS Invoice", "consolidated_invoice")
            and frappe.db.has_column("POS Invoice Item", "stock_qty")
        )
    except Exception:
        supported = False

    setattr(frappe.local, PENDING_POS_QTY_FLAG, supported)
    return supported


def _clean(values: Iterable[str]) -> List[str]:
    return sorted({cstr(value).strip() for value in (values or []) if cstr(value).strip()})


def _clean_warehouses(values: Iterable[str]) -> List[str]:
    """Return leaf warehouses, expanding any group warehouse into its children."""

    resolved = set()
    for warehouse in _clean(values):
        if frappe.db.get_value("Warehouse", warehouse, "is_group"):
            resolved.update(frappe.db.get_descendants("Warehouse", warehouse) or [])
        else:
            resolved.add(warehouse)
    return sorted(resolved)


def _update_stock_condition() -> str:
    """Stock-less POS Invoices only exist on forks that added ``update_stock``.

    Stock ERPNext always consolidates into a Sales Invoice with
    ``update_stock = 1``, and the POS Invoice doctype carries no such field, so
    the condition is only applied where the column actually exists.
    """

    try:
        if frappe.db.has_column("POS Invoice", "update_stock"):
            return "AND IFNULL(pi.update_stock, 1) = 1"
    except Exception:
        pass
    return ""


def _run(select: str, group_by: str, item_codes: List[str], warehouses: List[str], extra: str = ""):
    return frappe.db.sql(
        f"""
        SELECT {select}
        FROM `tabPOS Invoice Item` pii
        INNER JOIN `tabPOS Invoice` pi ON pi.name = pii.parent
        WHERE pi.docstatus = 1
            {_update_stock_condition()}
            AND IFNULL(pi.consolidated_invoice, '') = ''
            {extra}
            AND pii.item_code IN %(item_codes)s
            AND pii.warehouse IN %(warehouses)s
        GROUP BY {group_by}
        """,
        {"item_codes": item_codes, "warehouses": warehouses},
        as_dict=True,
    )


def get_pending_pos_qty_map(
    item_codes: Sequence[str], warehouses: Sequence[str]
) -> Dict[str, float]:
    """Return ``{item_code: net qty}`` committed by unconsolidated POS Invoices."""

    item_codes = _clean(item_codes)
    warehouses = _clean_warehouses(warehouses)
    if not item_codes or not warehouses or not pending_pos_qty_supported():
        return {}

    rows = _run(
        "pii.item_code AS item_code, SUM(pii.stock_qty) AS qty",
        "pii.item_code",
        item_codes,
        warehouses,
    )
    return {row.item_code: flt(row.qty) for row in rows if row.item_code}


def get_pending_pos_qty(item_code: str, warehouses: Sequence[str]) -> float:
    """Return the net qty committed by unconsolidated POS Invoices for one item."""

    if not item_code:
        return 0.0
    return flt(get_pending_pos_qty_map([item_code], warehouses).get(cstr(item_code).strip(), 0.0))


def get_pending_pos_batch_qty_map(
    item_codes: Sequence[str], warehouses: Sequence[str]
) -> Dict[Tuple[str, str], float]:
    """Return ``{(item_code, batch_no): net qty}`` for unconsolidated POS Invoices."""

    item_codes = _clean(item_codes)
    warehouses = _clean_warehouses(warehouses)
    if not item_codes or not warehouses or not pending_pos_qty_supported():
        return {}

    if not frappe.db.has_column("POS Invoice Item", "batch_no"):
        return {}

    rows = _run(
        "pii.item_code AS item_code, pii.batch_no AS batch_no, SUM(pii.stock_qty) AS qty",
        "pii.item_code, pii.batch_no",
        item_codes,
        warehouses,
        extra="AND IFNULL(pii.batch_no, '') != ''",
    )
    return {(row.item_code, row.batch_no): flt(row.qty) for row in rows if row.item_code and row.batch_no}


def apply_pending_pos_qty(
    qty_map: Dict[str, float], warehouses: Sequence[str]
) -> Dict[str, float]:
    """Net a ``{item_code: bin qty}`` map against unconsolidated POS Invoices."""

    if not qty_map:
        return qty_map

    pending = get_pending_pos_qty_map(list(qty_map.keys()), warehouses)
    if not pending:
        return qty_map

    return {code: flt(qty) - pending.get(code, 0.0) for code, qty in qty_map.items()}


def apply_pending_pos_batch_qty(batch_rows, warehouses: Sequence[str]):
    """Net ``batch_qty`` on batch rows against unconsolidated POS Invoices.

    Rows are copied rather than mutated because callers may hand over cached
    objects shared with other requests.
    """

    if not batch_rows:
        return batch_rows

    pending = get_pending_pos_batch_qty_map(
        [row.get("item_code") for row in batch_rows], warehouses
    )
    if not pending:
        return batch_rows

    netted = []
    for row in batch_rows:
        committed = pending.get((row.get("item_code"), row.get("batch_no")), 0.0)
        if not committed:
            netted.append(row)
            continue
        updated = frappe._dict(dict(row))
        updated["batch_qty"] = flt(row.get("batch_qty")) - committed
        netted.append(updated)
    return netted
