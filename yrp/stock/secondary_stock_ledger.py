"""Secondary Stock Ledger: every Stock Ledger Entry's movement counted in the Secondary UOM.

Only the Manage Stock secondary UOMs of the item (for its stage) are recorded, one entry per UOM.
Each UOM's qty comes from, in order:
1. the voucher row's Secondary Qty in that UOM, scaled to the share of the row this entry moves;
2. the outgoing leg of the same internal transfer;
3. for an outgoing entry, that UOM's secondary balance per stock unit.
"""

import math

import frappe
from frappe import _
from frappe.utils import flt

from yrp.stock.dimensions import get_dimension_fieldnames
from yrp.stock.secondary_uom import get_variant_secondary_uoms, read_secondary_quantities
from yrp.stock.shortage import get_dimension_text, get_stock_qty_precision, get_stock_shortage
from yrp.yrp.doctype.yrp_item.yrp_item import get_parent_item

DOCTYPE = "YRP Secondary Stock Ledger Entry"
RECONCILIATION = "YRP Stock Reconciliation"
SECONDARY_RECONCILIATION = "YRP Secondary Stock Reconciliation"
# Vouchers whose entries set a counted balance instead of moving stock.
RECONCILIATION_VOUCHERS = (RECONCILIATION, SECONDARY_RECONCILIATION)
COPIED_FIELDS = (
	"item",
	"warehouse",
	"posting_date",
	"posting_time",
	"posting_datetime",
	"voucher_type",
	"voucher_no",
	"voucher_detail_no",
	"remarks",
)
ROW_QUANTITY_FIELDS = ("quantity", "delivered_quantity", "qty")


def make_secondary_entries(sle_name, paired=None, allow_negative=False):
	"""Write one secondary entry per Manage Stock UOM a posted Stock Ledger Entry moves.

	paired holds the outgoing leg's secondary entries of the same internal transfer.
	An outgoing entry may not take its bucket below zero unless negative stock is allowed.
	"""
	sle = frappe.db.get_value("YRP Stock Ledger Entry", sle_name, "*", as_dict=True)
	managed = get_variant_secondary_uoms(sle.item).mandatory
	allow_negative = is_negative_allowed(sle.item, allow_negative)
	paired_by_uom = {entry.secondary_uom: entry for entry in paired or []}
	movements = get_row_movements(sle)
	if not movements and paired_by_uom and flt(sle.qty) > 0:
		movements = [
			frappe._dict(uom=uom, qty=abs(flt(entry.qty)), reconciled_qty=None)
			for uom, entry in paired_by_uom.items()
		]
	if not movements and flt(sle.qty) < 0:
		movements = get_outgoing_movements(sle, managed)
	return [
		write_secondary_entry(sle, movement, paired_by_uom.get(movement.uom), allow_negative)
		for movement in movements
		if movement.uom in managed
	]


def write_secondary_entry(sle, movement, paired=None, allow_negative=False):
	entry = frappe.new_doc(DOCTYPE)
	entry.update(
		{fieldname: sle.get(fieldname) for fieldname in (*COPIED_FIELDS, *get_dimension_fieldnames())}
	)
	entry.update(
		{
			"stock_ledger_entry": sle.name,
			"secondary_uom": movement.uom,
			"qty": movement.qty,
			"reconciled_qty": movement.reconciled_qty,
			"paired_secondary_stock_ledger_entry": paired.name if paired else None,
		}
	)
	entry.flags.ignore_permissions = True
	entry.submit()
	if paired:
		frappe.db.set_value(
			DOCTYPE, paired.name, "paired_secondary_stock_ledger_entry", entry.name, update_modified=False
		)
	recompute_bucket(entry, entry.posting_datetime, allow_negative)
	return frappe.get_doc(DOCTYPE, entry.name)


def get_row_movements(sle):
	"""Each Secondary Qty entered on the voucher row, for the part of the row this entry moves."""
	row = get_voucher_row(sle.voucher_type, sle.voucher_detail_no)
	entries = [entry for entry in read_secondary_quantities(row) if entry["qty"] > 0] if row else []
	if sle.voucher_type == RECONCILIATION:
		return [frappe._dict(uom=entry["uom"], qty=0, reconciled_qty=entry["qty"]) for entry in entries]
	if not flt(sle.qty):
		return []
	row_qty = get_row_stock_qty(row) if entries else 0
	share = abs(flt(sle.qty)) / row_qty if row_qty else 1
	return [
		frappe._dict(
			uom=entry["uom"], qty=math.copysign(entry["qty"] * share, flt(sle.qty)), reconciled_qty=None
		)
		for entry in entries
	]


