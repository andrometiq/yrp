import os
import random
import signal
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, cint, flt, now_datetime, nowdate

from yrp.stock.dimensions import get_dimension_fieldnames
from yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.test_yrp_stock_valuation_adjustment import (
	_stock_context,
	_stock_entry,
	_warehouse,
)
from yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment import (
	_complete_adjustment,
	_hash_key,
	_replay_target_bucket,
	_sva_lock_name,
	create_adjustment,
	create_reversal,
	process_adjustment,
	recover_stalled_adjustments,
	register_production_links,
	retry_adjustment,
)

BENCH_SITES_DIR = os.path.abspath(os.path.join(frappe.get_app_path("yrp"), "..", "..", "..", "sites"))
PYTHON_BIN = sys.executable


def _sle_for(voucher_no, *, incoming=True, warehouse=None):
	filters = {
		"voucher_no": voucher_no,
		"is_cancelled": 0,
		"qty": [">", 0] if incoming else ["<", 0],
	}
	if warehouse:
		filters["warehouse"] = warehouse
	return frappe.db.get_value(
		"YRP Stock Ledger Entry",
		filters,
		["name", "item", "warehouse", "qty", "rate", "stock_value_difference", "valuation_adjustment_value"],
		as_dict=True,
	)


_FOREIGN_SVAS = set()


def _ignore_existing_svas():
	"""Leave adjustments that were on the site before this test alone."""
	_FOREIGN_SVAS.clear()
	_FOREIGN_SVAS.update(
		frappe.get_all(
			"YRP Stock Valuation Adjustment",
			filters={"docstatus": 1, "status": ["in", ["Queued", "Calculating", "Applying"]]},
			pluck="name",
		)
	)


def _run_all_pending_svas(limit=40):
	ran = []
	for _ in range(limit):
		pending = frappe.get_all(
			"YRP Stock Valuation Adjustment",
			filters={"docstatus": 1, "status": ["in", ["Queued", "Calculating", "Applying"]]},
			pluck="name",
			order_by="creation asc, name asc",
		)
		pending = [name for name in pending if name not in _FOREIGN_SVAS]
		if not pending:
			break
		for name in pending:
			frappe.db.commit()
			process_adjustment(name)
			if name not in ran:
				ran.append(name)
	return ran


def _bucket_snapshot(warehouses):
	"""Return {(item, warehouse, dims_tuple): (qty, value)} and grand total across active SLEs."""
	dim_fields = get_dimension_fieldnames()
	rows = frappe.get_all(
		"YRP Stock Ledger Entry",
		filters={"warehouse": ["in", list(warehouses)], "is_cancelled": 0},
		fields=["item", "warehouse", "qty", "stock_value_difference", *dim_fields],
	)
	buckets = {}
	total_val = 0.0
	for r in rows:
		key = (r.item, r.warehouse, tuple(r.get(f) or "" for f in dim_fields))
		q, v = buckets.get(key, (0.0, 0.0))
		q = flt(q + flt(r.qty), 6)
		v = flt(v + flt(r.stock_value_difference), 6)
		buckets[key] = (q, v)
		total_val = flt(total_val + flt(r.stock_value_difference), 6)
	# Normalize warehouse names to slot index when comparing with an independent clean build.
	return buckets, total_val


def _snapshot_by_slot(slot_map):
	"""Return {(item, slot_name, dims_tuple): (qty, value)} and grand total."""
	wh_to_slot = {wh: slot for slot, wh in slot_map.items()}
	raw, total = _bucket_snapshot(list(wh_to_slot.keys()))
	mapped = {}
	for (item, wh, dims), val in raw.items():
		mapped[(item, wh_to_slot[wh], dims)] = val
	return mapped, total


def _assert_oracle_equal(test_case, actual_snap, actual_total, oracle_snap, oracle_total, *, delta=0.01, msg=""):
	all_keys = set(actual_snap) | set(oracle_snap)
	for key in sorted(all_keys):
		aq, av = actual_snap.get(key, (0.0, 0.0))
		oq, ov = oracle_snap.get(key, (0.0, 0.0))
		test_case.assertAlmostEqual(aq, oq, delta=0.0001, msg=f"{msg} qty mismatch at {key}: actual={aq} oracle={oq}")
		test_case.assertAlmostEqual(av, ov, delta=delta, msg=f"{msg} value mismatch at {key}: actual={av} oracle={ov}")
	test_case.assertAlmostEqual(
		actual_total, oracle_total, delta=delta, msg=f"{msg} total mismatch: actual={actual_total} oracle={oracle_total}"
	)


def _create_sva(receipt_doc, diff, *, apply=True, key_suffix=""):
	sle = _sle_for(receipt_doc.name, incoming=True)
	qty = flt(sle.qty)
	old_rate = flt(sle.rate)
	new_rate = old_rate + flt(diff) / qty
	sva = create_adjustment(
		adjustment_type="Work Order Excess Usage",
		source_doctype=receipt_doc.doctype,
		source_name=receipt_doc.name,
		effective_date=receipt_doc.posting_date,
		allocations=[
			{
				"source_row": "row-1",
				"target_sle": sle.name,
				"item": sle.item,
				"quantity": qty,
				"old_rate": old_rate,
				"new_rate": new_rate,
				"difference": diff,
				"allocation_weight": qty,
			}
		],
		idempotency_key=f"delta-test:{receipt_doc.name}:{diff}:{key_suffix}",
	)
	if apply and sva:
		frappe.db.commit()
		process_adjustment(sva)
	elif sva:
		frappe.db.commit()
	return sva, sle.name


