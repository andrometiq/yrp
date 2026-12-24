"""Auditable, restart-safe propagation of late stock-cost differences.

The source voucher creates one submitted Stock Valuation Adjustment.  The
worker applies a signed value overlay to an exact incoming SLE, replays only
that valuation bucket, and follows persisted transfer/production links when an
outgoing SLE's value changes.  Physical quantities and original incoming rates
are never rewritten by this module.
"""

from __future__ import annotations

import hashlib
import json
import time
import traceback

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_to_date, cint, flt, getdate, now_datetime, nowdate

from yrp import attribute_links as attribute_db
from yrp.stock.dimensions import get_dimension_fieldnames, get_valuation_dimensions

VALUE_TOLERANCE = 0.00001
CONSERVATION_TOLERANCE = 0.01
DEFAULT_CHUNK_SIZE = 25
DEFAULT_CHUNK_SECONDS = 45
MAX_AUTOMATIC_RETRIES = 3
STALE_HEARTBEAT_MINUTES = 5
ADJUSTMENT_JOB_TIMEOUT = 25 * 60
TRANSIENT_MYSQL_CODES = frozenset({1205, 1213, 2006, 2013})
TRANSIENT_BACKOFF_SECONDS = (15, 60, 300)
IN_QUERY_CHUNK_SIZE = 250
BUCKET_CHUNK_SIZE = 50
ACTIVE_STATUSES = (
	"Queued",
	"Calculating",
	"Applying",
	"Calculation Failed",
	"Apply Failed",
)


def _chunked(seq, size=IN_QUERY_CHUNK_SIZE):
	items = list(seq)
	for start in range(0, len(items), size):
		yield items[start : start + size]


def is_transient_valuation_error(exc):
	"""True for infrastructure/concurrency faults that must retry forever without failing permanently."""
	seen = set()
	cur = exc
	while cur is not None and id(cur) not in seen:
		seen.add(id(cur))
		if isinstance(cur, (frappe.QueryDeadlockError, frappe.QueryTimeoutError)):
			return True
		args = getattr(cur, "args", ())
		if args and isinstance(args[0], int) and args[0] in TRANSIENT_MYSQL_CODES:
			return True
		msg = str(cur)
		if (
			"Could not lock the stock valuation bucket" in msg
			or "Lock wait timeout exceeded" in msg
			or "Deadlock found" in msg
			or "MySQL server has gone away" in msg
			or "Lost connection to MySQL" in msg
		):
			return True
		cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
	return False


def transient_backoff_seconds(transient_retry_count):
	idx = min(max(cint(transient_retry_count) - 1, 0), len(TRANSIENT_BACKOFF_SECONDS) - 1)
	return TRANSIENT_BACKOFF_SECONDS[idx]


def _acquire_advisory_lock(lock_name, timeout=0):
	result = frappe.db.sql("SELECT GET_LOCK(%s, %s)", (lock_name, cint(timeout)))
	return bool(result and cint(result[0][0]) == 1)


def _release_advisory_lock(lock_name):
	try:
		frappe.db.sql("DO RELEASE_LOCK(%s)", (lock_name,))
	except Exception:
		frappe.logger("yrp").exception("Unable to release advisory lock %s", lock_name)


def _sva_lock_name(sva_name):
	prefix = frappe.conf.get("db_name") or frappe.local.site
	digest = hashlib.sha256(f"{prefix}|sva|{sva_name}".encode()).hexdigest()[:40]
	return f"yrp-vs-{digest}"


class YRPStockValuationAdjustment(Document):
	def validate(self):
		if not self.get("source_allocations"):
			frappe.throw(_("At least one source allocation is required."))
		self.total_source_difference = flt(sum(flt(row.difference) for row in self.source_allocations), 6)
		if not any(abs(flt(row.difference)) > VALUE_TOLERANCE for row in self.source_allocations):
			frappe.throw(_("The stock valuation difference is zero."))
		if not self.idempotency_key:
			self.idempotency_key = _hash_key(
				self.adjustment_type,
				self.source_doctype,
				self.source_name,
				self.source_revision or 1,
			)
		self.status = self.status or "Draft"

	def before_submit(self):
		self.status = "Queued"
		self.queued_at = now_datetime()
		self.progress = 0
		self.error_log = None

	def on_submit(self):
		if not self.flags.get("skip_valuation_enqueue"):
			enqueue_adjustment(self.name)

	def before_cancel(self):
		frappe.throw(
			_(
				"Stock Valuation Adjustments are immutable audit records. Cancel the source document to create a signed reversal."
			)
		)


def _hash_key(*parts):
	raw = "|".join(str(part or "") for part in parts)
	return hashlib.sha256(raw.encode()).hexdigest()


def is_stock_adjustment_enabled():
	"""Return the YRP Settings gate for creating new valuation adjustments."""
	field = frappe.get_meta("YRP Settings").get_field("apply_stock_adjustment")
	if not field:
		# Preserve existing behavior during a rolling deploy until the DocType is
		# synchronized and the new checkbox is available on the site.
		return True
	value = attribute_db.get_single_value("YRP Settings", "apply_stock_adjustment")
	return bool(cint(value))


def create_adjustment(
	*,
	adjustment_type,
	source_doctype,
	source_name,
	effective_date,
	allocations,
	idempotency_key=None,
	source_revision=1,
	reversal_of=None,
	enqueue=True,
	bypass_settings_gate=False,
):
	"""Create one submitted adjustment, returning its name.

	The idempotency key makes repeated source hooks harmless.  Zero-difference
	allocations are discarded; when every row is zero no document is created.
	"""
	all_rows = [frappe._dict(row) for row in (allocations or [])]
	rows = [row for row in all_rows if abs(flt(row.get("difference"))) > VALUE_TOLERANCE]
	if not rows:
		return None
	idempotency_key = idempotency_key or _hash_key(
		adjustment_type,
		source_doctype,
		source_name,
		source_revision,
		reversal_of,
	)
	existing = frappe.db.get_value(
		"YRP Stock Valuation Adjustment", {"idempotency_key": idempotency_key}, "name"
	)
	if existing:
		return existing
	# The setting gates only new originals. Signed reversals and cancel delta
	# adjustments must always finish so an applied value can never be stranded.
	is_cancel_flow = bool(reversal_of or bypass_settings_gate or adjustment_type == "Cancel FIFO Shift")
	if not is_cancel_flow and not is_stock_adjustment_enabled():
		return None

	from yrp.stock.stock_ledger import _lock_entry_buckets
	from yrp.yrp_stock.doctype.yrp_stock_valuation_closing.yrp_stock_valuation_closing import (
		lock_stock_valuation_period,
	)

	# Universal lock order: period -> sorted bucket mutexes -> sorted target SLEs -> parent creation lock.
	lock_stock_valuation_period(shared=True)
	target_sles = sorted({row.get("target_sle") for row in rows if row.get("target_sle")})
	for row in rows:
		if not row.get("target_sle") and not (
			adjustment_type == "Cancel FIFO Shift" and row.get("source_sle")
		):
			frappe.throw(_("Every source allocation requires an affected receipt SLE."))
	dim_fields = get_dimension_fieldnames()
	if target_sles:
		target_rows = []
		for chunk in _chunked(target_sles):
			target_rows.extend(
				frappe.get_all(
					"YRP Stock Ledger Entry",
					filters={"name": ["in", chunk]},
					fields=["name", "item", "warehouse", *dim_fields],
				)
			)
		_lock_entry_buckets(target_rows, dim_fields)
		_lock_target_sles(target_sles)
	_lock_adjustment_creation()
	winner = _find_existing_adjustment_by_key(idempotency_key)
	if winner:
		return winner

	# The adjustment becomes relevant at the first stock receipt it can change,
	# not merely on the later invoice/closing document date.
	target_dates = []
	for target_sle in target_sles:
		target_dates.append(
			getdate(
				_validate_target_sle(
					target_sle,
					for_update=True,
					allow_cancelled=bool(reversal_of),
				).posting_date
			)
		)
	requested_date = getdate(effective_date) if effective_date else getdate(nowdate())
	effective_date = min([requested_date, *target_dates])

	doc_dict = {
		"doctype": "YRP Stock Valuation Adjustment",
		"adjustment_type": adjustment_type,
		"source_doctype": source_doctype,
		"source_name": source_name,
		"source_revision": source_revision,
		"effective_date": effective_date,
		"posting_date": nowdate(),
		"idempotency_key": idempotency_key,
		"reversal_of": reversal_of,
	}
	doc = frappe.get_doc(doc_dict)
	for row in rows:
		doc.append("source_allocations", row)
	doc.flags.ignore_permissions = True
	# Cancellation reversals and cancel-delta adjustments intentionally audit
	# cancelled or reopened source vouchers.
	doc.flags.ignore_links = is_cancel_flow
	doc.flags.skip_valuation_enqueue = not enqueue
	try:
		doc.insert()
	except frappe.UniqueValidationError:
		existing = frappe.db.sql(
			"""
			SELECT name
			FROM `tabYRP Stock Valuation Adjustment`
			WHERE idempotency_key=%s
			LIMIT 1
			FOR UPDATE
			""",
			(idempotency_key,),
		)
		if existing:
			return existing[0][0]
		raise
	# Mark before submit: a synchronous queue completes the SVA inside submit,
	# and its completion must be the last writer of the stale flag.
	for chunk in _chunked(target_sles):
		frappe.db.sql(
			"""
			UPDATE `tabYRP Stock Ledger Entry`
			SET valuation_is_stale = 1
			WHERE name IN %(names)s AND is_cancelled = 0
			""",
			{"names": tuple(chunk)},
		)
	doc.submit()
	return doc.name


def _lock_target_sles(target_sles):
	for target_sle in sorted(set(target_sles or [])):
		frappe.db.sql(
			"SELECT name FROM `tabYRP Stock Ledger Entry` WHERE name=%s FOR UPDATE",
			(target_sle,),
		)


def _lock_adjustment_creation():
	"""Serialize the short source-conflict/insert phase without gap deadlocks."""
	frappe.db.sql(
		"""
		SELECT name
		FROM `tabDocType`
		WHERE name='YRP Stock Valuation Adjustment'
		FOR UPDATE
		"""
	)


