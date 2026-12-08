from contextlib import nullcontext
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt, nowdate

from yrp.stock.dimensions import get_stock_dimensions
from yrp.stock.test_uom import _dependent_item_variant, _ensure_uom
from yrp.yrp.doctype.yrp_goods_received_note.test_purchase_order_grn import (
	_address,
	_default_received_type,
	_item_uom,
	_process,
	_process_cost,
	_production_group_dimensions,
	_purchase_order,
	_purchase_order_grn,
	_supplier,
	_supplier_warehouse,
	_test_item_variant,
	_warehouse,
)
from yrp.yrp.doctype.yrp_item.yrp_item import get_parent_item
from yrp.yrp.doctype.yrp_purchase_invoice.yrp_purchase_invoice import PurchaseInvoice, _get_wo_process_cost


def _own_production_group_dimensions(item):
	"""Create fresh production groups for the test Item instead of reusing live ones."""
	values = {}
	for dimension in get_stock_dimensions():
		if not dimension.get("is_production_group"):
			continue
		meta = frappe.get_meta(dimension["dimension_doctype"])
		doc = frappe.new_doc(meta.name)
		if (meta.autoname or "").startswith("field:"):
			doc.set(meta.autoname.split(":", 1)[1], f"_Test PI WO {frappe.generate_hash(length=8)}")
		if meta.has_field("item"):
			doc.item = item
		values[dimension["fieldname"]] = doc.insert(ignore_permissions=True).name
	return values


def _work_order_for_invoice(qty=5):
	item_variant = _test_item_variant()
	parent_item = get_parent_item(item_variant)
	dimensions = _own_production_group_dimensions(parent_item)
	uom = frappe.db.get_value("Item", parent_item, "stock_uom") or "Piece"
	supplier = _supplier(f"_Test PI WO Supplier {frappe.generate_hash(length=6)}")
	delivery_location = _supplier(f"_Test PI WO Delivery {frappe.generate_hash(length=6)}")
	process_name = _process("_Test PI WO Process")
	for party, label in ((supplier, "Supplier"), (delivery_location, "Delivery")):
		# A host app may already create the party's Warehouse; a second one is ambiguous.
		if not frappe.db.exists("Warehouse", {"supplier": party, "disabled": 0}):
			_supplier_warehouse(party, f"_Test PI WO {label} WH {frappe.generate_hash(length=6)}")
	_process_cost(process_name, parent_item, supplier, dimensions)
	wo = frappe.get_doc(
		{
			"doctype": "YRP Work Order",
			"supplier": supplier,
			"delivery_location": delivery_location,
			"planned_end_date": nowdate(),
			"supplier_address": _address(f"_Test PI WO Supplier Address {frappe.generate_hash(length=6)}"),
			"delivery_address": _address(f"_Test PI WO Delivery Address {frappe.generate_hash(length=6)}"),
			"process_name": process_name,
			"item": parent_item,
			**dimensions,
			"deliverables": [
				{
					"item_variant": item_variant,
					"qty": qty,
					"uom": uom,
					"table_index": 0,
					"row_index": 0,
				}
			],
			"receivables": [
				{
					"item_variant": item_variant,
					"qty": qty,
					"uom": uom,
					"cost": 12,
					"table_index": 0,
					"row_index": 0,
				}
			],
			"work_order_calculated_items": [
				{
					"item_variant": item_variant,
					"quantity": qty,
					"received_qty": 0,
					"billed_qty": 0,
					"set_combination": {},
				}
			],
		}
	)
	host_validator = (
		patch("essdee_yrp.work_order_hooks.validate_lot_process_selection")
		if "essdee_yrp" in frappe.get_installed_apps()
		else nullcontext()
	)
	with host_validator:
		wo.insert(ignore_permissions=True)
		wo.submit()
	return wo


def _work_order_grn(wo, qty=5):
	received_type = _default_received_type()
	item = wo.receivables[0]
	grn = frappe.get_doc(
		{
			"doctype": "YRP Goods Received Note",
			"supplier_document_no": "_TEST-SUP-DOC",
			"against": "YRP Work Order",
			"against_id": wo.name,
			"to_warehouse": frappe.db.get_value("Warehouse", {"supplier": wo.delivery_location}, "name"),
			"supplier_address": wo.supplier_address,
			"delivery_address": wo.delivery_address,
			"items": [
				{
					"item_variant": item.item_variant,
					"quantity": qty,
					"uom": item.uom,
					"rate": item.cost,
					"ref_doctype": "YRP Work Order Receivables",
					"ref_docname": item.name,
					"received_type": received_type,
				}
			],
		}
	)
	grn.insert(ignore_permissions=True)
	grn.submit()
	return grn


