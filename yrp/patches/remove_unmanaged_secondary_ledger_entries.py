import frappe

from yrp.stock.secondary_stock_ledger import DOCTYPE
from yrp.stock.secondary_uom import get_variant_secondary_uoms


def execute():
	"""Drop Secondary Stock Ledger Entries whose UOM is not a Manage Stock UOM of the item."""
	pairs = frappe.get_all(DOCTYPE, fields=["item", "secondary_uom"], distinct=True)
	for pair in pairs:
		if pair.secondary_uom not in get_variant_secondary_uoms(pair.item).mandatory:
			frappe.db.delete(DOCTYPE, {"item": pair.item, "secondary_uom": pair.secondary_uom})
