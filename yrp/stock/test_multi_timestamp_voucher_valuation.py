import json

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import flt

from yrp.stock.dimensions import get_dimension_fieldnames, get_stock_dimensions, get_valuation_dimensions
from yrp.stock.stock_ledger import UpdateEntriesAfter, get_previous_sle, make_sl_entries
from yrp.stock.utils import get_combine_datetime
from yrp.yrp.doctype.yrp_item.yrp_item import get_parent_item


def _pick_item_and_uom():
	row = frappe.db.sql(
		"""
		SELECT iv.name
		FROM `tabItem` iv
		INNER JOIN `tabItem` p ON p.name = COALESCE(NULLIF(iv.variant_of, ''), iv.name)
		WHERE p.is_stock_item = 1
		  AND (COALESCE(iv.variant_of, '') != '' OR COALESCE(iv.has_variants, 0) = 0)
		ORDER BY iv.creation
		LIMIT 1
		"""
	)
	if not row:
		frappe.throw("No stock item available for multi-timestamp valuation tests.")
	item = row[0][0]
	uom = frappe.db.get_value("Item", get_parent_item(item), "stock_uom") or "Piece"
	return item, uom


def _pick_dimensions():
	dims = {}
	for dim in get_stock_dimensions():
		fn = dim["fieldname"]
		val = None
		if fn == "received_type":
			val = frappe.db.get_single_value("YRP Stock Settings", "default_received_type")
		val = val or frappe.db.get_value(dim["dimension_doctype"], {}, "name")
		if val:
			dims[fn] = val
	return dims


