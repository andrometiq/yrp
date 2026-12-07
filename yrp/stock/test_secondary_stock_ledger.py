import json
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt

from yrp.stock.dimensions import get_mandatory_dimensions
from yrp.stock.secondary_stock_ledger import DOCTYPE
from yrp.stock.stock_ledger import NegativeStockError
from yrp.stock.test_secondary_uom import _ensure_uom, _item


def _dimension_values():
	values = {}
	for dimension in get_mandatory_dimensions():
		if dimension["fieldname"] == "received_type":
			values["received_type"] = frappe.db.get_single_value(
				"YRP Stock Settings", "default_received_type"
			)
		else:
			values[dimension["fieldname"]] = frappe.db.get_value(dimension["dimension_doctype"], {}, "name")
	return values


class TestSecondaryStockLedger(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		_ensure_uom("Roll")
		cls.item = _item([{"uom": "Roll", "is_mandatory": 1}]).insert(ignore_permissions=True).name
		cls.warehouse = (
			frappe.get_doc(
				{
					"doctype": "Warehouse",
					"warehouse_name": f"_Test Secondary Ledger {frappe.generate_hash(length=8)}",
					"company": frappe.db.get_value("Company", {}, "name"),
				}
			)
			.insert(ignore_permissions=True)
			.name
		)
		cls.dimensions = _dimension_values()

	def _submit(self, purpose, qty, secondary_qty, warehouse_field, item=None, secondary_quantities=None):
		secondary = (
			{"secondary_quantities": json.dumps(secondary_quantities)}
			if secondary_quantities
			else {"secondary_uom": "Roll", "secondary_qty": secondary_qty}
		)
		entry = frappe.get_doc(
			{
				"doctype": "YRP Stock Entry",
				"purpose": purpose,
				warehouse_field: self.warehouse,
				"posting_date": frappe.utils.today(),
				"posting_time": frappe.utils.nowtime(),
				"items": [
					{
						"item": item or self.item,
						"qty": qty,
						"rate": 5,
						"uom": "Kg",
						**secondary,
						"row_index": 0,
						"table_index": 0,
						**self.dimensions,
					}
				],
			}
		)
		entry.insert(ignore_permissions=True)
		entry.submit()
		return entry

	def _entries(self, voucher_no, cancelled=0):
		return frappe.get_all(
			DOCTYPE,
			filters={"voucher_no": voucher_no, "is_cancelled": cancelled},
			fields=["qty", "qty_after_transaction", "secondary_uom", "stock_ledger_entry", "warehouse"],
		)

	def _balance(self):
		rows = frappe.get_all(
			DOCTYPE,
			filters={"item": self.item, "warehouse": self.warehouse, "is_cancelled": 0},
			fields=["qty_after_transaction"],
			order_by="posting_datetime desc, creation desc",
			limit=1,
		)
		return flt(rows[0].qty_after_transaction) if rows else 0

	def test_receipt_records_the_row_secondary_qty_linked_to_its_sle(self):
		receipt = self._submit("Material Receipt", 100, 20, "to_warehouse")
		[entry] = self._entries(receipt.name)
		self.assertEqual((entry.secondary_uom, flt(entry.qty)), ("Roll", 20))
		self.assertEqual(
			frappe.db.get_value("YRP Stock Ledger Entry", entry.stock_ledger_entry, "voucher_no"),
			receipt.name,
		)

	def test_a_default_only_secondary_uom_records_no_entry(self):
		default_only = _item([{"uom": "Roll", "is_default": 1}]).insert(ignore_permissions=True).name
		receipt = self._submit("Material Receipt", 100, 20, "to_warehouse", item=default_only)
		self.assertFalse(self._entries(receipt.name))

	def test_each_filled_manage_stock_uom_gets_its_own_entry(self):
		_ensure_uom("Bag")
		item = _item([{"uom": "Roll", "is_mandatory": 1}, {"uom": "Bag", "is_mandatory": 1}])
		item = item.insert(ignore_permissions=True).name
		both = [{"uom": "Roll", "qty": 20}, {"uom": "Bag", "qty": 4}]
		receipt = self._submit(
			"Material Receipt", 100, 0, "to_warehouse", item=item, secondary_quantities=both
		)
		entries = sorted((entry.secondary_uom, flt(entry.qty)) for entry in self._entries(receipt.name))
		self.assertEqual(entries, [("Bag", 4), ("Roll", 20)])

		only_bag = [{"uom": "Bag", "qty": 1}]
		receipt = self._submit(
			"Material Receipt", 10, 0, "to_warehouse", item=item, secondary_quantities=only_bag
		)
		entries = [(entry.secondary_uom, flt(entry.qty)) for entry in self._entries(receipt.name)]
		self.assertEqual(entries, [("Bag", 1)])

	def test_stock_balance_report_shows_each_secondary_balance(self):
		from yrp.yrp_stock.report.yrp_stock_balance.yrp_stock_balance import execute

		_ensure_uom("Bag")
		item = _item([{"uom": "Roll", "is_mandatory": 1}, {"uom": "Bag", "is_mandatory": 1}])
		item = item.insert(ignore_permissions=True).name
		both = [{"uom": "Roll", "qty": 5}, {"uom": "Bag", "qty": 3}]
		self._submit("Material Receipt", 50, 0, "to_warehouse", item=item, secondary_quantities=both)
		only_roll = [{"uom": "Roll", "qty": 3}]
		self._submit("Material Issue", 10, 0, "from_warehouse", item=item, secondary_quantities=only_roll)
		today = frappe.utils.today()
		columns, data = execute(
			{"from_date": today, "to_date": today, "item": [item], "warehouse": self.warehouse}
		)
		self.assertIn("secondary_qty", [column["fieldname"] for column in columns])
		[row] = data
		self.assertEqual(row["secondary_qty"], "Roll: 2, Bag: 3")

		only_bag = [{"uom": "Bag", "qty": 3}]
		self._submit("Material Issue", 10, 0, "from_warehouse", item=item, secondary_quantities=only_bag)
		_columns, [row] = execute(
			{"from_date": today, "to_date": today, "item": [item], "warehouse": self.warehouse}
		)
		self.assertEqual(row["secondary_qty"], "Roll: 2")

		self._submit(
			"Material Issue",
			10,
			0,
			"from_warehouse",
			item=item,
			secondary_quantities=[{"uom": "Roll", "qty": 2}],
		)
		_columns, [row] = execute(
			{"from_date": today, "to_date": today, "item": [item], "warehouse": self.warehouse}
		)
		self.assertEqual(
			row["secondary_qty"], "-", "every UOM counted down to zero shows a dash, not Roll: 0"
		)

	def _fresh_item(self, **extra):
		return _item([{"uom": "Roll", "is_mandatory": 1}], **extra).insert(ignore_permissions=True).name

	def test_sending_more_secondary_stock_than_on_hand_is_refused(self):
		item = self._fresh_item()
		receipt = self._submit("Material Receipt", 100, 1, "to_warehouse", item=item)
		# A refused submit rolls back its request; the savepoint does the same here.
		frappe.db.savepoint("secondary_shortage")
		with self.assertRaisesRegex(NegativeStockError, "needs 3.0 Roll .* only 1.0 Roll"):
			self._submit("Material Issue", 10, 3, "from_warehouse", item=item)
		frappe.db.rollback(save_point="secondary_shortage")
		issue = self._submit("Material Issue", 10, 1, "from_warehouse", item=item)
		frappe.db.savepoint("secondary_shortage")
		with self.assertRaises(NegativeStockError):
			frappe.get_doc("YRP Stock Entry", receipt.name).cancel()
		frappe.db.rollback(save_point="secondary_shortage")
		issue.reload()
		issue.cancel()
		frappe.get_doc("YRP Stock Entry", receipt.name).cancel()

	def test_item_allowing_negative_stock_may_go_below_zero(self):
		item = self._fresh_item(allow_negative_stock=1)
		self._submit("Material Receipt", 100, 1, "to_warehouse", item=item)
		issue = self._submit("Material Issue", 10, 3, "from_warehouse", item=item)
		[entry] = self._entries(issue.name)
		self.assertAlmostEqual(flt(entry.qty_after_transaction), -2)

	def test_issue_without_secondary_qty_takes_the_on_hand_ratio_and_cancel_restores(self):
		self._submit("Material Receipt", 100, 20, "to_warehouse")
		before = self._balance()
		# Stands in for a voucher whose rows carry no Secondary Qty.
		with patch("yrp.stock.secondary_uom.validate_mandatory_quantities"):
			issue = self._submit("Material Issue", 25, 0, "from_warehouse")
		[entry] = self._entries(issue.name)
		self.assertAlmostEqual(flt(entry.qty), -5)
		self.assertAlmostEqual(self._balance(), before - 5)

		issue.cancel()
		self.assertFalse(self._entries(issue.name))
		self.assertEqual(len(self._entries(issue.name, cancelled=1)), 1)
		self.assertAlmostEqual(self._balance(), before)
