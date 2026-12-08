"""Tests for the GRN excess-allowance feature.

PO side: Item.po_excess_allowed_percentage controls the max qty receivable on
GRN against Purchase Order, calculated as ordered_qty * (1 + pct/100).

WO side: Process.wo_excess_allowed_percentage controls the max qty receivable
on GRN against Work Order (per receivable line), using the source WO's process.
"""

from unittest.mock import Mock, patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt

from yrp.yrp.doctype.yrp_delivery_challan.test_internal_unit_transfer import _make_wo
from yrp.yrp.doctype.yrp_goods_received_note.test_purchase_order_grn import (
	_default_received_type,
	_process,
	_purchase_order,
	_purchase_order_grn,
	_supplier,
	_supplier_warehouse,
	_warehouse,
)
from yrp.yrp.doctype.yrp_goods_received_note.yrp_goods_received_note import (
	GoodsReceivedNote,
	_pending_correction_receivable_rows,
	get_purchase_order_defaults,
	get_work_order_defaults,
)
from yrp.yrp.doctype.yrp_item.yrp_item import get_parent_item


def _wo_grn(wo, from_wh, to_wh, item_variant, uom, qty):
	from frappe.utils import nowdate, nowtime

	receivable = wo.receivables[0]
	grn = frappe.get_doc(
		{
			"doctype": "YRP Goods Received Note",
			"against": "YRP Work Order",
			"against_id": wo.name,
			"supplier_document_no": "_TEST-SUP-DOC",
			"posting_date": nowdate(),
			"posting_time": nowtime(),
			"supplier": wo.supplier,
			"delivery_location": wo.delivery_location,
			"supplier_address": wo.supplier_address,
			"delivery_address": wo.delivery_address,
			"from_warehouse": from_wh,
			"to_warehouse": to_wh,
			"process_name": wo.process_name,
			"item": wo.item,
			"items": [
				{
					"item_variant": item_variant,
					"quantity": qty,
					"uom": uom,
					"stock_uom": uom,
					"conversion_factor": 1,
					"rate": 12,
					"ref_doctype": "YRP Work Order Receivables",
					"ref_docname": receivable.name,
					"table_index": 0,
					"row_index": "0",
				}
			],
		}
	)
	grn.insert(ignore_permissions=True)
	return grn


def _set_po_excess(item_variant, pct):
	parent_item = get_parent_item(item_variant)
	frappe.db.set_value("Item", parent_item, "po_excess_allowed_percentage", pct)
	frappe.clear_cache(doctype="Item")


def _set_wo_excess(process_name, pct):
	frappe.db.set_value("YRP Process", process_name, "wo_excess_allowed_percentage", pct)
	frappe.clear_cache(doctype="YRP Process")


def _set_delivered(wo, delivered_qty):
	deliverable = wo.deliverables[0]
	deliverable.db_set("pending_quantity", flt(deliverable.qty) - delivered_qty, update_modified=False)


def _wo_with_delivery(ordered_qty, delivered_qty, pct):
	sender = _supplier(f"_T_Excess_WO_Sup_{frappe.generate_hash(length=6)}")
	frappe.db.set_value("Supplier", sender, "is_company_location", 0)
	receiver = _supplier(f"_T_Excess_WO_Loc_{frappe.generate_hash(length=6)}")
	wo, from_wh, to_wh, iv, uom = _make_wo(sender, receiver, qty=ordered_qty)
	_set_wo_excess(wo.process_name, pct)
	_set_delivered(wo, delivered_qty)
	return wo, from_wh, to_wh, iv, uom


def _first_value_detail(defaults):
	for group in defaults.get("item_details") or []:
		for item in group.get("items") or []:
			for detail in (item.get("values") or {}).values():
				return detail
	return {}


