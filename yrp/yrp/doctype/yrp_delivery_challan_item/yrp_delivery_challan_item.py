from frappe.model.document import Document

from yrp.stock.secondary_uom import SecondaryQuantitiesRow


class YRPDeliveryChallanItem(SecondaryQuantitiesRow, Document):
	pass


DeliveryChallanItem = YRPDeliveryChallanItem
