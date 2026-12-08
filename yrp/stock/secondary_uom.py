import json

import frappe
from frappe import _
from frappe.utils import flt

from yrp.yrp.doctype.yrp_item_dependent_attribute_mapping.yrp_item_dependent_attribute_mapping import (
	get_dependent_attribute_details,
)

SECONDARY_UOM_TABLE = "secondary_uoms"
QUANTITIES_FIELD = "secondary_quantities"
ENFORCED_ROW_DOCTYPES = {
	"YRP Delivery Challan Item",
	"YRP Goods Received Note Item",
	"YRP Stock Entry Detail",
	"YRP Stock Update Detail",
	"YRP Stock Reconciliation Item",
	"SD YRP Lot Transfer Item",
}
ROW_QUANTITY_FIELDS = ("stock_qty", "quantity", "delivered_quantity", "qty")


class SecondaryUOMs:
	"""An Item's secondary UOM rule: a row records one Manage Stock UOM (chosen), else the Default."""

	def __init__(self, rows):
		self.mandatory = [row.get("uom") for row in rows or [] if row.get("uom") and row.get("is_mandatory")]
		defaults = [row.get("uom") for row in rows or [] if row.get("uom") and row.get("is_default")]
		self.default = None if self.mandatory else (defaults[0] if defaults else None)
		self.uoms = self.mandatory or ([self.default] if self.default else [])

	@property
	def has_mandatory(self):
		return bool(self.mandatory)

	@property
	def primary(self):
		"""The UOM shown in the legacy single secondary_uom field."""
		return self.mandatory[0] if self.mandatory else self.default

	def as_dict(self):
		return {
			"uoms": self.uoms,
			"mandatory": self.mandatory,
			"default": self.default,
			"primary": self.primary,
		}


def validate_secondary_uom_rows(rows, stages=None):
	"""Item-master rule per stage: Manage Stock UOMs and no Default, or exactly one Default.

	stages is None for an Item without a Dependent Attribute; otherwise the Item's stage values
	(empty when its Dependent Attribute Mapping is not created yet). Rows with a blank Stage
	apply to every stage that has no rows of its own.
	"""
	rows = [row for row in rows or [] if row.get("uom")]
	staged = next((row for row in rows if row.get("stage")), None)
	if stages is None and staged:
		frappe.throw(
			_("Secondary UOM {0}: Stage is only for Items with a Dependent Attribute.").format(staged.uom)
		)
	for row in rows:
		if stages and row.get("stage") and row.stage not in stages:
			frappe.throw(_("Secondary UOM {0}: {1} is not a Stage of this Item.").format(row.uom, row.stage))
	for stage in dict.fromkeys(row.get("stage") or None for row in rows):
		_validate_stage_rule([row for row in rows if (row.get("stage") or None) == stage], stage)
	if rows and stages and not any(not row.get("stage") for row in rows):
		configured = {row.stage for row in rows}
		missing = [stage for stage in stages if stage not in configured]
		if missing:
			frappe.throw(
				_("Stage {0}: select a Default Secondary UOM or tick a Manage Stock one.").format(missing[0])
			)


def _validate_stage_rule(rows, stage=None):
	prefix = _("Stage {0}: ").format(stage) if stage else ""
	seen = set()
	for row in rows:
		if row.uom in seen:
			frappe.throw(prefix + _("Secondary UOM {0} is repeated.").format(row.uom))
		seen.add(row.uom)
	if not rows:
		return
	defaults = [row for row in rows if row.get("is_default")]
	if any(row.get("is_mandatory") for row in rows):
		if defaults:
			frappe.throw(
				prefix
				+ _(
					"Remove Default from Secondary UOM {0}: an Item with a Manage Stock Secondary UOM has no Default."
				).format(defaults[0].uom)
			)
		return
	if len(defaults) != 1:
		frappe.throw(
			prefix + _("Mark exactly one Secondary UOM as Default, or mark at least one as Manage Stock.")
		)


def get_secondary_uom_stages(doc):
	"""None without a Dependent Attribute; else the stage values of its Dependent Attribute Mapping."""
	if not doc.get("dependent_attribute"):
		return None
	mapping = doc.get("dependent_attribute_mapping")
	if not mapping or not frappe.db.exists("YRP Item Dependent Attribute Mapping", mapping):
		return []
	return list(get_dependent_attribute_details(mapping).get("attr_list") or {})


