from frappe.model.document import Document

from yrp.stock.secondary_uom import SecondaryQuantitiesRow


class YRPStockEntryDetail(SecondaryQuantitiesRow, Document):
	pass


StockEntryDetail = YRPStockEntryDetail
