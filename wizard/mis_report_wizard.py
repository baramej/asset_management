# -*- coding: utf-8 -*-
"""Asset Management reports: one wizard, several reports.

Every report builds a list of detail rows. Each row carries
  * its column values, and
  * a "context" (company, department, location, building, team ...) used
    both to filter the row and to group it.
Grouping sums the numeric columns per group. The result is shown as an
HTML table on screen or written to an Excel file (summary + details).
"""
import base64
import io
from collections import OrderedDict, defaultdict
from datetime import datetime, time

from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import UserError

try:
    import xlsxwriter
except ImportError:  # pragma: no cover
    from odoo.tools.misc import xlsxwriter

SCREEN_ROW_LIMIT = 1000

REPORTS = [
    ("mis", "MIS Summary (KPIs)"),
    ("job_cost", "Job Orders & Maintenance Cost"),
    ("tickets", "Helpdesk Tickets"),
    ("materials", "Materials Used / Requested"),
    ("receipts", "AS400 Stock Receipts"),
    ("billing", "Billed Services (Invoices)"),
    ("manpower", "Manpower Supply Cost"),
    ("technician", "Technician Hours"),
]

GROUP_BY = [
    ("none", "No grouping (detail lines)"),
    ("company", "Company"),
    ("department", "Department"),
    ("location", "Location"),
    ("building", "Building / Sub-location"),
    ("compound", "Compound (Property)"),
    ("team", "Maintenance Team"),
    ("technician", "Technician / Employee"),
    ("category", "Job Category"),
    ("helpdesk_team", "Helpdesk Team"),
    ("service_type", "Service Type"),
    ("request_type", "Request Type"),
    ("state", "Status"),
    ("asset", "Asset"),
    ("product", "Product / Material"),
    ("partner", "Customer / Billing Entity"),
    ("source", "Billing Source"),
    ("month", "Month"),
]

# Group-by options that make sense for each report.
ALLOWED_GROUPS = {
    "mis": {"company", "department", "location", "building", "compound", "team", "technician",
            "category", "helpdesk_team", "service_type", "request_type",
            "asset", "partner", "month"},
    "job_cost": {"none", "company", "department", "location", "building", "compound", "team",
                 "technician", "category", "helpdesk_team", "service_type",
                 "request_type", "state", "asset", "partner", "month"},
    "tickets": {"none", "company", "department", "location", "building", "compound", "technician",
                "category", "helpdesk_team", "request_type", "state", "asset",
                "month"},
    "materials": {"none", "company", "department", "location", "building", "compound", "team",
                  "technician", "category", "state", "asset", "product", "month"},
    "receipts": {"none", "company", "product", "month"},
    "billing": {"none", "company", "department", "partner", "source", "state", "month"},
    "manpower": {"none", "department", "partner", "state", "month"},
    "technician": {"none", "company", "department", "location", "building", "compound", "team",
                   "technician", "category", "month"},
}

# Column kinds: char, date, int, float, hours, money, pct
NUMERIC = ("int", "float", "hours", "money")


def _sel(record, fname):
    """Label of a selection value."""
    if not record or fname not in record._fields or not record[fname]:
        return ""
    selection = record._fields[fname]._description_selection(record.env)
    return dict(selection).get(record[fname], record[fname])


def _name(record):
    return record.display_name if record else ""


