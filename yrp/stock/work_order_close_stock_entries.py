"""Stock Entry valuation, re-close bucket tracking, and lineage checks for Work Order close."""

import frappe
from frappe import _
from frappe.utils import cint, escape_html, flt

from yrp.stock.dimensions import get_dimension_fieldnames, get_valuation_dimensions
from yrp.stock.job_worker_variant import get_job_worker_stock_variant

QTY_TOLERANCE = 0.000001
LINEAGE_BUCKET_CHUNK_SIZE = 50
LINEAGE_STOCK_ENTRY_PURPOSES = frozenset(
	{"Send to Warehouse", "Receive at Warehouse", "DC Completion", "GRN Completion"}
)


def bucket_key(item, warehouse, dimensions):
	return (item, warehouse, tuple(sorted((k, v or None) for k, v in (dimensions or {}).items())))


def get_bucket_balance(
	remaining_by_bucket,
	bucket,
	item,
	warehouse,
	dimensions,
	posting_date,
	posting_time,
	get_stock_balance,
):
	if bucket not in remaining_by_bucket:
		balance, valuation_rate = get_stock_balance(
			item,
			warehouse,
			posting_date=posting_date,
			posting_time=posting_time,
			with_valuation_rate=True,
			**dimensions,
		)
		remaining_by_bucket[bucket] = {
			"qty": max(flt(balance), 0),
			"valuation_rate": flt(valuation_rate),
		}
	return remaining_by_bucket[bucket]


def get_last_close_valuation_creation(work_order):
	"""Creation timestamp of the latest active Work Order Excess Usage adjustment."""
	rows = frappe.db.sql(
		"""
		SELECT adjustment.creation
		FROM `tabYRP Stock Valuation Adjustment` adjustment
		WHERE adjustment.source_doctype = 'YRP Work Order'
		  AND adjustment.source_name = %(work_order)s
		  AND adjustment.adjustment_type = 'Work Order Excess Usage'
		  AND adjustment.docstatus = 1
		  AND NOT EXISTS (
			SELECT 1
			FROM `tabYRP Stock Valuation Adjustment` reversal
			WHERE reversal.reversal_of = adjustment.name AND reversal.docstatus = 1
		  )
		ORDER BY adjustment.creation DESC, adjustment.name DESC
		LIMIT 1
		""",
		{"work_order": work_order},
	)
	return rows[0][0] if rows else None


def get_new_work_order_stock_buckets_since(work_order, warehouse, since):
	"""Buckets that received new stock at the supplier for this Work Order after `since` (DC or Stock Entry)."""
	if not since:
		return set()
	rows = frappe.db.sql(
		"""
		SELECT sle.*
		FROM `tabYRP Stock Ledger Entry` sle
		LEFT JOIN `tabYRP Delivery Challan` dc
		  ON sle.voucher_type = 'YRP Delivery Challan' AND dc.name = sle.voucher_no
		LEFT JOIN `tabYRP Stock Entry` se
		  ON sle.voucher_type = 'YRP Stock Entry' AND se.name = sle.voucher_no
		LEFT JOIN `tabYRP Delivery Challan` comp_dc
		  ON se.purpose = 'DC Completion'
		 AND se.against = 'YRP Delivery Challan'
		 AND comp_dc.name = se.against_id
		LEFT JOIN `tabYRP Stock Entry` out_se
		  ON se.purpose = 'Receive at Warehouse'
		 AND out_se.name = se.outgoing_stock_entry
		WHERE sle.is_cancelled = 0
		  AND sle.qty > 0
		  AND sle.warehouse = %(warehouse)s
		  AND sle.creation > %(since)s
		  AND (
			(dc.docstatus = 1 AND dc.work_order = %(work_order)s)
			OR (se.docstatus = 1 AND comp_dc.docstatus = 1 AND comp_dc.work_order = %(work_order)s)
			OR (
				se.docstatus = 1
				AND se.purpose = 'Send to Warehouse'
				AND se.against = 'YRP Work Order'
				AND se.against_id = %(work_order)s
			)
			OR (
				se.docstatus = 1
				AND se.purpose = 'Receive at Warehouse'
				AND (
					(se.against = 'YRP Work Order' AND se.against_id = %(work_order)s)
					OR (
						out_se.docstatus = 1
						AND out_se.purpose = 'Send to Warehouse'
						AND out_se.against = 'YRP Work Order'
						AND out_se.against_id = %(work_order)s
					)
				)
			)
		  )
		""",
		{"work_order": work_order, "warehouse": warehouse, "since": since},
		as_dict=True,
	)
	if not rows:
		return set()
	dim_fields = get_dimension_fieldnames()
	return {
		bucket_key(row.item, warehouse, {fn: row.get(fn) for fn in dim_fields})
		for row in rows
	}


