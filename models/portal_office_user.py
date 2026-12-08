# -*- coding: utf-8 -*-
"""Employees allowed to raise portal service requests "For Office".

Same layout as the Service Request Approvers list, so the same sheet format
can be imported:

    Dept | Dept Name | Company | EmpCode | EGNAME | Name

On the portal's "For Office" tab these employees can pick every location,
compound, unit and asset. Their "For Myself" tab keeps the normal limits.
"""
import re

from odoo import api, fields, models


def _number(code):
    """B25728 -> 25728 (HR codes carry a company letter prefix)."""
    return re.sub(r"^[A-Z]+", "", (code or "").strip().upper())


class AssetPortalOfficeUser(models.Model):
    _name = "asset.portal.office.user"
    _description = "Office Request User"
    _order = "dept_name, name"
    _rec_names_search = ["name", "eg_name", "emp_code", "dept_code", "dept_name", "company_code"]

    dept_code = fields.Char(string="Dept", index=True, help="Department code, e.g. A2")
    dept_name = fields.Char(string="Dept Name", index=True, help="e.g. ADMINISTRATION")
    company_code = fields.Char(string="Company", help="Company code, e.g. B")
    emp_code = fields.Char(string="EmpCode", required=True, index=True)
    eg_name = fields.Char(string="EGNAME", help="Name as held in the legacy HR system.")
    name = fields.Char(string="Name", required=True)

    employee_id = fields.Many2one(
        "hr.employee",
        string="Employee",
        compute="_compute_employee_id",
        store=True,
        readonly=False,
        help="Matched automatically on EmpCode; can be set manually.",
    )
    user_id = fields.Many2one(
        related="employee_id.user_id", string="Portal User", store=True,
        help="The portal account that gets the 'For Office' tab.",
    )
    active = fields.Boolean(default=True)

    _company_emp_uniq = models.Constraint(
        "UNIQUE(company_code, emp_code)",
        "This employee is already in the office users list.",
    )

    @api.depends("emp_code", "company_code")
    def _compute_employee_id(self):
        for rec in self:
            rec.employee_id = rec._match_employee() or rec.employee_id

    def _match_employee(self):
        """hr.employee for this EmpCode, with or without the company letter."""
        self.ensure_one()
        Employee = self.env["hr.employee"].sudo()
        code = (self.emp_code or "").strip().upper()
        if not code or "employee_code" not in Employee._fields:
            return Employee.browse()
        employee = Employee.search([("employee_code", "=ilike", code)], limit=1)
        if not employee and self.company_code:
            employee = Employee.search(
                [("employee_code", "=ilike", self.company_code.strip().upper() + code)], limit=1
            )
        if not employee:
            candidates = Employee.search([("employee_code", "=ilike", "%" + _number(code))]).filtered(
                lambda e: _number(e.employee_code) == _number(code)
            )
            if self.company_code:
                candidates = candidates.filtered(lambda e: e._asset_matches_legacy_code(self.company_code))
            if len(candidates) == 1:
                employee = candidates
        return employee

    @api.depends("name", "emp_code", "dept_name", "dept_code", "company_code")
    def _compute_display_name(self):
        for rec in self:
            dept = rec.dept_name or ""
            if rec.dept_code:
                dept = f"{dept} ({rec.dept_code})" if dept else rec.dept_code
            parts = [rec.name or rec.eg_name or "", rec.emp_code or "", dept, rec.company_code or ""]
            rec.display_name = " · ".join(p for p in parts if p)

    def action_rematch_employees(self):
        for rec in self:
            rec.employee_id = rec._match_employee() or rec.employee_id

    @api.model
    def _is_office_employee(self, employee):
        """Is this employee (or another record of the same person) listed?"""
        if not employee:
            return False
        people = employee._asset_portal_twins()
        if self.sudo().search_count([("employee_id", "in", people.ids)], limit=1):
            return True
        # Not matched yet (employee synced after the list was imported):
        # compare the code number, and the company letter when given.
        number = _number(employee.employee_code)
        if not number:
            return False
        rows = self.sudo().search([("emp_code", "=ilike", "%" + number)])
        return any(
            _number(r.emp_code) == number
            and (not r.company_code or employee._asset_matches_legacy_code(r.company_code))
            for r in rows
        )
