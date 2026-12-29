import json
from pathlib import Path

import frappe
from frappe.tests import IntegrationTestCase

from yrp.yrp.doctype.yrp_goods_received_note.yrp_goods_received_note import has_mapped_grn_deliverables

STANDARD_LINKS = {"Item", "UOM", "YRP Received Type", "YRP Stock Ledger Entry"}


class TestYRPGRNDeliverable(IntegrationTestCase):
	def test_grn_owns_a_standard_consumed_materials_table(self):
		path = Path(frappe.get_app_path("yrp")) / (
			"yrp/doctype/yrp_goods_received_note/yrp_goods_received_note.json"
		)
		schema = json.loads(path.read_text())
		field = next(row for row in schema["fields"] if row["fieldname"] == "grn_deliverables")
		self.assertEqual(field["options"], "YRP GRN Deliverable")
		self.assertTrue(field["read_only"] and field["no_copy"] and field["print_hide"])
		order = schema["field_order"]
		self.assertEqual(order[order.index("grn_deliverables") - 1], "item_details")

	def test_table_does_not_depend_on_another_app(self):
		path = Path(__file__).with_name("yrp_grn_deliverable.json")
		fields = json.loads(path.read_text())["fields"]
		self.assertLessEqual({row["options"] for row in fields if row.get("options")}, STANDARD_LINKS)

	def test_mapped_posting_needs_every_row_linked_to_an_output(self):
		grn = frappe.new_doc("YRP Goods Received Note")
		self.assertFalse(has_mapped_grn_deliverables(grn))
		grn.append("grn_deliverables", {"goods_received_note_item": "OUT-1"})
		self.assertTrue(has_mapped_grn_deliverables(grn))
		grn.append("grn_deliverables", {"item_variant": "X"})
		self.assertFalse(has_mapped_grn_deliverables(grn))
