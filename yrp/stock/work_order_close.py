"""Valuation-aware Work Order close lifecycle."""

import frappe
from frappe import _
from frappe.utils import escape_html, flt, nowdate, nowtime

from yrp.stock.job_worker_variant import get_job_worker_stock_variant
from yrp.stock.shortage import get_stock_qty_precision
from yrp.stock.work_order_close_stock_entries import (
	QTY_TOLERANCE,
	bucket_key,
	build_transfer_stock_entry_write_offs,
	find_missing_downstream_lineage,
	get_bucket_balance,
	get_consumed_stock_entry_plans,
	get_last_close_valuation_creation,
	get_new_work_order_stock_buckets_since,
	get_skipped_lineage_comment,
)
from yrp.yrp.doctype.yrp_work_order.yrp_work_order import (
	_get_wo_close_approver_role,
	_is_wo_close_manager,
	_stock_dimension_values,
	_validate_wo_close,
)


def close_work_order(
	work_order,
	close_reason=None,
	close_other_reason=None,
	close_remarks=None,
	keep_remaining_by_row=None,
	close_options=None,
):
	"""Close with full actual excess usage or fail without clipping stock.

	`close_options` go unread to the Work Order's own close methods.
	"""
	from yrp.stock.stock_ledger import enqueue_voucher_repost
	from yrp.stock.utils import (
		close_voucher_reservations,
		get_conversion_factor,
		get_stock_balance,
	)
	from yrp.stock.work_order_correction import write_off_correction_stock
	from yrp.yrp.doctype.yrp_delivery_challan.yrp_delivery_challan import (
		_get_warehouse_for_supplier,
	)

	close_options = close_options or {}
	frappe.db.sql(
		"SELECT name FROM `tabYRP Work Order` WHERE name=%s FOR UPDATE",
		(work_order,),
	)
	doc = frappe.get_doc("YRP Work Order", work_order)
	doc.check_permission("write")
	if doc.docstatus != 1:
		frappe.throw(_("Only submitted Work Orders can be closed."))
	if doc.open_status == "Close":
		return _close_result(doc.name, "Close")

	doc.set_close_options(close_options)

	# Bulk Close closes directly; its endpoint owns the permission check.
	is_bulk_close = bool(frappe.flags.get("work_order_bulk_close"))
	if not is_bulk_close and not _is_wo_close_manager(throw_if_missing=True):
		if doc.open_status == "Close Request":
			approver_role = _get_wo_close_approver_role()
			frappe.throw(_("Only users with role {0} can approve close requests.").format(approver_role))
		doc.set_close_details("Close Request", close_reason, close_other_reason, close_remarks)
		doc.save(ignore_permissions=True)
		if not frappe.flags.get("suppress_work_order_close_alert"):
			frappe.msgprint(_("Close Request has been submitted for approval."), alert=True)
		return {"status": "Close Request", "deducted_qty": 0.0}

	_validate_wo_close(doc)
	_validate_internal_transfers_complete(doc.name)
	keep_map = frappe.parse_json(keep_remaining_by_row) if isinstance(keep_remaining_by_row, str) else (keep_remaining_by_row or {})
	if not isinstance(keep_map, dict):
		keep_map = {}
	ledger_options = doc.get_close_ledger_options(close_options)
	keeps_stock = doc.is_stock_kept_on_close()
	skip_stock_reduce = keeps_stock and not keep_map and not ledger_options

	posting_date = nowdate()
	posting_time = nowtime()
	precision = get_stock_qty_precision()
	entries = []
	excess_plans = []
	se_consumed_plans = []
	warehouse = None

	if not skip_stock_reduce:
		warehouse = _get_warehouse_for_supplier(doc.supplier)
		if not warehouse:
			frappe.throw(_("No active Warehouse found for supplier {0}.").format(doc.supplier))

		bucket_state = frappe._dict(remaining={}, deliverable_rows={}, overconsumed={}, stock_update={})

		entries, excess_plans = _build_deliverable_write_offs(
			doc,
			warehouse,
			posting_date,
			posting_time,
			precision,
			bucket_state,
			get_conversion_factor,
			get_stock_balance,
			keep_map=keep_map,
		)
		if not keeps_stock:
			se_entries, se_transfer_plans = build_transfer_stock_entry_write_offs(
				doc,
				warehouse,
				posting_date,
				posting_time,
				precision,
				bucket_state,
				get_stock_balance,
			)
			entries.extend(se_entries)
			excess_plans.extend(se_transfer_plans)

		if entries or not keeps_stock:
			ledger_result = doc.make_close_stock_entries(
				entries, return_details=True, force_inline=True, **ledger_options
			)
			for plan in excess_plans:
				detail = ledger_result["entries"].get(plan["result_key"])
				if not detail:
					frappe.throw(
						_("Could not calculate actual excess-usage value for {0}.").format(
							plan["item_variant"]
						)
					)
				plan["ledger_detail"] = detail
				_record_excess_usage(doc, plan)
				if plan.get("deliverable"):
					plan["deliverable"].stock_update = flt(plan["deliverable"].stock_update) + flt(
						plan["quantity"]
					)

		if not keeps_stock:
			se_consumed_plans = get_consumed_stock_entry_plans(doc, warehouse)

	doc.set_close_details("Close", close_reason, close_other_reason, close_remarks)
	doc.closed_by = frappe.session.user
	doc.is_delivered = 1
	doc.total_quantity = 0
	doc.save(ignore_permissions=True)
	if not keeps_stock:
		write_off_correction_stock(doc)

	if not skip_stock_reduce and (excess_plans or se_consumed_plans or not keeps_stock):
		_post_close_valuations_and_comments(doc, warehouse, excess_plans, se_consumed_plans, posting_date)
	close_voucher_reservations("YRP Work Order", doc.name)
	if not skip_stock_reduce and (excess_plans or not keeps_stock):
		enqueue_voucher_repost(
			frappe._dict(
				doctype=doc.doctype,
				name=doc.name,
				posting_date=posting_date,
				posting_time=posting_time,
			)
		)
	return {
		"status": "Close",
		"deducted_qty": round(sum(flt(plan["stock_quantity"]) for plan in excess_plans), 3),
	}