class TestMultiTimestampVoucherValuation(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		savepoint = f"mt_voucher_{frappe.generate_hash(length=8)}"
		frappe.db.savepoint(savepoint)
		self.addCleanup(lambda: frappe.db.rollback(save_point=savepoint))
		self.item, self.uom = _pick_item_and_uom()
		self.dims = _pick_dimensions()
		self.warehouse = (
			frappe.get_doc(
				{
					"doctype": "Warehouse",
					"warehouse_name": f"_Test MT Voucher {frappe.generate_hash(length=8)}",
					"company": frappe.db.get_value("Company", {}, "name"),
				}
			)
			.insert(ignore_permissions=True)
			.name
		)
		self.posting_date = "2026-12-20"

	def _ensure_voucher(self, voucher_no, voucher_type="YRP Stock Entry"):
		if not frappe.db.exists(voucher_type, voucher_no):
			doc = frappe.get_doc(
				{
					"doctype": voucher_type,
					"name": voucher_no,
					"purpose": "Material Issue",
					"posting_date": self.posting_date,
					"posting_time": "10:00:00",
				}
			)
			doc.db_insert()
		return voucher_no

	def _sle_row(self, voucher_no, qty, rate, posting_time, *, voucher_type="YRP Stock Entry"):
		self._ensure_voucher(voucher_no, voucher_type)
		return {
			"item": self.item,
			"warehouse": self.warehouse,
			"uom": self.uom,
			"voucher_type": voucher_type,
			"voucher_no": voucher_no,
			"posting_date": self.posting_date,
			"posting_time": posting_time,
			"qty": qty,
			"rate": rate if qty > 0 else 0,
			"outgoing_rate": rate if qty < 0 else 0,
			"is_cancelled": 0,
			**self.dims,
		}

	def _bucket_sles(self):
		filters = {"item": self.item, "warehouse": self.warehouse, "is_cancelled": 0, **self.dims}
		return frappe.get_all(
			"YRP Stock Ledger Entry",
			filters=filters,
			fields=[
				"name",
				"voucher_type",
				"voucher_no",
				"posting_datetime",
				"qty",
				"rate",
				"outgoing_rate",
				"qty_after_transaction",
				"valuation_rate",
				"stock_value",
				"stock_value_difference",
				"stock_queue",
			],
			order_by="posting_datetime asc, creation asc, name asc",
		)

	def _assert_bucket_invariants(self, sles):
		for sle in sles:
			queue = json.loads(sle.stock_queue or "[]")
			q_qty = sum(flt(layer[0]) for layer in queue)
			q_val = sum(flt(layer[0]) * flt(layer[1]) for layer in queue)
			self.assertAlmostEqual(
				q_qty,
				flt(sle.qty_after_transaction),
				places=4,
				msg=f"SLE {sle.name} ({sle.voucher_no}): queue qty {q_qty} != qty_after_transaction {sle.qty_after_transaction}",
			)
			self.assertAlmostEqual(
				q_val,
				flt(sle.stock_value),
				places=4,
				msg=f"SLE {sle.name} ({sle.voucher_no}): queue value {q_val} != stock_value {sle.stock_value}",
			)

	def test_same_voucher_two_timestamps_single_rate(self):
		make_sl_entries([self._sle_row("MT-SEED-1", 10, 20, "10:00:00")], force_inline=True)
		make_sl_entries([self._sle_row("MT-VCH-1", -4, 20, "10:01:00")], force_inline=True)
		make_sl_entries([self._sle_row("MT-VCH-1", -6, 20, "10:02:00")], force_inline=True)

		sles = self._bucket_sles()
		self.assertEqual(len(sles), 3)
		self._assert_bucket_invariants(sles)
		self.assertAlmostEqual(flt(sles[1].stock_value), 120.0, places=4)
		self.assertAlmostEqual(flt(sles[1].stock_value_difference), -80.0, places=4)
		self.assertAlmostEqual(flt(sles[2].qty_after_transaction), 0.0, places=4)
		self.assertAlmostEqual(flt(sles[2].stock_value), 0.0, places=4)
		self.assertAlmostEqual(flt(sles[2].stock_value_difference), -120.0, places=4)
		self.assertEqual(json.loads(sles[2].stock_queue or "[]"), [])

	def test_same_voucher_two_timestamps_two_fifo_rates(self):
		make_sl_entries([self._sle_row("MT-SEED-A", 4, 10, "10:00:00")], force_inline=True)
		make_sl_entries([self._sle_row("MT-SEED-B", 6, 30, "10:00:10")], force_inline=True)
		make_sl_entries([self._sle_row("MT-VCH-2", -4, 0, "10:01:00")], force_inline=True)
		make_sl_entries([self._sle_row("MT-VCH-2", -4, 0, "10:02:00")], force_inline=True)
		make_sl_entries([self._sle_row("MT-VCH-2", -2, 0, "10:03:00")], force_inline=True)

		sles = self._bucket_sles()
		self.assertEqual(len(sles), 5)
		self._assert_bucket_invariants(sles)
		# First issue consumes 4 @ 10
		self.assertAlmostEqual(flt(sles[2].stock_value_difference), -40.0, places=4)
		self.assertAlmostEqual(flt(sles[2].stock_value), 180.0, places=4)
		self.assertEqual(json.loads(sles[2].stock_queue), [[6.0, 30.0]])
		# Second issue consumes 4 @ 30 (must NOT rewind to 4 @ 10!)
		self.assertAlmostEqual(flt(sles[3].stock_value_difference), -120.0, places=4)
		self.assertAlmostEqual(flt(sles[3].stock_value), 60.0, places=4)
		self.assertEqual(json.loads(sles[3].stock_queue), [[2.0, 30.0]])
		# Third issue consumes remaining 2 @ 30
		self.assertAlmostEqual(flt(sles[4].stock_value_difference), -60.0, places=4)
		self.assertAlmostEqual(flt(sles[4].stock_value), 0.0, places=4)
		self.assertAlmostEqual(flt(sles[4].qty_after_transaction), 0.0, places=4)
		self.assertEqual(json.loads(sles[4].stock_queue), [])

	def test_same_voucher_two_timestamps_incoming_two_fifo_rates(self):
		make_sl_entries([self._sle_row("MT-IN-1", 4, 10, "10:01:00")], force_inline=True)
		make_sl_entries([self._sle_row("MT-IN-1", 6, 30, "10:02:00")], force_inline=True)

		sles = self._bucket_sles()
		self.assertEqual(len(sles), 2)
		self._assert_bucket_invariants(sles)
		self.assertAlmostEqual(flt(sles[1].qty_after_transaction), 10.0, places=4)
		self.assertAlmostEqual(flt(sles[1].stock_value), 220.0, places=4)
		self.assertAlmostEqual(flt(sles[1].valuation_rate), 22.0, places=4)
		self.assertEqual(json.loads(sles[1].stock_queue), [[4.0, 10.0], [6.0, 30.0]])

	def test_get_previous_sle_callers_and_sle_id_guard(self):
		make_sl_entries([self._sle_row("MT-GUARD-0", 10, 15, "10:00:00")], force_inline=True)
		make_sl_entries([self._sle_row("MT-GUARD-1", -4, 15, "10:01:00")], force_inline=True)
		sles = self._bucket_sles()
		sle0, sle1 = sles[0], sles[1]

		val_dims = get_valuation_dimensions()
		# strictly_before=True includes earlier SLE of same voucher_no
		prev = get_previous_sle(
			{
				"item": self.item,
				"warehouse": self.warehouse,
				"posting_datetime": get_combine_datetime(self.posting_date, "10:02:00"),
				"voucher_no": "MT-GUARD-1",
				**self.dims,
			},
			dim_fields=val_dims,
			strictly_before=True,
		)
		self.assertEqual(prev.name, sle1.name)

		# sle_id prevents self-match even if posting_dt > sle.posting_datetime (legacy truncated timestamp)
		prev_excl_self = get_previous_sle(
			{
				"item": self.item,
				"warehouse": self.warehouse,
				"posting_datetime": get_combine_datetime(self.posting_date, "10:02:00"),
				"voucher_no": "MT-GUARD-1",
				"sle_id": sle1.name,
				**self.dims,
			},
			dim_fields=val_dims,
			strictly_before=True,
		)
		self.assertEqual(prev_excl_self.name, sle0.name)

		# strictly_before=False retains inclusive voucher_no exclusion semantics
		prev_inclusive = get_previous_sle(
			{
				"item": self.item,
				"warehouse": self.warehouse,
				"posting_datetime": get_combine_datetime(self.posting_date, "10:01:00"),
				"voucher_no": "MT-GUARD-1",
				**self.dims,
			},
			dim_fields=get_dimension_fieldnames(),
			strictly_before=False,
		)
		self.assertEqual(prev_inclusive.name, sle0.name)

		# _get_previous_sle_current matches strictly_before=True
		engine = UpdateEntriesAfter(
			{
				"item": self.item,
				"warehouse": self.warehouse,
				"posting_date": self.posting_date,
				"posting_time": "10:02:00",
				"voucher_no": "MT-GUARD-1",
				**self.dims,
			},
			current_read=True,
		)
		curr = engine._get_previous_sle_current(get_combine_datetime(self.posting_date, "10:02:00"))
		self.assertEqual(curr.name, sle1.name)

	def test_cancel_multi_timestamp_voucher_restores_bucket(self):
		make_sl_entries([self._sle_row("MT-CAN-SEED", 4, 10, "10:00:00")], force_inline=True)
		make_sl_entries([self._sle_row("MT-CAN-SEED-2", 6, 30, "10:00:10")], force_inline=True)
		row1 = self._sle_row("MT-CAN-VCH", -4, 0, "10:01:00")
		row2 = self._sle_row("MT-CAN-VCH", -3, 0, "10:02:00")
		make_sl_entries([row1], force_inline=True)
		make_sl_entries([row2], force_inline=True)
		make_sl_entries([self._sle_row("MT-CAN-AFTER", -2, 0, "10:03:00")], force_inline=True)

		# Cancel the multi-timestamp voucher
		make_sl_entries(
			[
				{**row1, "qty": 4},
				{**row2, "qty": 3},
			],
			cancel=True,
			force_inline=True,
		)

		sles = self._bucket_sles()
		self.assertEqual([s.voucher_no for s in sles], ["MT-CAN-SEED", "MT-CAN-SEED-2", "MT-CAN-AFTER"])
		self._assert_bucket_invariants(sles)
		# After cancelling MT-CAN-VCH, MT-CAN-AFTER consumes 2 @ 10, leaving 2 @ 10 + 6 @ 30 = 200
		self.assertAlmostEqual(flt(sles[2].stock_value_difference), -20.0, places=4)
		self.assertAlmostEqual(flt(sles[2].stock_value), 200.0, places=4)
		self.assertAlmostEqual(flt(sles[2].qty_after_transaction), 8.0, places=4)