def _purchase_invoice(against, supplier, grn, approved=False, use_host_projection=True):
	data = _fetch_grn_details([grn.name], against, supplier, use_host_projection=use_host_projection)
	doc = frappe.get_doc(
		{
			"doctype": "YRP Purchase Invoice",
			"supplier": supplier,
			"billing_supplier": supplier,
			"against": against,
			"bill_no": f"BILL-{frappe.generate_hash(length=6)}",
			"bill_date": nowdate(),
			"grn": [{"grn": grn.name}],
			"items": data["items"],
			"pi_work_order_billed_details": data["wo_items"],
			"total_quantity": data["total_quantity"],
			**data.get("additional_field_values", {}),
		}
	)
	doc.insert(ignore_permissions=True)
	if approved:
		frappe.get_attr("yrp.yrp.doctype.yrp_purchase_invoice.yrp_purchase_invoice.approve_invoice")(
			doc.name, "Test approval"
		)
		doc.reload()
	return doc


def _fetch_grn_details(grns, against, supplier, purchase_invoice=None, use_host_projection=True):
	method = "yrp.yrp.doctype.yrp_purchase_invoice.yrp_purchase_invoice.fetch_grn_details"
	if use_host_projection and "essdee_yrp" in frappe.get_installed_apps():
		method = "essdee_yrp.purchase_invoice.fetch_grn_details"
	return frappe.get_attr(method)(grns, against, supplier, purchase_invoice)


def _commercial_rows(data):
	return data.get("additional_field_values", {}).get("essdee_items") or data["items"]


def _editable_rate_row(invoice):
	return (invoice.get("essdee_items") or invoice.get("items"))[0]