def _build_deliverable_write_offs(
	doc,
	warehouse,
	posting_date,
	posting_time,
	precision,
	bucket_state,
	get_conversion_factor,
	get_stock_balance,
	*,
	keep_map=None,
):
	entries = []
	plans = []
	keep_map = keep_map or {}
	for row in doc.get("deliverables") or []:
		if get_job_worker_stock_variant(doc, row.item_variant) != row.item_variant:
			# The unit holds these as another stage; they stay for later lots.
			continue
		conversion = get_conversion_factor(row.item_variant, row.uom)
		factor = flt(conversion.get("conversion_factor")) or 1
		stock_uom = conversion.get("stock_uom") or row.uom
		dimensions = _stock_dimension_values(doc, row)
		bucket = bucket_key(row.item_variant, warehouse, dimensions)
		bucket_state.deliverable_rows.setdefault(bucket, []).append(
			{"row": row, "factor": factor, "stock_uom": stock_uom, "dimensions": dimensions}
		)
		bucket_state.stock_update[bucket] = (
			bucket_state.stock_update.get(bucket, 0.0) + flt(row.stock_update) * factor
		)
		reduce_qty = flt(flt(row.qty) - flt(row.pending_quantity) - flt(row.stock_update), precision)
		if reduce_qty < 0:
			bucket_state.overconsumed[bucket] = (
				bucket_state.overconsumed.get(bucket, 0.0) + abs(reduce_qty) * factor
			)
			continue
		if reduce_qty <= 0:
			continue
		balance = get_bucket_balance(
			bucket_state.remaining,
			bucket,
			row.item_variant,
			warehouse,
			dimensions,
			posting_date,
			posting_time,
			get_stock_balance,
		)
		keep_stock_qty = max(flt(keep_map.get(row.name), precision), 0) * factor
		available_to_reduce = max(flt(balance["qty"] - keep_stock_qty, precision), 0)
		# Write off what the supplier consumed, leaving any kept remaining stock in the unit.
		reduce_stock_qty = min(reduce_qty * factor, available_to_reduce)
		if reduce_stock_qty <= QTY_TOLERANCE:
			continue
		reduce_qty = reduce_stock_qty / factor

		result_key = f"wo-close:{row.name}"
		entries.append(
			{
				"item": row.item_variant,
				"warehouse": warehouse,
				"uom": stock_uom,
				"voucher_type": doc.doctype,
				"voucher_no": doc.name,
				"voucher_detail_no": row.name,
				"posting_date": posting_date,
				"posting_time": posting_time,
				"qty": -reduce_stock_qty,
				"rate": 0,
				"outgoing_rate": flt(row.valuation_rate or row.rate or balance["valuation_rate"]),
				"is_cancelled": 0,
				"_result_key": result_key,
				**dimensions,
			}
		)
		plans.append(
			{
				"result_key": result_key,
				"deliverable": row,
				"item_variant": row.item_variant,
				"uom": row.uom,
				"quantity": reduce_qty,
				"stock_quantity": reduce_stock_qty,
				"stock_uom": stock_uom,
				"dimensions": dimensions,
				"bucket": bucket,
				"is_transfer_se": False,
			}
		)
		balance["qty"] -= reduce_stock_qty
	return entries, plans