class AssetMisReportWizard(models.TransientModel):
    _name = "asset.mis.report.wizard"
    _description = "Asset Management Report"

    # ── Report & output ───────────────────────────────────────────────
    report_type = fields.Selection(REPORTS, string="Report", required=True, default="mis")
    group_by = fields.Selection(GROUP_BY, string="Group By", required=True, default="department")
    state = fields.Selection([("filter", "Filter"), ("result", "Result")], default="filter")
    result_html = fields.Html(sanitize=False, readonly=True)
    result_count = fields.Integer(readonly=True)
    excel_file = fields.Binary(attachment=False, readonly=True)
    excel_filename = fields.Char(readonly=True)

    # ── Period ────────────────────────────────────────────────────────
    date_from = fields.Date(
        required=True, default=lambda self: fields.Date.context_today(self).replace(day=1))
    date_to = fields.Date(required=True, default=fields.Date.context_today)

    # ── Organisation ──────────────────────────────────────────────────
    company_ids = fields.Many2many(
        "res.company", string="Companies", default=lambda self: self.env.companies)
    department_ids = fields.Many2many("hr.department", string="Departments")
    partner_ids = fields.Many2many("res.partner", string="Customers / Billing Entities")

    # ── Location ──────────────────────────────────────────────────────
    location_ids = fields.Many2many(
        "asset.location", string="Locations / Buildings",
        help="Includes everything under the selected locations.")
    compound_ids = fields.Many2many("property.project", string="Compounds")
    property_building_ids = fields.Many2many("property.sub.project", string="Property Buildings")

    # ── Work ──────────────────────────────────────────────────────────
    team_ids = fields.Many2many("asset.maintenance.team", string="Maintenance Teams")
    employee_ids = fields.Many2many("hr.employee", string="Technicians / Employees")
    job_category_ids = fields.Many2many("helpdesk.job.category", string="Job Categories")
    helpdesk_team_ids = fields.Many2many("helpdesk.team", string="Helpdesk Teams")
    service_type = fields.Selection(
        lambda self: self.env["asset.maintenance.task"]._fields["service_type"].selection,
        string="Service Type")
    maintenance_type = fields.Selection(
        [("preventive", "Preventive"), ("corrective", "Corrective / Ad-hoc")],
        string="Maintenance Type")
    request_type = fields.Selection(
        [("self", "For Myself"), ("other", "For Someone Else"), ("office", "For Office")],
        string="Request Type")
    status_filter = fields.Selection(
        [("all", "All"), ("open", "Open only"), ("closed", "Closed / Done only")],
        string="Status", default="all", required=True)
    outsourced_filter = fields.Selection(
        [("all", "All"), ("yes", "Outsourced only"), ("no", "In-house only")],
        string="Outsourced", default="all", required=True)

    # ── Items ─────────────────────────────────────────────────────────
    asset_ids = fields.Many2many("account.asset", string="Assets")
    product_ids = fields.Many2many("product.product", string="Products / Materials")

    # ── Billing ───────────────────────────────────────────────────────
    include_draft_invoices = fields.Boolean(string="Include Draft Invoices")

    @api.onchange("report_type")
    def _onchange_report_type(self):
        allowed = ALLOWED_GROUPS.get(self.report_type, set())
        if self.group_by not in allowed:
            self.group_by = "department" if "department" in allowed else "none"

    # ==================================================================
    #  Actions
    # ==================================================================
    def _reopen(self):
        return {
            "type": "ir.actions.act_window",
            "res_model": self._name,
            "res_id": self.id,
            "view_mode": "form",
            "target": "current",
            "name": dict(REPORTS)[self.report_type],
        }

    def action_view(self):
        self.ensure_one()
        title, columns, rows, grouped, _details = self._compute_report()
        self.write({
            "state": "result",
            "result_html": self._render_html(title, columns, rows, grouped),
            "result_count": len(rows),
        })
        return self._reopen()

    def action_excel(self):
        self.ensure_one()
        title, columns, rows, grouped, detail_columns = self._compute_report()
        content = self._render_xlsx(title, columns, rows, grouped, detail_columns)
        filename = "%s %s - %s.xlsx" % (title, self.date_from, self.date_to)
        self.write({"excel_file": base64.b64encode(content), "excel_filename": filename})
        return {
            "type": "ir.actions.act_url",
            "url": "/web/content?model=%s&id=%s&field=excel_file&filename_field=excel_filename"
                   "&download=true" % (self._name, self.id),
            "target": "self",
        }

    def action_back(self):
        self.ensure_one()
        self.state = "filter"
        return self._reopen()

    # ==================================================================
    #  Core
    # ==================================================================
    def _compute_report(self):
        if self.date_from > self.date_to:
            raise UserError(_("The start date must be before the end date."))
        allowed = ALLOWED_GROUPS[self.report_type]
        if self.group_by not in allowed:
            labels = [label for key, label in GROUP_BY if key in allowed]
            raise UserError(_("This report can be grouped by: %s", ", ".join(labels)))
        builder = getattr(self, "_build_%s" % self.report_type)
        columns, rows = builder()
        title = dict(REPORTS)[self.report_type]
        if self.report_type == "mis":
            return title, columns, rows, True, None
        detail_columns = columns
        grouped = self.group_by != "none"
        if grouped:
            columns, rows = self._group_rows(columns, rows)
        return title, columns, rows, grouped, detail_columns

    def _date_domain(self, fname, is_datetime=True):
        if is_datetime:
            return [(fname, ">=", datetime.combine(self.date_from, time.min)),
                    (fname, "<=", datetime.combine(self.date_to, time.max))]
        return [(fname, ">=", self.date_from), (fname, "<=", self.date_to)]

    # ── Context of a record (used for filtering and grouping) ─────────
    def _empty_ctx(self):
        return {
            "company": "", "company_id": 0, "department": "", "department_id": 0,
            "location": "", "building": "", "loc_ids": set(), "compound": "", "compound_id": 0,
            "property_building_id": 0, "team": "", "team_id": 0, "technician": "",
            "technician_id": 0, "category": "", "category_id": 0, "helpdesk_team": "", "helpdesk_team_id": 0,
            "service_type": "", "service_type_key": "", "maintenance_type": "",
            "request_type": "", "request_type_key": "", "asset": "", "asset_id": 0,
            "partner": "", "partner_id": 0, "product": "", "product_id": 0, "state": "",
            "month": "", "source": "",
        }

    def _apply_location(self, ctx, location, sublocation=None):
        """Location = top of the asset.location tree, Building = the level below."""
        Location = self.env["asset.location"].sudo()
        for loc in (location, sublocation):
            if loc and loc.parent_path:
                ctx["loc_ids"].update(int(x) for x in loc.parent_path.strip("/").split("/") if x)
            elif loc:
                ctx["loc_ids"].add(loc.id)
        main = location or sublocation
        if not main:
            return
        chain = [int(x) for x in (main.parent_path or "").strip("/").split("/") if x] or [main.id]
        top = Location.browse(chain[0])
        ctx["location"] = top.name or ""
        if sublocation:
            ctx["building"] = sublocation.name
        elif main != top:
            ctx["building"] = main.name

    def _ticket_ctx(self, ticket, ctx=None):
        ctx = ctx or self._empty_ctx()
        if not ticket:
            return ctx
        line = ticket.portal_line_ids[:1]
        asset = ticket.asset_id or line.asset_id
        company = line.company_id or ticket.company_id or asset.company_id
        dept = ticket.asset_department_id or line.department_id or asset.department_id
        ctx.update({
            "company": company.name or "", "company_id": company.id,
            "department": _name(dept), "department_id": dept.id,
            "category": line.job_category_id.name or "", "category_id": line.job_category_id.id,
            "helpdesk_team": ticket.team_id.name or "", "helpdesk_team_id": ticket.team_id.id,
            "request_type": _sel(ticket, "portal_request_type"),
            "request_type_key": ticket.portal_request_type or "",
            "asset": _name(asset) if asset else ctx["asset"], "asset_id": asset.id or ctx["asset_id"],
        })
        self._apply_location(ctx, line.location_id or asset.location_id, line.sublocation_id)
        if not ctx["building"]:
            ctx["building"] = (ticket.property_subproject_id.name or line.building or "")
        compound = ticket.property_project_id
        ctx["compound"] = compound.name or ""
        ctx["compound_id"] = compound.id
        ctx["property_building_id"] = ticket.property_subproject_id.id
        if ticket.partner_id:
            ctx["partner"] = ticket.partner_id.display_name
            ctx["partner_id"] = ticket.partner_id.id
        return ctx

    def _asset_ctx(self, asset, ctx=None):
        ctx = ctx or self._empty_ctx()
        if not asset:
            return ctx
        ctx.update({
            "company": asset.company_id.name or "", "company_id": asset.company_id.id,
            "department": _name(asset.department_id), "department_id": asset.department_id.id,
            "asset": _name(asset), "asset_id": asset.id,
        })
        if asset.customer_id:
            ctx["partner"] = asset.customer_id.display_name
            ctx["partner_id"] = asset.customer_id.id
        self._apply_location(ctx, asset.location_id)
        return ctx

    def _task_ctx(self, task, ctx=None):
        ctx = ctx or self._empty_ctx()
        if not task:
            return ctx
        if task.helpdesk_ticket_id:
            self._ticket_ctx(task.helpdesk_ticket_id, ctx)
        else:
            self._asset_ctx(task.asset_id, ctx)
        tech = task.assigned_user_id or task.responsible_employee_id
        ctx.update({
            "team": task.maintenance_team_id.name or "", "team_id": task.maintenance_team_id.id,
            "technician": tech.name or "", "technician_id": tech.id,
            "service_type": _sel(task, "service_type"), "service_type_key": task.service_type or "",
            "maintenance_type": task.maintenance_type or "",
        })
        if task.billing_entity_id and not ctx["partner_id"]:
            ctx["partner"] = task.billing_entity_id.display_name
            ctx["partner_id"] = task.billing_entity_id.id
        return ctx

    def _jo_ctx(self, jo):
        ctx = self._task_ctx(jo.maintenance_task_id)
        if not jo.maintenance_task_id:
            self._ticket_ctx(jo.helpdesk_ticket_id, ctx) if jo.helpdesk_ticket_id \
                else self._asset_ctx(jo.asset_id, ctx)
        if jo.asset_department_id:
            ctx["department"] = _name(jo.asset_department_id)
            ctx["department_id"] = jo.asset_department_id.id
        if jo.maintenance_team_id:
            ctx["team"] = jo.maintenance_team_id.name
            ctx["team_id"] = jo.maintenance_team_id.id
        if jo.assigned_user_id:
            ctx["technician"] = jo.assigned_user_id.name
            ctx["technician_id"] = jo.assigned_user_id.id
        if jo.billing_partner_id:
            ctx["partner"] = jo.billing_partner_id.display_name
            ctx["partner_id"] = jo.billing_partner_id.id
        ctx["state"] = _sel(jo, "state")
        ctx["month"] = jo.create_date.strftime("%Y-%m") if jo.create_date else ""
        return ctx

    # ── Filters ───────────────────────────────────────────────────────
    def _match(self, ctx, skip=()):
        checks = [
            ("company_ids", "company_id"), ("department_ids", "department_id"),
            ("compound_ids", "compound_id"), ("property_building_ids", "property_building_id"),
            ("team_ids", "team_id"), ("employee_ids", "technician_id"),
            ("job_category_ids", "category_id"),
            ("helpdesk_team_ids", "helpdesk_team_id"), ("asset_ids", "asset_id"),
            ("product_ids", "product_id"), ("partner_ids", "partner_id"),
        ]
        for fname, key in checks:
            if fname in skip or not self[fname]:
                continue
            if fname == "company_ids" and not ctx.get(key):
                continue  # records without a company are never hidden by the company filter
            if ctx.get(key) not in self[fname].ids:
                return False
        if self.location_ids and "location_ids" not in skip:
            if not ctx["loc_ids"] & set(self.location_ids.ids):
                return False
        if self.service_type and "service_type" not in skip \
                and ctx["service_type_key"] != self.service_type:
            return False
        if self.maintenance_type and "maintenance_type" not in skip \
                and ctx["maintenance_type"] != self.maintenance_type:
            return False
        if self.request_type and "request_type" not in skip \
                and ctx["request_type_key"] != self.request_type:
            return False
        return True

    # ── Money helpers ─────────────────────────────────────────────────
    @staticmethod
    def _line_unit_cost(product):
        return product.standard_price if product else 0.0

    def _jo_costs(self, jo):
        hours = jo.total_hours or 0.0
        labour = hours * (jo.labour_rate or 0.0)
        material = sum(
            (l.quantity_used or 0.0) * self._line_unit_cost(l.product_id)
            for l in jo.material_line_ids if l.approval_state not in ("rejected", "returned"))
        services = sum(jo.additional_service_ids.mapped("subtotal"))
        invoice = jo.invoice_id
        billed = invoice.amount_untaxed_signed if invoice and invoice.state == "posted" else 0.0
        return hours, labour, material, services, billed

    # ==================================================================
    #  Report builders: return (columns, rows)
    #  columns = [(key, label, kind)], rows = [{key: value, "_ctx": ctx}]
    # ==================================================================
    def _build_job_cost(self):
        domain = self._date_domain("create_date")
        if self.status_filter == "open":
            domain.append(("state", "not in", ("done", "approved", "closed", "rejected")))
        elif self.status_filter == "closed":
            domain.append(("state", "in", ("done", "approved", "closed")))
        if self.outsourced_filter != "all":
            domain.append(("is_outsourced", "=", self.outsourced_filter == "yes"))
        columns = [
            ("name", "Job Order", "char"), ("date", "Date", "date"), ("state", "Status", "char"),
            ("ticket", "Ticket", "char"), ("company", "Company", "char"),
            ("department", "Department", "char"), ("location", "Location", "char"),
            ("building", "Building", "char"), ("compound", "Compound", "char"),
            ("asset", "Asset", "char"), ("category", "Job Category", "char"),
            ("service_type", "Service Type", "char"), ("job_type", "Job Type", "char"),
            ("team", "Team", "char"), ("technician", "Technician", "char"),
            ("vendor", "Outsourced To", "char"), ("hours", "Hours", "hours"),
            ("labour_cost", "Labour Cost", "money"), ("material_cost", "Material Cost", "money"),
            ("services", "Additional Services", "money"), ("total_cost", "Total Cost", "money"),
            ("invoice", "Invoice", "char"), ("billed", "Billed (untaxed)", "money"),
            ("closed_date", "Closed On", "date"),
        ]
        rows = []
        for jo in self.env["asset.job.order"].sudo().search(domain, order="create_date, id"):
            ctx = self._jo_ctx(jo)
            if not self._match(ctx, skip=("product_ids",)):
                continue
            hours, labour, material, services, billed = self._jo_costs(jo)
            rows.append({
                "name": jo.name, "date": jo.create_date.date() if jo.create_date else False,
                "state": ctx["state"], "ticket": _name(jo.helpdesk_ticket_id),
                "company": ctx["company"], "department": ctx["department"],
                "location": ctx["location"], "building": ctx["building"],
                "compound": ctx["compound"], "asset": ctx["asset"],
                "category": ctx["category"], "service_type": ctx["service_type"],
                "job_type": _sel(jo, "job_type"), "team": ctx["team"],
                "technician": ctx["technician"],
                "vendor": jo.outsource_vendor_id.display_name if jo.is_outsourced else "",
                "hours": hours, "labour_cost": labour, "material_cost": material,
                "services": services, "total_cost": labour + material + services,
                "invoice": jo.invoice_id.name or "", "billed": billed,
                "closed_date": jo.closed_date.date() if jo.closed_date else False,
                "_ctx": ctx,
            })
        return columns, rows

    def _ticket_closed(self, ticket):
        return bool(ticket.stage_id.fold)

    def _ticket_resolution_hours(self, ticket):
        close = ticket.close_date if "close_date" in ticket._fields else False
        if close and ticket.create_date and self._ticket_closed(ticket):
            return (close - ticket.create_date).total_seconds() / 3600.0
        return 0.0

    def _build_tickets(self):
        domain = self._date_domain("create_date")
        columns = [
            ("ref", "Ticket", "char"), ("subject", "Subject", "char"), ("date", "Created", "date"),
            ("stage", "Stage", "char"), ("closed", "Closed", "int"),
            ("closed_date", "Closed On", "date"), ("resolution", "Resolution (h)", "hours"),
            ("priority", "Priority", "char"), ("request_type", "Request Type", "char"),
            ("requester", "Requested By", "char"), ("beneficiary", "For Employee", "char"),
            ("company", "Company", "char"), ("department", "Department", "char"),
            ("location", "Location", "char"), ("building", "Building", "char"),
            ("compound", "Compound", "char"), ("unit", "Unit / Flat", "char"),
            ("category", "Job Category", "char"),
            ("helpdesk_team", "Helpdesk Team", "char"), ("assigned", "Assigned To", "char"),
            ("approval", "Manager Approval", "char"), ("inspection", "Inspection", "char"),
            ("job_order", "Job Order", "char"), ("job_status", "Job Order Status", "char"),
        ]
        rows = []
        for t in self.env["helpdesk.ticket"].sudo().search(domain, order="create_date, id"):
            closed = self._ticket_closed(t)
            if self.status_filter == "open" and closed or self.status_filter == "closed" and not closed:
                continue
            ctx = self._ticket_ctx(t)
            ctx["technician"] = t.user_id.name or ""
            ctx["technician_id"] = t.user_id.employee_id.id if t.user_id else 0
            ctx["state"] = t.stage_id.name or ""
            ctx["month"] = t.create_date.strftime("%Y-%m")
            if not self._match(ctx, skip=("team_ids", "product_ids", "service_type",
                                          "maintenance_type")):
                continue
            jo = t.maintenance_task_id.job_order_id
            rows.append({
                "ref": t.ticket_ref if "ticket_ref" in t._fields and t.ticket_ref else str(t.id),
                "subject": t.name or "", "date": t.create_date.date(),
                "stage": t.stage_id.name or "", "closed": 1 if closed else 0,
                "closed_date": t.close_date.date() if closed and "close_date" in t._fields
                and t.close_date else False,
                "resolution": self._ticket_resolution_hours(t),
                "priority": _sel(t, "priority"), "request_type": ctx["request_type"],
                "requester": t.portal_requested_by_id.name or t.partner_id.name or "",
                "beneficiary": t.portal_beneficiary_id.name or "",
                "company": ctx["company"], "department": ctx["department"],
                "location": ctx["location"], "building": ctx["building"],
                "compound": ctx["compound"], "unit": t.property_id.display_name if t.property_id else "",
                "category": ctx["category"],
                "helpdesk_team": ctx["helpdesk_team"], "assigned": t.user_id.name or "",
                "approval": _sel(t, "manager_approval_state"),
                "inspection": _sel(t, "inspection_type"),
                "job_order": jo.name or "", "job_status": _sel(jo, "state") if jo else "",
                "_ctx": ctx,
            })
        return columns, rows

    def _build_materials(self):
        columns = [
            ("date", "Date", "date"), ("source", "Source", "char"), ("doc", "Job / Inspection", "char"),
            ("code", "Item Code", "char"), ("as400_code", "AS400 Code", "char"),
            ("product", "Material", "char"), ("uom", "UoM", "char"), ("state", "Status", "char"),
            ("qty_requested", "Qty Requested", "float"), ("qty_used", "Qty Used", "float"),
            ("unit_cost", "Unit Cost", "money"), ("value_requested", "Value Requested", "money"),
            ("value_used", "Value Used", "money"), ("company", "Company", "char"),
            ("department", "Department", "char"), ("location", "Location", "char"),
            ("building", "Building", "char"), ("team", "Team", "char"),
            ("technician", "Technician", "char"),
        ]
        rows = []

        def add(line_date, source, doc, product, uom, state_label, qty_req, qty_used, ctx):
            ctx["product"] = _name(product)
            ctx["product_id"] = product.id
            ctx["state"] = state_label
            ctx["month"] = line_date.strftime("%Y-%m") if line_date else ""
            if not self._match(ctx):
                return
            cost = self._line_unit_cost(product)
            rows.append({
                "date": line_date, "source": source, "doc": doc,
                "code": product.default_code or "",
                "as400_code": product.as400_material_code or ""
                if "as400_material_code" in product._fields else "",
                "product": product.name or "", "uom": uom.name or "", "state": state_label,
                "qty_requested": qty_req, "qty_used": qty_used, "unit_cost": cost,
                "value_requested": qty_req * cost, "value_used": qty_used * cost,
                "company": ctx["company"], "department": ctx["department"],
                "location": ctx["location"], "building": ctx["building"], "team": ctx["team"],
                "technician": ctx["technician"], "_ctx": ctx,
            })

        jo_cache = {}
        for line in self.env["asset.job.finding.material.line"].sudo().search(
                self._date_domain("create_date"), order="create_date, id"):
            jo = line.job_order_id
            if jo.id not in jo_cache:
                jo_cache[jo.id] = self._jo_ctx(jo)
            add(line.create_date.date(), _("Job Order"), jo.name or "", line.product_id,
                line.uom_id or line.product_id.uom_id, _sel(line, "approval_state"),
                line.quantity_requested or 0.0, line.quantity_used or 0.0, dict(jo_cache[jo.id]))

        for line in self.env["asset.inspection.material"].sudo().search(
                self._date_domain("create_date"), order="create_date, id"):
            insp = line.inspection_id
            ctx = self._ticket_ctx(insp.ticket_id) if insp.ticket_id else self._asset_ctx(insp.asset_id)
            ctx["team"] = insp.maintenance_team_id.name or ""
            ctx["team_id"] = insp.maintenance_team_id.id
            add(line.create_date.date(), _("Inspection"), insp.name or "", line.product_id,
                line.product_uom_id or line.product_id.uom_id, _sel(line, "state"),
                line.qty_requested or 0.0, line.qty_consumed or 0.0, ctx)

        if self.status_filter == "open":
            rows = [r for r in rows if r["qty_used"] == 0]
        elif self.status_filter == "closed":
            rows = [r for r in rows if r["qty_used"] > 0]
        return columns, rows

    def _build_receipts(self):
        columns = [
            ("date", "Delivery Date", "date"), ("delivery", "Delivery No.", "char"),
            ("lpo", "LPO No.", "char"), ("code", "Material Code", "char"),
            ("material", "Material", "char"), ("product", "Odoo Product", "char"),
            ("company", "Company", "char"), ("location", "Stock Location", "char"),
            ("qty", "Quantity", "float"), ("unit_cost", "Unit Cost", "money"),
            ("value", "Value", "money"), ("qty_before", "Qty Before", "float"),
            ("qty_after", "Qty After", "float"), ("new_product", "New Product", "int"),
            ("note", "Note", "char"),
        ]
        if "as400.stock.receipt" not in self.env:
            raise UserError(_("The AS400 Integration module is not installed."))
        rows = []
        for r in self.env["as400.stock.receipt"].sudo().search(
                self._date_domain("delivery_date", is_datetime=False), order="delivery_date, id"):
            ctx = self._empty_ctx()
            ctx.update({
                "company": r.company_id.name or "", "company_id": r.company_id.id,
                "product": _name(r.product_id) or r.material_name or "",
                "product_id": r.product_id.id,
                "month": r.delivery_date.strftime("%Y-%m") if r.delivery_date else "",
            })
            if not self._match(ctx, skip=("department_ids", "location_ids", "compound_ids",
                                          "property_building_ids", "team_ids", "employee_ids",
                                          "job_category_ids",
                                          "helpdesk_team_ids", "asset_ids", "partner_ids",
                                          "service_type", "maintenance_type", "request_type")):
                continue
            rows.append({
                "date": r.delivery_date, "delivery": r.delivery_number or "",
                "lpo": r.lpo_number or "", "code": r.material_code or "",
                "material": r.material_name or "", "product": _name(r.product_id),
                "company": ctx["company"], "location": _name(r.location_id),
                "qty": r.quantity or 0.0, "unit_cost": r.unit_cost or 0.0,
                "value": (r.quantity or 0.0) * (r.unit_cost or 0.0),
                "qty_before": r.quantity_before or 0.0, "qty_after": r.quantity_after or 0.0,
                "new_product": 1 if r.product_created else 0, "note": r.note or "",
                "_ctx": ctx,
            })
        return columns, rows

    def _build_billing(self):
        Move = self.env["account.move"].sudo()
        states = ("posted", "draft") if self.include_draft_invoices else ("posted",)
        domain = [("move_type", "in", ("out_invoice", "out_refund")), ("state", "in", states)] \
            + self._date_domain("invoice_date", is_datetime=False)
        jo_by_move = {}
        for jo in self.env["asset.job.order"].sudo().search([("invoice_id", "!=", False)]):
            jo_by_move[jo.invoice_id.id] = jo
        mp_by_move = {}
        if "manpower.billing.summary" in self.env:
            for summary in self.env["manpower.billing.summary"].sudo().search(
                    [("invoice_ids", "!=", False)]):
                for move in summary.invoice_ids:
                    mp_by_move[move.id] = summary
        columns = [
            ("number", "Invoice", "char"), ("date", "Date", "date"), ("partner", "Customer", "char"),
            ("company", "Company", "char"), ("department", "Department", "char"),
            ("source", "Source", "char"), ("reference", "Reference", "char"),
            ("state", "Status", "char"), ("untaxed", "Untaxed", "money"), ("tax", "Tax", "money"),
            ("total", "Total", "money"), ("due", "Amount Due", "money"),
            ("payment", "Payment", "char"),
        ]
        if "as400_synced" in Move._fields:
            columns.append(("as400", "Sent to AS400", "int"))
        rows = []
        for move in Move.search(domain, order="invoice_date, id"):
            jo = jo_by_move.get(move.id)
            summary = mp_by_move.get(move.id)
            if jo:
                source, reference = _("Job Order"), jo.name
            elif summary:
                source, reference = _("Manpower Supply"), summary.period_label or ""
            elif move.asset_department_id:
                source, reference = _("Department Billing"), move.ref or ""
            else:
                continue  # not an asset-management invoice
            ctx = self._jo_ctx(jo) if jo else self._empty_ctx()
            dept = move.asset_department_id or (jo.asset_department_id if jo else False)
            if dept:
                ctx["department"] = _name(dept)
                ctx["department_id"] = dept.id
            ctx.update({
                "company": move.company_id.name, "company_id": move.company_id.id,
                "partner": move.partner_id.display_name, "partner_id": move.partner_id.id,
                "source": source, "state": _sel(move, "payment_state"),
                "month": move.invoice_date.strftime("%Y-%m") if move.invoice_date else "",
            })
            if not self._match(ctx, skip=("product_ids",)):
                continue
            if self.status_filter == "open" and move.payment_state in ("paid", "in_payment", "reversed"):
                continue
            if self.status_filter == "closed" and move.payment_state not in ("paid", "in_payment"):
                continue
            row = {
                "number": move.name or "", "date": move.invoice_date,
                "partner": ctx["partner"], "company": ctx["company"],
                "department": ctx["department"], "source": source, "reference": reference,
                "state": _sel(move, "state"), "untaxed": move.amount_untaxed_signed,
                "tax": move.amount_tax_signed, "total": move.amount_total_signed,
                "due": move.amount_residual_signed, "payment": _sel(move, "payment_state"),
                "_ctx": ctx,
            }
            if "as400_synced" in Move._fields:
                row["as400"] = 1 if move.as400_synced else 0
            rows.append(row)
        return columns, rows

    def _build_manpower(self):
        if "manpower.billing.summary" not in self.env:
            raise UserError(_("Manpower billing is not available."))
        first = (self.date_from.year, self.date_from.month)
        last = (self.date_to.year, self.date_to.month)
        columns = [
            ("period", "Period", "char"), ("dept_code", "Dept. Code", "char"),
            ("department", "Department", "char"), ("partner", "Customer", "char"),
            ("mandays", "Man-days", "int"), ("employees", "Employees", "int"),
            ("equivalent", "Employee Equivalent", "float"), ("rate", "Daily Rate", "money"),
            ("billed", "Billed Amount", "money"), ("invoiced", "Invoiced", "money"),
            ("invoice_state", "Invoice Status", "char"),
        ]
        Dept = self.env["hr.department"].sudo()
        rows = []
        for s in self.env["manpower.billing.summary"].sudo().search([], order="period_year, period_month"):
            period = (s.period_year or 0, int(s.period_month or 0))
            if not first <= period <= last:
                continue
            dept = Dept.search(["|", ("code", "=", s.dept_code), ("arms_dept_code", "=", s.dept_code)],
                               limit=1) if s.dept_code else Dept
            ctx = self._empty_ctx()
            ctx.update({
                "department": _name(dept) or s.dept_code or "", "department_id": dept.id,
                "partner": _name(s.partner_id), "partner_id": s.partner_id.id,
                "state": s.invoice_state or "", "month": "%04d-%02d" % period,
            })
            if not self._match(ctx, skip=("company_ids", "location_ids", "compound_ids",
                                          "property_building_ids", "team_ids", "employee_ids",
                                          "job_category_ids",
                                          "helpdesk_team_ids", "asset_ids", "product_ids",
                                          "service_type", "maintenance_type", "request_type")):
                continue
            if self.status_filter == "open" and s.invoice_count:
                continue
            if self.status_filter == "closed" and not s.invoice_count:
                continue
            rows.append({
                "period": s.period_label or ctx["month"], "dept_code": s.dept_code or "",
                "department": ctx["department"], "partner": ctx["partner"],
                "mandays": s.total_mandays or 0, "employees": s.unique_employees or 0,
                "equivalent": s.employee_equivalent or 0.0, "rate": s.daily_rate or 0.0,
                "billed": s.billed_amount or 0.0, "invoiced": s.total_invoiced or 0.0,
                "invoice_state": s.invoice_state or "", "_ctx": ctx,
            })
        return columns, rows

    def _build_technician(self):
        columns = [
            ("date", "Date", "date"), ("technician", "Technician", "char"),
            ("job_order", "Job Order", "char"), ("activity", "Activity", "char"),
            ("company", "Company", "char"), ("department", "Department", "char"),
            ("location", "Location", "char"), ("building", "Building", "char"),
            ("team", "Team", "char"), ("category", "Job Category", "char"),
            ("hours", "Hours", "hours"), ("labour_cost", "Labour Cost", "money"),
        ]
        rows = []
        jo_cache = {}
        for log in self.env["asset.technician.log"].sudo().search(
                self._date_domain("date", is_datetime=False), order="date, id"):
            jo = log.job_order_id
            if jo.id not in jo_cache:
                jo_cache[jo.id] = self._jo_ctx(jo)
            ctx = dict(jo_cache[jo.id])
            ctx["technician"] = log.employee_id.name or ""
            ctx["technician_id"] = log.employee_id.id
            ctx["month"] = log.date.strftime("%Y-%m") if log.date else ""
            if not self._match(ctx, skip=("product_ids",)):
                continue
            hours = log.hours or 0.0
            rows.append({
                "date": log.date, "technician": ctx["technician"], "job_order": jo.name or "",
                "activity": log.activity or "", "company": ctx["company"],
                "department": ctx["department"], "location": ctx["location"],
                "building": ctx["building"], "team": ctx["team"], "category": ctx["category"],
                "hours": hours, "labour_cost": hours * (jo.labour_rate or 0.0), "_ctx": ctx,
            })
        return columns, rows

    def _build_mis(self):
        """One row per group with ticket, job order, PM and cost KPIs."""
        key = self.group_by
        label = dict(GROUP_BY)[key]
        stats = defaultdict(lambda: defaultdict(float))

        def bucket(ctx):
            return ctx.get(key) or _("(Not set)")

        # Tickets
        for t in self.env["helpdesk.ticket"].sudo().search(self._date_domain("create_date")):
            ctx = self._ticket_ctx(t)
            ctx["technician"] = t.user_id.name or ""
            ctx["technician_id"] = t.user_id.employee_id.id if t.user_id else 0
            ctx["month"] = t.create_date.strftime("%Y-%m")
            if not self._match(ctx, skip=("team_ids", "product_ids", "service_type",
                                          "maintenance_type")):
                continue
            s = stats[bucket(ctx)]
            s["tickets"] += 1
            if self._ticket_closed(t):
                s["tickets_closed"] += 1
                hours = self._ticket_resolution_hours(t)
                if hours:
                    s["res_hours"] += hours
                    s["res_count"] += 1
            else:
                s["tickets_open"] += 1

        # Job orders
        jo_domain = self._date_domain("create_date")
        if self.outsourced_filter != "all":
            jo_domain.append(("is_outsourced", "=", self.outsourced_filter == "yes"))
        for jo in self.env["asset.job.order"].sudo().search(jo_domain):
            ctx = self._jo_ctx(jo)
            if not self._match(ctx, skip=("product_ids",)):
                continue
            s = stats[bucket(ctx)]
            hours, labour, material, services, billed = self._jo_costs(jo)
            s["jobs"] += 1
            if jo.state in ("done", "approved", "closed"):
                s["jobs_done"] += 1
            elif jo.state != "rejected":
                s["jobs_open"] += 1
            if jo.is_outsourced:
                s["outsourced"] += 1
            s["hours"] += hours
            s["labour"] += labour
            s["material"] += material
            s["services"] += services
            s["billed"] += billed

        # Preventive maintenance compliance
        today = fields.Date.context_today(self)
        pm_domain = self._date_domain("scheduled_date") + [
            "|", ("maintenance_type", "=", "preventive"),
            ("service_type", "=", "preventive_maintenance")]
        for task in self.env["asset.maintenance.task"].sudo().search(pm_domain):
            ctx = self._task_ctx(task)
            ctx["month"] = task.scheduled_date.strftime("%Y-%m") if task.scheduled_date else ""
            if not self._match(ctx, skip=("product_ids", "maintenance_type")):
                continue
            if task.state == "cancel":
                continue
            s = stats[bucket(ctx)]
            s["pm_planned"] += 1
            if task.state == "done":
                s["pm_done"] += 1
            elif task.scheduled_date and task.scheduled_date.date() < today:
                s["pm_overdue"] += 1

        columns = [
            ("group", label, "char"),
            ("tickets", "Tickets Raised", "int"), ("tickets_closed", "Tickets Closed", "int"),
            ("tickets_open", "Tickets Open", "int"), ("avg_res", "Avg Resolution (h)", "hours"),
            ("jobs", "Job Orders", "int"), ("jobs_done", "Jobs Completed", "int"),
            ("jobs_open", "Jobs Open", "int"), ("outsourced", "Outsourced", "int"),
            ("pm_planned", "PM Planned", "int"), ("pm_done", "PM Done", "int"),
            ("pm_overdue", "PM Overdue", "int"), ("pm_compliance", "PM Compliance %", "pct"),
            ("hours", "Labour Hours", "hours"), ("labour", "Labour Cost", "money"),
            ("material", "Material Cost", "money"), ("services", "Additional Services", "money"),
            ("total", "Total Cost", "money"), ("cost_per_job", "Cost per Job", "money"),
            ("billed", "Billed (untaxed)", "money"),
        ]
        rows = []
        totals = defaultdict(float)
        for group in sorted(stats, key=lambda g: str(g)):
            s = stats[group]
            for k, v in s.items():
                totals[k] += v
            rows.append(self._mis_row(group, s))
        if rows:
            total_row = self._mis_row(_("TOTAL"), totals)
            total_row["_total"] = True
            rows.append(total_row)
        return columns, rows

    @staticmethod
    def _mis_row(group, s):
        total = s["labour"] + s["material"] + s["services"]
        return {
            "group": group,
            "tickets": int(s["tickets"]), "tickets_closed": int(s["tickets_closed"]),
            "tickets_open": int(s["tickets_open"]),
            "avg_res": s["res_hours"] / s["res_count"] if s["res_count"] else 0.0,
            "jobs": int(s["jobs"]), "jobs_done": int(s["jobs_done"]),
            "jobs_open": int(s["jobs_open"]), "outsourced": int(s["outsourced"]),
            "pm_planned": int(s["pm_planned"]), "pm_done": int(s["pm_done"]),
            "pm_overdue": int(s["pm_overdue"]),
            "pm_compliance": (s["pm_done"] / s["pm_planned"] * 100.0) if s["pm_planned"] else 0.0,
            "hours": s["hours"], "labour": s["labour"], "material": s["material"],
            "services": s["services"], "total": total,
            "cost_per_job": total / s["jobs"] if s["jobs"] else 0.0,
            "billed": s["billed"],
        }

    # ==================================================================
    #  Grouping
    # ==================================================================
    def _group_rows(self, columns, rows):
        key = self.group_by
        label = dict(GROUP_BY)[key]
        numeric = [c for c in columns if c[2] in NUMERIC]
        groups = OrderedDict()
        for row in sorted(rows, key=lambda r: str(r["_ctx"].get(key) or "")):
            group = row["_ctx"].get(key) or _("(Not set)")
            agg = groups.setdefault(group, {"group": group, "count": 0, "_details": []})
            agg["count"] += 1
            agg["_details"].append(row)
            for col in numeric:
                agg[col[0]] = agg.get(col[0], 0.0) + (row.get(col[0]) or 0.0)
        out_columns = [("group", label, "char"), ("count", "Records", "int")] + numeric
        out_rows = list(groups.values())
        if out_rows:
            total = {"group": _("TOTAL"), "count": sum(r["count"] for r in out_rows), "_total": True}
            for col in numeric:
                total[col[0]] = sum(r.get(col[0], 0.0) for r in out_rows)
            out_rows.append(total)
        return out_columns, out_rows

    # ==================================================================
    #  Output
    # ==================================================================
    def _filters_summary(self):
        parts = ["%s %s → %s" % (_("Period:"), self.date_from.strftime("%d/%m/%Y"),
                                 self.date_to.strftime("%d/%m/%Y"))]
        for fname in ("company_ids", "department_ids", "partner_ids", "location_ids", "compound_ids",
                      "property_building_ids", "team_ids", "employee_ids", "job_category_ids",
                      "helpdesk_team_ids", "asset_ids", "product_ids"):
            recs = self[fname]
            if recs and not (fname == "company_ids" and recs == self.env.companies):
                names = recs.mapped("display_name")
                more = "" if len(names) <= 5 else " +%s" % (len(names) - 5)
                parts.append("%s: %s%s" % (self._fields[fname].string, ", ".join(names[:5]), more))
        for fname in ("service_type", "maintenance_type", "request_type"):
            if self[fname]:
                parts.append("%s: %s" % (self._fields[fname].string, _sel(self, fname)))
        if self.status_filter != "all":
            parts.append("%s: %s" % (_("Status"), _sel(self, "status_filter")))
        if self.outsourced_filter != "all":
            parts.append(_sel(self, "outsourced_filter"))
        parts.append("%s: %s" % (_("Grouped by"), _sel(self, "group_by")))
        return " | ".join(parts)

    def _fmt(self, value, kind):
        if kind == "date":
            return value.strftime("%d/%m/%Y") if value else ""
        if kind == "int":
            return "{:,}".format(int(value or 0))
        if kind == "money":
            digits = self.env.company.currency_id.decimal_places
            return "{:,.{d}f}".format(value or 0.0, d=digits)
        if kind in ("float", "hours"):
            return "{:,.2f}".format(value or 0.0)
        if kind == "pct":
            return "{:.1f} %".format(value or 0.0)
        return value or ""

    def _render_html(self, title, columns, rows, grouped):
        head = Markup("").join(
            Markup('<th class="%s">%s</th>') % ("text-end" if k in NUMERIC + ("pct",) else "", label)
            for _key, label, k in columns)
        body = []
        for row in rows[:SCREEN_ROW_LIMIT]:
            cls = "table-secondary fw-bold" if row.get("_total") else ""
            cells = Markup("").join(
                Markup('<td class="%s">%s</td>') % (
                    "text-end text-nowrap" if kind in NUMERIC + ("pct",) else "",
                    self._fmt(row.get(key), kind))
                for key, _label, kind in columns)
            body.append(Markup('<tr class="%s">%s</tr>') % (cls, cells))
        note = ""
        if len(rows) > SCREEN_ROW_LIMIT:
            note = Markup('<div class="alert alert-warning">%s</div>') % _(
                "Showing the first %(n)s of %(t)s lines. Download Excel for all lines.",
                n=SCREEN_ROW_LIMIT, t=len(rows))
        if not rows:
            return Markup('<div class="alert alert-info">%s</div>') % _(
                "No records match these filters.")
        return Markup(
            '<div><h4>%s</h4><p class="text-muted small">%s</p>%s'
            '<div style="overflow:auto;max-height:70vh">'
            '<table class="table table-sm table-hover table-bordered o_list_table">'
            '<thead class="table-light" style="position:sticky;top:0">%s</thead>'
            '<tbody>%s</tbody></table></div></div>') % (
            title, self._filters_summary(), note, Markup("<tr>%s</tr>") % head,
            Markup("").join(body))

    def _render_xlsx(self, title, columns, rows, grouped, detail_columns=None):
        output = io.BytesIO()
        wb = xlsxwriter.Workbook(output, {"in_memory": True})
        digits = self.env.company.currency_id.decimal_places
        fmt = {
            "title": wb.add_format({"bold": True, "font_size": 14}),
            "sub": wb.add_format({"italic": True, "font_color": "#555555"}),
            "head": wb.add_format({"bold": True, "bg_color": "#1F4E78", "font_color": "white",
                                   "border": 1, "text_wrap": True, "valign": "vcenter"}),
            "char": wb.add_format({"border": 1}),
            "date": wb.add_format({"border": 1, "num_format": "dd/mm/yyyy"}),
            "int": wb.add_format({"border": 1, "num_format": "#,##0"}),
            "float": wb.add_format({"border": 1, "num_format": "#,##0.00"}),
            "hours": wb.add_format({"border": 1, "num_format": "#,##0.00"}),
            "money": wb.add_format({"border": 1, "num_format": "#,##0." + "0" * digits
                                    if digits else "#,##0"}),
            "pct": wb.add_format({"border": 1, "num_format": "0.0\"%\""}),
        }
        total_fmt = {k: wb.add_format({"bold": True, "bg_color": "#DDEBF7", "border": 1,
                                       "num_format": v.num_format}) for k, v in fmt.items()
                     if k not in ("title", "sub", "head")}

        def write_sheet(name, cols, data):
            ws = wb.add_worksheet(name[:31])
            ws.write(0, 0, title, fmt["title"])
            ws.write(1, 0, self._filters_summary(), fmt["sub"])
            ws.write(2, 0, "%s %s" % (_("Generated:"), fields.Datetime.context_timestamp(
                self, fields.Datetime.now()).strftime("%d/%m/%Y %H:%M")), fmt["sub"])
            header_row = 4
            for c, (_key, label, kind) in enumerate(cols):
                ws.write(header_row, c, label, fmt["head"])
                ws.set_column(c, c, 14 if kind in NUMERIC + ("pct", "date") else 24)
            for r, row in enumerate(data, start=header_row + 1):
                style = total_fmt if row.get("_total") else fmt
                for c, (key, _label, kind) in enumerate(cols):
                    value = row.get(key)
                    if kind == "date":
                        if value:
                            ws.write_datetime(r, c, datetime.combine(value, time.min), style["date"])
                        else:
                            ws.write_blank(r, c, None, style["char"])
                    elif kind in NUMERIC + ("pct",):
                        ws.write_number(r, c, value or 0.0, style[kind])
                    else:
                        ws.write_string(r, c, str(value or ""), style["char"])
            ws.freeze_panes(header_row + 1, 1)
            if data:
                ws.autofilter(header_row, 0, header_row + len(data), len(cols) - 1)

        if grouped and self.report_type != "mis":
            write_sheet(_("Summary"), columns, rows)
            if detail_columns:
                details = [d for row in rows if not row.get("_total") for d in row["_details"]]
                write_sheet(_("Details"), detail_columns, details)
        else:
            write_sheet(title, columns, rows)
        wb.close()
        return output.getvalue()