class TestGRNExcessAllowance(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		_default_received_type()

	# ---------- PO side ----------

	def test_01_po_strict_when_pct_zero(self):
		warehouse = _warehouse(f"_T_Excess_POZero_{frappe.generate_hash(length=6)}")
		po = _purchase_order(qty=10, warehouse=warehouse)
		_set_po_excess(po.items[0].item_code, 0)
		grn = _purchase_order_grn(po, qty=11)
		with self.assertRaisesRegex(frappe.ValidationError, "exceeds allowance"):
			grn.submit()

	def test_02_po_within_allowance_succeeds(self):
		warehouse = _warehouse(f"_T_Excess_POIn_{frappe.generate_hash(length=6)}")
		po = _purchase_order(qty=100, warehouse=warehouse)
		_set_po_excess(po.items[0].item_code, 25)
		grn = _purchase_order_grn(po, qty=125)
		grn.submit()
		self.assertEqual(grn.docstatus, 1)

	def test_03_po_beyond_allowance_blocked(self):
		warehouse = _warehouse(f"_T_Excess_POOut_{frappe.generate_hash(length=6)}")
		po = _purchase_order(qty=100, warehouse=warehouse)
		_set_po_excess(po.items[0].item_code, 25)
		grn = _purchase_order_grn(po, qty=126)
		with self.assertRaisesRegex(frappe.ValidationError, "exceeds allowance"):
			grn.submit()

	def test_04_po_excess_consumes_across_multiple_grns(self):
		"""Two GRNs against same PO. ordered=100, pct=25, allowance=125 total.
		First GRN of 100 leaves pending=0. Second GRN of 25 is exactly at limit
		(still within allowance). A third GRN of 1 would exceed."""
		warehouse = _warehouse(f"_T_Excess_POMulti_{frappe.generate_hash(length=6)}")
		po = _purchase_order(qty=100, warehouse=warehouse)
		_set_po_excess(po.items[0].item_code, 25)

		grn_a = _purchase_order_grn(po, qty=100)
		grn_a.submit()

		po.reload()
		# Pending is now 0 but the allowance still permits 25 more
		grn_b = _purchase_order_grn(po, qty=25)
		grn_b.submit()
		self.assertEqual(grn_b.docstatus, 1)

		po.reload()
		# Excess driven pending_quantity to -25 — verify it's NOT clamped
		self.assertAlmostEqual(flt(po.items[0].pending_quantity), -25, places=4)
		self.assertAlmostEqual(flt(po.items[0].received_qty), 125, places=4)

		# Third receipt of 1 must fail — allowance fully consumed
		grn_c = _purchase_order_grn(po, qty=1)
		with self.assertRaisesRegex(frappe.ValidationError, "exceeds allowance"):
			grn_c.submit()

	# ---------- WO side ----------

	def test_05_wo_within_allowance_succeeds(self):
		sender = _supplier(f"_T_Excess_WO_Sup_{frappe.generate_hash(length=6)}")
		frappe.db.set_value("Supplier", sender, "is_company_location", 0)
		receiver = _supplier(f"_T_Excess_WO_Loc_{frappe.generate_hash(length=6)}")
		wo, from_wh, to_wh, iv, uom = _make_wo(sender, receiver, qty=100)
		_set_wo_excess(wo.process_name, 25)
		_set_delivered(wo, 100)
		grn = _wo_grn(wo, from_wh, to_wh, iv, uom, qty=125)
		grn.submit()
		self.assertEqual(grn.docstatus, 1)

	def test_06_wo_beyond_allowance_blocked(self):
		sender = _supplier(f"_T_Excess_WO_Sup_{frappe.generate_hash(length=6)}")
		frappe.db.set_value("Supplier", sender, "is_company_location", 0)
		receiver = _supplier(f"_T_Excess_WO_Loc_{frappe.generate_hash(length=6)}")
		wo, from_wh, to_wh, iv, uom = _make_wo(sender, receiver, qty=100)
		_set_wo_excess(wo.process_name, 25)
		_set_delivered(wo, 100)
		grn = _wo_grn(wo, from_wh, to_wh, iv, uom, qty=126)
		with self.assertRaisesRegex(frappe.ValidationError, "exceeds allowance"):
			grn.submit()

	def test_07_wo_strict_when_pct_zero(self):
		sender = _supplier(f"_T_Excess_WO_Sup_{frappe.generate_hash(length=6)}")
		frappe.db.set_value("Supplier", sender, "is_company_location", 0)
		receiver = _supplier(f"_T_Excess_WO_Loc_{frappe.generate_hash(length=6)}")
		wo, from_wh, to_wh, iv, uom = _make_wo(sender, receiver, qty=10)
		_set_wo_excess(wo.process_name, 0)
		_set_delivered(wo, 10)
		grn = _wo_grn(wo, from_wh, to_wh, iv, uom, qty=11)
		with self.assertRaisesRegex(frappe.ValidationError, "exceeds allowance"):
			grn.submit()

	def test_08_po_defaults_expose_allowed_quantity_for_ui_max(self):
		warehouse = _warehouse(f"_T_Excess_POUI_{frappe.generate_hash(length=6)}")
		po = _purchase_order(qty=100, warehouse=warehouse)
		_set_po_excess(po.items[0].item_code, 25)

		defaults = get_purchase_order_defaults(po.name)
		row = defaults["items"][0]
		detail = _first_value_detail(defaults)

		self.assertAlmostEqual(flt(row["quantity"]), 0, places=4)
		self.assertAlmostEqual(flt(row["pending_quantity"]), 100, places=4)
		self.assertAlmostEqual(flt(row["max_receivable_quantity"]), 125, places=4)
		self.assertAlmostEqual(flt(detail["qty"]), 0, places=4)
		self.assertAlmostEqual(flt(detail["max_receivable_quantity"]), 125, places=4)

	def test_09_po_defaults_keep_row_for_remaining_excess_after_pending_zero(self):
		warehouse = _warehouse(f"_T_Excess_POUIZero_{frappe.generate_hash(length=6)}")
		po = _purchase_order(qty=100, warehouse=warehouse)
		_set_po_excess(po.items[0].item_code, 25)
		grn = _purchase_order_grn(po, qty=100)
		grn.submit()

		defaults = get_purchase_order_defaults(po.name)
		row = defaults["items"][0]
		detail = _first_value_detail(defaults)

		self.assertAlmostEqual(flt(row["quantity"]), 0, places=4)
		self.assertAlmostEqual(flt(row["pending_quantity"]), 0, places=4)
		self.assertAlmostEqual(flt(row["max_receivable_quantity"]), 25, places=4)
		self.assertAlmostEqual(flt(detail["qty"]), 0, places=4)
		self.assertAlmostEqual(flt(detail["max_receivable_quantity"]), 25, places=4)

	def test_10_wo_defaults_keep_row_for_remaining_excess_after_pending_zero(self):
		sender = _supplier(f"_T_Excess_WO_Sup_{frappe.generate_hash(length=6)}")
		frappe.db.set_value("Supplier", sender, "is_company_location", 0)
		receiver = _supplier(f"_T_Excess_WO_Loc_{frappe.generate_hash(length=6)}")
		wo, from_wh, to_wh, iv, uom = _make_wo(sender, receiver, qty=100)
		_set_wo_excess(wo.process_name, 25)
		_set_delivered(wo, 100)
		grn = _wo_grn(wo, from_wh, to_wh, iv, uom, qty=100)
		grn.submit()

		defaults = get_work_order_defaults(wo.name)
		row = defaults["items"][0]
		detail = _first_value_detail(defaults)

		self.assertAlmostEqual(flt(row["quantity"]), 0, places=4)
		self.assertAlmostEqual(flt(row["pending_quantity"]), 0, places=4)
		self.assertAlmostEqual(flt(row["max_receivable_quantity"]), 25, places=4)
		self.assertAlmostEqual(flt(detail["qty"]), 0, places=4)
		self.assertAlmostEqual(flt(detail["max_receivable_quantity"]), 25, places=4)

	# ---------- WO side: delivered qty is the base ----------

	def test_11_wo_delivered_above_ordered_is_the_base(self):
		wo, from_wh, to_wh, iv, uom = _wo_with_delivery(206, 208, 0)
		grn = _wo_grn(wo, from_wh, to_wh, iv, uom, qty=209)
		with self.assertRaisesRegex(frappe.ValidationError, r"allowance 208\.0 .*delivered 208\.0"):
			grn.submit()
		grn = _wo_grn(wo, from_wh, to_wh, iv, uom, qty=208)
		grn.submit()
		self.assertEqual(grn.docstatus, 1)

	def test_12_wo_delivered_below_ordered_caps_at_delivered(self):
		wo, from_wh, to_wh, iv, uom = _wo_with_delivery(100, 80, 0)
		grn = _wo_grn(wo, from_wh, to_wh, iv, uom, qty=81)
		with self.assertRaisesRegex(frappe.ValidationError, "delivered 80"):
			grn.submit()
		grn = _wo_grn(wo, from_wh, to_wh, iv, uom, qty=80)
		grn.submit()
		self.assertEqual(grn.docstatus, 1)

	def test_13_wo_without_matching_deliverable_uses_ordered(self):
		wo, from_wh, to_wh, iv, uom = _wo_with_delivery(100, 0, 0)
		wo.deliverables[0].db_set("item_variant", "_T_Other_Variant", update_modified=False)
		grn = _wo_grn(wo, from_wh, to_wh, iv, uom, qty=101)
		with self.assertRaisesRegex(frappe.ValidationError, "ordered 100"):
			grn.submit()
		grn = _wo_grn(wo, from_wh, to_wh, iv, uom, qty=100)
		grn.submit()
		self.assertEqual(grn.docstatus, 1)

	def test_14_wo_defaults_max_uses_delivered(self):
		wo, _from_wh, _to_wh, _iv, _uom = _wo_with_delivery(206, 208, 0)
		defaults = get_work_order_defaults(wo.name)
		self.assertAlmostEqual(flt(defaults["items"][0]["max_receivable_quantity"]), 208, places=4)
		self.assertAlmostEqual(flt(_first_value_detail(defaults)["max_receivable_quantity"]), 208, places=4)

	def test_15_correction_allowance_uses_correction_delivered(self):
		receivable = frappe._dict(name="CORR-REC", item_variant="V", qty=50, pending_quantity=50)
		deliverable = frappe._dict(item_variant="V", qty=50, pending_quantity=-2)
		correction = frappe._dict(work_order="WO-1", receivables=[receivable], deliverables=[deliverable])
		for quantity, passes in ((52, True), (53, False)):
			with self.subTest(quantity=quantity):
				row = frappe._dict(idx=1, item_variant="V", quantity=quantity, work_order_correction="CORR-1")
				document = Mock(against_id="WO-1")
				document.get.return_value = [row]
				with patch.object(frappe, "get_doc", return_value=correction):
					if passes:
						GoodsReceivedNote.validate_against_correction_pending(document, 0)
						self.assertEqual(row.max_receivable_quantity, 52)
					else:
						with self.assertRaisesRegex(frappe.ValidationError, "delivered 52"):
							GoodsReceivedNote.validate_against_correction_pending(document, 0)

	def test_16_correction_draft_rows_max_uses_correction_delivered(self):
		receivable = frappe._dict(name="CORR-REC", item_variant="V", qty=50, pending_quantity=50, uom="Nos")
		deliverable = frappe._dict(item_variant="V", qty=50, pending_quantity=-2)
		correction = frappe._dict(receivables=[receivable], deliverables=[deliverable])
		with (
			patch.object(frappe, "get_all", return_value=["CORR-1"]),
			patch.object(frappe, "get_doc", return_value=correction),
			patch(f"{GoodsReceivedNote.__module__}._wo_excess_percentage", return_value=0),
		):
			rows = _pending_correction_receivable_rows(frappe._dict(name="WO-1"))
		self.assertEqual(rows[0]["max_receivable_quantity"], 52)