def _post_close_valuations_and_comments(doc, warehouse, excess_plans, se_consumed_plans, posting_date):
	already_valued = has_close_valuation(doc.name)
	if already_valued:
		last_close_creation = get_last_close_valuation_creation(doc.name)
		new_buckets = get_new_work_order_stock_buckets_since(doc.name, warehouse, last_close_creation)
		eligible_excess = [plan for plan in excess_plans if plan["bucket"] in new_buckets]
	else:
		eligible_excess = list(excess_plans)

	dc_valuation_plans = [plan for plan in eligible_excess if not plan.get("is_transfer_se")]
	se_valuation_plans = [
		*(plan for plan in eligible_excess if plan.get("is_transfer_se")),
		*se_consumed_plans,
	]

	outputs = get_work_order_output_allocations(doc) if (excess_plans or se_consumed_plans) else []
	if (excess_plans or se_consumed_plans) and not outputs:
		doc.add_comment("Comment", _get_write_off_comment(excess_plans, se_consumed_plans))

	se_skipped = False
	if outputs and se_valuation_plans:
		missing_sle = find_missing_downstream_lineage(outputs)
		if missing_sle:
			doc.add_comment("Comment", get_skipped_lineage_comment(se_valuation_plans, missing_sle))
			se_valuation_plans = []
			se_skipped = True

	valuation_plans = [*dc_valuation_plans, *se_valuation_plans]
	if se_skipped and not valuation_plans:
		return
	if not already_valued or valuation_plans:
		post_close_valuation(doc, valuation_plans, outputs, posting_date)


def has_close_valuation(work_order):
	"""True when an earlier close already moved this Work Order's excess value into its outputs."""
	return bool(
		frappe.db.sql(
			"""
			SELECT 1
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
			LIMIT 1
			""",
			{"work_order": work_order},
		)
	)


def post_close_valuation(doc, excess_plans, outputs, posting_date):
	"""Spread every close write-off's actual value over all received outputs by received qty."""
	from yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment import (
		create_adjustment,
		register_production_links,
	)

	adjustment_allocations = []
	production_links = []
	weights = sum(flt(output.allocation_weight) for output in outputs)
	for plan in excess_plans if weights > 0 else []:
		detail = plan["ledger_detail"]
		source_row = plan["audit_row"].name if plan.get("audit_row") else plan.get("source_row")
		dimensions = frappe.as_json(plan["dimensions"])
		assigned_value = 0.0
		assigned_qty = 0.0
		for index, output in enumerate(outputs):
			share = flt(output.allocation_weight) / weights
			is_last = index == len(outputs) - 1
			value_share = flt(detail["value"]) - assigned_value if is_last else flt(detail["value"]) * share
			qty_share = flt(plan["stock_quantity"]) - assigned_qty if is_last else flt(plan["stock_quantity"]) * share
			assigned_value += value_share
			assigned_qty += qty_share
			adjustment_allocations.append(
				{
					"source_row": source_row,
					"source_sle": detail["sle"],
					"target_sle": output.output_receipt_sle,
					"item": output.output_item,
					"quantity": qty_share,
					"old_rate": flt(output.rate),
					"new_rate": flt(output.rate) + value_share / flt(output.allocation_weight),
					"difference": value_share,
					"allocation_weight": output.allocation_weight,
					"stock_dimensions": dimensions,
				}
			)
			production_links.append(
				{
					"consumption_sle": detail["sle"],
					"output_receipt_sle": output.output_receipt_sle,
					"source_row": source_row,
					"input_quantity": qty_share,
					"allocation_weight": output.allocation_weight,
					"stock_dimensions": dimensions,
				}
			)

	close_key = adjustment_allocations[0]["source_sle"] if adjustment_allocations else 1
	idempotency_key = f"{doc.doctype}:{doc.name}:close:{close_key}"
	if adjustment_allocations and frappe.db.exists(
		"YRP Stock Valuation Adjustment",
		{"idempotency_key": idempotency_key},
	):
		idempotency_key = f"{idempotency_key}:{adjustment_allocations[0]['target_sle']}"
	register_production_links(doc.doctype, doc.name, production_links)
	create_adjustment(
		adjustment_type="Work Order Excess Usage",
		source_doctype=doc.doctype,
		source_name=doc.name,
		effective_date=posting_date,
		allocations=adjustment_allocations,
		idempotency_key=idempotency_key,
	)