def _find_existing_adjustment_by_key(idempotency_key):
	if not idempotency_key:
		return None
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabYRP Stock Valuation Adjustment`
		WHERE idempotency_key=%s
		LIMIT 1
		FOR UPDATE
		""",
		(idempotency_key,),
		pluck=True,
	)
	return rows[0] if rows else None


def create_purchase_invoice_adjustment(invoice):
	"""Allocate a PI's final-rate differences to its exact GRN receipt SLEs."""
	from yrp.yrp.doctype.yrp_purchase_invoice.yrp_purchase_invoice import (
		_get_po_material_rate,
		_get_wo_process_cost,
		_normal_json,
	)

	grn_names = list(dict.fromkeys(row.grn for row in (invoice.get("grn") or []) if row.grn))
	if not grn_names:
		return None

	work_orders = {}
	candidates = []
	for grn_name in grn_names:
		grn = frappe.get_doc("YRP Goods Received Note", grn_name)
		work_order = None
		if grn.against == "YRP Work Order":
			work_order = work_orders.setdefault(
				grn.against_id, frappe.get_doc("YRP Work Order", grn.against_id)
			)
		for grn_item in grn.get("items") or []:
			quantity = flt(grn_item.quantity)
			stock_quantity = flt(grn_item.stock_qty) or quantity
			if quantity <= 0 or stock_quantity <= 0:
				continue
			if work_order:
				stock_process_rate = _get_wo_process_cost(work_order, grn_item)
				billing_rate = (
					flt(stock_process_rate) * stock_quantity / quantity
					if stock_process_rate is not None
					else flt(grn_item.amount) / quantity
				)
			else:
				billing_rate = _get_po_material_rate(grn, grn_item)
			target_sle = find_receipt_sle(grn.doctype, grn.name, grn_item.name)
			if not target_sle:
				# Legacy Purchase-Order GRNs could be invoiced in older environments
				# without creating an MRP receipt SLE. Keep those invoices
				# submittable; without a receipt there is no stock value to revise.
				# Work-Order GRNs must always have their receipt because their
				# process-cost difference has to propagate through downstream stock.
				if grn.against == "Purchase Order":
					return None
				frappe.throw(_("No active receipt SLE was found for GRN row {0}.").format(grn_item.name))
			candidates.append(
				frappe._dict(
					grn=grn.name,
					grn_item=grn_item.name,
					item=grn_item.item_variant,
					uom=grn_item.uom,
					set_combination=_normal_json(grn_item.get("set_combination")),
					quantity=quantity,
					remaining_quantity=quantity,
					billing_rate=flt(billing_rate, 6),
					target_sle=target_sle,
				)
			)

	allocations = []
	for invoice_item in invoice.get("items") or []:
		requested = flt(invoice_item.qty)
		if requested <= 0:
			continue
		set_combination = _normal_json(invoice_item.get("set_combination"))
		matching = [
			row
			for row in candidates
			if row.item == invoice_item.item
			and row.uom == invoice_item.uom
			and row.set_combination == set_combination
			and flt(row.remaining_quantity) > VALUE_TOLERANCE
		]
		if not matching:
			frappe.throw(
				_("Purchase Invoice row {0} cannot be mapped to a selected GRN row.").format(invoice_item.idx)
			)

		source_rate = invoice_item.get("source_rate")
		if source_rate is None or source_rate == "":
			distinct_rates = {round(flt(row.billing_rate), 6) for row in matching}
			if len(distinct_rates) != 1:
				frappe.throw(
					_(
						"Purchase Invoice row {0} combines GRNs with different original rates. Fetch the GRNs again."
					).format(invoice_item.idx)
				)
			source_rate = distinct_rates.pop()
		source_rate = flt(source_rate, 6)
		matching = [row for row in matching if abs(flt(row.billing_rate) - source_rate) <= VALUE_TOLERANCE]
		remaining = requested
		for candidate in matching:
			if remaining <= VALUE_TOLERANCE:
				break
			take = min(remaining, flt(candidate.remaining_quantity))
			difference = take * (flt(invoice_item.rate) - source_rate)
			target = _get_sle(candidate.target_sle)
			allocations.append(
				{
					"source_row": invoice_item.name,
					"source_grn": candidate.grn,
					"source_grn_item": candidate.grn_item,
					"target_sle": candidate.target_sle,
					"item": candidate.item,
					"quantity": take,
					"old_rate": source_rate,
					"new_rate": flt(invoice_item.rate),
					"difference": flt(difference, 6),
					"allocation_weight": take,
					"stock_dimensions": frappe.as_json(
						{fieldname: target.get(fieldname) for fieldname in get_dimension_fieldnames()}
					),
				}
			)
			candidate.remaining_quantity -= take
			remaining -= take
		if remaining > VALUE_TOLERANCE:
			frappe.throw(
				_(
					"Purchase Invoice row {0} has {1} quantity, but only {2} can be allocated to selected GRNs at the original rate."
				).format(invoice_item.idx, requested, requested - remaining)
			)

	return create_adjustment(
		adjustment_type="Purchase Invoice Rate Difference",
		source_doctype=invoice.doctype,
		source_name=invoice.name,
		effective_date=invoice.posting_date,
		allocations=allocations,
		idempotency_key=_hash_key(invoice.doctype, invoice.name, "submit", 1),
	)


def validate_reversal_allowed(source_doctype, source_name):
	"""Fail before a source voucher mutates if its value cannot be reversed."""
	target_sles = frappe.db.sql(
		"""
		SELECT DISTINCT source.target_sle
		FROM `tabYRP Stock Valuation Adjustment Source` source
		INNER JOIN `tabYRP Stock Valuation Adjustment` adjustment
			ON adjustment.name = source.parent
		WHERE adjustment.source_doctype = %s
		  AND adjustment.source_name = %s
		  AND adjustment.docstatus = 1
		  AND adjustment.adjustment_type != 'Reversal'
		  AND adjustment.status != 'Reversed'
		  AND COALESCE(source.target_sle, '') != ''
		ORDER BY source.target_sle
		""",
		(source_doctype, source_name),
		pluck=True,
	)
	if not target_sles:
		return
	from yrp.yrp_stock.doctype.yrp_stock_valuation_closing.yrp_stock_valuation_closing import (
		lock_stock_valuation_period,
	)

	lock_stock_valuation_period(shared=True)
	for target_sle in target_sles:
		_validate_target_sle(target_sle, allow_cancelled=True)


def create_reversal(source_doctype, source_name, source_event="cancel"):
	"""Create a signed reversal for active adjustments owned by a voucher."""
	validate_reversal_allowed(source_doctype, source_name)
	adjustments = frappe.get_all(
		"YRP Stock Valuation Adjustment",
		filters={
			"source_doctype": source_doctype,
			"source_name": source_name,
			"docstatus": 1,
			"adjustment_type": ["!=", "Reversal"],
			"status": ["!=", "Reversed"],
		},
		fields=["name", "effective_date", "source_revision"],
		order_by="creation asc",
	)
	created = []
	for adjustment in adjustments:
		rows = frappe.get_all(
			"YRP Stock Valuation Adjustment Source",
			filters={"parent": adjustment.name, "parenttype": "YRP Stock Valuation Adjustment"},
			fields=[
				"source_row",
				"source_grn",
				"source_grn_item",
				"source_sle",
				"target_sle",
				"item",
				"quantity",
				"old_rate",
				"new_rate",
				"difference",
				"allocation_weight",
				"stock_dimensions",
			],
			order_by="idx asc",
		)
		# Lock bucket -> target SLEs -> parent adjustment in universal lock order.
		dim_fields = get_dimension_fieldnames()
		target_sles = sorted({row.target_sle for row in rows if row.target_sle})
		if target_sles:
			from yrp.stock.stock_ledger import _lock_entry_buckets

			trows = frappe.get_all(
				"YRP Stock Ledger Entry",
				filters={"name": ["in", target_sles]},
				fields=["name", "item", "warehouse", *dim_fields],
			)
			_lock_entry_buckets(trows, dim_fields)
			_lock_target_sles(target_sles)
		locked_adjustment = _lock_adjustment(adjustment.name)
		adjustment.status = locked_adjustment.status
		if adjustment.status == "Reversed":
			continue
		existing = frappe.db.sql(
			"""
			SELECT name
			FROM `tabYRP Stock Valuation Adjustment`
			WHERE reversal_of=%s AND docstatus=1
			ORDER BY creation, name
			LIMIT 1
			FOR UPDATE
			""",
			(adjustment.name,),
		)
		if existing:
			created.append(existing[0][0])
			continue
		for row in rows:
			row["difference"] = -flt(row.difference)
			row["old_rate"], row["new_rate"] = row.new_rate, row.old_rate
		original_is_applied = adjustment.status in {"Completed", "Reversal Queued"}
		name = create_adjustment(
			adjustment_type="Reversal",
			source_doctype=source_doctype,
			source_name=source_name,
			effective_date=adjustment.effective_date,
			allocations=rows,
			source_revision=cint(adjustment.source_revision) + 1,
			reversal_of=adjustment.name,
			idempotency_key=_hash_key(adjustment.name, source_event, "reversal"),
			enqueue=True,
		)
		if name:
			created.append(name)
			if original_is_applied:
				_set_adjustment_values(adjustment.name, status="Reversal Queued")
	return created


def _has_active_adjustment(adjustment_names):
	"""Check whether any candidate adjustment is active WITHOUT locking Adjustment rows.

	Uses a plain MVCC SELECT so a user's cancel never waits on or deadlocks with a running
	worker updating Adjustment progress. If a name discovered via a current read on Source/PE
	is not visible in our REPEATABLE READ snapshot yet, it was just committed and is active.
	"""
	names = sorted({n for n in (adjustment_names or ()) if n})
	if not names:
		return False
	for chunk in _chunked(names):
		rows = frappe.db.sql(
			"""
			SELECT name, docstatus, status
			FROM `tabYRP Stock Valuation Adjustment`
			WHERE name IN %(names)s
			""",
			{"names": tuple(chunk)},
			as_dict=True,
		)
		visible = {r.name: r for r in rows}
		for name in chunk:
			row = visible.get(name)
			if row is None or (cint(row.docstatus) == 1 and row.status != "Reversed"):
				return True
	return False


def _active_adjustment_names(adjustment_names):
	"""Return the subset of candidate adjustment names that are active (lock-free MVCC read)."""
	names = sorted({n for n in (adjustment_names or ()) if n})
	if not names:
		return set()
	active = set()
	for chunk in _chunked(names):
		rows = frappe.db.sql(
			"""
			SELECT name, docstatus, status
			FROM `tabYRP Stock Valuation Adjustment`
			WHERE name IN %(names)s
			""",
			{"names": tuple(chunk)},
			as_dict=True,
		)
		visible = {r.name: r for r in rows}
		for name in chunk:
			row = visible.get(name)
			if row is None or (cint(row.docstatus) == 1 and row.status != "Reversed"):
				active.add(name)
	return active


def cancel_touches_valuation_adjustment(sle_names, min_dt_by_bucket):
	"""Fast check whether any submitted non-Reversed SVA has reached these SLEs or buckets.

	Never takes any lock on tabYRP Stock Valuation Adjustment or on unlocked downstream PEs,
	so a user's cancel never waits on or deadlocks with a running valuation worker.
	"""
	if not sle_names:
		return False

	# 1. Direct Source / PE match on the cancelled SLEs (separate indexed queries).
	# Source rows are immutable (LOCK IN SHARE MODE never contends with workers).
	# PE target_sle rows belong to buckets already locked by this cancel.
	# PE source_sle rows may target an unlocked downstream bucket, so use plain MVCC SELECT.
	for chunk in _chunked(sorted(set(sle_names))):
		params = {"sles": tuple(chunk)}
		for col in ("target_sle", "source_sle"):
			parents = frappe.db.sql(
				f"""
				SELECT DISTINCT parent
				FROM `tabYRP Stock Valuation Adjustment Source`
				WHERE `{col}` IN %(sles)s
				LOCK IN SHARE MODE
				""",
				params,
				pluck=True,
			)
			if _has_active_adjustment(parents):
				return True

		pe_targets = frappe.db.sql(
			"""
			SELECT DISTINCT adjustment
			FROM `tabYRP Stock Valuation Propagation Entry`
			WHERE target_sle IN %(sles)s
			LOCK IN SHARE MODE
			""",
			params,
			pluck=True,
		)
		if _has_active_adjustment(pe_targets):
			return True

		pe_sources = frappe.db.sql(
			"""
			SELECT DISTINCT adjustment
			FROM `tabYRP Stock Valuation Propagation Entry`
			WHERE source_sle IN %(sles)s
			""",
			params,
			pluck=True,
		)
		if _has_active_adjustment(pe_sources):
			return True

	# 2. Bucket match: fetch active receipt SLE names in our already-locked buckets with a
	# lock-free read on tabYRP Stock Ledger Entry (never places range/gap locks on SLE),
	# then check Source / PE by indexed target_sle (never locks tabYRP Stock Valuation Adjustment).
	if not min_dt_by_bucket:
		return False
	val_dims = tuple(get_valuation_dimensions())
	items = list(min_dt_by_bucket.keys())
	receipt_sles = []
	for start in range(0, len(items), BUCKET_CHUNK_SIZE):
		chunk = items[start : start + BUCKET_CHUNK_SIZE]
		clauses = []
		params = []
		for item, wh, dim_vals in chunk:
			parts = ["sle.item = %s", "sle.warehouse = %s"]
			params.extend([item, wh])
			for d, v in zip(val_dims, dim_vals):
				if not v:
					parts.append(f"COALESCE(sle.`{d}`, '') = ''")
				else:
					parts.append(f"sle.`{d}` = %s")
					params.append(v)
			clauses.append("(" + " AND ".join(parts) + ")")
		where_buckets = " OR ".join(clauses)
		receipt_sles.extend(
			frappe.db.sql(
				f"""
				SELECT sle.name
				FROM `tabYRP Stock Ledger Entry` sle
				WHERE sle.is_cancelled = 0
				  AND sle.qty > 0
				  AND ({where_buckets})
				""",
				tuple(params),
				pluck=True,
			)
		)

	remaining_receipts = sorted(set(receipt_sles) - set(sle_names))
	for chunk in _chunked(remaining_receipts):
		params = {"sles": tuple(chunk)}
		for table, col in (
			("tabYRP Stock Valuation Adjustment Source", "parent"),
			("tabYRP Stock Valuation Propagation Entry", "adjustment"),
		):
			candidates = frappe.db.sql(
				f"""
				SELECT DISTINCT `{col}`
				FROM `{table}`
				WHERE target_sle IN %(sles)s
				LOCK IN SHARE MODE
				""",
				params,
				pluck=True,
			)
			if _has_active_adjustment(candidates):
				return True
	return False


def create_cancel_valuation_adjustments(*, voucher_type, voucher_no, cancelled_sles, fifo_deltas):
	"""Inside the cancel transaction: settle cancelled-target pending PEs, pass on FIFO deltas, and run app cancel hooks."""
	sle_names = sorted({r.name for r in cancelled_sles if r.get("name")})
	if not sle_names:
		return []

	# Rule 3: settle any Pending/Failed Propagation Entry pointing to a cancelled receipt without error.
	_settle_pending_entries_for_cancelled_targets(sle_names)

	created = []
	# Rule 1: pass on only the signed outgoing stock_value_difference changes from this cancel.
	allocations = _build_cancel_delta_allocations(fifo_deltas)
	if allocations:
		dates = [getdate(r.posting_date) for r in cancelled_sles if r.get("posting_date")]
		effective_date = min(dates) if dates else getdate(nowdate())
		adj = create_adjustment(
			adjustment_type="Cancel FIFO Shift",
			source_doctype=voucher_type,
			source_name=voucher_no,
			effective_date=effective_date,
			allocations=allocations,
			idempotency_key=_hash_key("cancel-delta", voucher_type, voucher_no, ",".join(sle_names)),
			bypass_settings_gate=True,
		)
		if adj:
			created.append(adj)

	# Rules 4 & 5: domain hooks (e.g., Essdee Work Order close Material Issue / GRN cancel adjustments).
	for hook_path in frappe.get_hooks("valuation_cancel_adjustments") or []:
		hook_fn = frappe.get_attr(hook_path)
		res = hook_fn(
			voucher_type=voucher_type,
			voucher_no=voucher_no,
			cancelled_sles=cancelled_sles,
		)
		if res:
			created.extend(res if isinstance(res, (list, tuple)) else [res])

	return created


def _settle_pending_entries_for_cancelled_targets(cancelled_sle_names):
	"""Close Pending/Failed PEs targeting cancelled receipts without locking active Adjustment rows.

	This cancel already holds bucket_mutex -> target_sle(X) in universal lock order, so locking
	only the matching PE rows (sorted by name) cannot deadlock with a running worker. Active
	Adjustment rows are NOT updated here; the running worker refreshes progress itself. Only an
	idle Apply Failed Adjustment whose last open entry was just settled is re-queued.
	"""
	affected_svas = set()
	now = now_datetime()
	for chunk in _chunked(cancelled_sle_names):
		rows = frappe.db.sql(
			"""
			SELECT name, adjustment, difference
			FROM `tabYRP Stock Valuation Propagation Entry`
			WHERE target_sle IN %(sles)s
			  AND status IN ('Pending', 'Failed')
			ORDER BY name
			FOR UPDATE
			""",
			{"sles": tuple(chunk)},
			as_dict=True,
		)
		active_svas = _active_adjustment_names([r.adjustment for r in rows])
		for row in rows:
			if row.adjustment not in active_svas:
				continue
			affected_svas.add(row.adjustment)
			frappe.db.set_value(
				"YRP Stock Valuation Propagation Entry",
				row.name,
				{
					"status": "Applied",
					"remaining_difference": 0.0,
					"terminal_difference": flt(row.difference, 6),
					"old_stock_value": 0.0,
					"new_stock_value": 0.0,
					"applied_at": now,
					"error_log": _("Target receipt SLE cancelled; settled without error."),
				},
				update_modified=False,
			)
	for sva in sorted(affected_svas):
		# Plain MVCC read: never block on or deadlock with a worker updating an active SVA.
		status = frappe.db.get_value("YRP Stock Valuation Adjustment", sva, "status")
		if status != "Apply Failed":
			continue
		remaining_open = frappe.db.count(
			"YRP Stock Valuation Propagation Entry",
			{"adjustment": sva, "status": ["in", ["Pending", "Failed", "Applying"]]},
		)
		if remaining_open == 0:
			_refresh_progress(sva)
			_set_adjustment_values(sva, status="Queued", next_retry_at=None, error_log=None)
			enqueue_adjustment(sva)


def _build_cancel_delta_allocations(fifo_deltas):
	"""Build Cancel FIFO Shift source rows referencing only the changed outgoing SLEs.

	Downstream target buckets are resolved by the background worker (target_sle=None) so the
	user's cancel transaction never acquires out-of-order downstream bucket locks or waits on
	a worker processing downstream stock. Pure terminal issues with no lineage are skipped.
	"""
	if not fifo_deltas:
		return []
	dim_fields = tuple(get_dimension_fieldnames())
	out_names = sorted(fifo_deltas.keys())

	out_rows = {}
	for chunk in _chunked(out_names):
		for r in frappe.get_all(
			"YRP Stock Ledger Entry",
			filters={"name": ["in", chunk], "is_cancelled": 0},
			fields=["name", "item", "qty", "paired_stock_ledger_entry", *dim_fields],
		):
			out_rows[r.name] = r

	if not out_rows:
		return []

	linked_outgoings = set()
	for chunk in _chunked(sorted(out_rows.keys())):
		linked_outgoings.update(
			frappe.get_all(
				"YRP Stock Valuation Production Link",
				filters={"consumption_sle": ["in", chunk], "active": 1},
				pluck="consumption_sle",
				distinct=True,
			)
		)

	allocations = []
	for out_sle in out_names:
		delta = flt(fifo_deltas[out_sle], 6)
		if abs(delta) <= VALUE_TOLERANCE:
			continue
		out_row = out_rows.get(out_sle)
		if not out_row:
			continue
		if (
			not out_row.paired_stock_ledger_entry
			and out_sle not in linked_outgoings
			and not _requires_persisted_lineage(out_sle)
		):
			continue
		qty = abs(flt(out_row.qty))
		allocations.append(
			{
				"source_row": out_sle,
				"source_sle": out_sle,
				"target_sle": None,
				"item": out_row.item,
				"quantity": qty,
				"old_rate": 0,
				"new_rate": 0,
				"difference": delta,
				"allocation_weight": qty or 1,
				"stock_dimensions": frappe.as_json({d: out_row.get(d) for d in dim_fields}),
			}
		)
	return allocations


def enqueue_adjustment(adjustment, retry=False):
	"""Queue a restart-safe worker only after the caller's transaction commits."""
	row = frappe.db.get_value(
		"YRP Stock Valuation Adjustment",
		adjustment,
		["status", "dispatch_seq"],
		as_dict=True,
	)
	if not row or row.status in {"Completed", "Reversed"}:
		return
	seq = cint(row.dispatch_seq) + 1
	frappe.db.set_value(
		"YRP Stock Valuation Adjustment",
		adjustment,
		"dispatch_seq",
		seq,
		update_modified=False,
	)
	queue = frappe.conf.get("stock_valuation_queue") or "long"
	frappe.enqueue(
		"yrp.yrp_stock.doctype.yrp_stock_valuation_adjustment.yrp_stock_valuation_adjustment.process_adjustment",
		adjustment=adjustment,
		queue=queue,
		timeout=ADJUSTMENT_JOB_TIMEOUT,
		enqueue_after_commit=True,
		job_id=f"valuation:{adjustment}:{seq}",
		deduplicate=True,
	)


def process_adjustment(adjustment):
	"""RQ entry point. Calculate once, then apply a bounded propagation chunk."""
	sva_lock = _sva_lock_name(adjustment)
	if not _acquire_advisory_lock(sva_lock, timeout=0):
		return

	phase = "Calculation"
	try:
		doc = _lock_adjustment(adjustment)
		if doc.docstatus != 1 or doc.status in {"Completed", "Reversed"}:
			return
		if doc.next_retry_at and doc.next_retry_at > now_datetime():
			return

		if doc.status == "Reversal Queued" and not doc.reversal_of:
			for reversal in frappe.get_all(
				"YRP Stock Valuation Adjustment",
				filters={
					"reversal_of": doc.name,
					"docstatus": 1,
					"status": ["not in", ["Completed", "Reversed"]],
				},
				pluck="name",
			):
				enqueue_adjustment(reversal, retry=True)
			return
		if doc.reversal_of:
			original = frappe.db.get_value(
				"YRP Stock Valuation Adjustment",
				doc.reversal_of,
				["status", "retry_count", "completed_entries"],
				as_dict=True,
			)
			original_status = original.status if original else None
			if original_status not in {"Completed", "Reversal Queued"}:
				if original_status in {"Calculation Failed", "Apply Failed"} and not cint(
					original.completed_entries
				):
					# Original never applied a single entry: settle pair cleanly without failing!
					_set_adjustment_values(
						doc.reversal_of,
						status="Reversed",
						completed_at=now_datetime(),
						error_log=None,
					)
					_set_adjustment_values(
						doc.name,
						status="Completed",
						progress=100,
						completed_at=now_datetime(),
						last_heartbeat=now_datetime(),
						error_log=None,
					)
					frappe.db.commit()
					return
				if (
					original_status in {"Calculation Failed", "Apply Failed"}
					and cint(original.retry_count) >= MAX_AUTOMATIC_RETRIES
				):
					_set_adjustment_values(
						doc.name,
						status="Apply Failed",
						retry_count=MAX_AUTOMATIC_RETRIES,
						last_heartbeat=now_datetime(),
						error_log=_(
							"Reversal is waiting for original adjustment {0}, which exhausted automatic retries. Repair and manually retry the original first."
						).format(doc.reversal_of),
					)
					frappe.db.commit()
					return
				_set_adjustment_values(
					doc.name,
					status="Queued",
					last_heartbeat=now_datetime(),
				)
				enqueue_adjustment(doc.reversal_of, retry=True)
				frappe.db.commit()
				return

		if not cint(doc.total_entries):
			_set_adjustment_values(
				doc.name,
				status="Calculating",
				started_at=doc.started_at or now_datetime(),
				last_heartbeat=now_datetime(),
				error_log=None,
			)
			_build_initial_entries(doc)
			_refresh_progress(doc.name, status="Applying")
		else:
			# Reset any PE left in 'Applying' after a hard crash/SIGKILL before resuming.
			frappe.db.sql(
				"""
				UPDATE `tabYRP Stock Valuation Propagation Entry`
				SET status = 'Pending'
				WHERE adjustment = %s AND status = 'Applying'
				""",
				(doc.name,),
			)

		frappe.db.commit()

		phase = "Apply"
		_apply_chunk(doc.name)
	except Exception as exc:
		frappe.db.rollback()
		if is_transient_valuation_error(exc):
			_schedule_transient_retry(adjustment, traceback.format_exc())
			return
		_mark_failed(adjustment, phase, traceback.format_exc())
		raise
	finally:
		_release_advisory_lock(sva_lock)


def _lock_adjustment(adjustment):
	rows = frappe.db.sql(
		"SELECT * FROM `tabYRP Stock Valuation Adjustment` WHERE name=%s FOR UPDATE",
		(adjustment,),
		as_dict=True,
	)
	if not rows:
		frappe.throw(_("Stock Valuation Adjustment {0} does not exist.").format(adjustment))
	return frappe._dict(rows[0])


def _build_initial_entries(doc):
	"""Create ONE Source propagation entry per distinct target_sle (aggregating source_allocations).

	The full per-(source_sle, target_sle) audit breakdown remains intact in
	tabYRP Stock Valuation Adjustment Source; grouping Source PEs avoids replaying
	the same bucket once per close-writeoff row (up to 34x speedup on WO Excess Usage).
	"""
	rows = frappe.get_all(
		"YRP Stock Valuation Adjustment Source",
		filters={"parent": doc.name, "parenttype": "YRP Stock Valuation Adjustment"},
		fields=["name", "source_sle", "target_sle", "difference"],
		order_by="idx asc",
	)
	if not rows:
		frappe.throw(_("Stock Valuation Adjustment {0} has no source rows.").format(doc.name))

	grouped = {}
	unresolved_outgoings = {}
	for row in rows:
		if not row.target_sle and row.source_sle:
			unresolved_outgoings[row.source_sle] = flt(
				unresolved_outgoings.get(row.source_sle, 0.0) + flt(row.difference), 6
			)
			continue
		entry = grouped.setdefault(row.target_sle, {"difference": 0.0, "source_sles": []})
		entry["difference"] = flt(entry["difference"] + flt(row.difference), 6)
		if row.source_sle:
			entry["source_sles"].append(row.source_sle)

	for target_sle, info in grouped.items():
		# The SVA was already validated active at creation time; if a target receipt
		# was cancelled while Queued, let it through so _apply_propagation_entry settles it cleanly.
		_validate_target_sle(target_sle, allow_cancelled=True)
		distinct_sources = list(dict.fromkeys(info["source_sles"]))
		source_sle = distinct_sources[0] if len(distinct_sources) == 1 else None
		_queue_propagation_entry(
			adjustment=doc.name,
			entry_type="Source",
			target_sle=target_sle,
			difference=info["difference"],
			source_sle=source_sle,
			idempotency_seed=f"source:{target_sle}",
		)

	for source_sle, diff in unresolved_outgoings.items():
		_queue_propagation_entry(
			adjustment=doc.name,
			entry_type="Transfer",
			target_sle=None,
			difference=diff,
			source_sle=source_sle,
			idempotency_seed=f"unresolved:{source_sle}",
		)


def _validate_target_sle(target_sle, *, for_update=False, allow_cancelled=False):
	from yrp.yrp_stock.doctype.yrp_stock_valuation_closing.yrp_stock_valuation_closing import (
		lock_stock_valuation_period,
	)

	lock_stock_valuation_period(shared=True)
	if for_update:
		rows = frappe.db.sql(
			"""
			SELECT name, qty, is_cancelled, posting_date, voucher_type, voucher_no
			FROM `tabYRP Stock Ledger Entry`
			WHERE name=%s
			FOR UPDATE
			""",
			(target_sle,),
			as_dict=True,
		)
		row = frappe._dict(rows[0]) if rows else None
	else:
		row = frappe.db.get_value(
			"YRP Stock Ledger Entry",
			target_sle,
			[
				"name",
				"qty",
				"is_cancelled",
				"posting_date",
				"voucher_type",
				"voucher_no",
			],
			as_dict=True,
		)
	if not row:
		frappe.throw(_("Affected receipt Stock Ledger Entry {0} does not exist.").format(target_sle))
	if not allow_cancelled and (row.is_cancelled or flt(row.qty) <= 0):
		frappe.throw(_("Stock Ledger Entry {0} is not an active incoming receipt.").format(target_sle))
	from yrp.stock.stock_ledger import validate_stock_valuation_period

	validate_stock_valuation_period(row.posting_date, row.voucher_type, row.voucher_no)
	return row


def _queue_propagation_entry(
	*,
	adjustment,
	entry_type,
	target_sle,
	difference,
	idempotency_seed,
	parent_entry=None,
	source_sle=None,
):
	difference = flt(difference, 6)
	if abs(difference) <= VALUE_TOLERANCE:
		return None
	if parent_entry and target_sle and _target_in_ancestry(parent_entry, target_sle):
		frappe.throw(_("Valuation lineage cycle detected at receipt SLE {0}.").format(target_sle))
	key = _hash_key(adjustment, idempotency_seed, target_sle or source_sle)

	target = None
	dimensions = {}
	if target_sle:
		target = frappe.db.get_value(
			"YRP Stock Ledger Entry",
			target_sle,
			["item", "warehouse", "qty", "is_cancelled", *get_dimension_fieldnames()],
			as_dict=True,
		)
		if not target:
			frappe.throw(_("Affected receipt Stock Ledger Entry {0} does not exist.").format(target_sle))
		dimensions = {fieldname: target.get(fieldname) for fieldname in get_dimension_fieldnames()}
		if entry_type != "Source":
			# Do NOT FOR UPDATE lock downstream target_sle while holding parent bucket mutex
			# (eliminates cross-bucket AB-BA deadlocks). Child PE revalidates under its own bucket lock.
			pending = frappe.db.sql(
				"""
				SELECT name, difference
				FROM `tabYRP Stock Valuation Propagation Entry`
				WHERE adjustment=%s AND target_sle=%s AND status='Pending'
				ORDER BY creation, name
				LIMIT 1
				FOR UPDATE
				""",
				(adjustment, target_sle),
				as_dict=True,
			)
			if pending:
				frappe.db.set_value(
					"YRP Stock Valuation Propagation Entry",
					pending[0].name,
					"difference",
					flt(flt(pending[0].difference) + difference, 6),
					update_modified=False,
				)
				return pending[0].name
	elif source_sle:
		src = frappe.db.get_value(
			"YRP Stock Ledger Entry",
			source_sle,
			["item", "warehouse", *get_dimension_fieldnames()],
			as_dict=True,
		)
		if src:
			target = src
			dimensions = {fieldname: src.get(fieldname) for fieldname in get_dimension_fieldnames()}

	doc = frappe.get_doc(
		{
			"doctype": "YRP Stock Valuation Propagation Entry",
			"adjustment": adjustment,
			"parent_entry": parent_entry,
			"entry_type": entry_type,
			"status": "Pending",
			"source_sle": source_sle,
			"target_sle": target_sle,
			"item": target.item if target else None,
			"warehouse": target.warehouse if target else None,
			"difference": difference,
			"stock_dimensions": frappe.as_json(dimensions),
			"idempotency_key": key,
		}
	)
	doc.flags.ignore_permissions = True
	try:
		doc.insert()
	except frappe.UniqueValidationError:
		existing = frappe.db.sql(
			"""
			SELECT name
			FROM `tabYRP Stock Valuation Propagation Entry`
			WHERE idempotency_key=%s
			LIMIT 1
			FOR UPDATE
			""",
			(key,),
		)
		if existing:
			return existing[0][0]
		raise
	if entry_type != "Source" and target_sle and not cint(target.is_cancelled):
		frappe.db.set_value(
			"YRP Stock Ledger Entry",
			target_sle,
			"valuation_is_stale",
			1,
			update_modified=False,
		)
	return doc.name


def _target_in_ancestry(parent_entry, target_sle):
	current = parent_entry
	visited = set()
	while current and current not in visited:
		visited.add(current)
		row = frappe.db.get_value(
			"YRP Stock Valuation Propagation Entry",
			current,
			["target_sle", "parent_entry"],
			as_dict=True,
		)
		if not row:
			return False
		if row.target_sle == target_sle:
			return True
		current = row.parent_entry
	return bool(current)


def _apply_chunk(adjustment):
	started = time.monotonic()
	chunk_size = cint(frappe.conf.get("stock_valuation_chunk_size")) or DEFAULT_CHUNK_SIZE
	soft_seconds = cint(frappe.conf.get("stock_valuation_chunk_seconds")) or DEFAULT_CHUNK_SECONDS
	processed = 0

	while processed < chunk_size and time.monotonic() - started < soft_seconds:
		name = frappe.db.get_value(
			"YRP Stock Valuation Propagation Entry",
			{"adjustment": adjustment, "status": "Pending"},
			"name",
			order_by="creation asc, name asc",
		)
		if not name:
			break
		try:
			_apply_propagation_entry(name)
		except Exception as exc:
			if is_transient_valuation_error(exc):
				raise
			# Rule 6: isolate non-transient errors (e.g. missing lineage) to ONLY this branch;
			# other Pending branches continue and finish normally.
			frappe.db.rollback()
			frappe.db.set_value(
				"YRP Stock Valuation Propagation Entry",
				name,
				{"status": "Failed", "error_log": traceback.format_exc()},
				update_modified=False,
			)
			_refresh_progress(adjustment, status="Applying")
			frappe.db.commit()
			processed += 1
			continue
		processed += 1
		_refresh_progress(adjustment, status="Applying")
		frappe.db.commit()

	pending = frappe.db.count(
		"YRP Stock Valuation Propagation Entry",
		{"adjustment": adjustment, "status": "Pending"},
	)
	if pending:
		enqueue_adjustment(adjustment)
		return

	failed_entries = frappe.get_all(
		"YRP Stock Valuation Propagation Entry",
		filters={"adjustment": adjustment, "status": "Failed"},
		fields=["name", "source_sle", "target_sle", "error_log"],
		order_by="creation asc, name asc",
	)
	if failed_entries:
		summary = "\n\n".join(
			f"Entry {e.name} (source={e.source_sle or '-'}, target={e.target_sle or '-'}): {e.error_log or ''}"
			for e in failed_entries
		)
		_mark_failed(adjustment, "Apply", summary)
		return

	if not _complete_adjustment(adjustment):
		frappe.db.commit()
		return
	frappe.db.commit()


def _apply_propagation_entry(entry_name):
	# Resolve immutable routing only as a lock hint, then end that read snapshot.
	# All valuation reads must start after the bucket mutex is acquired; otherwise
	# a worker that waited here could replay an overlay from its older RR snapshot.
	routing = frappe.db.get_value(
		"YRP Stock Valuation Propagation Entry",
		entry_name,
		["target_sle", "source_sle"],
		as_dict=True,
	)
	if not routing:
		return

	# Unresolved hop-1 Cancel FIFO Shift branch (target_sle is None; resolve from source_sle).
	if not routing.target_sle and routing.source_sle:
		entries = frappe.db.sql(
			"SELECT * FROM `tabYRP Stock Valuation Propagation Entry` WHERE name=%s FOR UPDATE",
			(entry_name,),
			as_dict=True,
		)
		if not entries or entries[0].status != "Pending":
			return
		entry = frappe._dict(entries[0])
		frappe.db.set_value(
			"YRP Stock Valuation Propagation Entry", entry.name, "status", "Applying", update_modified=False
		)
		src_row = frappe.db.get_value(
			"YRP Stock Ledger Entry", entry.source_sle, ["is_cancelled"], as_dict=True
		)
		if not src_row or cint(src_row.is_cancelled):
			result = {"propagated": 0.0, "terminal": flt(entry.difference)}
		else:
			result = _propagate_outgoing_difference(entry, entry.source_sle, entry.difference)
		frappe.db.set_value(
			"YRP Stock Valuation Propagation Entry",
			entry.name,
			{
				"status": "Applied",
				"remaining_difference": 0.0,
				"terminal_difference": flt(result["terminal"], 6),
				"old_stock_value": 0.0,
				"new_stock_value": 0.0,
				"applied_at": now_datetime(),
				"error_log": None,
			},
			update_modified=False,
		)
		return

	target_hint = _get_sle(routing.target_sle)
	if not target_hint:
		frappe.throw(_("Affected receipt Stock Ledger Entry {0} does not exist.").format(routing.target_sle))
	frappe.db.commit()

	from yrp.yrp_stock.doctype.yrp_stock_valuation_closing.yrp_stock_valuation_closing import (
		lock_stock_valuation_period,
	)

	# Universal order: period -> bucket -> target SLE -> propagation -> parent.
	# GET_LOCK waits before lock_valuation_bucket opens the new read snapshot.
	lock_stock_valuation_period(shared=True)
	_lock_valuation_bucket(target_hint)
	targets = frappe.db.sql(
		"SELECT * FROM `tabYRP Stock Ledger Entry` WHERE name=%s FOR UPDATE",
		(routing.target_sle,),
		as_dict=True,
	)
	if not targets:
		frappe.throw(_("Affected receipt Stock Ledger Entry {0} does not exist.").format(routing.target_sle))
	target = frappe._dict(targets[0])

	entries = frappe.db.sql(
		"""
		SELECT *
		FROM `tabYRP Stock Valuation Propagation Entry`
		WHERE name=%s
		FOR UPDATE
		""",
		(entry_name,),
		as_dict=True,
	)
	if not entries:
		return
	entry = frappe._dict(entries[0])
	if entry.status != "Pending":
		return

	# Rules 3 & 5: a Pending entry into a cancelled receipt settles cleanly without error.
	if cint(target.is_cancelled) or flt(target.qty) <= 0:
		frappe.db.set_value(
			"YRP Stock Valuation Propagation Entry",
			entry.name,
			{
				"status": "Applied",
				"remaining_difference": 0.0,
				"terminal_difference": flt(entry.difference, 6),
				"old_stock_value": 0.0,
				"new_stock_value": 0.0,
				"applied_at": now_datetime(),
				"error_log": _("Target receipt SLE cancelled; settled without error."),
			},
			update_modified=False,
		)
		return

	from yrp.stock.stock_ledger import validate_stock_valuation_period

	validate_stock_valuation_period(target.posting_date, target.voucher_type, target.voucher_no)
	frappe.db.set_value(
		"YRP Stock Valuation Propagation Entry",
		entry.name,
		"status",
		"Applying",
		update_modified=False,
	)
	old_outgoing = _get_outgoing_snapshot(target)
	old_window_svd_sum, pre_in_drift = _get_bucket_window_totals(target)
	old_baseline = flt(old_window_svd_sum + pre_in_drift, 6)

	new_overlay = flt(target.valuation_adjustment_value) + flt(entry.difference)
	if flt(target.qty) * flt(target.rate) + new_overlay < -VALUE_TOLERANCE:
		frappe.throw(
			_("Adjustment {0} would make receipt SLE {1} carry a negative value.").format(
				entry.adjustment, target.name
			)
		)
	frappe.db.set_value(
		"YRP Stock Ledger Entry",
		target.name,
		{
			"valuation_adjustment_value": flt(new_overlay, 6),
			"valuation_is_stale": 1,
		},
		update_modified=False,
	)
	_replay_target_bucket(target)
	_update_receipt_current_value(target)
	new_outgoing = _get_outgoing_snapshot(target)
	new_window_svd_sum, _new_drift = _get_bucket_window_totals(target)

	propagated = 0.0
	terminal = 0.0
	for sle_name in sorted(set(old_outgoing) | set(new_outgoing)):
		old_value = flt(old_outgoing.get(sle_name))
		new_value = flt(new_outgoing.get(sle_name))
		outgoing_difference = flt(-(new_value - old_value), 6)
		if abs(outgoing_difference) <= VALUE_TOLERANCE:
			continue
		result = _propagate_outgoing_difference(entry, sle_name, outgoing_difference)
		propagated += flt(result["propagated"])
		terminal += flt(result["terminal"])

	remaining = flt(entry.difference) - propagated - terminal
	frappe.db.set_value(
		"YRP Stock Valuation Propagation Entry",
		entry.name,
		{
			"status": "Applied",
			"remaining_difference": flt(remaining, 6),
			"terminal_difference": flt(terminal, 6),
			"old_stock_value": flt(old_baseline, 6),
			"new_stock_value": flt(new_window_svd_sum, 6),
			"applied_at": now_datetime(),
			"error_log": None,
		},
		update_modified=False,
	)


def _get_sle(name):
	fields = [
		"name",
		"item",
		"warehouse",
		"posting_date",
		"posting_time",
		"posting_datetime",
		"voucher_type",
		"voucher_no",
		"voucher_detail_no",
		"qty",
		"rate",
		"stock_value",
		"valuation_adjustment_value",
		"paired_stock_ledger_entry",
		*get_dimension_fieldnames(),
	]
	return frappe._dict(frappe.db.get_value("YRP Stock Ledger Entry", name, fields, as_dict=True))


def _update_receipt_current_value(target):
	"""Expose the effective receipt value without overwriting submitted rate."""
	if target.voucher_type != "YRP Goods Received Note" or not target.voucher_detail_no:
		return
	meta = frappe.get_meta("YRP Goods Received Note Item")
	if not (meta.get_field("current_valuation_rate") and meta.get_field("current_valuation_value")):
		return
	qty = flt(target.qty)
	current_value = qty * flt(target.rate) + flt(
		frappe.db.get_value("YRP Stock Ledger Entry", target.name, "valuation_adjustment_value")
	)
	grouped_rows = _grouped_grn_receipt_rows(target)
	if grouped_rows:
		weights = [
			flt(row.stock_qty or row.quantity) * flt(row.rate)
			for row in grouped_rows
		]
		if sum(weights) <= 0:
			weights = [flt(row.stock_qty or row.quantity) for row in grouped_rows]
		total_weight = sum(weights)
		assigned = 0.0
		for index, (row, weight) in enumerate(zip(grouped_rows, weights, strict=True)):
			row_qty = flt(row.stock_qty or row.quantity)
			is_last = index == len(grouped_rows) - 1
			value = (
				current_value - assigned
				if is_last
				else current_value * weight / total_weight
			)
			assigned += value
			frappe.db.set_value(
				"YRP Goods Received Note Item",
				row.name,
				{
					"current_valuation_rate": value / row_qty if row_qty else 0,
					"current_valuation_value": value,
				},
				update_modified=False,
			)
		return
	frappe.db.set_value(
		"YRP Goods Received Note Item",
		target.voucher_detail_no,
		{
			"current_valuation_rate": current_value / qty if qty else 0,
			"current_valuation_value": current_value,
		},
		update_modified=False,
	)


def _grouped_grn_receipt_rows(target):
	"""Return every GRN item sharing a mapped physical receipt SLE."""
	if target.voucher_type != "YRP Goods Received Note":
		return []
	parent_field = frappe.get_meta(target.voucher_type).get_field("grn_deliverables")
	if not parent_field or not parent_field.options:
		return []
	child_meta = frappe.get_meta(parent_field.options)
	if not (
		child_meta.get_field("goods_received_note_item")
		and child_meta.get_field("output_receipt_sle")
	):
		return []
	item_names = list(
		dict.fromkeys(
			frappe.get_all(
				parent_field.options,
				filters={
					"parent": target.voucher_no,
					"parenttype": target.voucher_type,
					"output_receipt_sle": target.name,
				},
				order_by="idx asc, name asc",
				pluck="goods_received_note_item",
			)
		)
	)
	if len(item_names) <= 1:
		return []
	rows = frappe.get_all(
		"YRP Goods Received Note Item",
		filters={"name": ["in", item_names]},
		fields=["name", "stock_qty", "quantity", "rate"],
	)
	by_name = {row.name: row for row in rows}
	return [by_name[name] for name in item_names if name in by_name]


def _effective_replay_start_dt(target):
	from frappe.utils import get_datetime

	from yrp.stock.stock_ledger import get_combine_datetime

	combined = get_combine_datetime(target.posting_date, target.posting_time)
	if target.get("posting_datetime"):
		explicit = get_datetime(target.posting_datetime)
		if explicit < combined:
			return explicit
	return combined


def _bucket_filters(target):
	filters = {
		"item": target.item,
		"warehouse": target.warehouse,
		"is_cancelled": 0,
		"posting_datetime": [">=", _effective_replay_start_dt(target)],
	}
	for fieldname in get_valuation_dimensions():
		filters[fieldname] = target.get(fieldname)
	return filters


def _lock_valuation_bucket(target):
	from yrp.stock.stock_ledger import lock_valuation_bucket

	lock_valuation_bucket(target)


def _get_outgoing_snapshot(target):
	rows = frappe.get_all(
		"YRP Stock Ledger Entry",
		filters={**_bucket_filters(target), "qty": ["<", 0]},
		fields=["name", "stock_value_difference"],
		order_by="posting_datetime asc, creation asc, name asc",
	)
	return {row.name: flt(row.stock_value_difference) for row in rows}


def _get_bucket_window_totals(target):
	"""Return (window_svd_sum, pre_in_drift) from target's replay start onward.

	pre_in_drift is the exact pre-existing discrepancy between a clean replay from
	previous_sle and the currently stored incoming stock_value_difference rows
	(e.g. legacy truncated-posting_datetime or RW-* rows) before this entry adds
	its overlay: (prev_queue_value - prev_stock_value) + sum(expected_in - stored_in).
	"""
	from yrp.stock.stock_ledger import get_previous_sle

	start_dt = _effective_replay_start_dt(target)
	val_dims = tuple(get_valuation_dimensions())
	prev_args = {"item": target.item, "warehouse": target.warehouse, "posting_datetime": start_dt}
	for d in val_dims:
		prev_args[d] = target.get(d)
	prev_sle = get_previous_sle(prev_args, dim_fields=list(val_dims), strictly_before=True)
	prev_offset = 0.0
	if prev_sle:
		try:
			prev_queue = json.loads(prev_sle.stock_queue or "[]")
		except json.JSONDecodeError:
			prev_queue = []
		prev_q_val = sum(flt(layer[0]) * flt(layer[1]) for layer in prev_queue)
		prev_offset = flt(prev_q_val - flt(prev_sle.stock_value), 6)

	conds = ["item = %s", "warehouse = %s", "is_cancelled = 0", "posting_datetime >= %s"]
	params = [target.item, target.warehouse, start_dt]
	for d in val_dims:
		v = target.get(d)
		if not v:
			conds.append(f"COALESCE(`{d}`, '') = ''")
		else:
			conds.append(f"`{d}` = %s")
			params.append(v)
	row = frappe.db.sql(
		f"""
		SELECT
			COALESCE(SUM(stock_value_difference), 0) AS svd_sum,
			COALESCE(SUM(
				CASE
					WHEN qty > 0 AND voucher_type != 'YRP Stock Reconciliation'
					THEN (qty * rate + valuation_adjustment_value) - stock_value_difference
					ELSE 0
				END
			), 0) AS pre_in_drift
		FROM `tabYRP Stock Ledger Entry`
		WHERE {' AND '.join(conds)}
		""",
		tuple(params),
		as_dict=True,
	)[0]
	return flt(row.svd_sum), flt(prev_offset + flt(row.pre_in_drift), 6)


def _replay_target_bucket(target):
	from yrp.stock.stock_ledger import UpdateEntriesAfter, _update_bins_in_valuation_bucket

	dim_fields = get_dimension_fieldnames()
	args = {
		"item": target.item,
		"warehouse": target.warehouse,
		"posting_date": target.posting_date,
		"posting_time": target.posting_time,
		"posting_datetime": target.posting_datetime,
		"voucher_type": target.voucher_type,
		"voucher_no": None,
		"allow_zero_rate": 1,
	}
	for fieldname in dim_fields:
		args[fieldname] = target.get(fieldname)
	UpdateEntriesAfter(args, allow_negative_stock=True).run()
	bucket = {"item": target.item, "warehouse": target.warehouse}
	for fieldname in dim_fields:
		bucket[fieldname] = target.get(fieldname)
	_update_bins_in_valuation_bucket(bucket, get_valuation_dimensions(), dim_fields)


def _propagate_outgoing_difference(entry, outgoing_sle, difference):
	links = frappe.get_all(
		"YRP Stock Valuation Production Link",
		filters={"consumption_sle": outgoing_sle, "active": 1},
		fields=["name", "output_receipt_sle", "allocation_weight"],
		order_by="creation asc, name asc",
	)
	if links:
		weights = sum(max(flt(link.allocation_weight), 0) for link in links)
		if weights <= 0:
			frappe.throw(
				_("Production links for consumption SLE {0} have no allocation weight.").format(outgoing_sle)
			)
		assigned = 0.0
		propagated = 0.0
		terminal = 0.0
		for index, link in enumerate(links):
			share = (
				flt(difference) - assigned
				if index == len(links) - 1
				else flt(difference) * flt(link.allocation_weight) / weights
			)
			assigned += share
			if _target_in_ancestry(entry.name, link.output_receipt_sle):
				terminal += share
				continue
			_queue_propagation_entry(
				adjustment=entry.adjustment,
				entry_type="Production",
				parent_entry=entry.name,
				source_sle=outgoing_sle,
				target_sle=link.output_receipt_sle,
				difference=share,
				idempotency_seed=f"production:{entry.name}:{link.name}",
			)
			propagated += share
		return {"propagated": flt(propagated), "terminal": flt(terminal)}

	paired = frappe.db.get_value("YRP Stock Ledger Entry", outgoing_sle, "paired_stock_ledger_entry")
	if paired:
		paired_row = frappe.db.get_value(
			"YRP Stock Ledger Entry", paired, ["qty", "is_cancelled"], as_dict=True
		)
		if paired_row and cint(paired_row.is_cancelled):
			return {"propagated": 0.0, "terminal": flt(difference)}
		if paired_row and not paired_row.is_cancelled and flt(paired_row.qty) > 0:
			if _target_in_ancestry(entry.name, paired):
				return {"propagated": 0.0, "terminal": flt(difference)}
			_queue_propagation_entry(
				adjustment=entry.adjustment,
				entry_type="Transfer",
				parent_entry=entry.name,
				source_sle=outgoing_sle,
				target_sle=paired,
				difference=difference,
				idempotency_seed=f"transfer:{entry.name}:{outgoing_sle}:{paired}",
			)
			return {"propagated": flt(difference), "terminal": 0.0}

	# If this consumption had production links whose outputs were later cancelled, settle cleanly.
	cancelled_links = frappe.db.sql(
		"""
		SELECT 1
		FROM `tabYRP Stock Valuation Production Link` l
		INNER JOIN `tabYRP Stock Ledger Entry` s ON s.name = l.output_receipt_sle
		WHERE l.consumption_sle = %s AND l.active = 0 AND s.is_cancelled = 1
		LIMIT 1
		""",
		(outgoing_sle,),
	)
	if cancelled_links:
		return {"propagated": 0.0, "terminal": flt(difference)}

	if _requires_persisted_lineage(outgoing_sle):
		frappe.throw(
			_(
				"Stock Ledger Entry {0} is a transfer or production consumption, but its valuation lineage is missing. Rebuild or map the legacy transaction before retrying."
			).format(outgoing_sle)
		)

	return {"propagated": 0.0, "terminal": flt(difference)}


def _requires_persisted_lineage(outgoing_sle):
	row = frappe.db.get_value(
		"YRP Stock Ledger Entry",
		outgoing_sle,
		["voucher_type", "voucher_no"],
		as_dict=True,
	)
	if not row:
		return False
	# A Work Order voucher SLE is a close write-off: production links are its only lineage.
	if row.voucher_type in {"YRP Delivery Challan", "YRP Goods Received Note"}:
		return True
	if row.voucher_type == "YRP Stock Entry":
		purpose = frappe.db.get_value("YRP Stock Entry", row.voucher_no, "purpose")
		return purpose in {
			"Send to Warehouse",
			"Receive at Warehouse",
			"DC Completion",
			"GRN Completion",
		}
	return False


def _refresh_progress(adjustment, status=None):
	total = frappe.db.count("YRP Stock Valuation Propagation Entry", {"adjustment": adjustment})
	completed = frappe.db.count(
		"YRP Stock Valuation Propagation Entry",
		{"adjustment": adjustment, "status": ["in", ["Applied", "Terminal"]]},
	)
	progress = (completed * 100 / total) if total else 0
	values = {
		"total_entries": total,
		"completed_entries": completed,
		"progress": flt(progress, 2),
		"last_heartbeat": now_datetime(),
	}
	if status:
		values["status"] = status
	_set_adjustment_values(adjustment, **values)


def _complete_adjustment(adjustment):
	reversal_of = frappe.db.get_value("YRP Stock Valuation Adjustment", adjustment, "reversal_of")
	stale_owners = [adjustment, reversal_of] if reversal_of else [adjustment]
	stale_targets, locked_entries = _lock_stale_targets(stale_owners)
	# Target locks prevent a new owner/reversal from slipping in. All following
	# reads are locking current reads so an older REPEATABLE READ snapshot cannot
	# hide work that committed while we waited for those targets.
	doc = _lock_adjustment(adjustment)
	current_entries = [row for row in locked_entries if row.adjustment == adjustment]
	if (not current_entries and abs(flt(doc.total_source_difference)) > CONSERVATION_TOLERANCE) or any(
		row.status not in {"Applied", "Terminal"} for row in current_entries
	):
		enqueue_adjustment(adjustment, retry=True)
		return False
	values = [row for row in current_entries if row.status == "Applied"]
	stock_difference = flt(sum(flt(row.remaining_difference) for row in values), 6)
	terminal_difference = flt(sum(flt(row.terminal_difference) for row in values), 6)
	unexplained = flt(doc.total_source_difference) - stock_difference - terminal_difference
	if abs(unexplained) > CONSERVATION_TOLERANCE:
		reason = _(
			"Final valuation check failed for {0}: source {1}, stock {2}, terminal {3}."
		).format(
			doc.name,
			flt(doc.total_source_difference, 6),
			stock_difference,
			terminal_difference,
		)
		_mark_failed(doc.name, "Apply", reason)
		return False

	# Requirement 9: verify touched rows' actual ledger value change == (change told to pass on - terminal) within 0.01,
	# AND verify every active touched receipt's stored overlay matches its Applied PEs (no row-0 replay!).
	actual_ledger_change = flt(
		sum(flt(row.new_stock_value) - flt(row.old_stock_value) for row in values), 6
	)
	expected_ledger_change = flt(flt(doc.total_source_difference) - terminal_difference, 6)
	if abs(actual_ledger_change - expected_ledger_change) > CONSERVATION_TOLERANCE:
		reason = _(
			"Final valuation check failed for {0}: expected ledger value change {1:.2f} "
			"(source {2:.2f} - terminal {3:.2f}), actual ledger value change {4:.2f}."
		).format(
			doc.name,
			expected_ledger_change,
			flt(doc.total_source_difference, 6),
			terminal_difference,
			actual_ledger_change,
		)
		_mark_failed(doc.name, "Apply", reason)
		return False
	overlay_err = _verify_touched_receipt_overlays(
		doc.name, [row.target_sle for row in values if row.target_sle]
	)
	if overlay_err:
		_mark_failed(doc.name, "Apply", overlay_err)
		return False

	waiting_reversals = []
	if not doc.reversal_of:
		waiting_reversals = frappe.db.sql(
			"""
			SELECT name
			FROM `tabYRP Stock Valuation Adjustment`
			WHERE reversal_of=%s
			  AND docstatus=1
			  AND status NOT IN ('Completed', 'Reversed')
			ORDER BY creation, name
			FOR UPDATE
			""",
			(doc.name,),
			pluck=True,
		)
	status = "Reversal Queued" if waiting_reversals else "Completed"
	_set_adjustment_values(
		doc.name,
		status=status,
		progress=100,
		propagated_stock_difference=stock_difference,
		terminal_difference=terminal_difference,
		completed_at=now_datetime(),
		last_heartbeat=now_datetime(),
		next_retry_at=None,
		error_log=None,
	)
	if doc.reversal_of:
		frappe.db.set_value(
			"YRP Stock Valuation Adjustment",
			doc.reversal_of,
			"status",
			"Reversed",
			update_modified=False,
		)
		_clear_stale_flags([doc.name, doc.reversal_of], stale_targets)
	elif waiting_reversals:
		for reversal in waiting_reversals:
			enqueue_adjustment(reversal)
	else:
		_clear_stale_flags([doc.name], stale_targets)
	return True


def _verify_touched_receipt_overlays(adjustment_name, target_sles):
	"""Verify every active receipt SLE touched by this job holds the exact sum of Applied PEs targeting it."""
	unique_sles = sorted(set(target_sles or []))
	if not unique_sles:
		return
	for chunk in _chunked(unique_sles):
		active_rows = frappe.get_all(
			"YRP Stock Ledger Entry",
			filters={"name": ["in", chunk], "is_cancelled": 0, "qty": [">", 0]},
			fields=["name", "valuation_adjustment_value"],
		)
		if not active_rows:
			continue
		active_names = tuple(r.name for r in active_rows)
		pe_sums = {
			r.target_sle: flt(r.total_diff, 6)
			for r in frappe.db.sql(
				"""
				SELECT p.target_sle, SUM(p.difference) AS total_diff
				FROM `tabYRP Stock Valuation Propagation Entry` p
				INNER JOIN `tabYRP Stock Valuation Adjustment` a ON a.name = p.adjustment
				WHERE p.target_sle IN %(sles)s
				  AND p.status IN ('Applied', 'Terminal')
				  AND a.docstatus = 1
				GROUP BY p.target_sle
				""",
				{"sles": active_names},
				as_dict=True,
			)
		}
		for row in active_rows:
			expected = flt(pe_sums.get(row.name, 0.0), 6)
			actual = flt(row.valuation_adjustment_value, 6)
			if abs(actual - expected) > CONSERVATION_TOLERANCE:
				return _(
					"Final valuation check failed for {0} on receipt {1}: "
					"expected overlay {2:.2f}, actual overlay {3:.2f}."
				).format(adjustment_name, row.name, expected, actual)
	return None


def _lock_stale_targets(adjustments):
	"""Lock a stable, current SVA target set bucket-first for completion."""
	adjustments = tuple(name for name in adjustments if name)
	dimension_fields = get_dimension_fieldnames()
	from yrp.stock.stock_ledger import _lock_entry_buckets

	for attempt in range(5):
		targets = {
			t
			for t in frappe.get_all(
				"YRP Stock Valuation Propagation Entry",
				filters={"adjustment": ["in", adjustments], "target_sle": ["is", "set"]},
				pluck="target_sle",
				distinct=True,
			)
			if t
		}
		if targets:
			rows = []
			for chunk in _chunked(sorted(targets)):
				rows.extend(
					frappe.get_all(
						"YRP Stock Ledger Entry",
						filters={"name": ["in", chunk]},
						fields=["name", "item", "warehouse", *dimension_fields],
					)
				)
			if {row.name for row in rows} != targets:
				frappe.db.rollback()
				if attempt == 4:
					frappe.throw(_("A valuation propagation target no longer exists."))
				continue
			_lock_entry_buckets(rows, dimension_fields)
			_lock_target_sles(targets)
		current_entries = frappe.db.sql(
			"""
			SELECT name, adjustment, target_sle, status,
			       remaining_difference, terminal_difference,
			       old_stock_value, new_stock_value
			FROM `tabYRP Stock Valuation Propagation Entry`
			WHERE adjustment IN %(adjustments)s
			ORDER BY target_sle, name
			FOR UPDATE
			""",
			{"adjustments": adjustments},
			as_dict=True,
		)
		current_targets = {row.target_sle for row in current_entries if row.target_sle}
		if current_targets == targets:
			return sorted(targets), current_entries
		frappe.db.rollback()
	frappe.throw(_("Valuation lineage kept changing during completion. Please retry."))


def _clear_stale_flags(adjustments, targets):
	"""Batched clear of valuation_is_stale for locked receipts owned by no other unfinished SVA."""
	if not targets:
		return
	adj_tuple = tuple(adjustments)
	still_owned = set()
	for chunk in _chunked(sorted(set(targets))):
		chunk_tuple = tuple(chunk)
		still_owned.update(
			frappe.db.sql(
				"""
				SELECT DISTINCT p.target_sle
				FROM `tabYRP Stock Valuation Propagation Entry` p
				INNER JOIN `tabYRP Stock Valuation Adjustment` a ON a.name = p.adjustment
				WHERE p.target_sle IN %(targets)s
				  AND p.adjustment NOT IN %(adjustments)s
				  AND a.docstatus = 1
				  AND a.status NOT IN ('Completed', 'Reversed')
				FOR UPDATE
				""",
				{"targets": chunk_tuple, "adjustments": adj_tuple},
				pluck=True,
			)
		)
		still_owned.update(
			frappe.db.sql(
				"""
				SELECT DISTINCT s.target_sle
				FROM `tabYRP Stock Valuation Adjustment Source` s
				INNER JOIN `tabYRP Stock Valuation Adjustment` a ON a.name = s.parent
				WHERE s.target_sle IN %(targets)s
				  AND s.parent NOT IN %(adjustments)s
				  AND a.docstatus = 1
				  AND a.status NOT IN ('Completed', 'Reversed')
				FOR UPDATE
				""",
				{"targets": chunk_tuple, "adjustments": adj_tuple},
				pluck=True,
			)
		)
	to_clear = [sle for sle in sorted(set(targets)) if sle not in still_owned]
	for chunk in _chunked(to_clear):
		frappe.db.sql(
			"""
			UPDATE `tabYRP Stock Ledger Entry`
			SET valuation_is_stale = 0
			WHERE name IN %(sles)s AND valuation_is_stale = 1
			""",
			{"sles": tuple(chunk)},
		)


def _set_adjustment_values(name, **values):
	frappe.db.set_value("YRP Stock Valuation Adjustment", name, values, update_modified=False)


def _schedule_transient_retry(adjustment, error_log):
	"""Retry transient DB/lock/worker faults forever with backoff (never fails permanently)."""
	if not frappe.db.exists("YRP Stock Valuation Adjustment", adjustment):
		return
	count = cint(
		frappe.db.get_value("YRP Stock Valuation Adjustment", adjustment, "transient_retry_count")
	) + 1
	delay = transient_backoff_seconds(count)
	_set_adjustment_values(
		adjustment,
		status="Queued",
		transient_retry_count=count,
		last_heartbeat=now_datetime(),
		next_retry_at=add_to_date(now_datetime(), seconds=delay),
		error_log=error_log,
	)
	frappe.db.commit()


def _mark_failed(adjustment, phase, error_log):
	if not frappe.db.exists("YRP Stock Valuation Adjustment", adjustment):
		return
	status = "Calculation Failed" if phase == "Calculation" else "Apply Failed"
	retry_count = cint(frappe.db.get_value("YRP Stock Valuation Adjustment", adjustment, "retry_count")) + 1
	_set_adjustment_values(
		adjustment,
		status=status,
		retry_count=retry_count,
		last_heartbeat=now_datetime(),
		next_retry_at=None,
		error_log=error_log,
	)
	frappe.db.commit()
	frappe.log_error(
		message=error_log,
		title=_("Stock Valuation Adjustment {0} failed").format(adjustment),
	)


@frappe.whitelist()
def retry_adjustment(adjustment):
	frappe.only_for("System Manager")
	doc = frappe.get_doc("YRP Stock Valuation Adjustment", adjustment)
	if doc.status not in {"Calculation Failed", "Apply Failed", "Queued", "Applying"}:
		frappe.throw(_("Only a queued, applying, or failed adjustment can be retried."))
	sva_lock = _sva_lock_name(doc.name)
	if not _acquire_advisory_lock(sva_lock, timeout=0):
		frappe.throw(_("Stock Valuation Adjustment {0} is currently being processed by a worker.").format(doc.name))
	try:
		frappe.db.sql(
			"""
			UPDATE `tabYRP Stock Valuation Propagation Entry`
			SET status = 'Pending', error_log = NULL
			WHERE adjustment = %s AND status IN ('Failed', 'Applying')
			""",
			(doc.name,),
		)
		_set_adjustment_values(
			doc.name,
			status="Queued",
			retry_count=0,
			queued_at=now_datetime(),
			next_retry_at=None,
			error_log=None,
		)
		enqueue_adjustment(doc.name, retry=True)
		return doc.name
	finally:
		_release_advisory_lock(sva_lock)


def recover_stalled_adjustments():
	"""5-minute scheduler safety net for lost RQ jobs, transient backoffs, and dead workers.

	Excludes permanently exhausted failures in SQL so old Apply Failed records never starve newer jobs.
	"""
	now = now_datetime()
	stale_before = add_to_date(now, minutes=-STALE_HEARTBEAT_MINUTES)
	rows = frappe.db.sql(
		"""
		SELECT name, status, last_heartbeat, queued_at, retry_count, next_retry_at
		FROM `tabYRP Stock Valuation Adjustment`
		WHERE docstatus = 1
		  AND (
			status IN ('Queued', 'Calculating', 'Applying', 'Reversal Queued')
			OR (status IN ('Calculation Failed', 'Apply Failed') AND COALESCE(retry_count, 0) < %(max_retries)s)
		  )
		  AND (next_retry_at IS NULL OR next_retry_at <= %(now)s)
		ORDER BY creation asc
		LIMIT 100
		""",
		{"max_retries": MAX_AUTOMATIC_RETRIES, "now": now},
		as_dict=True,
	)
	for row in rows:
		if row.status == "Reversal Queued":
			for rev in frappe.get_all(
				"YRP Stock Valuation Adjustment",
				filters={
					"reversal_of": row.name,
					"docstatus": 1,
					"status": ["not in", ["Completed", "Reversed"]],
				},
				pluck="name",
			):
				enqueue_adjustment(rev, retry=True)
			continue
		last_seen = row.last_heartbeat or row.queued_at
		if (
			row.status in {"Queued", "Calculation Failed", "Apply Failed"}
			or not last_seen
			or last_seen < stale_before
		):
			frappe.db.sql(
				"""
				UPDATE `tabYRP Stock Valuation Propagation Entry`
				SET status = 'Pending', error_log = NULL
				WHERE adjustment = %s AND status IN ('Failed', 'Applying')
				""",
				(row.name,),
			)
			_set_adjustment_values(
				row.name,
				status="Queued",
				queued_at=now,
				next_retry_at=None,
			)
			enqueue_adjustment(row.name, retry=True)


def register_production_links(source_doctype, source_name, links):
	"""Persist causal consumption-SLE -> output-receipt-SLE relationships."""
	created = []
	for row in links or []:
		row = frappe._dict(row)
		if not row.consumption_sle or not row.output_receipt_sle:
			frappe.throw(_("Both consumption and output receipt SLE are required."))
		_lock_target_sles([row.consumption_sle, row.output_receipt_sle])
		locked_sles = frappe.db.sql(
			"""
			SELECT name, qty, is_cancelled
			FROM `tabYRP Stock Ledger Entry`
			WHERE name IN %(sle_names)s
			FOR UPDATE
			""",
			{"sle_names": (row.consumption_sle, row.output_receipt_sle)},
			as_dict=True,
		)
		locked_by_name = {sle.name: sle for sle in locked_sles}
		consumption = locked_by_name.get(row.consumption_sle)
		output = locked_by_name.get(row.output_receipt_sle)
		if (
			not consumption
			or consumption.is_cancelled
			or flt(consumption.qty) >= 0
			or not output
			or output.is_cancelled
			or flt(output.qty) <= 0
		):
			frappe.throw(_("Production valuation links require active outgoing and incoming SLEs."))
		# A Work Order close records unreturned excess after its output receipt exists.
		# The exact SLE link carries causality; posting order does not define it.
		weight = flt(row.allocation_weight or row.input_quantity)
		if weight <= 0:
			frappe.throw(_("Production-link allocation weight must be greater than zero."))
		key = _hash_key(
			source_doctype,
			source_name,
			row.get("source_row"),
			row.consumption_sle,
			row.output_receipt_sle,
		)
		existing = frappe.db.get_value(
			"YRP Stock Valuation Production Link", {"idempotency_key": key}, "name"
		)
		if existing:
			frappe.db.set_value(
				"YRP Stock Valuation Production Link",
				existing,
				{
					"input_quantity": flt(row.input_quantity),
					"allocation_weight": weight,
					"active": 1,
				},
				update_modified=False,
			)
			created.append(existing)
			continue
		doc = frappe.get_doc(
			{
				"doctype": "YRP Stock Valuation Production Link",
				"consumption_sle": row.consumption_sle,
				"output_receipt_sle": row.output_receipt_sle,
				"source_doctype": source_doctype,
				"source_name": source_name,
				"source_row": row.get("source_row"),
				"input_quantity": flt(row.input_quantity),
				"allocation_weight": weight,
				"stock_dimensions": row.get("stock_dimensions") or "{}",
				"active": 1,
				"idempotency_key": key,
			}
		)
		doc.flags.ignore_permissions = True
		try:
			doc.insert()
		except frappe.UniqueValidationError:
			existing = frappe.db.sql(
				"""
				SELECT name
				FROM `tabYRP Stock Valuation Production Link`
				WHERE idempotency_key=%s
				LIMIT 1
				FOR UPDATE
				""",
				(key,),
				pluck=True,
			)
			if not existing:
				raise
			frappe.db.set_value(
				"YRP Stock Valuation Production Link",
				existing[0],
				{
					"input_quantity": flt(row.input_quantity),
					"allocation_weight": weight,
					"active": 1,
				},
				update_modified=False,
			)
			created.append(existing[0])
		else:
			created.append(doc.name)
	return created


def deactivate_production_links(source_doctype, source_name):
	frappe.db.set_value(
		"YRP Stock Valuation Production Link",
		{"source_doctype": source_doctype, "source_name": source_name, "active": 1},
		"active",
		0,
		update_modified=False,
	)


def find_receipt_sle(voucher_type, voucher_no, voucher_detail_no):
	direct = frappe.db.get_value(
		"YRP Stock Ledger Entry",
		{
			"voucher_type": voucher_type,
			"voucher_no": voucher_no,
			"voucher_detail_no": voucher_detail_no,
			"qty": [">", 0],
			"is_cancelled": 0,
		},
		"name",
		order_by="creation desc, name desc",
	)
	if direct or voucher_type != "YRP Goods Received Note":
		return direct
	# A qualified physical cloth GRN can deliberately group several child rows
	# into one receipt SLE. Custom apps persist that shared identity on their
	# mapped-input child contract; use it without introducing a hard dependency
	# on a particular custom child DocType.
	parent_field = frappe.get_meta(voucher_type).get_field("grn_deliverables")
	if not parent_field or not parent_field.options:
		return None
	child_meta = frappe.get_meta(parent_field.options)
	if not (
		child_meta.get_field("goods_received_note_item")
		and child_meta.get_field("output_receipt_sle")
	):
		return None
	return frappe.db.get_value(
		parent_field.options,
		{
			"parent": voucher_no,
			"parenttype": voucher_type,
			"goods_received_note_item": voucher_detail_no,
			"output_receipt_sle": ["is", "set"],
		},
		"output_receipt_sle",
		order_by="idx asc, name asc",
	)


StockValuationAdjustment = YRPStockValuationAdjustment
