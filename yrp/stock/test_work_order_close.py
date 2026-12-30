from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt

from yrp.stock.dimensions import get_stock_dimensions
from yrp.stock.utils import get_stock_balance
from yrp.stock.work_order_close import close_work_order
from yrp.stock.work_order_reopen import reopen_work_order
from yrp.yrp.doctype.yrp_delivery_challan.test_internal_unit_transfer import (
	_make_dc,
	_make_wo,
	_non_company_supplier,
	_seed_stock,
)
from yrp.yrp.doctype.yrp_goods_received_note.test_purchase_order_grn import _default_received_type
from yrp.yrp.doctype.yrp_goods_received_note.yrp_goods_received_note import get_work_order_grn_rate
from yrp.yrp.doctype.yrp_work_order.yrp_work_order import update_stock
from yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment import (
	_hash_key,
	process_adjustment,
)

ADJUSTMENT = "YRP Stock Valuation Adjustment"
SLE = "YRP Stock Ledger Entry"
CANCEL_HANDLER = "yrp.stock.work_order_close_stock_entries.handle_work_order_close_cancel"


class TestWorkOrderClose(FrappeTestCase):
	"""10 pieces at 10 go to the supplier; the GRNs use 6, so 4 pieces (40) are left at close."""

	def setUp(self):
		self.addCleanup(frappe.db.rollback)
		for patcher in (
			patch.object(frappe.db, "commit"),
			patch(
				"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
			),
		):
			patcher.start()
			self.addCleanup(patcher.stop)
		_default_received_type()
		frappe.db.set_single_value("YRP Settings", "work_order_closing_approver_role", "System Manager")
		self.set_stock_adjustment(1)

	def set_stock_adjustment(self, enabled):
		frappe.db.set_single_value("YRP Settings", "apply_stock_adjustment", enabled)

	def make_work_order(self):
		if "essdee_yrp" in frappe.get_installed_apps():
			self.skipTest("Essdee fills the deliverables itself and has its own close tests")
		self.store = _non_company_supplier("_T_WO_Close_Store")
		supplier = _non_company_supplier("_T_WO_Close_Unit")
		self.work_order, self.store_wh, self.unit_wh, self.item, self.uom = _make_wo(
			self.store, supplier, qty=10
		)
		row = self.work_order.deliverables[0]
		self.dimensions = {
			d["fieldname"]: row.get(d["fieldname"]) for d in get_stock_dimensions() if row.get(d["fieldname"])
		}
		_seed_stock(self.item, self.store_wh, 10, self.dimensions)
		self.challan = _make_dc(self.work_order, self.store_wh, self.unit_wh, self.item, self.uom, qty=10)
		self.challan.submit()
		return self.work_order.name

	def fill_deliverables(self, grn, used, link=True):
		deliverable = self.work_order.deliverables[0]
		grn.append(
			"grn_deliverables",
			{
				"item_variant": deliverable.item_variant,
				"quantity": used,
				"uom": deliverable.uom,
				"stock_qty": used,
				"stock_uom": deliverable.uom,
				"conversion_factor": 1,
				"valuation_rate": 10,
				"goods_received_note_item": grn.items[0].name,
				"received_item_variant": grn.items[0].item_variant,
				"work_order_deliverable": deliverable.name if link else None,
				"stock_dimensions": frappe.as_json(self.dimensions),
			},
		)
		grn.save(ignore_permissions=True)

	def make_grn(self, qty, used, link=True, **header):
		"""Receive `qty` made from `used`, filling the deliverables as a company app would."""
		wo = frappe.get_doc("YRP Work Order", self.work_order.name)
		receivable = wo.receivables[0]
		grn = frappe.get_doc(
			{
				"doctype": "YRP Goods Received Note",
				"supplier_document_no": "_TEST-SUP-DOC",
				"against": "YRP Work Order",
				"against_id": wo.name,
				"from_warehouse": self.unit_wh,
				"to_warehouse": self.store_wh,
				"supplier_address": wo.supplier_address,
				"delivery_address": wo.delivery_address,
				**header,
				"items": [
					{
						"item_variant": receivable.item_variant,
						"quantity": qty,
						"uom": receivable.uom,
						"ref_doctype": receivable.doctype,
						"ref_docname": receivable.name,
						**self.dimensions,
					}
				],
			}
		)
		grn.insert(ignore_permissions=True)
		if used:
			self.fill_deliverables(grn, used, link)
		grn.submit()
		return grn

	def amend(self, grn, used):
		amended = frappe.copy_doc(grn)
		amended.docstatus = 0
		amended.amended_from = grn.name
		amended.set("grn_deliverables", [])
		amended.insert(ignore_permissions=True)
		self.fill_deliverables(amended, used)
		amended.submit()
		return amended

	def receipt_value(self, voucher):
		return flt(
			frappe.db.get_value(
				SLE,
				{"voucher_no": voucher.name, "qty": [">", 0], "is_cancelled": 0},
				"stock_value_difference",
			)
		)

	def stock_update(self):
		return flt(
			frappe.db.get_value(
				"YRP Work Order Deliverables", self.work_order.deliverables[0].name, "stock_update"
			)
		)

	def run_adjustments(self):
		filters = {"docstatus": 1, "status": ["in", ["Queued", "Calculating", "Applying"]]}
		filters["source_name"] = self.work_order.name
		for name in frappe.get_all(ADJUSTMENT, filters=filters, pluck="name", order_by="creation, name"):
			process_adjustment(name)

	def added_value(self, voucher):
		return flt(
			frappe.db.get_value(
				SLE,
				{"voucher_no": voucher.name, "qty": [">", 0], "is_cancelled": 0},
				"valuation_adjustment_value",
			)
		)

	def balance(self):
		return flt(get_stock_balance(self.item, self.unit_wh, **self.dimensions))

	def test_close_adds_the_leftover_value_to_the_grns_by_received_qty(self):
		name = self.make_work_order()
		first, second = self.make_grn(1, 2), self.make_grn(3, 4)
		self.assertEqual(self.balance(), 4)

		self.assertEqual(update_stock(name, close_reason="NA", close_remarks="Done"), "Close")
		self.run_adjustments()

		self.assertEqual(self.balance(), 0)
		self.assertAlmostEqual(self.added_value(first), 10)
		self.assertAlmostEqual(self.added_value(second), 30)
		wo = frappe.get_doc("YRP Work Order", name)
		self.assertEqual((wo.open_status, wo.is_delivered, wo.closed_by), ("Close", 1, frappe.session.user))
		self.assertEqual(wo.close_remarks, "Done")
		self.assertEqual(wo.deliverables[0].stock_update, 10)
		usage = wo.work_order_excess_usage_items[0]
		self.assertEqual((usage.excess_quantity, usage.actual_value), (4, 40))
		source_sle = frappe.db.get_value(SLE, {"voucher_no": name}, "name")
		self.assertEqual(
			frappe.get_all(ADJUSTMENT, {"source_name": name}, pluck="idempotency_key"),
			[f"YRP Work Order:{name}:close:{source_sle}"],
		)

	def test_reopen_restores_the_stock_and_reclose_does_not_add_the_value_again(self):
		name = self.make_work_order()
		grn = self.make_grn(4, 6)
		close_work_order(name, close_reason="NA", close_remarks="Done")
		self.run_adjustments()

		self.assertEqual(reopen_work_order(name)["restored_qty"], 4)
		self.assertEqual(self.balance(), 4)
		wo = frappe.get_doc("YRP Work Order", name)
		self.assertEqual((wo.open_status, wo.deliverables[0].stock_update), ("Open", 6))
		self.assertFalse(wo.close_reason or wo.close_remarks or wo.closed_by)

		self.assertEqual(close_work_order(name, close_reason="NA")["deducted_qty"], 4)
		self.run_adjustments()
		self.assertEqual(self.balance(), 0)
		self.assertAlmostEqual(self.added_value(grn), 40)

	def test_cancelled_grn_passes_its_share_to_the_other_grn(self):
		name = self.make_work_order()
		first, second = self.make_grn(1, 2), self.make_grn(3, 4)
		close_work_order(name, close_reason="NA")
		self.run_adjustments()
		sles = sorted(frappe.get_all(SLE, {"voucher_no": first.name}, pluck="name"))

		first.reload()
		first.cancel()
		self.run_adjustments()

		self.assertAlmostEqual(self.added_value(second), 40)
		keys = frappe.get_all(ADJUSTMENT, {"source_name": name}, pluck="idempotency_key")
		self.assertEqual(len(keys), 2)
		self.assertIn(_hash_key("wo-grn-cancel", name, first.name, ",".join(sles)), keys)

	def test_last_grn_cancelled_after_reopen_returns_the_value_to_the_stock(self):
		name = self.make_work_order()
		grn = self.make_grn(4, 6)
		close_work_order(name, close_reason="NA")
		self.run_adjustments()
		receipt = frappe.get_doc("YRP Stock Entry", reopen_work_order(name)["stock_entry"])
		sles = sorted(frappe.get_all(SLE, {"voucher_no": grn.name}, pluck="name"))

		grn.reload()
		grn.cancel()
		self.run_adjustments()

		self.assertAlmostEqual(self.added_value(receipt), 40)
		self.assertTrue(
			frappe.db.exists(
				ADJUSTMENT,
				{"idempotency_key": _hash_key("wo-grn-cancel-last", name, grn.name, ",".join(sles))},
			)
		)

	def test_material_issue_value_is_added_and_its_cancel_takes_it_back(self):
		name = self.make_work_order()
		grn = self.make_grn(4, 10)
		_seed_stock(self.item, self.store_wh, 5, self.dimensions)
		issue = frappe.get_doc(
			{
				"doctype": "YRP Stock Entry",
				"purpose": "Material Issue",
				"from_warehouse": self.store_wh,
				"against": "YRP Work Order",
				"against_id": name,
				"items": [{"item": self.item, "qty": 1, "uom": self.uom, **self.dimensions}],
			}
		)
		issue.insert(ignore_permissions=True)
		issue.submit()
		value = abs(flt(frappe.db.get_value(SLE, {"voucher_no": issue.name}, "stock_value_difference")))
		self.assertGreater(value, 0)
		close_work_order(name, close_reason="NA")
		self.run_adjustments()
		self.assertAlmostEqual(self.added_value(grn), value)

		sles = frappe.get_all(SLE, {"voucher_no": issue.name}, pluck="name")
		issue.reload()
		issue.cancel()
		self.run_adjustments()
		self.assertAlmostEqual(self.added_value(grn), 0)
		self.assertTrue(
			frappe.db.exists(
				ADJUSTMENT, {"idempotency_key": _hash_key("wo-mi-cancel", name, issue.name, ",".join(sles))}
			)
		)

	def test_without_stock_adjustment_only_the_stock_moves(self):
		self.set_stock_adjustment(0)
		name = self.make_work_order()
		grn = self.make_grn(4, 6)
		self.assertEqual(close_work_order(name, close_reason="NA")["deducted_qty"], 4)
		self.assertEqual(self.balance(), 0)
		self.assertEqual(self.added_value(grn), 0)
		self.assertFalse(frappe.db.exists(ADJUSTMENT, {"source_name": name}))
		self.assertEqual(reopen_work_order(name)["restored_qty"], 4)
		self.assertEqual(self.balance(), 4)
		grn.reload()
		grn.cancel()
		self.assertFalse(frappe.db.exists(ADJUSTMENT, {"source_name": name}))

	def test_close_without_the_approver_role_is_a_request(self):
		name = self.make_work_order()
		self.make_grn(4, 6)
		with patch("yrp.stock.work_order_close._is_wo_close_manager", side_effect=[False, True]):
			self.assertEqual(update_stock(name, close_reason="NA"), "Close Request")
			self.assertEqual(self.balance(), 4)
			self.assertEqual(update_stock(name, close_reason="NA"), "Close")
		self.assertEqual(self.balance(), 0)

	def test_grn_submit_cancel_and_amend_keep_stock_update(self):
		name = self.make_work_order()
		self.make_grn(1, 2)
		grn = self.make_grn(3, 4)
		self.assertEqual(self.stock_update(), 6)
		grn.reload()
		grn.cancel()
		self.assertEqual(self.stock_update(), 2)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(grn.doctype, grn.name).cancel()
		self.assertEqual(self.stock_update(), 2)

		amended = self.amend(grn, 5)
		self.assertEqual(self.stock_update(), 7)

		self.assertEqual(close_work_order(name, close_reason="NA")["deducted_qty"], 3)
		self.run_adjustments()
		self.assertAlmostEqual(self.added_value(amended), 22.5)

	def test_grn_rows_without_a_work_order_row_leave_stock_update_alone(self):
		self.make_work_order()
		grn = self.make_grn(4, 6, link=False)
		self.assertEqual((self.stock_update(), self.balance()), (0, 4))
		grn.reload()
		grn.cancel()
		self.assertEqual((self.stock_update(), self.balance()), (0, 10))

	def test_cancel_leaves_a_grn_that_never_added_to_stock_update(self):
		self.make_work_order()
		grn = self.make_grn(4, 6)
		self.work_order.deliverables[0].db_set("stock_update", 0)
		grn.reload()
		grn.cancel()
		self.assertEqual(self.stock_update(), 0)

	def test_grn_takes_no_material_rate_from_the_delivery_challan(self):
		"""Without deliverables the material value (100) reaches the GRN once, at close."""
		name = self.make_work_order()
		grn = self.make_grn(4, 0, delivery_challan=self.challan.name)
		process_value = 4 * flt(frappe.get_doc("YRP Work Order", name).receivables[0].cost)
		self.assertAlmostEqual(self.receipt_value(grn), process_value)

		close_work_order(name, close_reason="NA")
		self.run_adjustments()
		self.assertAlmostEqual(self.receipt_value(grn), process_value + 100)

	def test_only_a_rework_grn_takes_the_delivery_challan_rate(self):
		row = {"item_variant": "X"}
		challan = frappe._dict(items=[frappe._dict(row, stock_qty=5, valuation_rate=10)])
		for is_rework, rate in ((0, 3), (1, 13)):
			receivable = frappe._dict(row, name="R", cost=3)
			wo = frappe._dict(is_rework=is_rework, receivables=[receivable])
			self.assertEqual(get_work_order_grn_rate(wo, challan, frappe._dict(row)), rate)

	def test_amended_grn_keeps_the_consumed_value_and_adds_freight_once(self):
		self.make_work_order()
		for method in ("By Quantity", "By Value"):
			frappe.db.set_single_value("YRP Stock Settings", "freight_allocation_method", method)
			for challan in (None, self.challan.name):
				with self.subTest(method=method, challan=challan):
					grn = self.make_grn(4, 6, delivery_challan=challan, freight_charges=20)
					value = self.receipt_value(grn)
					grn.reload()
					grn.cancel()
					amended = self.amend(grn, 6)
					self.assertAlmostEqual(self.receipt_value(amended), value)
					self.assertAlmostEqual(flt(amended.items[0].amount), value)
					self.assertGreater(value, 60 + 20)
					amended.reload()
					amended.cancel()

	def test_cancel_handler_is_registered_once(self):
		handlers = frappe.get_hooks("valuation_cancel_adjustments")
		self.assertEqual(
			[h for h in handlers if h.endswith("handle_work_order_close_cancel")], [CANCEL_HANDLER]
		)