def _validate_internal_transfers_complete(work_order):
	"""Internal-unit DCs and GRNs must finish their transfer before the Work Order closes."""
	for doctype, filters, message in (
		(
			"YRP Delivery Challan",
			{"work_order": work_order},
			_(
				"Delivery Challan {0} is not completed. Please complete the Delivery Challan before Close Work Order."
			),
		),
		(
			"YRP Goods Received Note",
			{"against": "YRP Work Order", "against_id": work_order},
			_("GRN {0} is not completed. Please complete the GRN before Close Work Order."),
		),
	):
		pending = frappe.get_all(
			doctype,
			filters={**filters, "docstatus": 1, "is_internal_unit": 1, "transfer_complete": 0},
			pluck="name",
			limit=1,
		)
		if pending:
			frappe.throw(message.format(pending[0]))


def get_work_order_output_allocations(work_order):
	"""Active output receipts of the Work Order's regular submitted GRNs (no return, rework or correction rows), weighted by qty."""
	return frappe.db.sql(
		"""
		SELECT sle.name AS output_receipt_sle, sle.voucher_no AS output_voucher,
		       sle.item AS output_item, sle.qty AS allocation_weight, sle.rate
		FROM `tabYRP Stock Ledger Entry` sle
		INNER JOIN `tabYRP Goods Received Note` g ON g.name = sle.voucher_no
		INNER JOIN `tabYRP Goods Received Note Item` item ON item.name = sle.voucher_detail_no
		WHERE sle.voucher_type = 'YRP Goods Received Note'
		  AND sle.is_cancelled = 0
		  AND sle.qty > 0
		  AND g.docstatus = 1
		  AND g.against = 'YRP Work Order'
		  AND g.against_id = %s
		  AND g.is_return = 0
		  AND g.is_rework = 0
		  AND item.parent = g.name
		  AND item.parentfield = 'items'
		ORDER BY g.posting_date, g.posting_time, g.creation, sle.creation, sle.name
		""",
		(work_order.name,),
		as_dict=True,
	)


def _get_write_off_comment(excess_plans, se_consumed_plans=None):
	lines = []
	for plan in excess_plans or []:
		deliverable = plan.get("deliverable")
		if deliverable:
			lines.append(
				_("Row {0}: {1} {2} {3}").format(
					deliverable.idx,
					escape_html(deliverable.item_variant),
					f"{round(flt(plan['stock_quantity']), 3):g}",
					plan["stock_uom"],
				)
			)
		else:
			lines.append(
				_("Stock Entry transfer: {0} {1} {2}").format(
					escape_html(plan["item_variant"]),
					f"{round(flt(plan['stock_quantity']), 3):g}",
					plan["stock_uom"],
				)
			)
	for plan in se_consumed_plans or []:
		lines.append(
			_("Material Issue {0}: {1} {2} {3}").format(
				escape_html(plan.get("stock_entry") or ""),
				escape_html(plan["item_variant"]),
				f"{round(flt(plan['stock_quantity']), 3):g}",
				plan["stock_uom"],
			)
		)
	return "<br>".join(
		[_("Leftover written off without cost allocation (no output received on this Work Order):"), *lines]
	)


def _record_excess_usage(work_order, plan):
	"""Persist the exact consumed quantity, SLE, dimensions, and actual value."""
	deliverable = plan.get("deliverable")
	detail = plan["ledger_detail"]
	row = work_order.append(
		"work_order_excess_usage_items",
		{
			"item_variant": deliverable.item_variant if deliverable else plan["item_variant"],
			"excess_quantity": plan["quantity"],
			"rate": detail["rate"],
			"actual_value": detail["value"],
			"uom": deliverable.uom if deliverable else plan["uom"],
			"stock_quantity": plan["stock_quantity"],
			"stock_uom": plan["stock_uom"],
			"work_order_deliverable": deliverable.name if deliverable else None,
			"source_sle": detail["sle"],
			"stock_dimensions": frappe.as_json(plan["dimensions"]),
		},
	)
	plan["audit_row"] = row
	return row


def _close_result(work_order, status):
	deducted = abs(
		flt(
			frappe.db.sql(
				"""
				SELECT COALESCE(SUM(qty), 0)
				FROM `tabYRP Stock Ledger Entry`
				WHERE voucher_type = 'YRP Work Order'
				  AND voucher_no = %s
				  AND is_cancelled = 0
				""",
				(work_order,),
			)[0][0]
		)
	)
	return {"status": status, "deducted_qty": round(deducted, 3)}