class TestCancelValuationDelta(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.item, cls.uom, cls.dimensions = _stock_context()

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		_ignore_existing_svas()
		self.addCleanup(frappe.set_user, "Administrator")
		real_rollback = frappe.db.rollback

		def _cleanup_rollback():
			real_rollback()

		self.addCleanup(_cleanup_rollback)
		frappe.db.savepoint("test_delta_commit")

		def _fake_commit():
			frappe.db.savepoint("test_delta_commit")

		def _fake_rollback(save_point=None, **kwargs):
			if save_point:
				return real_rollback(save_point=save_point, **kwargs)
			return real_rollback(save_point="test_delta_commit")

		for p in (
			patch(
				"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.is_stock_adjustment_enabled",
				return_value=True,
			),
			patch(
				"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
			),
			patch.object(frappe.db, "commit", side_effect=_fake_commit),
			patch.object(frappe.db, "rollback", side_effect=_fake_rollback),
		):
			p.start()
			self.addCleanup(p.stop)

	def _se(self, purpose, qty, rate, *, from_wh=None, to_wh=None, posting_time="09:00:00"):
		return _stock_entry(
			self.item,
			self.uom,
			self.dimensions,
			purpose,
			qty,
			rate,
			from_warehouse=from_wh,
			to_warehouse=to_wh,
			posting_time=posting_time,
		)

	# ------------------------------------------------------------------
	# 1. Review Case 1A: outgoing cancel shifts sibling transfer onto SVA layer
	# ------------------------------------------------------------------
	def test_review_case_1a_outgoing_cancel_shifts_sibling_transfer_onto_sva_layer(self):
		def build(*, include_out1):
			slots = {"W1": _warehouse("1A-W1"), "W2": _warehouse("1A-W2")}
			r1 = self._se("Material Receipt", 10, 10, to_wh=slots["W1"], posting_time="09:00:00")
			_create_sva(r1, 50, apply=True, key_suffix="1a")  # R1 effective 15/u
			self._se("Material Receipt", 10, 20, to_wh=slots["W1"], posting_time="09:01:00")
			out1 = (
				self._se("Material Issue", 10, 0, from_wh=slots["W1"], posting_time="09:02:00")
				if include_out1
				else None
			)
			self._se(
				"Send to Warehouse", 10, 0, from_wh=slots["W1"], to_wh=slots["W2"], posting_time="09:03:00"
			)
			return slots, out1

		actual_slots, out1 = build(include_out1=True)
		out1.reload()
		out1.cancel()
		ran = _run_all_pending_svas()
		self.assertEqual(len(ran), 1)
		self.assertEqual(
			frappe.db.get_value("YRP Stock Valuation Adjustment", ran[0], "adjustment_type"),
			"Cancel FIFO Shift",
		)
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", ran[0], "status"), "Completed")

		oracle_slots, _ = build(include_out1=False)
		_assert_oracle_equal(
			self,
			*_snapshot_by_slot(actual_slots),
			*_snapshot_by_slot(oracle_slots),
			msg="Review Case 1A",
		)

	# ------------------------------------------------------------------
	# 2. Review Case 1B: cancel consumed receipt covered by replacement (diff rate & same rate)
	# ------------------------------------------------------------------
	def test_review_case_1b_cancel_consumed_receipt_covered_by_replacement_receipt(self):
		for label, r2_rate in (("diff_rate", 25), ("same_rate", 10)):
			with self.subTest(case=label):
				def build(*, include_r1):
					slots = {"W1": _warehouse(f"1B-{label}-W1"), "W2": _warehouse(f"1B-{label}-W2")}
					r1 = None
					if include_r1:
						r1 = self._se("Material Receipt", 10, 10, to_wh=slots["W1"], posting_time="09:00:00")
						_create_sva(r1, 50, apply=True, key_suffix=f"1b-{label}")  # R1 effective 15/u
					self._se("Material Receipt", 10, r2_rate, to_wh=slots["W1"], posting_time="09:01:00")
					self._se(
						"Send to Warehouse",
						10,
						0,
						from_wh=slots["W1"],
						to_wh=slots["W2"],
						posting_time="09:02:00",
					)
					return slots, r1

				actual_slots, r1 = build(include_r1=True)
				r1.reload()
				r1.cancel()
				ran = _run_all_pending_svas()
				self.assertEqual(len(ran), 1)
				self.assertEqual(
					frappe.db.get_value("YRP Stock Valuation Adjustment", ran[0], "status"), "Completed"
				)

				oracle_slots, _ = build(include_r1=False)
				_assert_oracle_equal(
					self,
					*_snapshot_by_slot(actual_slots),
					*_snapshot_by_slot(oracle_slots),
					msg=f"Review Case 1B ({label})",
				)

	# ------------------------------------------------------------------
	# 3. Exact DC-2026-02035 shape with pre-existing leg drift (169.57)
	# ------------------------------------------------------------------
	def test_dc_2026_02035_exact_shape_with_old_drift_vs_oracle(self):
		DRIFT = 169.57

		def build(*, include_dc):
			slots = {
				"W_GRN": _warehouse("02035-GRN"),
				"W_SRC": _warehouse("02035-SRC"),
				"W_DC": _warehouse("02035-DC"),
				"W_RW": _warehouse("02035-RW"),
			}
			# 3 GRN receipts at distinct rates
			g1 = self._se("Material Receipt", 10, 100, to_wh=slots["W_GRN"], posting_time="09:00:00")
			g2 = self._se("Material Receipt", 10, 110, to_wh=slots["W_GRN"], posting_time="09:01:00")
			g3 = self._se("Material Receipt", 10, 120, to_wh=slots["W_GRN"], posting_time="09:02:00")
			# GRN completions moving all 3 into W_SRC
			self._se("Send to Warehouse", 10, 0, from_wh=slots["W_GRN"], to_wh=slots["W_SRC"], posting_time="09:03:00")
			self._se("Send to Warehouse", 10, 0, from_wh=slots["W_GRN"], to_wh=slots["W_SRC"], posting_time="09:04:00")
			self._se("Send to Warehouse", 10, 0, from_wh=slots["W_GRN"], to_wh=slots["W_SRC"], posting_time="09:05:00")
			# WO Close SVA across the 3 GRNs (+100 each, propagated through GRN completions into W_SRC)
			for idx, g in enumerate((g1, g2, g3)):
				_create_sva(g, 100, apply=True, key_suffix=f"02035-g{idx}")
			# DC taking 10 pcs out of W_SRC (from layer 1)
			dc = (
				self._se("Send to Warehouse", 10, 0, from_wh=slots["W_SRC"], to_wh=slots["W_DC"], posting_time="09:10:00")
				if include_dc
				else None
			)
			# Later paired RW movement taking 6 pcs out of W_SRC
			rw = self._se("Send to Warehouse", 6, 0, from_wh=slots["W_SRC"], to_wh=slots["W_RW"], posting_time="09:11:00")
			# Inject pre-existing historical leg drift of 169.57 on RW incoming leg (simulating old STE-03201 drift)
			rw_in = _sle_for(rw.name, incoming=True)
			frappe.db.set_value(
				"YRP Stock Ledger Entry",
				rw_in.name,
				"rate",
				flt(rw_in.rate) + DRIFT / flt(rw_in.qty),
				update_modified=False,
			)
			_replay_target_bucket(frappe.get_doc("YRP Stock Ledger Entry", rw_in.name))
			# Later Material Issue taking 4 pcs from W_SRC
			self._se("Material Issue", 4, 0, from_wh=slots["W_SRC"], posting_time="09:12:00")
			return slots, dc, rw

		actual_slots, dc, actual_rw = build(include_dc=True)
		rw_out_before = _sle_for(actual_rw.name, incoming=False)
		rw_in_before = _sle_for(actual_rw.name, incoming=True)
		gap_before = flt(rw_in_before.stock_value_difference) + flt(rw_out_before.stock_value_difference)
		self.assertAlmostEqual(gap_before, DRIFT, delta=0.01)

		dc.reload()
		dc.cancel()
		ran = _run_all_pending_svas()
		self.assertEqual(len(ran), 1)
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", ran[0], "status"), "Completed")

		# Pre-existing 169.57 drift on RW legs MUST remain exact (not rewritten)!
		rw_out_after = _sle_for(actual_rw.name, incoming=False)
		rw_in_after = _sle_for(actual_rw.name, incoming=True)
		gap_after = flt(rw_in_after.stock_value_difference) + flt(rw_out_after.stock_value_difference)
		self.assertAlmostEqual(gap_after, DRIFT, delta=0.01)

		oracle_slots, _, _ = build(include_dc=False)
		_assert_oracle_equal(
			self,
			*_snapshot_by_slot(actual_slots),
			*_snapshot_by_slot(oracle_slots),
			msg="DC-2026-02035 shape with preserved drift",
		)

	# ------------------------------------------------------------------
	# 4. Terminal Material Issue cancel (03201 shape)
	# ------------------------------------------------------------------
	def test_terminal_material_issue_cancel_03201_shape_vs_oracle(self):
		def build(*, include_mi):
			slots = {"W1": _warehouse("03201-W1"), "W2": _warehouse("03201-W2")}
			r1 = self._se("Material Receipt", 10, 10, to_wh=slots["W1"], posting_time="09:00:00")
			self._se("Material Receipt", 10, 20, to_wh=slots["W1"], posting_time="09:01:00")
			mi = (
				self._se("Material Issue", 10, 0, from_wh=slots["W1"], posting_time="09:02:00")
				if include_mi
				else None
			)
			self._se("Send to Warehouse", 5, 0, from_wh=slots["W1"], to_wh=slots["W2"], posting_time="09:03:00")
			# SVA runs AFTER MI -> MI is purely terminal (no PE names MI!)
			_create_sva(r1, 60, apply=True, key_suffix="03201")
			return slots, mi

		actual_slots, mi = build(include_mi=True)
		# Prove no PE names MI
		mi_sle = _sle_for(mi.name, incoming=False)
		self.assertEqual(
			frappe.db.count("YRP Stock Valuation Propagation Entry", {"source_sle": mi_sle.name}), 0
		)
		mi.reload()
		mi.cancel()
		ran = _run_all_pending_svas()
		self.assertEqual(len(ran), 1)
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", ran[0], "status"), "Completed")

		oracle_slots, _ = build(include_mi=False)
		_assert_oracle_equal(
			self,
			*_snapshot_by_slot(actual_slots),
			*_snapshot_by_slot(oracle_slots),
			msg="Terminal MI cancel 03201 shape",
		)

	# ------------------------------------------------------------------
	# 5. Non-SVA cancel creates zero adjustments
	# ------------------------------------------------------------------
	def test_non_sva_cancel_creates_zero_adjustments(self):
		w1, w2, w3 = _warehouse("NoSVA-1"), _warehouse("NoSVA-2"), _warehouse("NoSVA-3")
		self._se("Material Receipt", 10, 10, to_wh=w1, posting_time="09:00:00")
		self._se("Material Receipt", 10, 25, to_wh=w1, posting_time="09:01:00")
		t1 = self._se("Send to Warehouse", 10, 0, from_wh=w1, to_wh=w2, posting_time="09:02:00")
		self._se("Send to Warehouse", 5, 0, from_wh=w1, to_wh=w3, posting_time="09:03:00")
		t1.reload()
		t1.cancel()
		self.assertEqual(
			frappe.db.count(
				"YRP Stock Valuation Adjustment",
				{"source_doctype": t1.doctype, "source_name": t1.name},
			),
			0,
		)

	# ------------------------------------------------------------------
	# 6. Old ₹1,00,000 Lot Transfer gaps preserved (same bucket & downstream bucket)
	# ------------------------------------------------------------------
	def test_old_one_lakh_lot_transfer_gaps_preserved_same_and_downstream_buckets(self):
		GAP = 100000.0
		w1, w_old1, w_cancel, w2, w_old2, w3 = (
			_warehouse("Gap-W1"),
			_warehouse("Gap-Old1"),
			_warehouse("Gap-Cancel"),
			_warehouse("Gap-W2"),
			_warehouse("Gap-Old2"),
			_warehouse("Gap-W3"),
		)
		# Early stock + old paired transfer in W1 with ₹1,00,000 gap
		self._se("Material Receipt", 10, 10, to_wh=w1, posting_time="08:00:00")
		old_tx1 = self._se("Send to Warehouse", 10, 0, from_wh=w1, to_wh=w_old1, posting_time="08:01:00")
		old1_in = _sle_for(old_tx1.name, incoming=True)
		frappe.db.set_value(
			"YRP Stock Ledger Entry", old1_in.name, "rate", flt(old1_in.rate) + GAP / 10.0, update_modified=False
		)
		_replay_target_bucket(frappe.get_doc("YRP Stock Ledger Entry", old1_in.name))

		# Later stock in W1 touched by SVA
		r1 = self._se("Material Receipt", 10, 100, to_wh=w1, posting_time="09:00:00")
		_create_sva(r1, 500, apply=True, key_suffix="gap")  # effective 150/u
		self._se("Material Receipt", 10, 200, to_wh=w1, posting_time="09:01:00")

		t_cancel = self._se("Send to Warehouse", 10, 0, from_wh=w1, to_wh=w_cancel, posting_time="09:02:00")
		t_stay = self._se("Send to Warehouse", 10, 0, from_wh=w1, to_wh=w2, posting_time="09:03:00")

		# Downstream bucket W2 also has an old ₹1,00,000 gap on an earlier paired transfer
		self._se("Material Receipt", 5, 50, to_wh=w2, posting_time="08:05:00")
		old_tx2 = self._se("Send to Warehouse", 5, 0, from_wh=w2, to_wh=w_old2, posting_time="08:06:00")
		old2_in = _sle_for(old_tx2.name, incoming=True)
		frappe.db.set_value(
			"YRP Stock Ledger Entry", old2_in.name, "rate", flt(old2_in.rate) + GAP / 5.0, update_modified=False
		)
		_replay_target_bucket(frappe.get_doc("YRP Stock Ledger Entry", old2_in.name))

		t_down = self._se("Send to Warehouse", 5, 0, from_wh=w2, to_wh=w3, posting_time="09:04:00")

		t_cancel.reload()
		t_cancel.cancel()
		ran = _run_all_pending_svas()
		self.assertEqual(len(ran), 1)
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", ran[0], "status"), "Completed")

		# Verify BOTH ₹1,00,000 gaps stayed EXACT to 0.01!
		for label, tx in (("same-bucket", old_tx1), ("downstream-bucket", old_tx2)):
			out_s = _sle_for(tx.name, incoming=False)
			in_s = _sle_for(tx.name, incoming=True)
			gap = flt(in_s.stock_value_difference) + flt(out_s.stock_value_difference)
			self.assertAlmostEqual(gap, GAP, delta=0.01, msg=f"{label} ₹1L gap mutated!")

		# And t_stay + t_down shifted cleanly (-500 on 10 pcs -> -50/u; -250 on 5 pcs at W3)!
		t_stay_in = _sle_for(t_stay.name, incoming=True)
		t_down_in = _sle_for(t_down.name, incoming=True)
		self.assertAlmostEqual(flt(t_stay_in.valuation_adjustment_value), -500.0, delta=0.01)
		self.assertAlmostEqual(flt(t_down_in.valuation_adjustment_value), -250.0, delta=0.01)

	# ------------------------------------------------------------------
	# 7. Stacked SVAs + gap posting + later PI/SVA reversal linearity
	# ------------------------------------------------------------------
	def test_stacked_svas_gap_posting_and_later_pi_cancel_linearity(self):
		def build(*, include_t1, include_svas=True):
			slots = {
				"W1": _warehouse("Stack-W1"),
				"W2": _warehouse("Stack-W2"),
				"W3": _warehouse("Stack-W3"),
				"W4": _warehouse("Stack-W4"),
			}
			r1 = self._se("Material Receipt", 10, 10, to_wh=slots["W1"], posting_time="09:00:00")
			svas = []
			if include_svas:
				svas.append(_create_sva(r1, 40, apply=True, key_suffix="s1")[0])
				svas.append(_create_sva(r1, 60, apply=True, key_suffix="s2")[0])  # R1 effective 20/u
			self._se("Material Receipt", 10, 30, to_wh=slots["W1"], posting_time="09:01:00")
			t1 = (
				self._se("Send to Warehouse", 10, 0, from_wh=slots["W1"], to_wh=slots["W2"], posting_time="09:02:00")
				if include_t1
				else None
			)
			t2 = self._se("Send to Warehouse", 5, 0, from_wh=slots["W1"], to_wh=slots["W3"], posting_time="09:03:00")
			return slots, r1, t1, t2, svas

		actual_slots, r1, t1, t2, svas = build(include_t1=True, include_svas=True)
		t1.reload()
		t1.cancel()  # Do NOT run delta SVA yet
		# Gap posting while delta SVA is still Queued
		t3 = self._se(
			"Send to Warehouse", 3, 0, from_wh=actual_slots["W1"], to_wh=actual_slots["W4"], posting_time="09:04:00"
		)
		_run_all_pending_svas()

		# Build clean oracle WITH t3 and WITHOUT t1
		oracle_slots, _, _, _, _ = build(include_t1=False, include_svas=True)
		self._se(
			"Send to Warehouse", 3, 0, from_wh=oracle_slots["W1"], to_wh=oracle_slots["W4"], posting_time="09:04:00"
		)
		_assert_oracle_equal(
			self,
			*_snapshot_by_slot(actual_slots),
			*_snapshot_by_slot(oracle_slots),
			msg="Stacked SVAs + gap posting",
		)

		# Now reverse BOTH stacked SVAs -> linearity must bring EVERY bucket to the clean no-SVA oracle!
		create_reversal(r1.doctype, r1.name)
		_run_all_pending_svas()

		oracle_no_sva, _, _, _, _ = build(include_t1=False, include_svas=False)
		self._se(
			"Send to Warehouse", 3, 0, from_wh=oracle_no_sva["W1"], to_wh=oracle_no_sva["W4"], posting_time="09:04:00"
		)
		_assert_oracle_equal(
			self,
			*_snapshot_by_slot(actual_slots),
			*_snapshot_by_slot(oracle_no_sva),
			msg="Stacked SVAs reversed back to clean no-SVA oracle",
		)
		self.assertAlmostEqual(
			flt(_sle_for(r1.name, incoming=True).valuation_adjustment_value), 0.0, delta=0.01
		)

	# ------------------------------------------------------------------
	# 8. Pending PE into cancelled receipt + PI reversal targeting cancelled receipt
	# ------------------------------------------------------------------
	def test_pending_pe_and_pi_reversal_targeting_cancelled_receipt_settle_cleanly(self):
		# (a) Pending Transfer PE targeting a receipt that gets cancelled
		w1, w2 = _warehouse("Pend-W1"), _warehouse("Pend-W2")
		r1 = self._se("Material Receipt", 10, 10, to_wh=w1, posting_time="09:00:00")
		t1 = self._se("Send to Warehouse", 10, 0, from_wh=w1, to_wh=w2, posting_time="09:01:00")
		t1_in = _sle_for(t1.name, incoming=True)
		sva, _ = _create_sva(r1, 100, apply=False, key_suffix="pend")

		# Apply ONLY the first PE (chunk_size=1) so T1's W2 PE is left Pending
		with patch.dict(frappe.conf, {"stock_valuation_chunk_size": 1}):
			process_adjustment(sva)
		self.assertEqual(
			frappe.db.get_value(
				"YRP Stock Valuation Propagation Entry",
				{"adjustment": sva, "target_sle": t1_in.name},
				"status",
			),
			"Pending",
		)

		# Cancel T1 while its PE is Pending!
		t1.reload()
		t1.cancel()
		pe = frappe.db.get_value(
			"YRP Stock Valuation Propagation Entry",
			{"adjustment": sva, "target_sle": t1_in.name},
			["status", "terminal_difference", "remaining_difference"],
			as_dict=True,
		)
		self.assertEqual(pe.status, "Applied")
		self.assertAlmostEqual(flt(pe.terminal_difference), 100.0, delta=0.01)
		self.assertAlmostEqual(flt(pe.remaining_difference), 0.0, delta=0.01)

		# SVA finishes cleanly, and the full +100 value sits back on R1 in W1!
		_run_all_pending_svas()
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", sva, "status"), "Completed")
		r1_sle = _sle_for(r1.name, incoming=True)
		self.assertAlmostEqual(flt(r1_sle.valuation_adjustment_value), 100.0, delta=0.01)
		_, total_w1 = _bucket_snapshot([w1])
		self.assertAlmostEqual(total_w1, 200.0, delta=0.01)

		# (b) Reversal (like PI cancel) targeting an already-cancelled receipt settles cleanly
		w3 = _warehouse("RevCanc-W3")
		r_grn = self._se("Material Receipt", 5, 20, to_wh=w3, posting_time="09:00:00")
		sva2, _ = _create_sva(r_grn, 50, apply=True, key_suffix="revcanc")
		r_grn.reload()
		r_grn.cancel()
		revs = create_reversal(r_grn.doctype, r_grn.name)
		self.assertEqual(len(revs), 1)
		rev = revs[0]
		_run_all_pending_svas()
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", rev, "status"), "Completed")
		self.assertEqual(
			frappe.db.count("YRP Stock Valuation Propagation Entry", {"adjustment": rev, "status": ["!=", "Applied"]}),
			0,
		)

	# ------------------------------------------------------------------
	# 9. Partly applied (00450 shape) and 0-applied (00244/00251 shape) Apply Failed SVAs
	# ------------------------------------------------------------------
	def test_partly_applied_and_zero_applied_apply_failed_svas(self):
		# (a) 00450 shape: 1 of 2 entries applied, 2nd entry Failed; cancelling 2nd target keeps 1st intact
		w1 = _warehouse("00450-W1")
		r1 = self._se("Material Receipt", 10, 10, to_wh=w1, posting_time="09:00:00")
		r2 = self._se("Material Receipt", 10, 10, to_wh=w1, posting_time="09:01:00")
		s1, s2 = _sle_for(r1.name, incoming=True), _sle_for(r2.name, incoming=True)
		# R1 gets +50 (valid), R2 gets -500 (would make receipt negative -> Apply Failed on R2 only!)
		sva = create_adjustment(
			adjustment_type="Work Order Excess Usage",
			source_doctype=r1.doctype,
			source_name=r1.name,
			effective_date=r1.posting_date,
			allocations=[
				{
					"source_row": "r1",
					"target_sle": s1.name,
					"item": s1.item,
					"quantity": 10,
					"old_rate": 10,
					"new_rate": 15,
					"difference": 50,
					"allocation_weight": 10,
				},
				{
					"source_row": "r2",
					"target_sle": s2.name,
					"item": s2.item,
					"quantity": 10,
					"old_rate": 10,
					"new_rate": -40,
					"difference": -500,
					"allocation_weight": 10,
				},
			],
			idempotency_key=f"00450:{r1.name}",
		)
		frappe.db.commit()
		process_adjustment(sva)
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", sva, "status"), "Apply Failed")
		self.assertEqual(
			frappe.db.get_value("YRP Stock Valuation Propagation Entry", {"adjustment": sva, "target_sle": s1.name}, "status"),
			"Applied",
		)
		self.assertEqual(
			frappe.db.get_value("YRP Stock Valuation Propagation Entry", {"adjustment": sva, "target_sle": s2.name}, "status"),
			"Failed",
		)

		# Cancel R2 -> R2's failed PE is settled, R1's applied +50 stays untouched and matches SUM(Applied PEs)!
		r2.reload()
		r2.cancel()
		_run_all_pending_svas()
		self.assertEqual(
			frappe.db.get_value("YRP Stock Valuation Propagation Entry", {"adjustment": sva, "target_sle": s2.name}, "status"),
			"Applied",
		)
		self.assertAlmostEqual(
			flt(frappe.db.get_value("YRP Stock Ledger Entry", s1.name, "valuation_adjustment_value")),
			50.0,
			delta=0.01,
		)

		# (b) 00244/00251 shape: 0 applied, target R3 cancelled -> zero Pending/Failed PEs left
		w2 = _warehouse("00244-W2")
		r3 = self._se("Material Receipt", 10, 10, to_wh=w2, posting_time="09:00:00")
		s3 = _sle_for(r3.name, incoming=True)
		sva0, _ = _create_sva(r3, -500, apply=True, key_suffix="00244")
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", sva0, "status"), "Apply Failed")
		r3.reload()
		r3.cancel()
		self.assertEqual(
			frappe.db.count(
				"YRP Stock Valuation Propagation Entry",
				{"adjustment": sva0, "target_sle": s3.name, "status": ["in", ["Pending", "Failed"]]},
			),
			0,
		)

	# ------------------------------------------------------------------
	# 10. Missing lineage: untouched layer passes; real missing branch isolates & retries
	# ------------------------------------------------------------------
	def test_missing_lineage_untouched_layer_passes_and_real_branch_isolates_and_retries(self):
		# (a) GRN-2627-08286 shape: earlier unadjusted layer consumed by unlinked DC-like outgoing
		w1 = _warehouse("Unlinked-W1")
		self._se("Material Receipt", 10, 10, to_wh=w1, posting_time="09:00:00")
		# Outgoing consuming layer 1, disguised as YRP Delivery Challan without paired receipt
		out0 = self._se("Material Issue", 10, 0, from_wh=w1, posting_time="09:01:00")
		out0_sle = _sle_for(out0.name, incoming=False)
		frappe.db.set_value(
			"YRP Stock Ledger Entry", out0_sle.name, "voucher_type", "YRP Delivery Challan", update_modified=False
		)
		r1 = self._se("Material Receipt", 10, 20, to_wh=w1, posting_time="09:02:00")
		sva, _ = _create_sva(r1, 50, apply=True, key_suffix="08286")
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", sva, "status"), "Completed")

		# (b) Two branches on cancel: Branch A valid transfer, Branch B missing lineage (Δ != 0)
		w_src, w_cancel, w_a, w_b = (
			_warehouse("Iso-Src"),
			_warehouse("Iso-Canc"),
			_warehouse("Iso-A"),
			_warehouse("Iso-B"),
		)
		ra = self._se("Material Receipt", 10, 10, to_wh=w_src, posting_time="09:00:00")
		_create_sva(ra, 100, apply=True, key_suffix="iso")  # 20/u
		self._se("Material Receipt", 10, 30, to_wh=w_src, posting_time="09:01:00")

		t_canc = self._se("Send to Warehouse", 10, 0, from_wh=w_src, to_wh=w_cancel, posting_time="09:02:00")
		branch_a = self._se("Send to Warehouse", 5, 0, from_wh=w_src, to_wh=w_a, posting_time="09:03:00")
		branch_b_out = self._se("Material Issue", 5, 0, from_wh=w_src, posting_time="09:04:00")
		branch_b_sle = _sle_for(branch_b_out.name, incoming=False)
		# Make Branch B require lineage (YRP Delivery Challan) with NO paired receipt yet!
		frappe.db.set_value(
			"YRP Stock Ledger Entry", branch_b_sle.name, "voucher_type", "YRP Delivery Challan", update_modified=False
		)

		t_canc.reload()
		t_canc.cancel()
		ran = _run_all_pending_svas()
		self.assertEqual(len(ran), 1)
		delta_sva = ran[0]
		# SVA ends Apply Failed ONLY because of Branch B, while Branch A ALREADY finished (-50)!
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", delta_sva, "status"), "Apply Failed")
		ba_in = _sle_for(branch_a.name, incoming=True)
		self.assertAlmostEqual(flt(ba_in.valuation_adjustment_value), -50.0, delta=0.01)
		self.assertEqual(
			frappe.db.count("YRP Stock Valuation Propagation Entry", {"adjustment": delta_sva, "status": "Failed"}),
			1,
		)

		# Now provide the missing link for Branch B and Retry as System Manager!
		rb = self._se("Material Receipt", 5, 30, to_wh=w_b, posting_time="09:04:00")
		rb_in = _sle_for(rb.name, incoming=True)
		register_production_links(
			"YRP Stock Entry",
			branch_b_out.name,
			[
				{
					"consumption_sle": branch_b_sle.name,
					"output_receipt_sle": rb_in.name,
					"source_row": "dc-1",
					"input_quantity": 5,
					"allocation_weight": 5,
					"stock_dimensions": "{}",
				}
			],
		)
		retry_adjustment(delta_sva)
		_run_all_pending_svas()
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", delta_sva, "status"), "Completed")
		self.assertAlmostEqual(
			flt(frappe.db.get_value("YRP Stock Ledger Entry", rb_in.name, "valuation_adjustment_value")),
			-50.0,
			delta=0.01,
		)
		# Branch A was NOT applied twice!
		self.assertAlmostEqual(
			flt(frappe.db.get_value("YRP Stock Ledger Entry", ba_in.name, "valuation_adjustment_value")),
			-50.0,
			delta=0.01,
		)

	# ------------------------------------------------------------------
	# 11. Bug B: truncated posting_datetime on legacy SLE is replayed properly
	# ------------------------------------------------------------------
	def test_bug_b_truncated_posting_datetime_replayed_properly(self):
		w1, w2 = _warehouse("BugB-W1"), _warehouse("BugB-W2")
		r1 = self._se("Material Receipt", 10, 10, to_wh=w1, posting_time="09:00:00.500000")
		r1_sle = _sle_for(r1.name, incoming=True)
		# Simulate legacy MariaDB row where posting_datetime was truncated to whole seconds
		# while posting_time still carries .500000 microseconds!
		frappe.db.sql(
			"""
			UPDATE `tabYRP Stock Ledger Entry`
			SET posting_datetime = DATE_FORMAT(posting_datetime, '%%Y-%%m-%%d %%H:%%i:%%s')
			WHERE name = %s
			""",
			(r1_sle.name,),
		)
		t1 = self._se("Send to Warehouse", 6, 0, from_wh=w1, to_wh=w2, posting_time="09:01:00")
		sva, _ = _create_sva(r1, 50, apply=True, key_suffix="bugb")
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", sva, "status"), "Completed")
		t1_in = _sle_for(t1.name, incoming=True)
		self.assertAlmostEqual(flt(t1_in.valuation_adjustment_value), 30.0, delta=0.01)

	# ------------------------------------------------------------------
	# 12. Requirement 9 final check: catches injected wrong value & ignores early drift
	# ------------------------------------------------------------------
	def test_final_check_catches_injected_wrong_value_and_ignores_historical_early_drift(self):
		# (a) Injecting a wrong overlay right before _complete_adjustment MUST fail the SVA!
		w1 = _warehouse("FinChk-W1")
		r1 = self._se("Material Receipt", 10, 10, to_wh=w1, posting_time="09:00:00")
		sva, r1_sle = _create_sva(r1, 50, apply=True, key_suffix="finchk-a")
		# Corrupt overlay and re-run _complete_adjustment
		frappe.db.set_value("YRP Stock Ledger Entry", r1_sle, "valuation_adjustment_value", 99.0, update_modified=False)
		frappe.db.set_value("YRP Stock Valuation Adjustment", sva, "status", "Applying", update_modified=False)
		frappe.db.commit()
		ok = _complete_adjustment(sva)
		self.assertFalse(ok)
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", sva, "status"), "Apply Failed")
		err = frappe.db.get_value("YRP Stock Valuation Adjustment", sva, "error_log") or ""
		self.assertIn("Final valuation check failed", err)
		self.assertIn("99.00", err)

		# (b) Historical ₹5,000 drift on an early row BEFORE the touched receipt MUST pass!
		w2 = _warehouse("FinChk-W2")
		early = self._se("Material Receipt", 5, 10, to_wh=w2, posting_time="08:00:00")
		early_sle = _sle_for(early.name, incoming=True)
		frappe.db.set_value("YRP Stock Ledger Entry", early_sle.name, "stock_value", 5050.0, update_modified=False)
		r2 = self._se("Material Receipt", 10, 20, to_wh=w2, posting_time="09:00:00")
		sva2, _ = _create_sva(r2, 40, apply=True, key_suffix="finchk-b")
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", sva2, "status"), "Completed")

		# (c) Injecting a wrong stock_value_difference written BY the job during replay MUST fail!
		w3 = _warehouse("FinChk-W3")
		r3 = self._se("Material Receipt", 10, 10, to_wh=w3, posting_time="09:00:00")
		r3_sle = _sle_for(r3.name, incoming=True)
		sva3, _ = _create_sva(r3, 30, apply=False, key_suffix="finchk-c")
		orig_replay = _replay_target_bucket

		def corrupting_replay(target):
			orig_replay(target)
			frappe.db.set_value(
				"YRP Stock Ledger Entry",
				r3_sle.name,
				"stock_value_difference",
				flt(frappe.db.get_value("YRP Stock Ledger Entry", r3_sle.name, "stock_value_difference")) + 35.0,
				update_modified=False,
			)

		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment._replay_target_bucket",
			side_effect=corrupting_replay,
		):
			process_adjustment(sva3)
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", sva3, "status"), "Apply Failed")
		err3 = frappe.db.get_value("YRP Stock Valuation Adjustment", sva3, "error_log") or ""
		self.assertIn("Final valuation check failed", err3)

	# ------------------------------------------------------------------
	# 12b. Pre-existing Bug-B (shortened posting_datetime) and Bug-A (rework) stored drift:
	#      ordinary WO close AND cancel both complete cleanly with HEAD propagation behaviour.
	# ------------------------------------------------------------------
	def test_final_check_handles_preexisting_bug_b_and_rework_drift_on_close_and_cancel(self):
		# --- Shape 1: Pre-existing Bug-B (truncated posting_datetime with un-replayed old overlay) ---
		# (1a) Ordinary Work Order close SVA on a bucket holding a Bug-B row
		w1, w2 = _warehouse("PreBugB-Close-W1"), _warehouse("PreBugB-Close-W2")
		r1 = self._se("Material Receipt", 10, 100, to_wh=w1, posting_time="09:00:00.500000")
		t1 = self._se("Send to Warehouse", 4, 0, from_wh=w1, to_wh=w2, posting_time="09:01:00")
		# Earlier SVA (+50 on R1) applied, THEN simulate old Bug-B corruption:
		# posting_datetime truncated to whole seconds, R1 svd stuck at 1000 (missing +50), T1 svd stuck at -400, T1_in overlay cleared to 0.
		_create_sva(r1, 50, apply=True, key_suffix="prebugb-old")
		r1_sle = _sle_for(r1.name, incoming=True)
		t1_out = _sle_for(t1.name, incoming=False)
		t1_in = _sle_for(t1.name, incoming=True)
		frappe.db.sql(
			"UPDATE `tabYRP Stock Ledger Entry` SET posting_datetime = DATE_FORMAT(posting_datetime, '%%Y-%%m-%%d %%H:%%i:%%s'), stock_value_difference = 1000.0 WHERE name = %s",
			(r1_sle.name,),
		)
		frappe.db.set_value("YRP Stock Ledger Entry", t1_out.name, "stock_value_difference", -400.0, update_modified=False)
		frappe.db.set_value(
			"YRP Stock Ledger Entry",
			t1_in.name,
			{"valuation_adjustment_value": 0.0, "stock_value_difference": 400.0},
			update_modified=False,
		)
		# Remove old T1_in PE so overlay sum matches the simulated Bug-B state (0 on T1_in, +50 on R1)
		frappe.db.sql(
			"DELETE FROM `tabYRP Stock Valuation Propagation Entry` WHERE target_sle = %s",
			(t1_in.name,),
		)
		frappe.db.commit()

		# Now run a normal Work Order Excess Usage close SVA (+20 on R1)!
		sva_close, _ = _create_sva(r1, 20, apply=True, key_suffix="prebugb-close")
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", sva_close, "status"), "Completed")
		# R1 healed to 1070, T1 healed & updated to -428, T1_in received +28 (+8 new + 20 healed, HEAD behaviour)
		self.assertAlmostEqual(flt(_sle_for(r1.name, incoming=True).stock_value_difference), 1070.0, delta=0.01)
		self.assertAlmostEqual(flt(_sle_for(t1.name, incoming=False).stock_value_difference), -428.0, delta=0.01)
		self.assertAlmostEqual(flt(_sle_for(t1.name, incoming=True).valuation_adjustment_value), 28.0, delta=0.01)
		_, total_1a = _bucket_snapshot([w1, w2])
		self.assertAlmostEqual(total_1a, 1070.0, delta=0.01)

		# (1b) Cancel on a bucket holding a Bug-B row (tc BEFORE Bug-B rb1 so cancel replays rb1!)
		wb1, wb_c, wb2 = _warehouse("PreBugB-Canc-W1"), _warehouse("PreBugB-Canc-C"), _warehouse("PreBugB-Canc-W2")
		self._se("Material Receipt", 10, 150, to_wh=wb1, posting_time="08:50:00")
		tc = self._se("Send to Warehouse", 6, 0, from_wh=wb1, to_wh=wb_c, posting_time="08:55:00")
		rb1 = self._se("Material Receipt", 10, 100, to_wh=wb1, posting_time="09:00:00.500000")
		_create_sva(rb1, 50, apply=True, key_suffix="prebugb-canc-old")
		tb = self._se("Send to Warehouse", 8, 0, from_wh=wb1, to_wh=wb2, posting_time="09:02:00")
		rb1_sle = _sle_for(rb1.name, incoming=True)
		tb_out = _sle_for(tb.name, incoming=False)
		frappe.db.sql(
			"UPDATE `tabYRP Stock Ledger Entry` SET posting_datetime = DATE_FORMAT(posting_datetime, '%%Y-%%m-%%d %%H:%%i:%%s'), stock_value_difference = 1000.0 WHERE name = %s",
			(rb1_sle.name,),
		)
		frappe.db.set_value("YRP Stock Ledger Entry", tb_out.name, "stock_value_difference", -1000.0, update_modified=False)
		frappe.db.commit()

		tc.reload()
		tc.cancel()
		ran_1b = _run_all_pending_svas()
		self.assertEqual(len(ran_1b), 1)
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", ran_1b[0], "status"), "Completed")
		self.assertAlmostEqual(flt(_sle_for(rb1.name, incoming=True).stock_value_difference), 1050.0, delta=0.01)
		# Without tc, tb (8 pcs) consumes 8 @ 150 = -1200!
		self.assertAlmostEqual(flt(_sle_for(tb.name, incoming=False).stock_value_difference), -1200.0, delta=0.01)

		# --- Shape 2: Pre-existing Bug-A (rework multi-timestamp corrupted stored_svd on outgoing & incoming) ---
		# (2a) Ordinary Work Order close SVA on a bucket holding corrupted RW rows
		wr1, wr_rw = _warehouse("PreRW-Close-W1"), _warehouse("PreRW-Close-RW")
		rr1 = self._se("Material Receipt", 10, 100, to_wh=wr1, posting_time="09:00:00")
		self._se("Material Receipt", 10, 150, to_wh=wr1, posting_time="09:01:00")
		rw_in = self._se("Material Receipt", 2, 100, to_wh=wr1, posting_time="09:02:00")
		rw_tx = self._se("Send to Warehouse", 4, 0, from_wh=wr1, to_wh=wr_rw, posting_time="09:03:00")
		# Inject Bug-A stored_svd corruption: rw_in svd wrong (+60 high: 260 vs 200), rw_tx out svd wrong (-600 vs -400)
		frappe.db.set_value("YRP Stock Ledger Entry", _sle_for(rw_in.name, incoming=True).name, "stock_value_difference", 260.0, update_modified=False)
		frappe.db.set_value("YRP Stock Ledger Entry", _sle_for(rw_tx.name, incoming=False).name, "stock_value_difference", -600.0, update_modified=False)
		# Give rw_tx incoming receipt enough base rate (150/u = 600) so -160 healed delta stays positive (440)
		frappe.db.set_value("YRP Stock Ledger Entry", _sle_for(rw_tx.name, incoming=True).name, {"rate": 150.0, "stock_value_difference": 600.0}, update_modified=False)
		frappe.db.commit()

		sva_rw, _ = _create_sva(rr1, 100, apply=True, key_suffix="prerw-close")
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", sva_rw, "status"), "Completed")
		self.assertAlmostEqual(flt(_sle_for(rw_in.name, incoming=True).stock_value_difference), 200.0, delta=0.01)
		self.assertAlmostEqual(flt(_sle_for(rw_tx.name, incoming=False).stock_value_difference), -440.0, delta=0.01)
		self.assertAlmostEqual(flt(_sle_for(rw_tx.name, incoming=True).valuation_adjustment_value), -160.0, delta=0.01)
		_, total_2a = _bucket_snapshot([wr1, wr_rw])
		# Clean total: R1 (1000+100) + R2 (1500) + rw_in (200) = 2800.0 exact!
		self.assertAlmostEqual(total_2a, 2800.0, delta=0.01)

		# (2b) Cancel on a bucket holding corrupted RW rows
		wc1, wc_c, wc_rw = _warehouse("PreRW-Canc-W1"), _warehouse("PreRW-Canc-C"), _warehouse("PreRW-Canc-RW")
		rc1 = self._se("Material Receipt", 10, 100, to_wh=wc1, posting_time="09:00:00")
		_create_sva(rc1, 100, apply=True, key_suffix="prerw-canc-old")  # 110/u
		self._se("Material Receipt", 10, 150, to_wh=wc1, posting_time="09:01:00")
		rc_canc = self._se("Send to Warehouse", 10, 0, from_wh=wc1, to_wh=wc_c, posting_time="09:02:00")
		rc_rw_in = self._se("Material Receipt", 2, 100, to_wh=wc1, posting_time="09:03:00")
		rc_rw_tx = self._se("Send to Warehouse", 4, 0, from_wh=wc1, to_wh=wc_rw, posting_time="09:04:00")
		frappe.db.set_value("YRP Stock Ledger Entry", _sle_for(rc_rw_in.name, incoming=True).name, "stock_value_difference", 260.0, update_modified=False)
		frappe.db.set_value("YRP Stock Ledger Entry", _sle_for(rc_rw_tx.name, incoming=False).name, "stock_value_difference", -700.0, update_modified=False)
		frappe.db.set_value("YRP Stock Ledger Entry", _sle_for(rc_rw_tx.name, incoming=True).name, {"rate": 175.0, "stock_value_difference": 700.0}, update_modified=False)
		frappe.db.commit()

		rc_canc.reload()
		rc_canc.cancel()
		ran_2b = _run_all_pending_svas()
		self.assertEqual(len(ran_2b), 1)
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", ran_2b[0], "status"), "Completed")
		self.assertAlmostEqual(flt(_sle_for(rc_rw_tx.name, incoming=False).stock_value_difference), -440.0, delta=0.01)
		self.assertAlmostEqual(flt(_sle_for(rc_rw_tx.name, incoming=True).valuation_adjustment_value), -260.0, delta=0.01)
		_, total_2b = _bucket_snapshot([wc1, wc_c, wc_rw])
		# Clean total: rc1 (1000+100) + R2 (1500) + rc_rw_in (200) = 2800.0 exact!
		self.assertAlmostEqual(total_2b, 2800.0, delta=0.01)

	# ------------------------------------------------------------------
	# 13. Permission check, busy lock on retry, and non-starving sweep
	# ------------------------------------------------------------------
	def test_retry_permission_busy_lock_and_non_starving_sweep(self):
		w1 = _warehouse("Perm-W1")
		r1 = self._se("Material Receipt", 10, 10, to_wh=w1, posting_time="09:00:00")
		sva, _ = _create_sva(r1, -500, apply=True, key_suffix="perm")
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", sva, "status"), "Apply Failed")

		# Non-System-Manager is denied retry_adjustment
		frappe.set_user("Guest")
		try:
			with patch.object(frappe, "get_roles", return_value=["Stock Manager"]):
				with self.assertRaises(frappe.PermissionError):
					retry_adjustment(sva)
		finally:
			frappe.set_user("Administrator")

		# Busy advisory lock rejects retry_adjustment
		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment._acquire_advisory_lock",
			return_value=False,
		):
			with self.assertRaisesRegex(frappe.ValidationError, "currently being processed"):
				retry_adjustment(sva)

		# Non-starving sweep: 100 exhausted Apply Failed records must NOT starve #101!
		old_dt = add_to_date(now_datetime(), minutes=-20)
		frappe.db.set_value(
			"YRP Stock Valuation Adjustment",
			sva,
			{"retry_count": 3, "last_heartbeat": old_dt},
			update_modified=False,
		)
		r_live = self._se("Material Receipt", 10, 10, to_wh=w1, posting_time="09:05:00")
		sva_live, _ = _create_sva(r_live, 30, apply=False, key_suffix="sweep-live")
		frappe.db.set_value(
			"YRP Stock Valuation Adjustment",
			sva_live,
			{"queued_at": old_dt},
			update_modified=False,
		)
		# Create 100 exhausted dummy Apply Failed SVAs directly in DB (rolled back in tearDown)
		for i in range(100):
			name = f"_TEST-EXH-{i:03d}-{frappe.generate_hash(length=6)}"
			frappe.db.sql(
				"""
				INSERT INTO `tabYRP Stock Valuation Adjustment`
				(name, creation, modified, modified_by, owner, docstatus, adjustment_type,
				 source_doctype, source_name, effective_date, posting_date, idempotency_key,
				 status, retry_count, last_heartbeat, total_source_difference)
				VALUES (%s, %s, %s, 'Administrator', 'Administrator', 1, 'Work Order Excess Usage',
				 'YRP Stock Entry', %s, %s, %s, %s, 'Apply Failed', 3, %s, 10)
				""",
				(name, old_dt, old_dt, r1.name, nowdate(), nowdate(), f"exh:{name}", old_dt),
			)
		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
		) as mock_enq:
			recover_stalled_adjustments()
			enqueued_names = [call.args[0] for call in mock_enq.call_args_list]
		self.assertIn(sva_live, enqueued_names)
		self.assertNotIn(sva, enqueued_names)

	# ------------------------------------------------------------------
	# 14. Endless transient retry (>20 deadlocks) + lost Redis queue recovery
	# ------------------------------------------------------------------
	def test_endless_transient_retry_and_lost_queue_recovery(self):
		w1 = _warehouse("Trans-W1")
		r1 = self._se("Material Receipt", 10, 10, to_wh=w1, posting_time="09:00:00")
		sva, _ = _create_sva(r1, 40, apply=False, key_suffix="trans")

		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment._apply_chunk",
			side_effect=frappe.QueryDeadlockError("Deadlock found when trying to get lock"),
		):
			for i in range(1, 26):
				if i > 1:
					frappe.db.set_value(
						"YRP Stock Valuation Adjustment",
						sva,
						"next_retry_at",
						add_to_date(now_datetime(), seconds=-1),
						update_modified=False,
					)
				process_adjustment(sva)
				row = frappe.db.get_value(
					"YRP Stock Valuation Adjustment",
					sva,
					["status", "transient_retry_count", "next_retry_at"],
					as_dict=True,
				)
				# NEVER ends as Apply Failed even after 25 deadlocks!
				self.assertNotEqual(row.status, "Apply Failed")
				self.assertEqual(cint(row.transient_retry_count), i)
				self.assertIsNotNone(row.next_retry_at)

		# Next run without deadlock succeeds cleanly!
		frappe.db.set_value(
			"YRP Stock Valuation Adjustment",
			sva,
			"next_retry_at",
			add_to_date(now_datetime(), minutes=-1),
			update_modified=False,
		)
		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
		) as mock_enq:
			recover_stalled_adjustments()
			self.assertIn(sva, [call.args[0] for call in mock_enq.call_args_list])
		process_adjustment(sva)
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", sva, "status"), "Completed")

	# ------------------------------------------------------------------
	# 15. Randomized oracle test with printed seed (25 random sequences)
	# ------------------------------------------------------------------
	def test_randomized_sequences_match_clean_oracle(self):
		SEED = int(os.environ.get("DELTA_RANDOM_SEED") or 20261224)
		NUM_SEQUENCES = int(os.environ.get("DELTA_RANDOM_SEQUENCES") or 25)
		rng = random.Random(SEED)
		print(f"\n[RANDOM-ORACLE] seed={SEED} sequences={NUM_SEQUENCES}", flush=True)

		for seq_idx in range(NUM_SEQUENCES):
			# Generate a random valid event script over 4 warehouse slots
			wh_slots = ["W0", "W1", "W2", "W3"]
			bal = {s: 0 for s in wh_slots}
			events = []
			t_sec = 0

			def next_time():
				nonlocal t_sec
				t_sec += 5
				return f"{9 + t_sec // 3600:02d}:{(t_sec % 3600) // 60:02d}:{t_sec % 60:02d}"

			# Start with 2-3 initial receipts in W0/W1 so transfers & issues have stock
			for _ in range(rng.randint(2, 3)):
				slot = rng.choice(["W0", "W1"])
				qty = rng.randint(4, 12)
				rate = rng.randint(10, 60)
				events.append({"op": "receipt", "slot": slot, "qty": qty, "rate": rate, "time": next_time()})
				bal[slot] += qty

			# Add 8-12 random ops: receipt, transfer, production, issue, adjustment
			receipt_indices = list(range(len(events)))
			for _ in range(rng.randint(8, 12)):
				choices = ["receipt", "sva"]
				non_empty = [s for s in wh_slots if bal[s] >= 2]
				if non_empty:
					choices.extend(["transfer", "transfer", "issue", "production"])
				op = rng.choice(choices)
				if op == "receipt":
					slot = rng.choice(wh_slots[:3])
					qty = rng.randint(3, 10)
					rate = rng.randint(10, 80)
					idx = len(events)
					events.append({"op": "receipt", "slot": slot, "qty": qty, "rate": rate, "time": next_time()})
					receipt_indices.append(idx)
					bal[slot] += qty
				elif op == "transfer":
					src = rng.choice(non_empty)
					dst = rng.choice([s for s in wh_slots if s != src])
					qty = rng.randint(1, min(bal[src], 6))
					events.append({"op": "transfer", "src": src, "dst": dst, "qty": qty, "time": next_time()})
					bal[src] -= qty
					bal[dst] += qty
				elif op == "issue":
					src = rng.choice(non_empty)
					qty = rng.randint(1, min(bal[src], 4))
					events.append({"op": "issue", "src": src, "qty": qty, "time": next_time()})
					bal[src] -= qty
				elif op == "production":
					src = rng.choice(non_empty)
					dst = rng.choice([s for s in wh_slots if s != src])
					in_qty = rng.randint(1, min(bal[src], 5))
					out_qty = rng.randint(2, 6)
					out_rate = rng.randint(15, 70)
					idx = len(events)
					events.append(
						{
							"op": "production",
							"src": src,
							"dst": dst,
							"in_qty": in_qty,
							"out_qty": out_qty,
							"out_rate": out_rate,
							"time": next_time(),
						}
					)
					receipt_indices.append(idx)
					bal[src] -= in_qty
					bal[dst] += out_qty
				elif op == "sva" and receipt_indices:
					target_idx = rng.choice(receipt_indices)
					# Keep net adjustment safely positive so receipt value stays >= 0
					diff = rng.choice([20, 35, 50, -10, 75])
					events.append({"op": "sva", "target_idx": target_idx, "diff": diff})

			# Ensure SVAs reach all active buckets so every SVA-touched cancel is tested against the oracle
			# (per Q2, non-SVA buckets intentionally do NOT create Cancel FIFO Shift adjustments).
			events.append({"op": "sva", "target_idx": 0, "diff": 45})
			if len(receipt_indices) > 1:
				events.append({"op": "sva", "target_idx": receipt_indices[1], "diff": 30})

			# Choose 1 or 2 events to cancel whose removal keeps every warehouse balance >= 0 at every point!
			def is_valid_without(drop_set):
				sim = {s: 0 for s in wh_slots}
				for i, ev in enumerate(events):
					if i in drop_set:
						continue
					if ev["op"] == "receipt":
						sim[ev["slot"]] += ev["qty"]
					elif ev["op"] == "transfer":
						sim[ev["src"]] -= ev["qty"]
						if sim[ev["src"]] < 0:
							return False
						sim[ev["dst"]] += ev["qty"]
					elif ev["op"] == "issue":
						sim[ev["src"]] -= ev["qty"]
						if sim[ev["src"]] < 0:
							return False
					elif ev["op"] == "production":
						sim[ev["src"]] -= ev["in_qty"]
						if sim[ev["src"]] < 0:
							return False
						sim[ev["dst"]] += ev["out_qty"]
				return True

			cancel_candidates = [
				i
				for i, ev in enumerate(events)
				if ev["op"] in ("transfer", "issue", "receipt") and is_valid_without({i})
			]
			if not cancel_candidates:
				continue
			chosen = [rng.choice(cancel_candidates)]
			# Try picking a second simultaneous/sequential cancel too!
			more = [i for i in cancel_candidates if i != chosen[0] and is_valid_without({chosen[0], i})]
			if more and rng.random() < 0.6:
				chosen.append(rng.choice(more))
			drop_set = set(chosen)

			def replay_script(prefix, skip_set):
				slots = {s: _warehouse(f"R{seq_idx}-{prefix}-{s}") for s in wh_slots}
				docs = {}
				for i, ev in enumerate(events):
					if i in skip_set:
						continue
					if ev["op"] == "receipt":
						docs[i] = self._se(
							"Material Receipt", ev["qty"], ev["rate"], to_wh=slots[ev["slot"]], posting_time=ev["time"]
						)
					elif ev["op"] == "transfer":
						docs[i] = self._se(
							"Send to Warehouse",
							ev["qty"],
							0,
							from_wh=slots[ev["src"]],
							to_wh=slots[ev["dst"]],
							posting_time=ev["time"],
						)
					elif ev["op"] == "issue":
						docs[i] = self._se(
							"Material Issue", ev["qty"], 0, from_wh=slots[ev["src"]], posting_time=ev["time"]
						)
					elif ev["op"] == "production":
						out_se = self._se(
							"Material Issue", ev["in_qty"], 0, from_wh=slots[ev["src"]], posting_time=ev["time"]
						)
						out_sle = _sle_for(out_se.name, incoming=False)
						# Real production output rate = (consumed input value + processing charge) / out_qty
						out_rate = (abs(flt(out_sle.stock_value_difference)) + flt(ev["out_rate"])) / flt(
							ev["out_qty"]
						)
						in_se = self._se(
							"Material Receipt",
							ev["out_qty"],
							out_rate,
							to_wh=slots[ev["dst"]],
							posting_time=ev["time"],
						)
						in_sle = _sle_for(in_se.name, incoming=True)
						register_production_links(
							"YRP Stock Entry",
							out_se.name,
							[
								{
									"consumption_sle": out_sle.name,
									"output_receipt_sle": in_sle.name,
									"source_row": f"p-{i}",
									"input_quantity": ev["in_qty"],
									"allocation_weight": ev["out_qty"],
									"stock_dimensions": "{}",
								}
							],
						)
						docs[i] = in_se
					elif ev["op"] == "sva":
						t_doc = docs.get(ev["target_idx"])
						if t_doc:
							_create_sva(t_doc, ev["diff"], apply=True, key_suffix=f"r{seq_idx}-{prefix}-{i}")
				return slots, docs

			actual_slots, actual_docs = replay_script("A", set())
			from yrp.stock.stock_ledger import _min_cancel_dt_by_bucket
			from yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment import (
				cancel_touches_valuation_adjustment,
			)

			# Only cancel candidates touching SVA-reached stock (per Q2, non-SVA cancels are intentionally untouched).
			sva_touched_candidates = []
			for idx in cancel_candidates:
				doc = actual_docs[idx]
				sles = frappe.get_all(
					"YRP Stock Ledger Entry",
					filters={"voucher_type": doc.doctype, "voucher_no": doc.name, "is_cancelled": 0},
					fields=["name", "item", "warehouse", "posting_datetime", *get_dimension_fieldnames()],
				)
				if sles and cancel_touches_valuation_adjustment(
					[s.name for s in sles], _min_cancel_dt_by_bucket(sles)
				):
					sva_touched_candidates.append(idx)
			if not sva_touched_candidates:
				continue
			chosen = [rng.choice(sva_touched_candidates)]
			more = [i for i in sva_touched_candidates if i != chosen[0] and is_valid_without({chosen[0], i})]
			if more and rng.random() < 0.6:
				chosen.append(rng.choice(more))
			drop_set = set(chosen)

			for idx in chosen:
				doc = actual_docs[idx]
				doc.reload()
				doc.cancel()
				_run_all_pending_svas()

			oracle_slots, _ = replay_script("O", drop_set)
			_assert_oracle_equal(
				self,
				*_snapshot_by_slot(actual_slots),
				*_snapshot_by_slot(oracle_slots),
				delta=0.01,
				msg=f"Random seed={SEED} seq={seq_idx} cancelled={chosen}",
			)