class TestPurchaseInvoice(FrappeTestCase):
	def setUp(self):
		super().setUp()
		setting = patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.is_stock_adjustment_enabled",
			return_value=True,
		)
		setting.start()
		self.addCleanup(setting.stop)

	def test_wo_process_cost_resolves_actual_dia_row_through_its_receivable_reference(self):
		work_order = frappe._dict(
			receivables=[
				frappe._dict(name="planned-26", item_variant="Cloth-26", set_combination="{}", cost=20),
				frappe._dict(name="planned-32", item_variant="Cloth-32", set_combination="{}", cost=21),
			]
		)
		planned_row = frappe._dict(
			item_variant="Cloth-26",
			set_combination="{}",
			ref_doctype="YRP Work Order Receivables",
			ref_docname="planned-32",
		)
		actual_dia_row = frappe._dict(
			item_variant="Cloth-30",
			set_combination="{}",
			ref_doctype="YRP Work Order Receivables",
			ref_docname="planned-32",
		)
		unplanned_row = frappe._dict(item_variant="Cloth-30", set_combination="{}")

		self.assertEqual(_get_wo_process_cost(work_order, planned_row), 20)
		self.assertEqual(_get_wo_process_cost(work_order, actual_dia_row), 21)
		self.assertIsNone(_get_wo_process_cost(work_order, unplanned_row))

	def test_supplier_is_not_masked_for_invoice_users(self):
		frappe.set_user("Guest")
		self.addCleanup(frappe.set_user, "Administrator")

		masked = {df.fieldname for df in frappe.get_meta("YRP Purchase Invoice").get_masked_fields()}

		self.assertNotIn("supplier", masked)

	def test_eligible_grns_exclude_other_invoices_but_keep_current_selection(self):
		po = _purchase_order(
			qty=2, warehouse=_warehouse(f"_Test_PI_Eligible_WH_{frappe.generate_hash(length=6)}")
		)
		grn = _purchase_order_grn(po, qty=2)
		grn.submit()
		invoice = _purchase_invoice("Purchase Order", po.supplier, grn)

		get_eligible = frappe.get_attr(
			"yrp.yrp.doctype.yrp_purchase_invoice.yrp_purchase_invoice.get_eligible_grns"
		)
		self.assertNotIn(
			grn.name,
			[row.name for row in get_eligible(po.supplier, "Purchase Order")],
		)
		current_rows = get_eligible(po.supplier, "Purchase Order", purchase_invoice=invoice.name)
		self.assertIn(grn.name, [row.name for row in current_rows])
		self.assertTrue(next(row.selected for row in current_rows if row.name == grn.name))

	def test_fetch_rejects_grn_linked_to_another_invoice(self):
		po = _purchase_order(
			qty=2, warehouse=_warehouse(f"_Test_PI_Linked_WH_{frappe.generate_hash(length=6)}")
		)
		grn = _purchase_order_grn(po, qty=2)
		grn.submit()
		_purchase_invoice("Purchase Order", po.supplier, grn)

		with self.assertRaises(frappe.ValidationError):
			frappe.get_attr("yrp.yrp.doctype.yrp_purchase_invoice.yrp_purchase_invoice.fetch_grn_details")(
				[grn.name], "Purchase Order", po.supplier
			)

	def test_deleting_draft_invoice_releases_grn(self):
		po = _purchase_order(
			qty=2, warehouse=_warehouse(f"_Test_PI_Delete_WH_{frappe.generate_hash(length=6)}")
		)
		grn = _purchase_order_grn(po, qty=2)
		grn.submit()
		invoice = _purchase_invoice("Purchase Order", po.supplier, grn)

		invoice.delete(ignore_permissions=True)
		self.assertFalse(frappe.db.get_value("YRP Goods Received Note", grn.name, "purchase_invoice_name"))

	def test_fetch_groups_same_item_across_grns_and_rate_remains_editable(self):
		po = _purchase_order(
			qty=5, warehouse=_warehouse(f"_Test_PI_Group_WH_{frappe.generate_hash(length=6)}")
		)
		first_grn = _purchase_order_grn(po, qty=2)
		first_grn.submit()
		second_grn = _purchase_order_grn(po, qty=3)
		second_grn.submit()

		data = _fetch_grn_details([first_grn.name, second_grn.name], "Purchase Order", po.supplier)
		commercial_rows = _commercial_rows(data)
		self.assertEqual(len(commercial_rows), 1)
		self.assertAlmostEqual(flt(commercial_rows[0]["qty"]), 5)
		self.assertEqual(data["allow_to_change_rate"], 1)

		invoice = frappe.get_doc(
			{
				"doctype": "YRP Purchase Invoice",
				"supplier": po.supplier,
				"billing_supplier": po.supplier,
				"against": "Purchase Order",
				"bill_no": f"BILL-{frappe.generate_hash(length=6)}",
				"bill_date": nowdate(),
				"allow_to_change_rate": data["allow_to_change_rate"],
				"grn": [{"grn": first_grn.name}, {"grn": second_grn.name}],
				"items": data["items"],
				**data.get("additional_field_values", {}),
			}
		)
		invoice.insert(ignore_permissions=True)
		rate_row = _editable_rate_row(invoice)
		rate_row.rate = flt(rate_row.rate) + 10
		invoice.save(ignore_permissions=True)
		rate_row = _editable_rate_row(invoice)
		self.assertAlmostEqual(
			flt(rate_row.amount),
			flt(rate_row.qty) * flt(rate_row.rate),
		)

	def test_fetch_keeps_same_item_with_different_prices_as_separate_rows(self):
		supplier = _supplier(f"_Test PI Price Supplier {frappe.generate_hash(length=6)}")
		po = _purchase_order(
			qty=2,
			warehouse=_warehouse(f"_Test_PI_Price_Group_WH_{frappe.generate_hash(length=6)}"),
			supplier=supplier,
			rate=25,
		)
		second_po = _purchase_order(
			qty=3,
			warehouse=_warehouse(f"_Test_PI_Price_Group_WH_{frappe.generate_hash(length=6)}"),
			supplier=supplier,
			rate=35,
		)
		first_grn = _purchase_order_grn(po, qty=2)
		first_grn.submit()
		second_grn = _purchase_order_grn(second_po, qty=3)
		second_grn.submit()

		data = _fetch_grn_details([first_grn.name, second_grn.name], "Purchase Order", po.supplier)
		commercial_rows = _commercial_rows(data)

		self.assertEqual(len(commercial_rows), 2)
		self.assertEqual(
			sorted(flt(row["qty"]) for row in commercial_rows),
			[2, 3],
		)
		self.assertEqual(len({flt(row["rate"]) for row in commercial_rows}), 2)

	def test_fetch_skips_zero_quantity_grn_rows(self):
		supplier = _supplier(f"_Test PI Zero Supplier {frappe.generate_hash(length=6)}")
		billed_po, zero_po = (
			_purchase_order(
				qty=2,
				warehouse=_warehouse(f"_Test_PI_Zero_WH_{frappe.generate_hash(length=6)}"),
				supplier=supplier,
				rate=rate,
			)
			for rate in (25, 35)
		)
		billed_grn = _purchase_order_grn(billed_po, qty=2)
		billed_grn.submit()
		zero_grn = _purchase_order_grn(zero_po, qty=2)
		zero_grn.submit()
		# Migrated F15 GRNs can hold zero-quantity rows.
		frappe.db.set_value("YRP Goods Received Note Item", zero_grn.items[0].name, "quantity", 0)

		for use_host_projection in (False, True):
			with self.subTest(use_host_projection=use_host_projection):
				data = _fetch_grn_details(
					[billed_grn.name, zero_grn.name],
					"Purchase Order",
					supplier,
					use_host_projection=use_host_projection,
				)
				self.assertEqual([flt(row["qty"]) for row in data["items"]], [2])
				self.assertEqual([flt(row["qty"]) for row in _commercial_rows(data)], [2])
				with self.assertRaisesRegex(
					frappe.ValidationError, "no item with quantity greater than zero"
				):
					_fetch_grn_details(
						[zero_grn.name],
						"Purchase Order",
						supplier,
						use_host_projection=use_host_projection,
					)

	def test_purchase_order_invoice_tracks_grn_and_blocks_grn_cancel(self):
		po = _purchase_order(qty=4, warehouse=_warehouse(f"_Test_PI_PO_WH_{frappe.generate_hash(length=6)}"))
		grn = _purchase_order_grn(po, qty=4)
		grn.submit()

		invoice = _purchase_invoice("Purchase Order", po.supplier, grn)
		invoice.submit()

		grn.reload()
		self.assertEqual(grn.purchase_invoice_name, invoice.name)
		with self.assertRaises(frappe.ValidationError):
			grn.cancel()

		invoice.cancel()
		grn.reload()
		self.assertFalse(grn.purchase_invoice_name)

	def test_purchase_invoice_rate_difference_creates_and_applies_adjustment(self):
		po = _purchase_order(
			qty=4,
			warehouse=_warehouse(f"_Test_PI_Adjustment_WH_{frappe.generate_hash(length=6)}"),
			rate=25,
		)
		grn = _purchase_order_grn(po, qty=4)
		grn.submit()
		invoice = _purchase_invoice("Purchase Order", po.supplier, grn)
		invoice.allow_to_change_rate = 1
		rate_row = _editable_rate_row(invoice)
		rate_row.rate = flt(rate_row.source_rate) + 5
		invoice.save(ignore_permissions=True)
		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
		):
			invoice.submit()

		adjustment = frappe.db.get_value(
			"YRP Stock Valuation Adjustment",
			{
				"source_doctype": invoice.doctype,
				"source_name": invoice.name,
				"adjustment_type": "Purchase Invoice Rate Difference",
			},
			["name", "status", "total_source_difference"],
			as_dict=True,
		)
		self.assertIsNotNone(adjustment)
		self.assertEqual(adjustment.status, "Queued")
		self.assertAlmostEqual(flt(adjustment.total_source_difference), 20)
		adjustment_name = adjustment.name

		from yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment import (
			process_adjustment,
		)

		process_adjustment(adjustment_name)
		adjustment = frappe.db.get_value(
			"YRP Stock Valuation Adjustment",
			adjustment_name,
			["status", "propagated_stock_difference", "terminal_difference"],
			as_dict=True,
		)
		target_sle = frappe.db.get_value(
			"YRP Stock Ledger Entry",
			{
				"voucher_type": grn.doctype,
				"voucher_no": grn.name,
				"voucher_detail_no": grn.items[0].name,
				"qty": [">", 0],
				"is_cancelled": 0,
			},
			["name", "rate", "valuation_adjustment_value"],
			as_dict=True,
		)
		self.assertEqual(adjustment.status, "Completed")
		self.assertAlmostEqual(flt(adjustment.propagated_stock_difference), 20)
		self.assertAlmostEqual(flt(adjustment.terminal_difference), 0)
		self.assertAlmostEqual(flt(target_sle.valuation_adjustment_value), 20)
		current_rate, current_value = frappe.db.get_value(
			"YRP Goods Received Note Item",
			grn.items[0].name,
			["current_valuation_rate", "current_valuation_value"],
		)
		self.assertAlmostEqual(flt(current_rate), flt(target_sle.rate) + 5)
		self.assertAlmostEqual(flt(current_value), flt(target_sle.rate) * flt(grn.items[0].stock_qty) + 20)

		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
		):
			invoice.cancel()
		reversal = frappe.db.get_value(
			"YRP Stock Valuation Adjustment",
			{"reversal_of": adjustment_name, "docstatus": 1},
			"name",
		)
		self.assertTrue(reversal)

		# A corrected bill cannot race ahead of the old bill's signed reversal.
		# It may be prepared as a draft, but its submission must wait until the
		# previous valuation revision has reached its terminal Reversed state.
		pending_replacement = _purchase_invoice("Purchase Order", po.supplier, grn)
		pending_replacement.allow_to_change_rate = 1
		# Zero delta is intentional: it must still obey revision ordering even
		# though it will not create a new adjustment after the reversal finishes.
		pending_rate_row = _editable_rate_row(pending_replacement)
		pending_rate_row.rate = flt(pending_rate_row.source_rate)
		pending_replacement.save(ignore_permissions=True)
		frappe.db.savepoint("before_pending_replacement_submit")
		with self.assertRaisesRegex(frappe.ValidationError, "still Reversal Queued"):
			pending_replacement.submit()
		frappe.db.rollback(save_point="before_pending_replacement_submit")
		pending_replacement.reload()
		pending_replacement.delete(ignore_permissions=True)

		process_adjustment(reversal)
		self.assertAlmostEqual(
			flt(frappe.db.get_value("YRP Stock Ledger Entry", target_sle.name, "valuation_adjustment_value")),
			0,
		)
		current_rate, current_value = frappe.db.get_value(
			"YRP Goods Received Note Item",
			grn.items[0].name,
			["current_valuation_rate", "current_valuation_value"],
		)
		self.assertAlmostEqual(flt(current_rate), flt(target_sle.rate))
		self.assertAlmostEqual(flt(current_value), flt(target_sle.rate) * flt(grn.items[0].stock_qty))
		self.assertEqual(
			frappe.db.get_value("YRP Stock Valuation Adjustment", adjustment_name, "status"),
			"Reversed",
		)

		# A corrected PI is a new independent revision. It is allowed only after
		# the old signed reversal completed, and it applies exactly once.
		replacement = _purchase_invoice("Purchase Order", po.supplier, grn)
		replacement.allow_to_change_rate = 1
		replacement_rate_row = _editable_rate_row(replacement)
		replacement_rate_row.rate = flt(replacement_rate_row.source_rate) + 7
		replacement.save(ignore_permissions=True)
		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
		):
			replacement.submit()
		replacement_adjustment = frappe.db.get_value(
			"YRP Stock Valuation Adjustment",
			{
				"source_doctype": replacement.doctype,
				"source_name": replacement.name,
				"adjustment_type": "Purchase Invoice Rate Difference",
			},
			"name",
		)
		process_adjustment(replacement_adjustment)
		replacement_source = frappe.db.get_value(
			"YRP Stock Valuation Adjustment Source",
			{"parent": replacement_adjustment},
			["target_sle", "difference"],
			as_dict=True,
		)
		self.assertEqual(replacement_source.target_sle, target_sle.name)
		self.assertAlmostEqual(flt(replacement_source.difference), 28)
		self.assertEqual(
			frappe.db.get_value("YRP Stock Valuation Adjustment", replacement_adjustment, "status"),
			"Completed",
		)
		self.assertAlmostEqual(
			flt(frappe.db.get_value("YRP Stock Ledger Entry", target_sle.name, "valuation_adjustment_value")),
			28,
		)

	def test_rebalanced_rates_with_unchanged_total_move_value_between_receipts(self):
		supplier = _supplier(f"_Test PI Rebalance Supplier {frappe.generate_hash(length=6)}")
		grns = []
		for rate in (25, 35):
			po = _purchase_order(
				qty=2,
				warehouse=_warehouse(f"_Test_PI_Rebalance_WH_{frappe.generate_hash(length=6)}"),
				supplier=supplier,
				rate=rate,
			)
			grn = _purchase_order_grn(po, qty=2)
			grn.submit()
			grns.append(grn)
		data = _fetch_grn_details([grn.name for grn in grns], "Purchase Order", supplier)
		invoice = frappe.get_doc(
			{
				"doctype": "YRP Purchase Invoice",
				"supplier": supplier,
				"billing_supplier": supplier,
				"against": "Purchase Order",
				"bill_no": f"BILL-{frappe.generate_hash(length=6)}",
				"bill_date": nowdate(),
				"allow_to_change_rate": 1,
				"grn": [{"grn": grn.name} for grn in grns],
				"items": data["items"],
				**data.get("additional_field_values", {}),
			}
		)
		invoice.insert(ignore_permissions=True)
		for row in invoice.get("essdee_items") or invoice.get("items"):
			row.rate = 30
		invoice.save(ignore_permissions=True)
		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
		):
			invoice.submit()

		adjustment = frappe.db.get_value(
			"YRP Stock Valuation Adjustment",
			{"source_doctype": invoice.doctype, "source_name": invoice.name},
			["name", "total_source_difference"],
			as_dict=True,
		)
		self.assertIsNotNone(adjustment)
		self.assertAlmostEqual(flt(adjustment.total_source_difference), 0)

		from yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment import (
			process_adjustment,
		)

		process_adjustment(adjustment.name)
		self.assertEqual(
			frappe.db.get_value("YRP Stock Valuation Adjustment", adjustment.name, "status"), "Completed"
		)
		moved_values = [
			flt(
				frappe.db.get_value(
					"YRP Stock Ledger Entry",
					{"voucher_no": grn.name, "qty": [">", 0], "is_cancelled": 0},
					"valuation_adjustment_value",
				)
			)
			for grn in grns
		]
		self.assertEqual(moved_values, [10, -10])

	def test_legacy_purchase_order_invoice_does_not_require_receipt_sle(self):
		po = _purchase_order(
			qty=2,
			warehouse=_warehouse(f"_Test_PI_Legacy_No_SLE_WH_{frappe.generate_hash(length=6)}"),
		)
		grn = _purchase_order_grn(po, qty=2)
		grn.submit()
		invoice = _purchase_invoice("Purchase Order", po.supplier, grn)

		from yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment import (
			create_purchase_invoice_adjustment,
		)

		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.find_receipt_sle",
			return_value=None,
		):
			self.assertIsNone(create_purchase_invoice_adjustment(invoice))

		self.assertFalse(
			frappe.db.exists(
				"YRP Stock Valuation Adjustment",
				{"source_doctype": invoice.doctype, "source_name": invoice.name},
			)
		)

	def test_grn_can_cancel_after_pi_valuation_reversal_completes(self):
		po = _purchase_order(
			qty=4,
			warehouse=_warehouse(f"_Test_PI_GRN_Cancel_WH_{frappe.generate_hash(length=6)}"),
			rate=25,
		)
		grn = _purchase_order_grn(po, qty=4)
		grn.submit()
		invoice = _purchase_invoice("Purchase Order", po.supplier, grn)
		invoice.allow_to_change_rate = 1
		rate_row = _editable_rate_row(invoice)
		rate_row.rate = flt(rate_row.source_rate) + 5
		invoice.save(ignore_permissions=True)
		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
		):
			invoice.submit()

		from yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment import (
			process_adjustment,
		)

		adjustment = frappe.db.get_value(
			"YRP Stock Valuation Adjustment",
			{"source_doctype": invoice.doctype, "source_name": invoice.name},
			"name",
		)
		process_adjustment(adjustment)
		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
		):
			invoice.cancel()
		reversal = frappe.db.get_value(
			"YRP Stock Valuation Adjustment",
			{"reversal_of": adjustment, "docstatus": 1},
			"name",
		)
		process_adjustment(reversal)

		grn.reload()
		grn.cancel()
		self.assertEqual(grn.docstatus, 2)
		self.assertFalse(
			frappe.db.exists(
				"YRP Stock Ledger Entry",
				{
					"voucher_type": grn.doctype,
					"voucher_no": grn.name,
					"is_cancelled": 0,
				},
			)
		)

	def test_work_order_invoice_updates_billed_qty(self):
		original_get_single_value = frappe.db.get_single_value

		def get_single_value(doctype, fieldname, *args, **kwargs):
			if doctype == "YRP Settings" and fieldname == "override_pi_approve":
				return 1
			return original_get_single_value(doctype, fieldname, *args, **kwargs)

		with patch.object(frappe.db, "get_single_value", side_effect=get_single_value):
			wo = _work_order_for_invoice(qty=3)
			grn = _work_order_grn(wo, qty=3)
			invoice = _purchase_invoice(
				"YRP Work Order",
				wo.supplier,
				grn,
				approved=True,
				use_host_projection=False,
			)
			# This is the base controller's billed-quantity contract. A host app may
			# require its own commercial projection before Work Order invoices.
			with (
				patch.object(type(invoice), "before_submit", PurchaseInvoice.before_submit),
				patch.object(type(invoice), "before_cancel", PurchaseInvoice.before_cancel),
			):
				invoice.submit()

				wo.reload()
				self.assertAlmostEqual(wo.work_order_calculated_items[0].billed_qty, 3)

				invoice.cancel()
				wo.reload()
				self.assertAlmostEqual(wo.work_order_calculated_items[0].billed_qty, 0)

	def test_purchase_order_invoice_uses_form_uom_rate_after_freight(self):
		original_get_single_value = frappe.db.get_single_value

		def get_single_value(doctype, fieldname, *args, **kwargs):
			if doctype == "YRP Stock Settings" and fieldname == "freight_allocation_method":
				return "By Quantity"
			return original_get_single_value(doctype, fieldname, *args, **kwargs)

		with patch.object(frappe.db, "get_single_value", side_effect=get_single_value):
			_item, variant = _dependent_item_variant(_ensure_uom("Piece"), _ensure_uom("Box"))
			item_variant = variant.name
			uom = _item_uom(item_variant)
			warehouse = _warehouse(f"_Test_PI_Freight_CF_{frappe.generate_hash(length=6)}")
			po = frappe.get_doc(
				{
					"doctype": "Purchase Order",
					"is_yrp_managed": 1,
					"supplier": _supplier(f"_Test PI Freight Supplier {frappe.generate_hash(length=6)}"),
					"set_warehouse": warehouse,
					**_production_group_dimensions(),
					"items": [
						{
							"item_code": item_variant,
							"qty": 2,
							"uom": uom,
							"stock_uom": uom,
							"conversion_factor": 10,
							"rate": 100,
							"table_index": 0,
							"row_index": 0,
						}
					],
				}
			)
			po.insert(ignore_permissions=True)
			po.submit()
			grn = frappe.get_doc(
				{
					"doctype": "YRP Goods Received Note",
					"supplier_document_no": "_TEST-SUP-DOC",
					"against": "Purchase Order",
					"against_id": po.name,
					"to_warehouse": warehouse,
					"supplier_address": _address(
						f"_Test PI Freight Supplier Address {frappe.generate_hash(length=6)}"
					),
					"delivery_address": _address(
						f"_Test PI Freight Delivery Address {frappe.generate_hash(length=6)}"
					),
					"freight_charges": 20,
					"items": [
						{
							"item_variant": item_variant,
							"quantity": 2,
							"uom": uom,
							"stock_uom": uom,
							"conversion_factor": 10,
							"rate": 100,
							"ref_doctype": "Purchase Order Item",
							"ref_docname": po.items[0].name,
						}
					],
				}
			)
			grn.insert(ignore_permissions=True)
			grn.submit()
			grn.reload()

			self.assertAlmostEqual(flt(grn.items[0].rate), 11, places=4)
			self.assertAlmostEqual(flt(grn.items[0].amount), 220, places=2)

			data = _fetch_grn_details([grn.name], "Purchase Order", po.supplier)
			# The PI bills the net material component only. Freight stays in the
			# submitted GRN/SLE and is not treated as supplier material rate again.
			self.assertAlmostEqual(flt(data["items"][0]["rate"]), 100, places=4)
			self.assertAlmostEqual(flt(data["items"][0]["amount"]), 200, places=2)

			invoice = _purchase_invoice("Purchase Order", po.supplier, grn)
			invoice.allow_to_change_rate = 1
			_editable_rate_row(invoice).rate = 120
			invoice.save(ignore_permissions=True)
			with patch(
				"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
			):
				invoice.submit()
			adjustment = frappe.db.get_value(
				"YRP Stock Valuation Adjustment",
				{
					"source_doctype": invoice.doctype,
					"source_name": invoice.name,
					"adjustment_type": "Purchase Invoice Rate Difference",
				},
				["name", "total_source_difference"],
				as_dict=True,
			)
			self.assertAlmostEqual(flt(adjustment.total_source_difference), 40)
			from yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment import (
				process_adjustment,
			)

			process_adjustment(adjustment.name)
			target = frappe.db.get_value(
				"YRP Stock Ledger Entry",
				{
					"voucher_no": grn.name,
					"voucher_detail_no": grn.items[0].name,
					"qty": [">", 0],
					"is_cancelled": 0,
				},
				["rate", "valuation_adjustment_value"],
				as_dict=True,
			)
			self.assertAlmostEqual(flt(target.rate), 11)
			self.assertAlmostEqual(flt(target.valuation_adjustment_value), 40)
			current_rate = frappe.db.get_value(
				"YRP Goods Received Note Item",
				grn.items[0].name,
				"current_valuation_rate",
			)
			self.assertAlmostEqual(flt(current_rate), 13)


