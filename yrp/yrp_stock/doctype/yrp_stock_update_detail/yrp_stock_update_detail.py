from frappe.model.document import Document

from yrp.stock.secondary_uom import SecondaryQuantitiesRow


class YRPStockUpdateDetail(SecondaryQuantitiesRow, Document):
	pass


StockUpdateDetail = YRPStockUpdateDetail
