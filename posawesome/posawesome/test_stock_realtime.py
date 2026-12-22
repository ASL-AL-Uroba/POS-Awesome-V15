import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe

from posawesome.posawesome import stock_realtime

ITEM = "عيش ابيض"
WAREHOUSE = "Stores - TC"


def _pos_invoice(update_stock=None):
    """Stock ERPNext ships no update_stock field on POS Invoice."""

    fields = {"items": [{"item_code": ITEM, "warehouse": WAREHOUSE}]}
    if update_stock is not None:
        fields["update_stock"] = update_stock
    return SimpleNamespace(
        doctype="POS Invoice",
        get=lambda field, default=None: fields.get(field, default),
    )


class TestPosInvoiceStockBroadcast(unittest.TestCase):
    """A POS Invoice writes no Bin row, so it has to announce the change itself."""

    def setUp(self):
        # frappe.flags and frappe.db are request-bound proxies; swap the handles.
        self.flags = SimpleNamespace()
        db = MagicMock()
        db.after_commit = set()
        for patcher in (patch.object(frappe, "flags", self.flags), patch.object(frappe, "db", db)):
            self.addCleanup(patcher.stop)
            patcher.start()
        self.db = db

    def test_submitted_invoice_queues_its_items(self):
        stock_realtime.publish_pos_invoice_stock_change(_pos_invoice())
        self.assertEqual(
            self.flags._posa_stock_change_queue,
            {(ITEM, WAREHOUSE): "POS Invoice"},
        )
        self.assertIn(stock_realtime._flush_stock_change_queue, self.db.after_commit)

    def test_fork_field_can_opt_out_of_the_broadcast(self):
        stock_realtime.publish_pos_invoice_stock_change(_pos_invoice(update_stock=0))
        self.assertFalse(getattr(self.flags, "_posa_stock_change_queue", None))
        self.assertFalse(self.db.after_commit)

    def test_flush_broadcasts_availability_not_the_raw_bin(self):
        stock_realtime.publish_pos_invoice_stock_change(_pos_invoice())
        with patch(
            "posawesome.posawesome.api.item_processing.stock.get_bulk_stock_availability",
            return_value={(ITEM, WAREHOUSE, ""): 97.0},
        ), patch.object(frappe, "get_cached_value", return_value="Test Company"), patch.object(
            frappe, "publish_realtime"
        ) as publish:
            stock_realtime._flush_stock_change_queue()

        payload = publish.call_args[0][1]
        self.assertEqual(publish.call_args[0][0], stock_realtime.STOCK_CHANGE_EVENT)
        self.assertEqual(payload["items"], [
            {
                "item_code": ITEM,
                "warehouse": WAREHOUSE,
                "company": "Test Company",
                "actual_qty": 97.0,
            }
        ])
        self.assertEqual(payload["source_doctype"], "POS Invoice")
        self.assertFalse(getattr(self.flags, "_posa_stock_change_queue", None))


if __name__ == "__main__":
    unittest.main()
