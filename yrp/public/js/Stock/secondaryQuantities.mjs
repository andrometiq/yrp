// Mirrors yrp.stock.secondary_uom: the secondary_uom/secondary_qty pair is the row's chosen entry.
const EMPTY_RULE = Object.freeze({ uoms: [], mandatory: [], default: null });

export function secondaryRule(rule, fallbackUom) {
	if (rule) return rule;
	return fallbackUom ? { uoms: [fallbackUom], mandatory: [], default: fallbackUom } : EMPTY_RULE;
}

// An Item with a Dependent Attribute has one rule per stage; null until its stage is chosen.
export function stageSecondaryRule(details, stage) {
	if (!details?.dependent_attribute) return details?.secondary_uoms || null;
	if (!stage) return null;
	return details.dependent_attribute_details?.attr_list?.[stage]?.secondary_uoms || EMPTY_RULE;
}

// The stored list is the record; the legacy secondary_uom/qty pair is read only when no list was stored.
function storedEntries(cell) {
	let raw = cell?.secondary_quantities;
	if (typeof raw === 'string') raw = raw.trim() ? JSON.parse(raw) : [];
	const entries = (raw || []).filter((entry) => entry?.uom).map((entry) => ({ uom: entry.uom, qty: Number(entry.qty) || 0 }));
	if (entries.length || !cell?.secondary_uom) return entries;
	return [{ uom: cell.secondary_uom, qty: Number(cell.secondary_qty) || 0 }];
}

// One entry per rule UOM (every Manage Stock UOM, else the Default); each cell fills any of them.
export function secondaryEntries(cell, rule) {
	const stored = storedEntries(cell);
	return rule.uoms.map((uom) => ({ uom, qty: stored.find((entry) => entry.uom === uom)?.qty || 0 }));
}

// Manage Stock UOMs need at least one quantity above zero.
export function hasRequiredSecondaryQuantity(cell, rule) {
	return !rule.mandatory.length || secondaryEntries(cell, rule).some((entry) => entry.qty > 0);
}

// The legacy pair mirrors the first filled entry.
export function setSecondaryEntries(cell, entries) {
	cell.secondary_quantities = entries.map((entry) => ({ uom: entry.uom, qty: Number(entry.qty) || 0 }));
	const lead = cell.secondary_quantities.find((entry) => entry.qty) || cell.secondary_quantities[0];
	cell.secondary_uom = lead?.uom || '';
	cell.secondary_qty = lead?.qty || 0;
}

export function formatSecondaryQuantities(cell) {
	return storedEntries(cell)
		.filter((entry) => entry.qty)
		.map((entry) => `${entry.qty} ${entry.uom}`)
		.join(' · ');
}

export function addSecondaryQuantities(left, right) {
	const totals = new Map();
	for (const entry of [...storedEntries(left), ...storedEntries(right)]) {
		totals.set(entry.uom, Math.round(((totals.get(entry.uom) || 0) + entry.qty) * 1e9) / 1e9);
	}
	return [...totals].map(([uom, qty]) => ({ uom, qty }));
}

export function hasSecondaryQuantity(cell) {
	return storedEntries(cell).some((entry) => entry.qty);
}

export function clearSecondaryQuantities(cell) {
	if (Array.isArray(cell.secondary_quantities) || typeof cell.secondary_quantities === 'string') {
		cell.secondary_quantities = storedEntries(cell).map((entry) => ({ ...entry, qty: 0 }));
	}
	cell.secondary_qty = 0;
}

// "Secondary Qty (Kg)" when the UOMs given agree on one; plain "Secondary Qty" otherwise.
export function secondaryQtyLabel(uoms) {
	const unique = [...new Set([uoms].flat().map((uom) => String(uom || '').trim()).filter(Boolean))];
	return unique.length === 1 ? `Secondary Qty (${unique[0]})` : 'Secondary Qty';
}

export function secondaryQtyText(cell) {
	return storedEntries(cell)
		.filter((entry) => entry.qty)
		.map((entry) => `${secondaryQtyLabel(entry.uom)}: ${entry.qty}`)
		.join(' · ');
}