def build_transfer_stock_entry_write_offs(
	doc,
	warehouse,
	posting_date,
	posting_time,
	precision,
	bucket_state,
	get_stock_balance,
):
	"""Return (entries, plans) for unconsumed stock arrived via Send/Receive Stock Entries against the WO."""
	arrived_rows = _get_arrived_transfer_stock_entries(doc.name, warehouse)
	if not arrived_rows:
		return [], []

	dim_fields = get_dimension_fieldnames()
	grouped = _group_arrived_transfers(doc, warehouse, arrived_rows, dim_fields)
	if not grouped:
		return [], []

	grn_consumed = _get_wo_grn_consumed_by_bucket(doc.name, warehouse, dim_fields)
	unreversed_close = _get_unreversed_close_qty_by_bucket(doc.name, warehouse, dim_fields)

	entries = []
	plans = []
	for index, (bucket, group) in enumerate(grouped.items(), start=1):
		leftover = _transfer_bucket_leftover(
			bucket, group["arrived_qty"], bucket_state, grn_consumed, unreversed_close, precision
		)
		if leftover <= QTY_TOLERANCE:
			continue

		balance = get_bucket_balance(
			bucket_state.remaining,
			bucket,
			group["item"],
			warehouse,
			group["dimensions"],
			posting_date,
			posting_time,
			get_stock_balance,
		)
		reduce_stock_qty = min(leftover, balance["qty"])
		if reduce_stock_qty <= QTY_TOLERANCE:
			continue

		deliv_infos = bucket_state.deliverable_rows.get(bucket) or []
		primary_deliv = deliv_infos[0] if deliv_infos else None
		factor = primary_deliv["factor"] if primary_deliv else 1.0
		voucher_detail_no = primary_deliv["row"].name if primary_deliv else group["detail_no"]
		uom = primary_deliv["row"].uom if primary_deliv else group["uom"]
		stock_uom = primary_deliv["stock_uom"] if primary_deliv else group["uom"]

		result_key = f"wo-close-se:{index}"
		entries.append(
			{
				"item": group["item"],
				"warehouse": warehouse,
				"uom": stock_uom,
				"voucher_type": doc.doctype,
				"voucher_no": doc.name,
				"voucher_detail_no": voucher_detail_no,
				"posting_date": posting_date,
				"posting_time": posting_time,
				"qty": -reduce_stock_qty,
				"rate": 0,
				"outgoing_rate": flt(balance["valuation_rate"]),
				"is_cancelled": 0,
				"_result_key": result_key,
				**group["dimensions"],
			}
		)
		plans.append(
			{
				"result_key": result_key,
				"deliverable": primary_deliv["row"] if primary_deliv else None,
				"item_variant": group["item"],
				"uom": uom,
				"quantity": reduce_stock_qty / factor,
				"stock_quantity": reduce_stock_qty,
				"stock_uom": stock_uom,
				"dimensions": group["dimensions"],
				"bucket": bucket,
				"is_transfer_se": True,
				"stock_entries": sorted(group["stock_entries"]),
			}
		)
		balance["qty"] -= reduce_stock_qty

	return entries, plans