class TestCancelValuationDeltaMultiprocess(FrappeTestCase):
	"""Real multi-process reliability tests (SIGKILL at each commit point, duplicate worker, concurrent cancels)."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.item, cls.uom, cls.dimensions = _stock_context()

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		_ignore_existing_svas()
		self.addCleanup(frappe.set_user, "Administrator")
		self._created_warehouses = []
		self._created_vouchers = []
		self._created_svas = []
		self.addCleanup(self._cleanup_committed_fixtures)

	def _cleanup_committed_fixtures(self):
		try:
			frappe.db.rollback()
		except Exception:
			pass
		if not self._created_warehouses and not self._created_vouchers and not self._created_svas:
			return
		wh_list = list(self._created_warehouses)
		sle_names = (
			frappe.get_all("YRP Stock Ledger Entry", filters={"warehouse": ["in", wh_list]}, pluck="name")
			if wh_list
			else []
		)
		sva_names = set(self._created_svas)
		if sle_names:
			sva_names.update(
				frappe.get_all(
					"YRP Stock Valuation Adjustment Source",
					filters={"target_sle": ["in", sle_names]},
					pluck="parent",
				)
			)
			sva_names.update(
				frappe.get_all(
					"YRP Stock Valuation Propagation Entry",
					filters={"target_sle": ["in", sle_names]},
					pluck="adjustment",
				)
			)
		if self._created_vouchers:
			sva_names.update(
				frappe.get_all(
					"YRP Stock Valuation Adjustment",
					filters={"source_name": ["in", self._created_vouchers]},
					pluck="name",
				)
			)
		if sva_names:
			sva_tuple = tuple(sva_names)
			frappe.db.sql("DELETE FROM `tabYRP Stock Valuation Propagation Entry` WHERE adjustment IN %s", (sva_tuple,))
			frappe.db.sql("DELETE FROM `tabYRP Stock Valuation Adjustment Source` WHERE parent IN %s", (sva_tuple,))
			frappe.db.sql("DELETE FROM `tabYRP Stock Valuation Adjustment` WHERE name IN %s", (sva_tuple,))
		if sle_names:
			sle_tuple = tuple(sle_names)
			frappe.db.sql(
				"DELETE FROM `tabYRP Stock Valuation Production Link` WHERE consumption_sle IN %s OR output_receipt_sle IN %s",
				(sle_tuple, sle_tuple),
			)
			frappe.db.sql("DELETE FROM `tabYRP Stock Ledger Entry` WHERE name IN %s", (sle_tuple,))
		if self._created_vouchers:
			vt = tuple(self._created_vouchers)
			frappe.db.sql("DELETE FROM `tabYRP Stock Entry Detail` WHERE parent IN %s", (vt,))
			frappe.db.sql("DELETE FROM `tabYRP Stock Entry` WHERE name IN %s", (vt,))
		if wh_list:
			frappe.db.sql("DELETE FROM `tabYRP Bin` WHERE warehouse IN %s", (tuple(wh_list),))
			frappe.db.sql("DELETE FROM `tabWarehouse` WHERE name IN %s", (tuple(wh_list),))
		frappe.db.commit()

	def _wh(self, label):
		w = _warehouse(f"MP-{label}")
		self._created_warehouses.append(w)
		return w

	def _se(self, purpose, qty, rate, *, from_wh=None, to_wh=None, posting_time="09:00:00"):
		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
		):
			doc = _stock_entry(
				self.item,
				self.uom,
				self.dimensions,
				purpose,
				qty,
				rate,
				from_warehouse=from_wh,
				to_warehouse=to_wh,
				posting_time=posting_time,
			)
		self._created_vouchers.append(doc.name)
		return doc

	def _spawn_python(self, code):
		return subprocess.Popen(
			[PYTHON_BIN, "-c", code],
			cwd=BENCH_SITES_DIR,
			stdout=subprocess.PIPE,
			stderr=subprocess.PIPE,
			text=True,
		)

	def _worker_preamble(self):
		return (
			"import os, time, frappe\n"
			"from unittest.mock import patch\n"
			"frappe.init(site='erp-migration-test.site')\n"
			"frappe.connect()\n"
			"frappe.set_user('Administrator')\n"
			"patch('yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment').start()\n"
		)

	# ------------------------------------------------------------------
	# 16. Real SIGKILL at each commit point: after build, mid-chunk, pre-complete
	# ------------------------------------------------------------------
	def test_sigkill_at_each_commit_point_resumes_to_exact_result(self):
		def setup_scenario(tag):
			w1, w_canc, w2, w3 = self._wh(f"{tag}-1"), self._wh(f"{tag}-C"), self._wh(f"{tag}-2"), self._wh(f"{tag}-3")
			r1 = self._se("Material Receipt", 10, 10, to_wh=w1, posting_time="09:00:00")
			with patch(
				"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
			):
				sva, _ = _create_sva(r1, 100, apply=True, key_suffix=f"kill-{tag}")  # 20/u
			self._created_svas.append(sva)
			self._se("Material Receipt", 10, 30, to_wh=w1, posting_time="09:01:00")
			tc = self._se("Send to Warehouse", 10, 0, from_wh=w1, to_wh=w_canc, posting_time="09:02:00")
			self._se("Send to Warehouse", 10, 0, from_wh=w1, to_wh=w2, posting_time="09:03:00")
			self._se("Send to Warehouse", 6, 0, from_wh=w2, to_wh=w3, posting_time="09:04:00")
			with patch(
				"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
			):
				tc.reload()
				tc.cancel()
			delta_sva = frappe.db.get_value(
				"YRP Stock Valuation Adjustment",
				{"source_name": tc.name, "adjustment_type": "Cancel FIFO Shift"},
				"name",
			)
			self.assertTrue(delta_sva)
			self._created_svas.append(delta_sva)
			frappe.db.commit()
			return {"W1": w1, "WC": w_canc, "W2": w2, "W3": w3}, delta_sva

		# Baseline uninterrupted run
		base_slots, base_sva = setup_scenario("base")
		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
		):
			process_adjustment(base_sva)
		frappe.db.commit()
		base_snap, base_total = _snapshot_by_slot(base_slots)

		kill_points = [
			(
				"after_build_initial",
				"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment._build_initial_entries",
			),
			(
				"mid_apply_chunk",
				"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment._apply_propagation_entry",
			),
			(
				"pre_complete",
				"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment._complete_adjustment",
			),
		]

		for label, target_fn in kill_points:
			with self.subTest(kill_point=label):
				slots, sva = setup_scenario(label)
				with tempfile.NamedTemporaryFile(delete=False) as tf:
					marker = tf.name
				os.unlink(marker)

				if label == "pre_complete":
					hook_body = (
						f"orig = mod._complete_adjustment\n"
						f"def wrapped(*a, **kw):\n"
						f"    open({marker!r}, 'w').write('ready')\n"
						f"    time.sleep(30)\n"
						f"    return orig(*a, **kw)\n"
						f"mod._complete_adjustment = wrapped\n"
					)
				elif label == "after_build_initial":
					hook_body = (
						f"orig = mod._build_initial_entries\n"
						f"def wrapped(*a, **kw):\n"
						f"    res = orig(*a, **kw)\n"
						f"    frappe.db.commit()\n"
						f"    open({marker!r}, 'w').write('ready')\n"
						f"    time.sleep(30)\n"
						f"    return res\n"
						f"mod._build_initial_entries = wrapped\n"
					)
				else:  # mid_apply_chunk: pause right AFTER 1st PE commits!
					hook_body = (
						f"orig = mod._apply_propagation_entry\n"
						f"count = [0]\n"
						f"def wrapped(*a, **kw):\n"
						f"    res = orig(*a, **kw)\n"
						f"    count[0] += 1\n"
						f"    if count[0] == 1:\n"
						f"        frappe.db.commit()\n"
						f"        open({marker!r}, 'w').write('ready')\n"
						f"        time.sleep(30)\n"
						f"    return res\n"
						f"mod._apply_propagation_entry = wrapped\n"
					)

				script = (
					self._worker_preamble()
					+ "import yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment as mod\n"
					+ hook_body
					+ f"mod.process_adjustment({sva!r})\n"
				)
				proc = self._spawn_python(script)
				try:
					deadline = time.monotonic() + 20
					while not os.path.exists(marker) and time.monotonic() < deadline:
						if proc.poll() is not None:
							out, err = proc.communicate()
							self.fail(f"Child exited early at {label}: rc={proc.returncode} stdout={out} stderr={err}")
						time.sleep(0.05)
					self.assertTrue(os.path.exists(marker), f"Marker never reached at {label}")
					os.kill(proc.pid, signal.SIGKILL)
					proc.wait(timeout=10)
				finally:
					if proc.poll() is None:
						os.kill(proc.pid, signal.SIGKILL)
					if os.path.exists(marker):
						os.unlink(marker)

				# Make heartbeat stale so sweep recovers it, then finish!
				frappe.db.rollback()
				frappe.db.set_value(
					"YRP Stock Valuation Adjustment",
					sva,
					"last_heartbeat",
					add_to_date(now_datetime(), minutes=-15),
					update_modified=False,
				)
				frappe.db.commit()
				with patch(
					"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
				) as mock_enq:
					recover_stalled_adjustments()
					self.assertIn(sva, [c.args[0] for c in mock_enq.call_args_list])
					for _ in range(10):
						if frappe.db.get_value("YRP Stock Valuation Adjustment", sva, "status") == "Completed":
							break
						process_adjustment(sva)
				frappe.db.commit()
				self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", sva, "status"), "Completed")
				_assert_oracle_equal(
					self,
					*_snapshot_by_slot(slots),
					base_snap,
					base_total,
					delta=0.001,
					msg=f"SIGKILL recovery at {label}",
				)

	# ------------------------------------------------------------------
	# 17. Duplicate worker in 2 processes on the same adjustment
	# ------------------------------------------------------------------
	def test_duplicate_worker_two_processes_same_adjustment(self):
		w1, w2, w3 = self._wh("Dup-1"), self._wh("Dup-2"), self._wh("Dup-3")
		r1 = self._se("Material Receipt", 10, 10, to_wh=w1, posting_time="09:00:00")
		self._se("Send to Warehouse", 10, 0, from_wh=w1, to_wh=w2, posting_time="09:01:00")
		self._se("Send to Warehouse", 6, 0, from_wh=w2, to_wh=w3, posting_time="09:02:00")
		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
		):
			sva, _ = _create_sva(r1, 100, apply=False, key_suffix="dup")
		self._created_svas.append(sva)
		frappe.db.commit()

		code = (
			self._worker_preamble()
			+ "from yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment import process_adjustment\n"
			+ f"process_adjustment({sva!r})\n"
		)
		p1 = self._spawn_python(code)
		p2 = self._spawn_python(code)
		out1, err1 = p1.communicate(timeout=30)
		out2, err2 = p2.communicate(timeout=30)
		self.assertEqual(p1.returncode, 0, f"p1 failed: {out1} {err1}")
		self.assertEqual(p2.returncode, 0, f"p2 failed: {out2} {err2}")

		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", sva, "status"), "Completed")
		_, total = _bucket_snapshot([w1, w2, w3])
		self.assertAlmostEqual(total, 200.0, delta=0.01)

	# ------------------------------------------------------------------
	# 18. Two simultaneous cancels in two processes on the same SVA bucket
	# ------------------------------------------------------------------
	def test_two_simultaneous_cancels_in_two_processes(self):
		w1, wc1, wc2, w2 = self._wh("Sim-1"), self._wh("Sim-C1"), self._wh("Sim-C2"), self._wh("Sim-2")
		r1 = self._se("Material Receipt", 10, 10, to_wh=w1, posting_time="09:00:00")
		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
		):
			sva, _ = _create_sva(r1, 100, apply=True, key_suffix="sim")  # 20/u
		self._created_svas.append(sva)
		self._se("Material Receipt", 10, 40, to_wh=w1, posting_time="09:01:00")
		t1 = self._se("Send to Warehouse", 5, 0, from_wh=w1, to_wh=wc1, posting_time="09:02:00")
		t2 = self._se("Send to Warehouse", 5, 0, from_wh=w1, to_wh=wc2, posting_time="09:03:00")
		self._se("Send to Warehouse", 10, 0, from_wh=w1, to_wh=w2, posting_time="09:04:00")
		frappe.db.commit()

		def cancel_code(name):
			return (
				self._worker_preamble()
				+ f"doc = frappe.get_doc('YRP Stock Entry', {name!r})\n"
				+ "doc.cancel()\n"
				+ "frappe.db.commit()\n"
			)

		p1 = self._spawn_python(cancel_code(t1.name))
		p2 = self._spawn_python(cancel_code(t2.name))
		out1, err1 = p1.communicate(timeout=30)
		out2, err2 = p2.communicate(timeout=30)
		self.assertEqual(p1.returncode, 0, f"cancel p1 failed: {out1} {err1}")
		self.assertEqual(p2.returncode, 0, f"cancel p2 failed: {out2} {err2}")

		frappe.db.rollback()
		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
		):
			for name in frappe.get_all(
				"YRP Stock Valuation Adjustment",
				filters={"source_name": ["in", [t1.name, t2.name]]},
				pluck="name",
				order_by="creation asc, name asc",
			):
				self._created_svas.append(name)
				process_adjustment(name)
		frappe.db.commit()

		# Clean oracle: W1 has R2 (10@40 = 400), W2 has R1+SVA (10@20 = 200), total = 600
		snap, total = _snapshot_by_slot({"W1": w1, "WC1": wc1, "WC2": wc2, "W2": w2})
		self.assertAlmostEqual(total, 600.0, delta=0.01)
		w1_val = sum(v for (_, slot, _), (_, v) in snap.items() if slot == "W1")
		w2_val = sum(v for (_, slot, _), (_, v) in snap.items() if slot == "W2")
		self.assertAlmostEqual(w1_val, 400.0, delta=0.01)
		self.assertAlmostEqual(w2_val, 200.0, delta=0.01)

	# ------------------------------------------------------------------
	# 19. Cancel while an SVA is actively applying in another process
	# ------------------------------------------------------------------
	def test_cancel_while_sva_actively_applying_in_other_process(self):
		w1, w2 = self._wh("Conc-1"), self._wh("Conc-2")
		r1 = self._se("Material Receipt", 10, 10, to_wh=w1, posting_time="09:00:00")
		t1 = self._se("Send to Warehouse", 10, 0, from_wh=w1, to_wh=w2, posting_time="09:01:00")
		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
		):
			sva, _ = _create_sva(r1, 100, apply=False, key_suffix="conc")
		self._created_svas.append(sva)
		frappe.db.commit()

		with tempfile.NamedTemporaryFile(delete=False) as tf1, tempfile.NamedTemporaryFile(delete=False) as tf2:
			paused_flag, resume_flag = tf1.name, tf2.name
		os.unlink(paused_flag)
		os.unlink(resume_flag)

		# Worker A applies PE-1 (on R1), commits, signals paused_flag, waits for resume_flag, then finishes!
		worker_code = (
			self._worker_preamble()
			+ "import yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment as mod\n"
			+ "orig = mod._apply_propagation_entry\n"
			+ "n = [0]\n"
			+ "def wrapped(*a, **kw):\n"
			+ "    res = orig(*a, **kw)\n"
			+ "    n[0] += 1\n"
			+ "    if n[0] == 1:\n"
			+ "        frappe.db.commit()\n"
			+ f"        open({paused_flag!r}, 'w').write('paused')\n"
			+ f"        while not os.path.exists({resume_flag!r}):\n"
			+ "            time.sleep(0.05)\n"
			+ "    return res\n"
			+ "mod._apply_propagation_entry = wrapped\n"
			+ f"mod.process_adjustment({sva!r})\n"
		)
		proc_a = self._spawn_python(worker_code)
		try:
			deadline = time.monotonic() + 20
			while not os.path.exists(paused_flag) and time.monotonic() < deadline:
				if proc_a.poll() is not None:
					out, err = proc_a.communicate()
					self.fail(f"Worker A exited early: {out} {err}")
				time.sleep(0.05)
			self.assertTrue(os.path.exists(paused_flag))

			# While Worker A holds the SVA mid-apply, Process B cancels T1 immediately!
			cancel_code = (
				self._worker_preamble()
				+ f"doc = frappe.get_doc('YRP Stock Entry', {t1.name!r})\n"
				+ "doc.cancel()\n"
				+ "frappe.db.commit()\n"
			)
			proc_b = self._spawn_python(cancel_code)
			out_b, err_b = proc_b.communicate(timeout=20)
			self.assertEqual(proc_b.returncode, 0, f"Concurrent cancel failed: {out_b} {err_b}")

			# Let Worker A finish!
			open(resume_flag, "w").write("go")
			out_a, err_a = proc_a.communicate(timeout=20)
			self.assertEqual(proc_a.returncode, 0, f"Worker A failed: {out_a} {err_a}")
		finally:
			for f in (paused_flag, resume_flag):
				if os.path.exists(f):
					os.unlink(f)
			if proc_a.poll() is None:
				os.kill(proc_a.pid, signal.SIGKILL)

		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", sva, "status"), "Completed")
		# All 200 (100 base + 100 SVA) sits cleanly on W1; W2 is 0!
		snap, total = _snapshot_by_slot({"W1": w1, "W2": w2})
		self.assertAlmostEqual(total, 200.0, delta=0.01)
		w1_val = sum(v for (_, slot, _), (_, v) in snap.items() if slot == "W1")
		self.assertAlmostEqual(w1_val, 200.0, delta=0.01)

	# ------------------------------------------------------------------
	# 20. Long adjustment worker on same stock while cancelling 20 docs consecutively
	# ------------------------------------------------------------------
	def test_long_worker_adjustment_while_cancelling_twenty_vouchers_consecutively(self):
		w_src = self._wh("LongW-Src")
		branch_whs = [self._wh(f"LongW-B{i}") for i in range(15)]
		hop2_whs = [self._wh(f"LongW-H{i}") for i in range(15)]
		canc_whs = [self._wh(f"LongW-C{i}") for i in range(20)]

		# Seed stock in W_src: R1 (200@10) + R2 (200@30)
		r1 = self._se("Material Receipt", 200, 10, to_wh=w_src, posting_time="08:00:00")
		self._se("Material Receipt", 200, 30, to_wh=w_src, posting_time="08:01:00")

		# 15 two-hop downstream branches (31 PEs total in SVA-long, all on the same stock!)
		t_sec = 0
		for i in range(15):
			t_sec += 2
			pt1 = f"08:{2 + t_sec // 60:02d}:{t_sec % 60:02d}"
			self._se("Send to Warehouse", 4, 0, from_wh=w_src, to_wh=branch_whs[i], posting_time=pt1)
			t_sec += 1
			pt2 = f"08:{2 + t_sec // 60:02d}:{t_sec % 60:02d}"
			self._se("Send to Warehouse", 2, 0, from_wh=branch_whs[i], to_wh=hop2_whs[i], posting_time=pt2)

		# 20 transfers from W_src to be cancelled one after the other while SVA-long is running!
		cancel_docs = []
		for i in range(20):
			t_sec += 2
			pt = f"08:{2 + t_sec // 60:02d}:{t_sec % 60:02d}"
			cancel_docs.append(
				self._se("Send to Warehouse", 5, 0, from_wh=w_src, to_wh=canc_whs[i], posting_time=pt)
			)

		# Create a queued SVA on R1 (+400 -> +2/u across all 50+ PEs!)
		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
		):
			sva, _ = _create_sva(r1, 400, apply=False, key_suffix="long-worker-20")
		self._created_svas.append(sva)
		frappe.db.commit()

		with tempfile.NamedTemporaryFile(delete=False) as tf:
			started_flag = tf.name
		os.unlink(started_flag)

		# Process A: runs process_adjustment(sva) continuously until Completed, pacing 20ms per PE
		# so it genuinely overlaps all 20 consecutive cancels and updates Adjustment after every PE!
		worker_code = (
			self._worker_preamble()
			+ "import yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment as mod\n"
			+ "orig = mod._apply_propagation_entry\n"
			+ "first = [True]\n"
			+ "def wrapped(*a, **kw):\n"
			+ "    if first[0]:\n"
			+ "        first[0] = False\n"
			+ f"        open({started_flag!r}, 'w').write('started')\n"
			+ "    time.sleep(0.02)\n"
			+ "    return orig(*a, **kw)\n"
			+ "mod._apply_propagation_entry = wrapped\n"
			+ "for _ in range(20):\n"
			+ f"    st = frappe.db.get_value('YRP Stock Valuation Adjustment', {sva!r}, 'status')\n"
			+ "    if st in ('Completed', 'Apply Failed'):\n"
			+ "        break\n"
			+ f"    mod.process_adjustment({sva!r})\n"
			+ "    frappe.db.rollback()\n"
		)

		cancel_names = [d.name for d in cancel_docs]
		canceller_code = (
			self._worker_preamble()
			+ "import json\n"
			+ f"names = {cancel_names!r}\n"
			+ "waits_ms = []\n"
			+ "for name in names:\n"
			+ "    t0 = time.perf_counter()\n"
			+ "    doc = frappe.get_doc('YRP Stock Entry', name)\n"
			+ "    doc.cancel()\n"
			+ "    frappe.db.commit()\n"
			+ "    waits_ms.append(round((time.perf_counter() - t0) * 1000.0, 1))\n"
			+ "print('CANCEL_WAITS:' + json.dumps(waits_ms))\n"
		)

		proc_w = self._spawn_python(worker_code)
		try:
			deadline = time.monotonic() + 20
			while not os.path.exists(started_flag) and time.monotonic() < deadline:
				if proc_w.poll() is not None:
					out_w, err_w = proc_w.communicate()
					self.fail(f"Worker exited before starting: {out_w} {err_w}")
				time.sleep(0.02)
			self.assertTrue(os.path.exists(started_flag), "Worker never entered _apply_propagation_entry")

			proc_c = self._spawn_python(canceller_code)
			out_c, err_c = proc_c.communicate(timeout=90)
			out_w, err_w = proc_w.communicate(timeout=90)
			self.assertEqual(proc_c.returncode, 0, f"Canceller failed: stdout={out_c}\nstderr={err_c}")
			self.assertEqual(proc_w.returncode, 0, f"Worker failed: stdout={out_w}\nstderr={err_w}")
		finally:
			if os.path.exists(started_flag):
				os.unlink(started_flag)
			if proc_w.poll() is None:
				os.kill(proc_w.pid, signal.SIGKILL)

		import json as _json

		wait_line = next((l for l in out_c.splitlines() if l.startswith("CANCEL_WAITS:")), "")
		self.assertTrue(wait_line, f"Missing CANCEL_WAITS in stdout: {out_c}")
		waits = _json.loads(wait_line.split("CANCEL_WAITS:", 1)[1])
		self.assertEqual(len(waits), 20)
		print(
			f"\n[CONCURRENT-20-CANCELS] count=20 failures=0 max_wait_ms={max(waits):.1f} "
			f"avg_wait_ms={sum(waits)/len(waits):.1f}",
			flush=True,
		)

		# Drain any Cancel FIFO Shift SVAs created during the 20 cancels and verify conservation!
		frappe.db.rollback()
		with patch(
			"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.enqueue_adjustment"
		):
			delta_svas = frappe.get_all(
				"YRP Stock Valuation Adjustment",
				filters={"source_name": ["in", cancel_names]},
				pluck="name",
				order_by="creation asc, name asc",
			)
			for ds in delta_svas:
				self._created_svas.append(ds)
				for _ in range(10):
					if frappe.db.get_value("YRP Stock Valuation Adjustment", ds, "status") == "Completed":
						break
					process_adjustment(ds)
			# Finish sva if any chunk remained
			for _ in range(10):
				if frappe.db.get_value("YRP Stock Valuation Adjustment", sva, "status") == "Completed":
					break
				process_adjustment(sva)
		frappe.db.commit()

		self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", sva, "status"), "Completed")
		for ds in delta_svas:
			self.assertEqual(frappe.db.get_value("YRP Stock Valuation Adjustment", ds, "status"), "Completed")

		all_whs = [w_src, *branch_whs, *hop2_whs, *canc_whs]
		_, grand_total = _bucket_snapshot(all_whs)
		# Expected total value: R1 (200*10 + 400 = 2400) + R2 (200*30 = 6000) = 8400.00 exact!
		self.assertAlmostEqual(grand_total, 8400.0, delta=0.01)

	# ------------------------------------------------------------------
	# 21. Two unrelated documents submitted concurrently in neighbouring buckets
	# ------------------------------------------------------------------
	def test_two_unrelated_documents_submitted_concurrently_in_neighbouring_buckets(self):
		# Neighbouring buckets (same item & dims, adjacent warehouse names)
		w_a = self._wh("Neigh-A")
		w_b = self._wh("Neigh-B")
		self._se("Material Receipt", 100, 15, to_wh=w_a, posting_time="08:00:00")
		self._se("Material Receipt", 100, 25, to_wh=w_b, posting_time="08:00:00")
		frappe.db.commit()

		def submit_loop_code(wh, start_min):
			return (
				self._worker_preamble()
				+ "import json\n"
				+ "from yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.test_yrp_stock_valuation_adjustment import _stock_entry\n"
				+ f"item, uom, dims = {self.item!r}, {self.uom!r}, {self.dimensions!r}\n"
				+ "created = []\n"
				+ "for i in range(10):\n"
				+ f"    pt = f'09:{{{start_min} + i:02d}}:00'\n"
				+ f"    d = _stock_entry(item, uom, dims, 'Material Issue', 2, 0, from_warehouse={wh!r}, posting_time=pt)\n"
				+ "    frappe.db.commit()\n"
				+ "    created.append(d.name)\n"
				+ "print('CREATED:' + json.dumps(created))\n"
			)

		p_a = self._spawn_python(submit_loop_code(w_a, 1))
		p_b = self._spawn_python(submit_loop_code(w_b, 1))
		out_a, err_a = p_a.communicate(timeout=45)
		out_b, err_b = p_b.communicate(timeout=45)

		import json as _json

		for out in (out_a, out_b):
			for line in out.splitlines():
				if line.startswith("CREATED:"):
					self._created_vouchers.extend(_json.loads(line.split("CREATED:", 1)[1]))

		self.assertEqual(p_a.returncode, 0, f"Process A failed: {out_a}\n{err_a}")
		self.assertEqual(p_b.returncode, 0, f"Process B failed: {out_b}\n{err_b}")
		frappe.db.rollback()
		snap, total = _snapshot_by_slot({"A": w_a, "B": w_b})
		# A: (100 - 20) * 15 = 1200; B: (100 - 20) * 25 = 2000; total = 3200
		self.assertAlmostEqual(total, 3200.0, delta=0.01)

