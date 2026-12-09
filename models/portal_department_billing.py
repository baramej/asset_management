# -*- coding: utf-8 -*-
"""Department on service requests, job orders and invoices (billing).

Requests are billed to the company behind the requester's department
(hr.department "Invoicing Company"). The department is therefore stored on:

* the helpdesk ticket  -> asset_department_id
  - For Myself / For Someone Else: the requester's (or colleague's) legacy HR
    department, matched to hr.department on its Code;
  - For Office: the department picked on the portal;
  - backend tickets: the customer's employee department, when found.
* the job order        -> asset_department_id (from the ticket, editable)
* the customer invoice -> asset_department_id (copied when the job order
  creates the invoice), shown on the invoice form and the printed invoice.
"""
from odoo import api, fields, models


class HrDepartment(models.Model):
    _inherit = "hr.department"

    # Search departments by their code as well as their name, everywhere.
    _rec_names_search = ["complete_name", "code", "arms_dept_code"]

    def _asset_portal_label(self):
        """'A2 · KIA SALES · Saud Bahwan Group' - what the portal lists."""
        self.ensure_one()
        parts = [self.code or "", self.name or "", self.company_id.name or ""]
        return " · ".join(p for p in parts if p)

    @staticmethod
    def _asset_norm_code(code):
        """'010', '10' and ' 10 ' are the same code; 'A2' stays 'A2'."""
        code = (code or "").strip().upper()
        return code.lstrip("0") or code

    @api.model
    def _asset_find_by_code(self, code, company=None):
        """hr.department whose accounts Code - or, failing that, ARMS Dept Code -
        matches `code` ('010' = '10'). With several matches, the one of
        `company` wins."""
        wanted = self._asset_norm_code(code)
        if not wanted:
            return self.browse()
        departments = self.sudo().search(
            ["|", ("code", "!=", False), ("arms_dept_code", "!=", False)])
        matches = departments.filtered(lambda d: self._asset_norm_code(d.code) == wanted)
        if not matches:
            matches = departments.filtered(
                lambda d: self._asset_norm_code(d.arms_dept_code) == wanted)
        if len(matches) > 1 and company:
            matches = matches.filtered(lambda d: d.company_id == company) or matches
        return matches[:1]


class HrEmployee(models.Model):
    _inherit = "hr.employee"

    def _asset_portal_hr_department(self):
        """hr.department used for billing: the legacy HR department code
        matched on hr.department Code, else the employee's Odoo department."""
        self.ensure_one()
        code, _name = self._asset_legacy_department()
        company = self._asset_portal_effective_company().company_id or self.company_id
        department = self.env["hr.department"]._asset_find_by_code(code, company) if code else False
        return department or self.department_id


class HelpdeskTicket(models.Model):
    _inherit = "helpdesk.ticket"

    asset_department_id = fields.Many2one(
        "hr.department",
        string="Department",
        tracking=True,
        index="btree_not_null",
        help="Department the request is billed to. Filled from the portal "
             "(requester's department, or the department picked on 'For Office').",
    )
    asset_department_code = fields.Char(
        related="asset_department_id.code", string="Dept Code")
    asset_department_billing_id = fields.Many2one(
        related="asset_department_id.invoicing_partner_id",
        string="Department Billing Company",
    )

    @api.model_create_multi
    def create(self, vals_list):
        tickets = super().create(vals_list)
        # Backend tickets: take the department from the customer's employee.
        for ticket in tickets.filtered(lambda t: not t.asset_department_id and t.partner_id):
            employee = ticket.portal_beneficiary_id or ticket._get_requester_employee()
            department = employee._asset_portal_hr_department() if employee else False
            if department:
                ticket.asset_department_id = department
        return tickets


class AssetJobOrder(models.Model):
    _inherit = "asset.job.order"

    asset_department_id = fields.Many2one(
        "hr.department",
        string="Department",
        compute="_compute_asset_department",
        store=True,
        readonly=False,
        tracking=True,
        help="From the helpdesk ticket. Its Invoicing Company becomes the "
             "Billing Entity.",
    )
    asset_department_code = fields.Char(
        related="asset_department_id.code", string="Dept Code")

    @api.depends("helpdesk_ticket_id", "helpdesk_ticket_id.asset_department_id")
    def _compute_asset_department(self):
        for rec in self:
            rec.asset_department_id = rec.helpdesk_ticket_id.asset_department_id or rec.asset_department_id

    @api.depends("asset_id", "asset_id.customer_id",
                 "asset_department_id", "asset_department_id.invoicing_partner_id")
    def _compute_billing_partner(self):
        """Bill the department's Invoicing Company; without one, the asset's
        customer as before."""
        for rec in self:
            rec.billing_partner_id = (
                rec.asset_department_id.invoicing_partner_id
                or (rec.asset_id.customer_id if rec.asset_id else False)
            )

    def _create_invoice(self):
        result = super()._create_invoice()
        for rec in self.filtered(lambda r: r.invoice_id and r.asset_department_id):
            rec.invoice_id.asset_department_id = rec.asset_department_id
        return result


class AccountMove(models.Model):
    _inherit = "account.move"

    asset_department_id = fields.Many2one(
        "hr.department",
        string="Department",
        tracking=True,
        index="btree_not_null",
        help="Department this invoice is billed for (from the job order / service request).",
    )
    asset_department_code = fields.Char(
        related="asset_department_id.code", string="Dept Code")
