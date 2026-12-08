from frappe.model.document import Document

from yrp.stock.secondary_uom import SecondaryQuantitiesRow


class YRPStockReconciliationItem(SecondaryQuantitiesRow, Document):
	pass


StockReconciliationItem = YRPStockReconciliationItem