def get_item_secondary_uoms(item, stage=None):
	"""SecondaryUOMs for an Item doc or name; a stage with its own rows uses them, else the blank-Stage rows."""
	if isinstance(item, str):
		item = frappe.get_cached_doc("Item", item)
	rows = item.get(SECONDARY_UOM_TABLE) or []
	if item.get("dependent_attribute"):
		own = [row for row in rows if stage and row.get("stage") == stage]
		rows = own or [row for row in rows if not row.get("stage")]
	return SecondaryUOMs(rows)


def get_variant_stage(item, item_variant):
	"""The variant's value for the Item's Dependent Attribute, or None."""
	if not item.get("dependent_attribute"):
		return None
	return frappe.db.get_value(
		"Item Variant Attribute",
		{"parent": item_variant, "parenttype": "Item", "attribute": item.dependent_attribute},
		"attribute_value",
	)


def get_variant_secondary_uoms(item_variant):
	"""SecondaryUOMs for an Item Variant, following its stage."""
	from yrp.yrp.doctype.yrp_item.yrp_item import get_parent_item

	parent_item = get_parent_item(item_variant) if item_variant else None
	if not parent_item:
		return SecondaryUOMs([])
	item = frappe.get_cached_doc("Item", parent_item)
	return get_item_secondary_uoms(item, get_variant_stage(item, item_variant))


def read_secondary_quantities(row):
	"""The row's secondary entries [{uom, qty}] from the stored JSON.

	The legacy secondary_uom/qty pair mirrors the first filled entry; a pair that no longer
	matches it was edited directly (for example in a Desk grid) and replaces that entry.
	"""
	entries = get_stored_secondary_quantities(row)
	if not row.get("secondary_uom"):
		return entries
	pair = {"uom": row.get("secondary_uom"), "qty": flt(row.get("secondary_qty"))}
	lead = next((entry for entry in entries if entry["qty"]), entries[0] if entries else None)
	if lead and lead["uom"] == pair["uom"] and abs(lead["qty"] - pair["qty"]) < 1e-9:
		return entries
	replaced = {pair["uom"], lead["uom"] if lead else None}
	return [entry for entry in entries if entry["uom"] not in replaced] + [pair]


class SecondaryQuantitiesRow:
	"""Mixin for item rows: prints secondary_quantities as 'Roll: 4, Bag: 6' instead of the stored list."""

	def get_formatted(self, fieldname, *args, **kwargs):
		if fieldname == QUANTITIES_FIELD:
			return format_secondary_quantities(self)
		return super().get_formatted(fieldname, *args, **kwargs)


def format_secondary_quantities(row):
	"""'Roll: 4, Bag: 6' for the row's non-zero secondary quantities, or '-' when there are none."""
	return (
		", ".join(
			f"{entry['uom']}: {flt(entry['qty'], 3):g}"
			for entry in get_stored_secondary_quantities(row)
			if flt(entry["qty"], 3)
		)
		or "-"
	)


def get_stored_secondary_quantities(row):
	"""The row's secondary_quantities JSON as [{uom, qty}], ignoring the legacy pair."""
	raw = row.get(QUANTITIES_FIELD)
	if isinstance(raw, str):
		raw = json.loads(raw) if raw.strip() else []
	return [
		{"uom": entry.get("uom"), "qty": flt(entry.get("qty"))} for entry in raw or [] if entry.get("uom")
	]


def is_secondary_pair_edited(row):
	"""True when only the legacy pair changed since the row was saved, as in a Desk grid edit.

	An unsaved row has nothing to compare with, so read_secondary_quantities matches pair and JSON.
	"""
	saved = row.name and frappe.db.get_value(
		row.doctype, row.name, [QUANTITIES_FIELD, "secondary_uom", "secondary_qty"], as_dict=True
	)
	if not saved:
		return True
	pair_changed = (row.get("secondary_uom"), flt(row.get("secondary_qty"))) != (
		saved.secondary_uom,
		flt(saved.secondary_qty),
	)
	json_changed = get_stored_secondary_quantities(row) != get_stored_secondary_quantities(saved)
	return pair_changed and not json_changed


