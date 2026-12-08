import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt

from yrp.stock.utils import get_stock_balance
from yrp.yrp.doctype.yrp_delivery_challan.test_internal_unit_transfer import _item_uom, _row_dimensions
from yrp.yrp.doctype.yrp_delivery_challan.test_yrp_delivery_challan_return import _make_return_cycle
from yrp.yrp.doctype.yrp_delivery_challan.yrp_delivery_challan import (
	create_return_grn,
	get_return_delivery_items,
)
from yrp.yrp.doctype.yrp_goods_received_note.test_purchase_order_grn import _default_received_type


def _issue_stock(item_variant, warehouse, qty, dimensions):
	"""Take stock out of the job worker the way production consumption does (qty in the item UOM)."""
	stock_entry = frappe.get_doc(
		{
			"doctype": "YRP Stock Entry",
			"purpose": "Material Issue",
			"from_warehouse": warehouse,
			"items": [
				{
					"item": item_variant,
					"qty": qty,
					"uom": _item_uom(item_variant),
					**dimensions,
				}
			],
		}
	)
	stock_entry.insert(ignore_permissions=True)
	stock_entry.submit()


class TestDeliveryChallanReturnGain(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		_default_received_type()

	def setUp(self):
		previous = frappe.db.get_single_value("YRP Stock Settings", "return_gain_tolerance")
		self.addCleanup(frappe.db.set_single_value, "YRP Stock Settings", "return_gain_tolerance", previous)
		(
			self.work_order,
			self.delivery_challan,
			self.store_warehouse,
			self.supplier_warehouse,
			self.item_variant,
			_reservation,
		) = _make_return_cycle(delivered=100, consumed=60)
		self.dc_item = self.delivery_challan.items[0]
		self.conversion_factor = flt(self.dc_item.conversion_factor) or 1
		self.source_dimensions = _row_dimensions(self.dc_item)
		_issue_stock(self.item_variant, self.supplier_warehouse, 60, self.source_dimensions)

	def set_tolerance(self, percent):
		frappe.db.set_single_value("YRP Stock Settings", "return_gain_tolerance", percent)

	def returnable(self):
		return get_return_delivery_items(self.delivery_challan.name)["items"][0]["returnable_quantity"]

	def make_return(self, quantity):
		return create_return_grn(
			self.delivery_challan.name,
			[{"delivery_challan_item": self.dc_item.name, "return_quantity": quantity}],
			received_type=_default_received_type(),
		)

	def balance(self, warehouse, dimensions=None):
		return flt(get_stock_balance(self.item_variant, warehouse, **(dimensions or self.source_dimensions)))

	def test_zero_tolerance_keeps_unconsumed_cap(self):
		self.set_tolerance(0)
		self.assertAlmostEqual(self.returnable(), 40)
		with self.assertRaises(frappe.ValidationError) as raised:
			self.make_return(41)
		self.assertIn("40", str(raised.exception))

	def test_tolerance_allows_gain_above_supplier_stock(self):
		self.set_tolerance(2)
		self.assertAlmostEqual(self.returnable(), 42)
		return_grn = frappe.get_doc("YRP Goods Received Note", self.make_return(42))
		target_dimensions = {**self.source_dimensions, **_row_dimensions(return_grn.items[0])}
		store_before = self.balance(self.store_warehouse, target_dimensions)

		return_grn.submit()

		self.assertAlmostEqual(flt(return_grn.items[0].gain_qty), 2 * self.conversion_factor)
		self.assertAlmostEqual(self.balance(self.supplier_warehouse), 0)
		self.assertAlmostEqual(
			self.balance(self.store_warehouse, target_dimensions),
			store_before + 42 * self.conversion_factor,
		)
		ledger = frappe.get_all(
			"YRP Stock Ledger Entry",
			filters={"voucher_no": return_grn.name, "is_cancelled": 0},
			fields=["warehouse", "qty", "valuation_rate", "qty_after_transaction"],
			order_by="creation asc",
		)
		self.assertEqual(
			[(row.warehouse, flt(row.qty)) for row in ledger],
			[
				(self.supplier_warehouse, -40 * self.conversion_factor),
				(self.store_warehouse, 40 * self.conversion_factor),
				(self.store_warehouse, 2 * self.conversion_factor),
			],
		)
		self.assertGreaterEqual(flt(ledger[0].qty_after_transaction), 0)
		self.assertGreater(flt(ledger[2].valuation_rate), 0)

		return_grn.cancel()
		self.assertAlmostEqual(self.balance(self.supplier_warehouse), 40 * self.conversion_factor)
		self.assertAlmostEqual(self.balance(self.store_warehouse, target_dimensions), store_before)

	def test_return_over_tolerance_is_blocked(self):
		self.set_tolerance(2)
		with self.assertRaises(frappe.ValidationError) as raised:
			self.make_return(42.5)
		self.assertIn("42", str(raised.exception))

		return_grn = frappe.get_doc("YRP Goods Received Note", self.make_return(42))
		return_grn.items[0].quantity = 43
		return_grn.save()
		with self.assertRaises(frappe.ValidationError) as raised:
			return_grn.submit()
		self.assertIn("2%", str(raised.exception))
		self.assertAlmostEqual(self.balance(self.supplier_warehouse), 40 * self.conversion_factor)

	def test_fully_consumed_row_is_not_offered_for_gain(self):
		self.set_tolerance(2)
		frappe.db.set_value(
			"YRP Work Order Deliverables",
			self.work_order.deliverables[0].name,
			"stock_update",
			100,
			update_modified=False,
		)
		_issue_stock(self.item_variant, self.supplier_warehouse, 40, self.source_dimensions)
		with self.assertRaises(frappe.ValidationError):
			get_return_delivery_items(self.delivery_challan.name)