def get_consumed_stock_entry_plans(doc, warehouse):
	"""Unallocated Material Issue / Material Consumed SLEs against this WO, as filtered by the Work Order."""
	rows = frappe.db.sql(
		"""
		SELECT sle.*
		FROM `tabYRP Stock Ledger Entry` sle
		INNER JOIN `tabYRP Stock Entry` se ON se.name = sle.voucher_no
		WHERE sle.voucher_type = 'YRP Stock Entry'
		  AND sle.is_cancelled = 0
		  AND sle.qty < 0
		  AND sle.paired_stock_ledger_entry IS NULL
		  AND se.docstatus = 1
		  AND se.against = 'YRP Work Order'
		  AND se.against_id = %(work_order)s
		  AND se.purpose IN ('Material Issue', 'Material Consumed')
		  AND NOT EXISTS (
			SELECT 1
			FROM `tabYRP Stock Valuation Production Link` link
			WHERE link.consumption_sle = sle.name
			  AND link.source_doctype = 'YRP Work Order'
			  AND link.source_name = %(work_order)s
			  AND link.active = 1
		  )
		ORDER BY sle.posting_datetime, sle.creation, sle.name
		""",
		{"work_order": doc.name},
		as_dict=True,
	)
	if not rows:
		return []

	dim_fields = get_dimension_fieldnames()
	plans = []
	for row in doc.filter_close_consumption(rows, warehouse):
		stock_qty = abs(flt(row.qty))
		value = abs(flt(row.stock_value_difference))
		if stock_qty <= QTY_TOLERANCE or value <= QTY_TOLERANCE:
			continue
		plans.append(
			{
				"source_row": row.voucher_detail_no or row.name,
				"stock_entry": row.voucher_no,
				"item_variant": row.item,
				"stock_quantity": stock_qty,
				"stock_uom": row.uom,
				"dimensions": {fn: row.get(fn) for fn in dim_fields},
				"ledger_detail": {
					"sle": row.name,
					"qty": stock_qty,
					"value": value,
					"rate": value / stock_qty,
				},
			}
		)
	return plans


def find_missing_downstream_lineage(outputs):
	"""Walk downstream consumption from output receipts using process_adjustment rules; return first missing SLE."""
	output_sles = list(dict.fromkeys(o.output_receipt_sle for o in (outputs or []) if o.get("output_receipt_sle")))
	if not output_sles:
		return None

	val_dims = tuple(get_valuation_dimensions())
	dim_cols = "".join(f", `{d}`" for d in val_dims)
	visited_receipts = set()
	visited_outgoings = set()
	frontier = output_sles

	while frontier:
		batch = [sle for sle in frontier if sle not in visited_receipts]
		frontier = []
		if not batch:
			break
		visited_receipts.update(batch)

		receipts = frappe.db.sql(
			f"""
			SELECT name, item, warehouse, posting_datetime{dim_cols}
			FROM `tabYRP Stock Ledger Entry`
			WHERE name IN %(names)s AND is_cancelled = 0 AND qty > 0
			""",
			{"names": tuple(batch)},
			as_dict=True,
		)
		if not receipts:
			continue

		outgoings = _get_downstream_outgoings_for_receipts(receipts, val_dims, visited_outgoings)
		if not outgoings:
			continue

		links_by_out = _get_active_production_links_map(outgoings)
		valid_paired = _get_valid_paired_receipt_set(outgoings)

		for out in outgoings:
			links = links_by_out.get(out.name)
			if links:
				if sum(max(flt(link.allocation_weight), 0) for link in links) <= 0:
					return out.name
				for link in links:
					if link.output_receipt_sle not in visited_receipts:
						frontier.append(link.output_receipt_sle)
				continue
			if out.paired_stock_ledger_entry and out.paired_stock_ledger_entry in valid_paired:
				if out.paired_stock_ledger_entry not in visited_receipts:
					frontier.append(out.paired_stock_ledger_entry)
				continue
			if _outgoing_requires_persisted_lineage(out):
				return out.name

	return None


def get_skipped_lineage_comment(plans, missing_sle):
	lines = []
	for plan in plans:
		value = flt((plan.get("ledger_detail") or {}).get("value"))
		qty = f"{round(flt(plan.get('stock_quantity')), 3):g}"
		uom = plan.get("stock_uom") or plan.get("uom") or ""
		if plan.get("stock_entry"):
			label = _("Material Issue {0}").format(escape_html(plan["stock_entry"]))
		else:
			se_list = ", ".join(plan.get("stock_entries") or [])
			label = (
				_("Stock Entry transfer ({0})").format(escape_html(se_list))
				if se_list
				else _("Stock Entry transfer")
			)
		lines.append(
			_("{0}: {1} {2} {3} (₹{4})").format(
				label,
				escape_html(plan["item_variant"]),
				qty,
				uom,
				f"{value:,.2f}",
			)
		)
	header = _(
		"Stock Entry valuation skipped on close because downstream consumption {0} is missing valuation lineage:"
	).format(escape_html(missing_sle))
	return "<br>".join([header, *lines])


