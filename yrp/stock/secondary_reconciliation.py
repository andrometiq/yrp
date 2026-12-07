import frappe
from frappe import _
from frappe.utils import flt, nowdate

from yrp.stock.dimensions import get_dimension_fieldnames, get_production_group
from yrp.stock.secondary_stock_ledger import get_secondary_balances
from yrp.stock.secondary_uom import get_variant_secondary_uoms


def get_bucket_key(row):
	return (
		row.get("item"),
		row.get("warehouse"),
		*(row.get(fieldname) or "" for fieldname in get_dimension_fieldnames()),
	)


def get_main_balances(warehouse, lot=None):
	"""Latest main balance of every item/dimension bucket in the Warehouse (and Lot), leaving out empty ones."""
	fields = ["item", "warehouse", *get_dimension_fieldnames()]
	columns = ", ".join(f"`{fieldname}`" for fieldname in fields)
	conditions = "is_cancelled = 0 AND warehouse = %(warehouse)s"
	if lot:
		conditions += f" AND `{get_production_group()['fieldname']}` = %(lot)s"
	return frappe.db.sql(
		f"""
		SELECT {columns}, uom, qty_after_transaction FROM (
			SELECT {columns}, uom, qty_after_transaction, ROW_NUMBER() OVER (
				PARTITION BY {columns} ORDER BY posting_datetime DESC, creation DESC
			) AS position
			FROM `tabYRP Stock Ledger Entry`
			WHERE {conditions}
		) latest
		WHERE position = 1 AND qty_after_transaction != 0
		ORDER BY item, warehouse
		""",
		{"lot": lot, "warehouse": warehouse},
		as_dict=True,
	)


def get_secondary_stock(warehouse, lot=None):
	"""Every bucket in the Warehouse whose Item has Manage Stock secondary UOMs, with each UOM's balance."""
	if not warehouse:
		frappe.throw(_("Select a Warehouse."))
	balances = get_main_balances(warehouse, lot)
	secondary = get_secondary_balances({row.item for row in balances}, nowdate())
	stock = []
	for row in balances:
		uoms = get_variant_secondary_uoms(row.item).mandatory
		if not uoms:
			continue
		current = secondary.get(get_bucket_key(row)) or {}
		stock.append(
			{
				**row,
				"item_name": frappe.get_cached_value("Item", row.item, "item_name"),
				"bal_qty": flt(row.qty_after_transaction),
				"stock_uom": row.uom,
				"quantities": [{"uom": uom, "qty": flt(current.get(uom))} for uom in uoms],
			}
		)
	return stock
