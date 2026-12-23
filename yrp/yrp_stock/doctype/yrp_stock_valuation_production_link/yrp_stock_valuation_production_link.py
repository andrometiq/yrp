import frappe
from frappe.model.document import Document


class YRPStockValuationProductionLink(Document):
	pass


def on_doctype_update():
	# Every cancel and delete reads this Dynamic Link's distinct types, then looks up its documents.
	frappe.db.add_index("YRP Stock Valuation Production Link", ["source_doctype", "source_name"])


StockValuationProductionLink = YRPStockValuationProductionLink
