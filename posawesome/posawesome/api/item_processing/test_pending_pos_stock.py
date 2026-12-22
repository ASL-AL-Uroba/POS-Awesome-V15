import unittest
from unittest.mock import MagicMock, patch

import frappe

from posawesome.posawesome.api.item_processing import pending_pos_stock
from posawesome.posawesome.api.item_processing.pending_pos_stock import (
    PENDING_POS_QTY_FLAG,
    apply_pending_pos_batch_qty,
    apply_pending_pos_qty,
    get_pending_pos_qty,
    get_pending_pos_qty_map,
)

ITEM = "عيش ابيض"
WAREHOUSE = "Stores - TC"


class TestPendingPosStock(unittest.TestCase):
    """Availability must follow the open shift, not the Bin.

    Starting from 100: sell 3 -> 97, return 1 -> 98, close the shift -> still 98,
    cancel a sale -> the quantity goes back up.
    """

    def setUp(self):
        if hasattr(frappe.local, PENDING_POS_QTY_FLAG):
            delattr(frappe.local, PENDING_POS_QTY_FLAG)
        self.addCleanup(self._clear_flag)

    def _clear_flag(self):
        if hasattr(frappe.local, PENDING_POS_QTY_FLAG):
            delattr(frappe.local, PENDING_POS_QTY_FLAG)

    def _patch_backend(self, rows, supported=True):
        """Stand in for the POS Invoice tables and the warehouse tree.

        ``frappe.db`` is a request-bound proxy, so the whole handle is replaced
        rather than patched attribute by attribute.
        """

        db = MagicMock()
        db.has_column.return_value = supported
        db.get_value.return_value = 0  # warehouse is not a group
        db.sql.return_value = rows
        patcher = patch.object(frappe, "db", db)
        self.addCleanup(patcher.stop)
        patcher.start()
        return db

    def test_sales_and_returns_net_out(self):
        self._patch_backend([frappe._dict({"item_code": ITEM, "qty": 2.0})])
        self.assertEqual(get_pending_pos_qty(ITEM, [WAREHOUSE]), 2.0)

    def test_screen_qty_drops_before_the_shift_closes(self):
        # 3 sold, 1 returned on submitted but unconsolidated POS Invoices.
        self._patch_backend([frappe._dict({"item_code": ITEM, "qty": 2.0})])
        self.assertEqual(apply_pending_pos_qty({ITEM: 100.0}, [WAREHOUSE]), {ITEM: 98.0})

    def test_nothing_is_counted_twice_after_consolidation(self):
        # Closing the shift moves the stock (Bin 100 -> 98) and stamps
        # consolidated_invoice, so there is nothing left to deduct.
        self._patch_backend([])
        self.assertEqual(apply_pending_pos_qty({ITEM: 98.0}, [WAREHOUSE]), {ITEM: 98.0})

    def test_cancelled_sale_releases_the_quantity(self):
        # A cancelled POS Invoice is docstatus 2 and drops out of the query.
        self._patch_backend([frappe._dict({"item_code": ITEM, "qty": 1.0})])
        self.assertEqual(apply_pending_pos_qty({ITEM: 100.0}, [WAREHOUSE]), {ITEM: 99.0})

    def test_only_submitted_unconsolidated_invoices_are_counted(self):
        db = self._patch_backend([])
        get_pending_pos_qty_map([ITEM], [WAREHOUSE])
        query = db.sql.call_args[0][0]
        self.assertIn("pi.docstatus = 1", query)
        self.assertIn("IFNULL(pi.consolidated_invoice, '') = ''", query)
        # Stock ERPNext has no update_stock column on POS Invoice.
        self.assertIn("IFNULL(pi.update_stock, 1) = 1", query)

    def test_update_stock_filter_is_skipped_when_the_column_is_absent(self):
        db = self._patch_backend([])
        db.has_column.side_effect = lambda doctype, column: column != "update_stock"
        get_pending_pos_qty_map([ITEM], [WAREHOUSE])
        self.assertNotIn("update_stock", db.sql.call_args[0][0])

    def test_no_deduction_when_pos_invoice_fields_are_missing(self):
        db = self._patch_backend([], supported=False)
        self.assertEqual(apply_pending_pos_qty({ITEM: 100.0}, [WAREHOUSE]), {ITEM: 100.0})
        db.sql.assert_not_called()

    def test_group_warehouse_is_expanded_to_children(self):
        db = self._patch_backend([])
        db.get_value.return_value = 1  # group warehouse
        db.get_descendants.return_value = ["Shop - TC", "Stores - TC"]
        get_pending_pos_qty_map([ITEM], ["All Warehouses - TC"])
        self.assertEqual(db.sql.call_args[0][1]["warehouses"], ["Shop - TC", "Stores - TC"])

    def test_batch_rows_are_netted_without_mutating_the_cached_row(self):
        cached_row = frappe._dict({"item_code": ITEM, "batch_no": "BATCH-1", "batch_qty": 100.0})
        self._patch_backend(
            [frappe._dict({"item_code": ITEM, "batch_no": "BATCH-1", "qty": 2.0})]
        )
        netted = apply_pending_pos_batch_qty([cached_row], [WAREHOUSE])
        self.assertEqual(netted[0]["batch_qty"], 98.0)
        self.assertEqual(cached_row["batch_qty"], 100.0)

    def test_support_probe_is_cached_per_request(self):
        db = self._patch_backend([])
        pending_pos_stock.pending_pos_qty_supported()
        pending_pos_stock.pending_pos_qty_supported()
        self.assertEqual(db.has_column.call_count, 2)  # one probe per column, once only


if __name__ == "__main__":
    unittest.main()