def _get_arrived_transfer_stock_entries(work_order, warehouse):
	return frappe.db.sql(
		"""
		SELECT sle.*
		FROM `tabYRP Stock Ledger Entry` sle
		INNER JOIN `tabYRP Stock Entry` se ON se.name = sle.voucher_no
		LEFT JOIN `tabYRP Stock Entry` out_se ON out_se.name = se.outgoing_stock_entry
		WHERE sle.voucher_type = 'YRP Stock Entry'
		  AND sle.is_cancelled = 0
		  AND sle.qty > 0
		  AND sle.warehouse = %(warehouse)s
		  AND se.docstatus = 1
		  AND (
			(
				se.purpose = 'Send to Warehouse'
				AND se.against = 'YRP Work Order'
				AND se.against_id = %(work_order)s
			)
			OR (
				se.purpose = 'Receive at Warehouse'
				AND (
					(se.against = 'YRP Work Order' AND se.against_id = %(work_order)s)
					OR (
						out_se.docstatus = 1
						AND out_se.purpose = 'Send to Warehouse'
						AND out_se.against = 'YRP Work Order'
						AND out_se.against_id = %(work_order)s
					)
				)
			)
		  )
		ORDER BY sle.posting_datetime, sle.creation, sle.name
		""",
		{"work_order": work_order, "warehouse": warehouse},
		as_dict=True,
	)


def _group_arrived_transfers(doc, warehouse, arrived_rows, dim_fields):
	grouped = {}
	for row in arrived_rows:
		if get_job_worker_stock_variant(doc, row.item) != row.item:
			continue
		dims = {fn: row.get(fn) for fn in dim_fields}
		bucket = bucket_key(row.item, warehouse, dims)
		group = grouped.setdefault(
			bucket,
			{
				"item": row.item,
				"uom": row.uom,
				"dimensions": dims,
				"detail_no": row.voucher_detail_no or row.name,
				"arrived_qty": 0.0,
				"stock_entries": set(),
			},
		)
		group["arrived_qty"] += flt(row.qty)
		if row.get("voucher_no"):
			group["stock_entries"].add(row.voucher_no)
	return grouped


def _transfer_bucket_leftover(bucket, arrived_qty, bucket_state, grn_consumed, unreversed_close, precision):
	if bucket_state.deliverable_rows.get(bucket):
		# Deliverable rows already netted DC delivered - stock_update; subtract over-consumption
		# above DC plus any raw GRN consumption not reflected in deliverable.stock_update.
		extra_grn = max(flt(grn_consumed.get(bucket)) - flt(bucket_state.stock_update.get(bucket)), 0.0)
		consumed = flt(bucket_state.overconsumed.get(bucket)) + extra_grn
	else:
		consumed = flt(grn_consumed.get(bucket)) + flt(unreversed_close.get(bucket))
	return flt(arrived_qty - consumed, precision)


def _get_wo_grn_consumed_by_bucket(work_order, warehouse, dim_fields):
	dim_sql = "".join(f", sle.`{fieldname}`" for fieldname in dim_fields)
	rows = frappe.db.sql(
		f"""
		SELECT sle.item, sle.warehouse, ABS(sle.qty) AS qty{dim_sql}
		FROM `tabYRP Stock Ledger Entry` sle
		INNER JOIN `tabYRP Goods Received Note` g ON g.name = sle.voucher_no
		WHERE sle.voucher_type = 'YRP Goods Received Note'
		  AND sle.is_cancelled = 0
		  AND sle.qty < 0
		  AND sle.warehouse = %(warehouse)s
		  AND g.docstatus = 1
		  AND g.against = 'YRP Work Order'
		  AND g.against_id = %(work_order)s
		  AND g.is_return = 0
		  AND g.is_rework = 0
		""",
		{"work_order": work_order, "warehouse": warehouse},
		as_dict=True,
	)
	totals = {}
	for row in rows or []:
		dims = {fn: row.get(fn) for fn in dim_fields}
		key = bucket_key(row.item, warehouse, dims)
		totals[key] = totals.get(key, 0.0) + flt(row.qty)
	return totals