def get_outgoing_movements(sle, uoms):
	"""Take out each UOM's secondary balance in proportion to the stock qty going out."""
	stock_before = flt(sle.qty_after_transaction) - flt(sle.qty)
	if stock_before <= 0:
		return []
	share = min(abs(flt(sle.qty)) / stock_before, 1)
	movements = []
	for uom in uoms:
		filters = {**get_bucket_filters(sle), "secondary_uom": uom}
		last = get_last_entry(filters, sle.posting_datetime, inclusive=True)
		if last and flt(last.qty_after_transaction) > 0:
			movements.append(
				frappe._dict(uom=uom, qty=-flt(last.qty_after_transaction) * share, reconciled_qty=None)
			)
	return movements


def get_voucher_row(voucher_type, detail_no):
	if not detail_no:
		return None
	for table in frappe.get_meta(voucher_type).get_table_fields():
		if not frappe.get_meta(table.options).has_field("secondary_qty"):
			continue
		row = frappe.db.get_value(table.options, detail_no, "*", as_dict=True)
		if row:
			return row
	return None


def get_row_stock_qty(row):
	if flt(row.get("stock_qty")):
		return abs(flt(row.stock_qty))
	quantity = next(
		(flt(row.get(fieldname)) for fieldname in ROW_QUANTITY_FIELDS if flt(row.get(fieldname))), 0
	)
	return abs(quantity * (flt(row.get("conversion_factor")) or 1))


def get_bucket_filters(entry, with_uom=False):
	filters = {"item": entry.item, "warehouse": entry.warehouse, "is_cancelled": 0}
	filters.update({fieldname: entry.get(fieldname) for fieldname in get_dimension_fieldnames()})
	if with_uom:
		filters["secondary_uom"] = entry.secondary_uom
	return filters


def get_last_entry(filters, before, inclusive=False):
	rows = frappe.get_all(
		DOCTYPE,
		filters={**filters, "posting_datetime": ("<=" if inclusive else "<", before)},
		fields=["name", "secondary_uom", "qty_after_transaction"],
		order_by="posting_datetime desc, creation desc",
		limit=1,
	)
	return rows[0] if rows else None


def get_secondary_balance(entry, at):
	"""One bucket's balance in entry.secondary_uom up to and including the given posting datetime."""
	last = get_last_entry(get_bucket_filters(entry, with_uom=True), at, inclusive=True)
	return flt(last.qty_after_transaction) if last else 0


def make_reconciliation_entries(doc):
	"""Write each changed row of a YRP Secondary Stock Reconciliation as a counted secondary entry.

	These entries have no Stock Ledger Entry: the count changes only the secondary balance.
	"""
	for row in doc.items:
		if not flt(row.difference, get_stock_qty_precision()):
			continue
		source = frappe._dict(
			item=row.item,
			warehouse=doc.warehouse,
			posting_date=doc.posting_date,
			posting_time=doc.posting_time,
			voucher_type=doc.doctype,
			voucher_no=doc.name,
			voucher_detail_no=row.name,
			remarks=doc.remarks,
			name=None,
			**{fieldname: row.get(fieldname) for fieldname in get_dimension_fieldnames()},
		)
		movement = frappe._dict(uom=row.secondary_uom, qty=0, reconciled_qty=flt(row.qty))
		write_secondary_entry(source, movement, allow_negative=is_negative_allowed(row.item))


def is_negative_allowed(item, allow_negative=False):
	"""Negative secondary stock follows the voucher's override, else the Item's Allow Negative Stock."""
	parent_item = get_parent_item(item)
	return bool(
		allow_negative
		or (parent_item and frappe.get_cached_value("Item", parent_item, "allow_negative_stock"))
	)


def recompute_bucket(entry, from_datetime, allow_negative=False):
	"""Re-run the running balance of one item/warehouse/dimension/UOM bucket from a posting time on.

	Throws when an outgoing entry leaves the bucket below zero and negative stock is not allowed.
	"""
	filters = get_bucket_filters(entry, with_uom=True)
	previous = get_last_entry(filters, from_datetime)
	balance = flt(previous.qty_after_transaction) if previous else 0
	later = frappe.get_all(
		DOCTYPE,
		filters={**filters, "posting_datetime": (">=", from_datetime)},
		fields=["name", "voucher_type", "voucher_no", "qty", "reconciled_qty"],
		order_by="posting_datetime asc, creation asc",
	)
	precision = get_stock_qty_precision()
	for row in later:
		qty = (
			flt(row.reconciled_qty) - balance if row.voucher_type in RECONCILIATION_VOUCHERS else flt(row.qty)
		)
		if qty < 0 and not allow_negative and get_stock_shortage(balance, -qty, precision):
			throw_secondary_shortage(entry, row, balance, -qty)
		balance += qty
		frappe.db.set_value(
			DOCTYPE, row.name, {"qty": qty, "qty_after_transaction": balance}, update_modified=False
		)


