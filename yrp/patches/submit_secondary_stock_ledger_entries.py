import frappe


def execute():
	"""Secondary Stock Ledger Entries are submitted, read-only records like Stock Ledger Entries."""
	frappe.db.sql("UPDATE `tabYRP Secondary Stock Ledger Entry` SET docstatus=1 WHERE docstatus=0")
