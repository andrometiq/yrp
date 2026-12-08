import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import get_datetime


class YRPSecondaryStockLedgerEntry(Document):
	"""A Stock Ledger Entry's movement counted in the row's Secondary UOM."""

	def validate(self):
		self.posting_datetime = get_datetime(f"{self.posting_date} {self.posting_time or '00:00'}")
		for fieldname in ("item", "warehouse", "posting_date", "voucher_type", "voucher_no", "secondary_uom"):
			if not self.get(fieldname):
				frappe.throw(_("{0} is mandatory for Secondary Stock Ledger Entry").format(self.meta.get_label(fieldname)))


def on_doctype_update():
	frappe.db.add_index("YRP Secondary Stock Ledger Entry", ["item", "warehouse", "posting_datetime", "creation"])
	frappe.db.add_index("YRP Secondary Stock Ledger Entry", ["voucher_type", "voucher_no"])