def set_secondary_quantities(row, entries):
	"""Store entries on a row dict or doc; the legacy pair mirrors the first filled entry."""
	lead = next((entry for entry in entries if flt(entry["qty"])), entries[0] if entries else {})
	row.update(
		{
			QUANTITIES_FIELD: json.dumps(entries) if entries else None,
			"secondary_uom": lead.get("uom"),
			"secondary_qty": flt(lead.get("qty")),
		}
	)


def add_secondary_quantities(target, source):
	"""Add source's secondary entries onto target, per UOM, when two rows merge."""
	totals = {entry["uom"]: entry["qty"] for entry in read_secondary_quantities(target)}
	for entry in read_secondary_quantities(source):
		totals[entry["uom"]] = totals.get(entry["uom"], 0) + entry["qty"]
	set_secondary_quantities(target, [{"uom": uom, "qty": qty} for uom, qty in totals.items()])


def scale_secondary_quantities(row, factor):
	"""The row's secondary entries with every qty scaled by factor (a partial movement of the row)."""
	return [
		{"uom": entry["uom"], "qty": flt(entry["qty"]) * factor} for entry in read_secondary_quantities(row)
	]


def clean_secondary_quantities(value):
	"""Browser-sent [{uom, qty}] as stored JSON; quantities must be numbers >= 0."""
	entries = frappe.parse_json(value) if isinstance(value, str) else value
	if not isinstance(entries, list):
		frappe.throw(_("Secondary quantities must be a list."))
	cleaned = []
	for entry in entries:
		if not isinstance(entry, dict) or not entry.get("uom"):
			frappe.throw(_("Each secondary quantity needs a UOM."))
		try:
			qty = float(entry.get("qty") or 0)
		except (TypeError, ValueError):
			frappe.throw(_("Secondary quantity must be a number."))
		if qty < 0:
			frappe.throw(_("Secondary quantity cannot be negative."))
		cleaned.append({"uom": str(entry["uom"]), "qty": qty})
	return json.dumps(cleaned)


def normalize_secondary_quantities(entries, rule):
	"""One entry per rule UOM (every Manage Stock UOM, else the Default), in the rule's order."""
	if not rule.uoms:
		return []
	given = {}
	for entry in entries:
		if entry["uom"] not in rule.uoms:
			frappe.throw(_("Secondary UOM {0} is not allowed for this Item.").format(entry["uom"]))
		if flt(entry["qty"]) < 0:
			frappe.throw(_("Secondary Qty in {0} cannot be negative.").format(entry["uom"]))
		given[entry["uom"]] = flt(entry["qty"])
	return [{"uom": uom, "qty": given.get(uom, 0)} for uom in rule.uoms]


def apply_secondary_quantities(row, rule):
	"""Normalize a transaction row's secondary quantities and keep the legacy pair derived from them."""
	given = (
		read_secondary_quantities(row)
		if is_secondary_pair_edited(row)
		else get_stored_secondary_quantities(row)
	)
	entries = normalize_secondary_quantities(given, rule)
	lead = next((entry for entry in entries if entry["qty"]), entries[0] if entries else {})
	if row.meta.get_field(QUANTITIES_FIELD):
		row.set(QUANTITIES_FIELD, json.dumps(entries) if entries else None)
	if row.meta.get_field("secondary_uom"):
		row.set("secondary_uom", lead.get("uom"))
	if row.meta.get_field("secondary_qty"):
		row.set("secondary_qty", flt(lead.get("qty")))
	if row.get("docstatus") == 1 and row.doctype in ENFORCED_ROW_DOCTYPES:
		validate_mandatory_quantities(row, entries, rule)
	return entries


def validate_mandatory_quantities(row, entries, rule):
	if not rule.has_mandatory or not _row_has_quantity(row):
		return
	if not any(flt(entry["qty"]) > 0 for entry in entries):
		frappe.throw(
			_("Row {0}: enter Secondary Qty in {1}.").format(row.idx, _(" or ").join(rule.mandatory)),
			title=_("Secondary Qty Required"),
		)


def _row_has_quantity(row):
	return any(flt(row.get(fieldname)) for fieldname in ROW_QUANTITY_FIELDS if row.meta.get_field(fieldname))


def validate_item_group(doc, method=None):
	validate_secondary_uom_rows(doc.get(SECONDARY_UOM_TABLE))