def _get_unreversed_close_qty_by_bucket(work_order, warehouse, dim_fields):
	from yrp.stock.work_order_reopen import get_unreversed_close_entries

	correction_details = set()
	if frappe.db.exists("DocType", "YRP Work Order Correction"):
		correction_names = frappe.get_all(
			"YRP Work Order Correction",
			filters={"work_order": work_order, "docstatus": 1},
			pluck="name",
		)
		if correction_names:
			correction_details = set(
				frappe.get_all(
					"YRP Work Order Deliverables",
					filters={"parent": ["in", correction_names], "parenttype": "YRP Work Order Correction"},
					pluck="name",
				)
			)
	totals = {}
	for entry in get_unreversed_close_entries(work_order) or []:
		if entry.warehouse != warehouse or entry.voucher_detail_no in correction_details:
			continue
		dims = {fn: entry.get(fn) for fn in dim_fields}
		key = bucket_key(entry.item, warehouse, dims)
		totals[key] = totals.get(key, 0.0) + abs(flt(entry.qty))
	return totals


def _get_downstream_outgoings_for_receipts(receipts, val_dims, visited_outgoings):
	buckets = {}
	for row in receipts:
		key = (row.item, row.warehouse, tuple(row.get(d) for d in val_dims))
		if key not in buckets or row.posting_datetime < buckets[key]:
			buckets[key] = row.posting_datetime

	items = list(buckets.items())
	outgoings = []
	for start in range(0, len(items), LINEAGE_BUCKET_CHUNK_SIZE):
		chunk = items[start : start + LINEAGE_BUCKET_CHUNK_SIZE]
		clauses = []
		params = []
		for (item, warehouse, dim_vals), min_dt in chunk:
			parts = ["sle.item = %s", "sle.warehouse = %s", "sle.posting_datetime >= %s"]
			params.extend([item, warehouse, min_dt])
			for dim, val in zip(val_dims, dim_vals, strict=False):
				if val is None:
					parts.append(f"sle.`{dim}` IS NULL")
				else:
					parts.append(f"sle.`{dim}` = %s")
					params.append(val)
			clauses.append("(" + " AND ".join(parts) + ")")

		rows = frappe.db.sql(
			f"""
			SELECT sle.name, sle.voucher_type, sle.voucher_no, sle.paired_stock_ledger_entry,
			       se.purpose AS se_purpose
			FROM `tabYRP Stock Ledger Entry` sle
			LEFT JOIN `tabYRP Stock Entry` se
			  ON sle.voucher_type = 'YRP Stock Entry' AND se.name = sle.voucher_no
			WHERE sle.is_cancelled = 0
			  AND sle.qty < 0
			  AND ({" OR ".join(clauses)})
			""",
			tuple(params),
			as_dict=True,
		)
		for row in rows:
			if row.name not in visited_outgoings:
				visited_outgoings.add(row.name)
				outgoings.append(row)
	return outgoings


def _get_active_production_links_map(outgoings):
	rows = frappe.db.sql(
		"""
		SELECT consumption_sle, output_receipt_sle, allocation_weight
		FROM `tabYRP Stock Valuation Production Link`
		WHERE consumption_sle IN %(names)s AND active = 1
		""",
		{"names": tuple(row.name for row in outgoings)},
		as_dict=True,
	)
	by_out = {}
	for row in rows:
		by_out.setdefault(row.consumption_sle, []).append(row)
	return by_out


