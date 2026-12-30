import frappe
from frappe.utils import flt

from yrp.stock.shortage import get_stock_qty_precision

CORRECTION_DOCTYPE = "YRP Work Order Correction"


def write_off_correction_stock(doc):
	"""Called by Work Order close: remove correction-delivered stock still at the supplier (no valuation transfer)."""
	if doc.get("open_status") != "Close":
		return
	from frappe.utils import nowdate, nowtime

	from yrp.yrp.doctype.yrp_delivery_challan.yrp_delivery_challan import _get_warehouse_for_supplier

	warehouse = _get_warehouse_for_supplier(doc.supplier)
	rows = _delivered_correction_rows(doc.name)
	if not warehouse or not rows:
		return
	entries = _correction_write_off_entries(doc, rows, warehouse, nowdate(), nowtime())
	if entries:
		doc.make_close_stock_entries(entries, force_inline=True)


def _delivered_correction_rows(work_order):
	from yrp.stock.work_order_reopen import get_unreversed_close_entries

	precision = get_stock_qty_precision()
	written_off = {}
	for entry in get_unreversed_close_entries(work_order):
		written_off[entry.voucher_detail_no] = written_off.get(entry.voucher_detail_no, 0) + abs(entry.qty)
	rows = []
	for name in frappe.get_all(
		CORRECTION_DOCTYPE, filters={"work_order": work_order, "docstatus": 1}, pluck="name"
	):
		for row in frappe.get_doc(CORRECTION_DOCTYPE, name).get("deliverables") or []:
			row.outstanding_qty = flt(
				row.qty - row.pending_quantity - written_off.get(row.name, 0), precision
			)
			if row.outstanding_qty > 0:
				rows.append(row)
	return rows


def _correction_write_off_entries(doc, rows, warehouse, posting_date, posting_time):
	from yrp.stock.dimensions import get_dimension_fieldnames
	from yrp.stock.utils import get_conversion_factor, get_stock_balance

	balances = {}
	entries = []
	for row in rows:
		conversion = get_conversion_factor(row.item_variant, row.uom)
		stock_qty = row.outstanding_qty * (conversion.get("conversion_factor") or 1)
		dimensions = {
			fieldname: row.get(fieldname) for fieldname in get_dimension_fieldnames() if row.get(fieldname)
		}
		bucket = (row.item_variant, tuple(sorted(dimensions.items())))
		if bucket not in balances:
			balances[bucket] = max(
				get_stock_balance(
					row.item_variant,
					warehouse,
					posting_date=posting_date,
					posting_time=posting_time,
					**dimensions,
				)
				or 0,
				0,
			)
		stock_qty = min(stock_qty, balances[bucket])
		if stock_qty <= 0:
			continue
		balances[bucket] -= stock_qty
		entries.append(
			{
				"item": row.item_variant,
				"warehouse": warehouse,
				"uom": conversion.get("stock_uom") or row.uom,
				"voucher_type": doc.doctype,
				"voucher_no": doc.name,
				"voucher_detail_no": row.name,
				"posting_date": posting_date,
				"posting_time": posting_time,
				"qty": -stock_qty,
				"rate": 0,
				"is_cancelled": 0,
				**dimensions,
			}
		)
	return entries
