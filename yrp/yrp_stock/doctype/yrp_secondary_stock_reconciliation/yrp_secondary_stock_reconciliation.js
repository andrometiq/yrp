frappe.ui.form.on("YRP Secondary Stock Reconciliation", {
	refresh(frm) {
		if (frm.doc.docstatus === 0) {
			frm.add_custom_button(__("Get Items"), () => {
				if (!frm.doc.warehouse) {
					frappe.msgprint(__("Select a Warehouse first."));
					return;
				}
				frm.call({ doc: frm.doc, method: "get_stock_items", freeze: true }).then(() => frm.dirty());
			});
		}
		if (frm.doc.docstatus === 1) {
			frm.add_custom_button(__("View Secondary Ledger"), () => {
				frappe.set_route("List", "YRP Secondary Stock Ledger Entry", {
					voucher_type: frm.doctype,
					voucher_no: frm.doc.name,
				});
			});
		}
	},
});

frappe.ui.form.on("YRP Secondary Stock Reconciliation Item", {
	qty(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		frappe.model.set_value(cdt, cdn, "difference", flt(row.qty) - flt(row.current_qty));
	},
});
