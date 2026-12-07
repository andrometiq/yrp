import json

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt

from yrp.stock.dimensions import get_production_group
from yrp.stock.secondary_stock_ledger import DOCTYPE as LEDGER
from yrp.stock.test_secondary_stock_ledger import _dimension_values
from yrp.stock.test_secondary_uom import _ensure_uom, _item


class TestYRPSecondaryStockReconciliation(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		for uom in ("Roll", "Bag"):
			_ensure_uom(uom)
		cls.item = _item([{"uom": "Roll", "is_mandatory": 1}, {"uom": "Bag", "is_mandatory": 1}])
		cls.item = cls.item.insert(ignore_permissions=True).name
		cls.warehouse = (
			frappe.get_doc(
				{
					"doctype": "Warehouse",
					"warehouse_name": f"_Test Secondary Count {frappe.generate_hash(length=8)}",
					"company": frappe.db.get_value("Company", {}, "name"),
				}
			)
			.insert(ignore_permissions=True)
			.name
		)
		cls.dimensions = _dimension_values()
		cls.lot_field = get_production_group()["fieldname"]
		receipt = frappe.get_doc(
			{
				"doctype": "YRP Stock Entry",
				"purpose": "Material Receipt",
				"to_warehouse": cls.warehouse,
				"items": [
					{
						"item": cls.item,
						"qty": 50,
						"rate": 7,
						"uom": "Kg",
						"secondary_quantities": json.dumps(
							[{"uom": "Roll", "qty": 5}, {"uom": "Bag", "qty": 3}]
						),
						"row_index": 0,
						"table_index": 0,
						**cls.dimensions,
					}
				],
			}
		)
		receipt.insert(ignore_permissions=True)
		receipt.submit()

	def _count(self, lot=None, **counted):
		doc = frappe.new_doc("YRP Secondary Stock Reconciliation")
		doc.warehouse = self.warehouse
		doc.set(self.lot_field, lot)
		doc.get_stock_items()
		for row in doc.items:
			if row.secondary_uom in counted:
				row.qty = counted[row.secondary_uom]
		doc.insert()
		return doc

	def _balances(self):
		rows = frappe.get_all(
			LEDGER,
			filters={"item": self.item, "warehouse": self.warehouse, "is_cancelled": 0},
			fields=["secondary_uom", "qty_after_transaction"],
			order_by="posting_datetime asc, creation asc",
		)
		return {row.secondary_uom: flt(row.qty_after_transaction) for row in rows}

	def _main_entries(self):
		return frappe.db.count("YRP Stock Ledger Entry", {"item": self.item, "warehouse": self.warehouse})

	def test_get_items_lists_each_manage_stock_uom_with_its_balance(self):
		doc = self._count()
		rows = [(row.item, row.secondary_uom, flt(row.current_qty), flt(row.qty)) for row in doc.items]
		self.assertEqual(rows, [(self.item, "Roll", 5, 5), (self.item, "Bag", 3, 3)])
		self.assertEqual(doc.items[0].get(self.lot_field), self.dimensions[self.lot_field])
		other_lot = frappe.new_doc("YRP Secondary Stock Reconciliation")
		other_lot.warehouse = self.warehouse
		other_lot.set(self.lot_field, "_No Such Lot")
		other_lot.get_stock_items()
		self.assertEqual(other_lot.items, [], "a Lot narrows Get Items")

	def test_submit_writes_only_secondary_ledger_and_cancel_restores(self):
		main_before = self._main_entries()
		doc = self._count(Roll=2, Bag=0)
		self.assertEqual([flt(row.difference) for row in doc.items], [-3, -3])
		doc.submit()
		self.assertEqual(self._balances(), {"Roll": 2, "Bag": 0})
		self.assertEqual(self._main_entries(), main_before)
		entries = frappe.get_all(LEDGER, filters={"voucher_no": doc.name}, fields=["stock_ledger_entry"])
		self.assertEqual(len(entries), 2)
		self.assertFalse(any(entry.stock_ledger_entry for entry in entries))

		doc.cancel()
		self.assertEqual(self._balances(), {"Roll": 5, "Bag": 3})

	def test_unchanged_negative_or_unmanaged_counts_are_refused(self):
		self.assertRaisesRegex(frappe.ValidationError, "No Secondary Qty was changed", self._count().submit)
		self.assertRaisesRegex(frappe.ValidationError, "cannot be negative", self._count, Roll=-1)
		doc = self._count()
		doc.items[0].secondary_uom = "Kg"
		self.assertRaisesRegex(frappe.ValidationError, "not a Manage Stock Secondary UOM", doc.save)