class TestWorkOrderCloseBypass(FrappeTestCase):
	OPEN_STATUS = {"all_closed": False, "open_work_orders": ["WO-OPEN"], "close_request_wos": []}

	def approve_open_invoice(self, roles):
		module = "yrp.yrp.doctype.yrp_purchase_invoice.yrp_purchase_invoice"
		doc = frappe._dict(name="PI-1", docstatus=0, against="YRP Work Order", senior_merch_approved_by=None)
		doc.append = lambda *args: None
		doc.save = lambda **kwargs: None
		with (
			patch.object(frappe, "get_doc", return_value=doc),
			patch.object(frappe, "get_roles", return_value=roles),
			patch(f"{module}.get_merch_roles", return_value="merch_manager"),
			patch(f"{module}._override_pi_approve", return_value=False),
			patch(f"{module}.check_all_wo_closed", return_value=self.OPEN_STATUS),
		):
			return frappe.get_attr(f"{module}.approve_invoice")("PI-1")

	def test_system_manager_approves_with_open_work_order(self):
		self.assertEqual(self.approve_open_invoice(["Merch Manager", "System Manager"]), "Approved")

	def test_other_approver_is_blocked_by_open_work_order(self):
		with self.assertRaisesRegex(
			frappe.ValidationError, "Cannot approve before closing all Work Orders: WO-OPEN"
		):
			self.approve_open_invoice(["Merch Manager"])

	def test_system_manager_submits_approved_invoice_with_open_work_order(self):
		module = "yrp.yrp.doctype.yrp_purchase_invoice.yrp_purchase_invoice"
		doc = frappe._dict(grn=[1], items=[1], against="YRP Work Order", approved_by="a@b.c")
		doc.get = lambda key: doc[key]
		for roles, blocked in ((["System Manager"], False), (["Merch Manager"], True)):
			with (
				self.subTest(roles=roles),
				patch.object(frappe, "get_roles", return_value=roles),
				patch(f"{module}._override_pi_approve", return_value=False),
				patch(f"{module}.check_all_wo_closed", return_value=self.OPEN_STATUS),
				patch(f"{module}.update_wo_billed_qty") as update_billed,
			):
				if blocked:
					with self.assertRaisesRegex(frappe.ValidationError, "All Work Orders must be closed"):
						PurchaseInvoice.before_submit(doc)
				else:
					PurchaseInvoice.before_submit(doc)
					update_billed.assert_called_once_with(doc)

	def test_invoice_approved_by_system_manager_submits_with_open_work_order(self):
		module = "yrp.yrp.doctype.yrp_purchase_invoice.yrp_purchase_invoice"
		approver_roles = {"sm@example.com": ["System Manager"], "mm@example.com": ["Merch Manager"]}
		for approved_by, blocked in (("sm@example.com", False), ("mm@example.com", True), (None, True)):
			doc = frappe._dict(grn=[1], items=[1], against="YRP Work Order", approved_by=approved_by)
			doc.get = lambda key, doc=doc: doc[key]
			with (
				self.subTest(approved_by=approved_by),
				patch.object(
					frappe,
					"get_roles",
					side_effect=lambda user=None: approver_roles.get(user, ["Accounts User"]),
				),
				patch(f"{module}._override_pi_approve", return_value=False),
				patch(f"{module}.check_all_wo_closed", return_value=self.OPEN_STATUS),
				patch(f"{module}.update_wo_billed_qty") as update_billed,
			):
				if not blocked:
					PurchaseInvoice.before_submit(doc)
					update_billed.assert_called_once_with(doc)
				elif approved_by:
					with self.assertRaisesRegex(frappe.ValidationError, "All Work Orders must be closed"):
						PurchaseInvoice.before_submit(doc)
				else:
					with self.assertRaisesRegex(frappe.ValidationError, "Invoice is not approved"):
						PurchaseInvoice.before_submit(doc)