def throw_secondary_shortage(entry, row, available, needed):
	from yrp.stock.stock_ledger import NegativeStockError

	dimensions = {
		fieldname: entry.get(fieldname) for fieldname in get_dimension_fieldnames() if entry.get(fieldname)
	}
	frappe.throw(
		_("{0} {1} needs {2} {3} of {4} in {5}{6}, but only {7} {3} is in Secondary Stock.").format(
			_(row.voucher_type),
			row.voucher_no,
			flt(needed, 3),
			entry.secondary_uom,
			entry.item,
			entry.warehouse,
			get_dimension_text(dimensions),
			flt(available, 3),
		),
		exc=NegativeStockError,
		title=_("Insufficient Secondary Stock"),
	)


def cancel_secondary_entries(voucher_type, voucher_no, allow_negative=False):
	entries = frappe.get_all(
		DOCTYPE,
		filters={"voucher_type": voucher_type, "voucher_no": voucher_no, "is_cancelled": 0},
		fields=[
			"name",
			"item",
			"warehouse",
			"secondary_uom",
			"posting_datetime",
			*get_dimension_fieldnames(),
		],
	)
	for entry in entries:
		frappe.db.set_value(DOCTYPE, entry.name, "is_cancelled", 1, update_modified=False)
	for entry in entries:
		recompute_bucket(entry, entry.posting_datetime, is_negative_allowed(entry.item, allow_negative))


def get_secondary_balances(items, to_date):
	"""{(item, warehouse, *dimensions): {uom: balance}} as of the end of to_date, for the given items."""
	if not items:
		return {}
	fields = ["item", "warehouse", *get_dimension_fieldnames(), "secondary_uom"]
	columns = ", ".join(f"`{fieldname}`" for fieldname in fields)
	rows = frappe.db.sql(
		f"""
		SELECT {columns}, qty_after_transaction FROM (
			SELECT {columns}, qty_after_transaction, ROW_NUMBER() OVER (
				PARTITION BY {columns} ORDER BY posting_datetime DESC, creation DESC
			) AS position
			FROM `tab{DOCTYPE}`
			WHERE is_cancelled = 0 AND item IN %(items)s AND posting_datetime <= %(until)s
		) latest
		WHERE position = 1
		""",
		{"items": list(items), "until": f"{to_date} 23:59:59.999999"},
		as_dict=True,
	)
	balances = {}
	for row in rows:
		key = tuple(row.get(fieldname) or "" for fieldname in fields[:-1])
		balances.setdefault(key, {})[row.secondary_uom] = flt(row.qty_after_transaction)
	return balances


def format_secondary_balance(item, balance):
	"""'Roll: 2, Bag: 3' in the Item's Secondary UOM order, leaving out zero balances; '-' when none is left."""
	order = get_variant_secondary_uoms(item).uoms
	uoms = sorted(balance, key=lambda uom: order.index(uom) if uom in order else len(order))
	return ", ".join(f"{uom}: {flt(balance[uom], 3):g}" for uom in uoms if flt(balance[uom], 3)) or "-"


def rebuild_secondary_ledger():
	"""Rewrite the Secondary Stock Ledger from the live Stock Ledger Entries.

	Secondary Stock Reconciliation entries have no Stock Ledger Entry, so they are kept and
	every rewritten entry recomputes its bucket around them.
	"""
	frappe.db.delete(DOCTYPE, {"voucher_type": ("!=", SECONDARY_RECONCILIATION)})
	sles = frappe.get_all(
		"YRP Stock Ledger Entry",
		filters={"is_cancelled": 0},
		fields=["name", "qty", "paired_stock_ledger_entry"],
		order_by="posting_datetime asc, creation asc",
	)
	written = {}
	for sle in sles:
		paired = written.get(sle.paired_stock_ledger_entry) if flt(sle.qty) > 0 else None
		if entries := make_secondary_entries(sle.name, paired=paired, allow_negative=True):
			written[sle.name] = entries
	return sum(len(entries) for entries in written.values())
