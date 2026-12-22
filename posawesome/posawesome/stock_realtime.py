import frappe
from frappe.utils import flt


STOCK_CHANGE_EVENT = "posa_stock_changed"


def publish_bin_stock_change(doc, method=None):
    """Queue Bin stock changes and broadcast them after the transaction commits."""

    if not doc or not doc.get("item_code") or not doc.get("warehouse"):
        return

    has_changed = True
    has_value_changed = getattr(doc, "has_value_changed", None)
    if callable(has_value_changed):
        try:
            has_changed = bool(
                doc.has_value_changed("actual_qty")
                or doc.has_value_changed("item_code")
                or doc.has_value_changed("warehouse")
            )
        except Exception:
            has_changed = True

    if not has_changed:
        return

    _queue_stock_change(doc.get("item_code"), doc.get("warehouse"), "Bin")


def publish_pos_invoice_stock_change(doc, method=None):
    """Broadcast availability after a POS Invoice is submitted or cancelled.

    A POS Invoice posts no Stock Ledger Entry until the shift is consolidated, so
    no Bin write fires and the other terminals would keep showing the pre-sale
    quantity. Availability still moved - ``get_stock_availability`` nets
    unconsolidated POS Invoices - so push the new figure out here.
    """

    if not doc:
        return

    # Stock ERPNext has no update_stock field on POS Invoice - consolidation
    # always moves stock. Only forks that added the field can opt out.
    update_stock = doc.get("update_stock")
    if update_stock is not None and not update_stock:
        return

    for item in doc.get("items") or []:
        _queue_stock_change(item.get("item_code"), item.get("warehouse"), doc.doctype)


def _queue_stock_change(item_code, warehouse, source_doctype):
    item_code = str(item_code or "").strip()
    warehouse = str(warehouse or "").strip()
    if not item_code or not warehouse:
        return

    queue = getattr(frappe.flags, "_posa_stock_change_queue", None)
    if queue is None:
        queue = {}
        frappe.flags._posa_stock_change_queue = queue

    queue[(item_code, warehouse)] = source_doctype

    if getattr(frappe.flags, "_posa_stock_change_flush_registered", False):
        return

    frappe.flags._posa_stock_change_flush_registered = True
    frappe.db.after_commit.add(_flush_stock_change_queue)


def _flush_stock_change_queue():
    queue = getattr(frappe.flags, "_posa_stock_change_queue", None) or {}
    frappe.flags._posa_stock_change_queue = {}
    frappe.flags._posa_stock_change_flush_registered = False

    if not queue:
        return

    # Resolve quantities after the commit so the broadcast carries the same
    # availability a fresh POS screen would fetch, POS Invoices included.
    from posawesome.posawesome.api.item_processing.stock import get_bulk_stock_availability

    pairs = sorted(queue.keys())
    sources = set(queue.values())
    availability = get_bulk_stock_availability(
        [{"item_code": item_code, "warehouse": warehouse} for item_code, warehouse in pairs]
    )

    items = []
    for item_code, warehouse in pairs:
        items.append(
            {
                "item_code": item_code,
                "warehouse": warehouse,
                "company": frappe.get_cached_value("Warehouse", warehouse, "company"),
                "actual_qty": flt(availability.get((item_code, warehouse, ""), 0.0)),
            }
        )

    payload = {
        "items": items,
        "item_codes": sorted({row["item_code"] for row in items}),
        "warehouses": sorted({row["warehouse"] for row in items}),
        "companies": sorted({row["company"] for row in items if row.get("company")}),
        "source_doctype": sources.pop() if len(sources) == 1 else "Bin",
    }
    frappe.publish_realtime(STOCK_CHANGE_EVENT, payload)
