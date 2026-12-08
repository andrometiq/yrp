from frappe.model.document import Document

from yrp.stock.secondary_uom import SecondaryQuantitiesRow


class YRPGoodsReceivedNoteItem(SecondaryQuantitiesRow, Document):
	pass


GoodsReceivedNoteItem = YRPGoodsReceivedNoteItem
