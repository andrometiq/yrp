"""Work Order ``stock_update`` from the materials a GRN consumed."""

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import flt

QTY_TOLERANCE = 0.000001


def apply_work_order_stock_update(work_order, plan, cancel=False, work_order_doc=None):
	"""Apply mapped input quantities exactly once to their Work Order rows."""
	if not plan:
		return
	from yrp.yrp.doctype.yrp_delivery_challan.yrp_delivery_challan import (
		_update_work_order_status,
	)

	rows = {
		row.name: row
		for row in (work_order_doc or frappe.get_doc("YRP Work Order", work_order)).get("deliverables") or []
	}
	qty_by_row = defaultdict(float)
	for item in plan:
		row_name = item.get("work_order_deliverable")
		if not row_name:
			frappe.throw(_("A new mapped GRN input is missing its Work Order Deliverable."))
		qty_by_row[row_name] += flt(item["quantity"])

	for row_name, qty in qty_by_row.items():
		row = rows.get(row_name)
		if not row:
			frappe.throw(
				_("Work Order Deliverable {0} no longer exists on {1}.").format(row_name, work_order)
			)
		current = flt(row.stock_update)
		if cancel and current + QTY_TOLERANCE < qty:
			frappe.throw(_("Consumed stock audit mismatch for Work Order Deliverable {0}.").format(row_name))
		new_value = current - qty if cancel else current + qty
		frappe.db.set_value(
			"YRP Work Order Deliverables",
			row_name,
			"stock_update",
			flt(max(new_value, 0), 6),
			update_modified=False,
		)
	_update_work_order_status(work_order)


def get_locked_deliverables(work_order):
	"""Lock and read the current counters, so two GRNs cannot overwrite each other."""
	return frappe.db.sql(
		"""
		SELECT name, stock_update
		FROM `tabYRP Work Order Deliverables`
		WHERE parent = %s AND parenttype = 'YRP Work Order'
		ORDER BY idx, name
		FOR UPDATE
		""",
		(work_order,),
		as_dict=True,
	)


def get_consumption_plan(consumed_rows, deliverables, cancel=False):
	"""Consumed quantity per Work Order row; rows without a link to this Work Order are left out.

	On cancel, a Work Order row holding less than this GRN used never got it, so it is left alone.
	"""
	stock_update = {row.name: flt(row.stock_update) for row in deliverables}
	used = defaultdict(float)
	for row in consumed_rows:
		if row.get("work_order_deliverable") in stock_update:
			used[row.work_order_deliverable] += flt(row.quantity)
	return [
		{"work_order_deliverable": name, "quantity": quantity}
		for name, quantity in used.items()
		if not cancel or stock_update[name] + QTY_TOLERANCE >= quantity
	]
