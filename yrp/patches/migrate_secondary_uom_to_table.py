import frappe

SOURCES = ("Item", "Item Group", "YRP Item Master Template")


def execute():
	"""Move each single Secondary UOM into the secondary_uoms table as its Default row."""
	frappe.reload_doc("yrp", "doctype", "yrp_item_secondary_uom")
	for doctype in SOURCES:
		if not frappe.db.has_column(doctype, "secondary_unit_of_measure"):
			continue
		for row in frappe.get_all(
			doctype,
			filters={"secondary_unit_of_measure": ["is", "set"]},
			fields=["name", "secondary_unit_of_measure"],
		):
			if frappe.db.exists("YRP Item Secondary UOM", {"parenttype": doctype, "parent": row.name}):
				continue
			frappe.get_doc(
				{
					"doctype": "YRP Item Secondary UOM",
					"parent": row.name,
					"parenttype": doctype,
					"parentfield": "secondary_uoms",
					"idx": 1,
					"uom": row.secondary_unit_of_measure,
					"is_default": 1,
				}
			).db_insert()
		frappe.db.sql(f"update `tab{doctype}` set secondary_unit_of_measure = null")