def _get_valid_paired_receipt_set(outgoings):
	paired_ids = tuple({row.paired_stock_ledger_entry for row in outgoings if row.paired_stock_ledger_entry})
	if not paired_ids:
		return set()
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabYRP Stock Ledger Entry`
		WHERE name IN %(names)s AND is_cancelled = 0 AND qty > 0
		""",
		{"names": paired_ids},
		as_dict=True,
	)
	return {row.name for row in rows}


def _outgoing_requires_persisted_lineage(out):
	if out.voucher_type in {"YRP Delivery Challan", "YRP Goods Received Note"}:
		return True
	return out.voucher_type == "YRP Stock Entry" and out.se_purpose in LINEAGE_STOCK_ENTRY_PURPOSES


def handle_work_order_close_cancel(*, voucher_type, voucher_no, cancelled_sles):
	"""Delta-only hook for YRP cancel valuation adjustments (Rules 4 & 5).

	- Rule 4 (cancelled Material Issue / Material Consumed allocated at WO close):
	  posts a signed negative Work Order Excess Usage adjustment removing its net share from active GRNs.
	- Rule 5 (cancelled WO GRN that was a target of WO close):
	  posts a signed positive Work Order Excess Usage adjustment spreading its net share over the
	  Work Order's remaining active GRNs, or restores/comments when no active GRNs remain.
	"""
	from yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment import (
		_chunked,
		_hash_key,
		create_adjustment,
		register_production_links,
	)

	sle_names = sorted({r.name for r in (cancelled_sles or []) if r.get("name")})
	if not sle_names:
		return []
	sle_name_set = set(sle_names)
	dates = [r.posting_date for r in cancelled_sles if r.get("posting_date")]
	effective_date = min(dates) if dates else frappe.utils.nowdate()
	created = []

	# Rule 4: cancelled Material Issue / Consumed that was allocated at Work Order close.
	mi_work_orders = set()
	for chunk in _chunked(sle_names):
		mi_work_orders.update(
			frappe.db.sql(
				"""
				SELECT DISTINCT a.source_name
				FROM `tabYRP Stock Valuation Adjustment Source` s
				INNER JOIN `tabYRP Stock Valuation Adjustment` a ON a.name = s.parent
				WHERE s.source_sle IN %(sles)s
				  AND a.docstatus = 1
				  AND a.status != 'Reversed'
				  AND a.adjustment_type = 'Work Order Excess Usage'
				  AND a.source_doctype = 'YRP Work Order'
				""",
				{"sles": tuple(chunk)},
				pluck=True,
			)
		)
	for wo_name in sorted(mi_work_orders):
		rows = []
		for chunk in _chunked(sle_names):
			rows.extend(
				frappe.db.sql(
					"""
					SELECT s.source_sle, MAX(s.source_row) AS source_row, s.target_sle,
					       MAX(s.stock_dimensions) AS stock_dimensions,
					       SUM(s.difference) AS net_diff, SUM(s.quantity) AS net_qty,
					       MAX(sle.item) AS item, MAX(sle.qty) AS target_qty, MAX(sle.rate) AS target_rate,
					       MAX(sle.valuation_adjustment_value) AS target_overlay
					FROM `tabYRP Stock Valuation Adjustment Source` s
					INNER JOIN `tabYRP Stock Valuation Adjustment` a ON a.name = s.parent
					INNER JOIN `tabYRP Stock Ledger Entry` sle ON sle.name = s.target_sle
					WHERE a.docstatus = 1
					  AND a.status != 'Reversed'
					  AND a.adjustment_type = 'Work Order Excess Usage'
					  AND a.source_doctype = 'YRP Work Order'
					  AND a.source_name = %(wo)s
					  AND s.source_sle IN %(sles)s
					  AND sle.is_cancelled = 0
					  AND sle.qty > 0
					GROUP BY s.source_sle, s.target_sle
					""",
					{"wo": wo_name, "sles": tuple(chunk)},
					as_dict=True,
				)
			)
		allocations = []
		for r in rows:
			net_diff = flt(r.net_diff, 6)
			if abs(net_diff) <= QTY_TOLERANCE:
				continue
			t_qty = flt(r.target_qty)
			cur_val = t_qty * flt(r.target_rate) + flt(r.target_overlay)
			neg_diff = flt(-net_diff, 6)
			allocations.append(
				{
					"source_row": r.source_row,
					"source_sle": r.source_sle,
					"target_sle": r.target_sle,
					"item": r.item,
					"quantity": flt(r.net_qty, 6),
					"old_rate": cur_val / t_qty if t_qty else 0,
					"new_rate": (cur_val + neg_diff) / t_qty if t_qty else 0,
					"difference": neg_diff,
					"allocation_weight": t_qty,
					"stock_dimensions": r.stock_dimensions,
				}
			)
		if allocations:
			adj = create_adjustment(
				adjustment_type="Work Order Excess Usage",
				source_doctype="YRP Work Order",
				source_name=wo_name,
				effective_date=effective_date,
				allocations=allocations,
				idempotency_key=_hash_key("wo-mi-cancel", wo_name, voucher_no, ",".join(sle_names)),
				bypass_settings_gate=True,
			)
			if adj:
				created.append(adj)

	# Rule 5: cancelled GRN that was a target of Work Order close.
	grn_work_orders = set()
	for chunk in _chunked(sle_names):
		grn_work_orders.update(
			frappe.db.sql(
				"""
				SELECT DISTINCT a.source_name
				FROM `tabYRP Stock Valuation Adjustment Source` s
				INNER JOIN `tabYRP Stock Valuation Adjustment` a ON a.name = s.parent
				WHERE s.target_sle IN %(sles)s
				  AND a.docstatus = 1
				  AND a.status != 'Reversed'
				  AND a.adjustment_type = 'Work Order Excess Usage'
				  AND a.source_doctype = 'YRP Work Order'
				""",
				{"sles": tuple(chunk)},
				pluck=True,
			)
		)
	if not grn_work_orders:
		return created

	from yrp.stock.work_order_close import get_work_order_output_allocations

	for wo_name in sorted(grn_work_orders):
		merged_shares = {}
		for chunk in _chunked(sle_names):
			for g in frappe.db.sql(
				"""
				SELECT s.source_sle, MAX(s.source_row) AS source_row, MAX(s.stock_dimensions) AS stock_dimensions,
				       SUM(s.difference) AS net_diff, SUM(s.quantity) AS net_qty,
				       MAX(src.is_cancelled) AS src_cancelled, MAX(src.voucher_type) AS src_voucher_type,
				       MAX(src.voucher_no) AS src_voucher_no, MAX(src.item) AS src_item
				FROM `tabYRP Stock Valuation Adjustment Source` s
				INNER JOIN `tabYRP Stock Valuation Adjustment` a ON a.name = s.parent
				LEFT JOIN `tabYRP Stock Ledger Entry` src ON src.name = s.source_sle
				WHERE a.docstatus = 1
				  AND a.status != 'Reversed'
				  AND a.adjustment_type = 'Work Order Excess Usage'
				  AND a.source_doctype = 'YRP Work Order'
				  AND a.source_name = %(wo)s
				  AND s.target_sle IN %(sles)s
				GROUP BY s.source_sle
				""",
				{"wo": wo_name, "sles": tuple(chunk)},
				as_dict=True,
			):
				acc = merged_shares.get(g.source_sle)
				if acc is None:
					merged_shares[g.source_sle] = frappe._dict(g)
				else:
					acc.net_diff = flt(acc.net_diff) + flt(g.net_diff)
					acc.net_qty = flt(acc.net_qty) + flt(g.net_qty)
		surviving_groups = [
			g
			for g in merged_shares.values()
			if abs(flt(g.net_diff)) > QTY_TOLERANCE
			and not (g.source_sle and (g.source_sle in sle_name_set or cint(g.src_cancelled)))
		]
		if not surviving_groups:
			continue

		work_order = frappe.get_doc("YRP Work Order", wo_name)
		remaining_outputs = get_work_order_output_allocations(work_order)
		allocations = []
		production_links = []

		if remaining_outputs:
			# Case 5A: spread the cancelled GRN's net share over remaining active GRN outputs.
			weights = sum(flt(out.allocation_weight) for out in remaining_outputs)
			for group in surviving_groups:
				total_diff = flt(group.net_diff, 6)
				total_qty = flt(group.net_qty, 6)
				if abs(total_diff) <= QTY_TOLERANCE or weights <= 0:
					continue
				assigned_val = 0.0
				assigned_qty = 0.0
				for idx, out in enumerate(remaining_outputs):
					is_last = idx == len(remaining_outputs) - 1
					share = flt(out.allocation_weight) / weights
					val_share = flt(total_diff - assigned_val, 6) if is_last else flt(total_diff * share, 6)
					qty_share = flt(total_qty - assigned_qty, 6) if is_last else flt(total_qty * share, 6)
					assigned_val += val_share
					assigned_qty += qty_share
					allocations.append(
						{
							"source_row": group.source_row,
							"source_sle": group.source_sle,
							"target_sle": out.output_receipt_sle,
							"item": out.output_item,
							"quantity": qty_share,
							"old_rate": flt(out.rate),
							"new_rate": flt(out.rate) + val_share / flt(out.allocation_weight),
							"difference": val_share,
							"allocation_weight": out.allocation_weight,
							"stock_dimensions": group.stock_dimensions,
						}
					)
					if group.source_sle:
						production_links.append(
							{
								"consumption_sle": group.source_sle,
								"output_receipt_sle": out.output_receipt_sle,
								"source_row": group.source_row,
								"input_quantity": qty_share,
								"allocation_weight": out.allocation_weight,
								"stock_dimensions": group.stock_dimensions or "{}",
							}
						)
			if production_links:
				register_production_links("YRP Work Order", wo_name, production_links)
			if allocations:
				adj = create_adjustment(
					adjustment_type="Work Order Excess Usage",
					source_doctype="YRP Work Order",
					source_name=wo_name,
					effective_date=effective_date,
					allocations=allocations,
					idempotency_key=_hash_key("wo-grn-cancel", wo_name, voucher_no, ",".join(sle_names)),
					bypass_settings_gate=True,
				)
				if adj:
					created.append(adj)
			continue

		# Case 5B: last GRN cancelled — restore close write-off onto reopen receipt or comment unallocated MI.
		restored_lines = []
		unallocated_lines = []
		for group in surviving_groups:
			total_diff = flt(group.net_diff, 6)
			source_sle = group.source_sle
			reopen_receipt = _find_active_reopen_receipt_sle(wo_name, source_sle) if source_sle else None
			if reopen_receipt and group.src_voucher_type == "YRP Work Order":
				qty = flt(reopen_receipt.qty)
				allocations.append(
					{
						"source_row": group.source_row,
						"source_sle": source_sle,
						"target_sle": reopen_receipt.name,
						"item": reopen_receipt.item,
						"quantity": qty,
						"old_rate": flt(reopen_receipt.rate),
						"new_rate": flt(reopen_receipt.rate) + (total_diff / qty if qty else 0),
						"difference": total_diff,
						"allocation_weight": qty,
						"stock_dimensions": group.stock_dimensions,
					}
				)
				restored_lines.append(
					_("{0} ({1} {2}): ₹{3} restored to reopen receipt {4}").format(
						escape_html(reopen_receipt.item),
						f"{round(qty, 3):g}",
						reopen_receipt.uom or "",
						f"{total_diff:,.2f}",
						escape_html(reopen_receipt.voucher_no),
					)
				)
			else:
				item_label = escape_html(group.src_item or source_sle or "")
				src_label = (
					f"{group.src_voucher_type} {group.src_voucher_no}"
					if group.src_voucher_type
					else (source_sle or wo_name)
				)
				unallocated_lines.append(
					_("{0} ({1}): ₹{2}").format(
						escape_html(src_label),
						item_label,
						f"{total_diff:,.2f}",
					)
				)
		if allocations:
			adj = create_adjustment(
				adjustment_type="Work Order Excess Usage",
				source_doctype="YRP Work Order",
				source_name=wo_name,
				effective_date=effective_date,
				allocations=allocations,
				idempotency_key=_hash_key("wo-grn-cancel-last", wo_name, voucher_no, ",".join(sle_names)),
				bypass_settings_gate=True,
			)
			if adj:
				created.append(adj)
		if restored_lines:
			_add_wo_comment_once(
				wo_name,
				"<br>".join(
					[
						_(
							"Last GRN was cancelled; close write-off value was returned to the reopen Material Receipt:"
						),
						*restored_lines,
					]
				),
			)
		if unallocated_lines:
			_add_wo_comment_once(
				wo_name,
				"<br>".join(
					[
						_(
							"Last GRN was cancelled leaving no active outputs on this Work Order. "
							"The following close cost could not be allocated (post a replacement GRN and re-close to include Material Issues):"
						),
						*unallocated_lines,
					]
				),
			)
	return created


def _add_wo_comment_once(work_order_name, content):
	if not content or frappe.db.exists(
		"Comment",
		{"reference_doctype": "YRP Work Order", "reference_name": work_order_name, "content": content},
	):
		return
	frappe.get_doc("YRP Work Order", work_order_name).add_comment("Comment", content)


def _find_active_reopen_receipt_sle(work_order, close_source_sle):
	rows = frappe.db.sql(
		"""
		SELECT sle.name, sle.item, sle.uom, sle.qty, sle.rate, sle.voucher_no
		FROM `tabYRP Stock Entry Detail` detail
		INNER JOIN `tabYRP Stock Entry` entry ON entry.name = detail.parent
		INNER JOIN `tabYRP Stock Ledger Entry` sle
		  ON sle.voucher_type = 'YRP Stock Entry'
		 AND sle.voucher_no = entry.name
		 AND sle.voucher_detail_no = detail.name
		WHERE entry.docstatus = 1
		  AND entry.purpose = 'Material Receipt'
		  AND entry.against = 'YRP Work Order'
		  AND entry.against_id = %(work_order)s
		  AND detail.against = 'YRP Stock Ledger Entry'
		  AND detail.against_id_detail = %(source_sle)s
		  AND sle.is_cancelled = 0
		  AND sle.qty > 0
		ORDER BY sle.creation DESC, sle.name DESC
		LIMIT 1
		""",
		{"work_order": work_order, "source_sle": close_source_sle},
		as_dict=True,
	)
	return rows[0] if rows else None
