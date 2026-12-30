# -*- coding: utf-8 -*-
"""Portal User Access: which employees may raise requests for others or
"For Office", and how far that goes (Asset Management > Configuration).

Categories (an employee not in this list is a normal user: own home only):
  * Department Secretary  - "For Someone Else" limited to colleagues of their
    department(s), and "For Office" for their department(s).
  * Branch Security       - "For Office" for any department, for the compounds
    (buildings, units) whose City is one of the Branch Locations on the line
    (none set = every compound).
    Asset locations are not limited.
  * Commercial & Maintenance Staff - "For Someone Else" for any employee and
    "For Office" for any department, everywhere; also the only users who see
    job categories flagged "Commercial & Maintenance only".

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


ACCESS_TYPES = [
    ("dept_secretary", "Department Secretary"),
    ("branch_security", "Branch Security"),
    ("commercial_maintenance", "Commercial & Maintenance Staff"),
]


class AssetPortalOfficeUser(models.Model):
    _name = "asset.portal.office.user"
    _description = "Portal User Access"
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
    department_ids = fields.Many2many(
        "hr.department",
        "asset_portal_office_user_department_rel",
        "office_user_id",
        "department_id",
        string="Allowed Departments",
        help="Departments this user may pick on the portal's 'For Office' tab. "
             "Leave empty to allow every department.",
    )
    access_type = fields.Selection(
        ACCESS_TYPES,
        string="User Category",
        required=True,
        default="branch_security",
        index=True,
        help="Department Secretary: requests for colleagues of their department and "
             "office requests for their department.\n"
             "Branch Security: office requests for any department, for the compounds in the branch locations (compound city).\n"
             "Commercial & Maintenance Staff: requests for any employee or department, "
             "including the Commercial & Maintenance job categories.",
    )
    branch_city_ids = fields.Many2many(
        "property.res.city",
        "asset_portal_office_user_city_rel",
        "office_user_id",
        "city_id",
        string="Branch Locations",
        help="Branch Security: every compound whose address City is one of these "
             "(with all its buildings and units) is offered on the For Office tab. "
             "Empty = every compound.",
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
    def _office_rows(self, employee):
        """Office Request Users rows for this employee (or another record of
        the same person): matched employee first, else the code number and,
        when given, the company letter (employee synced after the import)."""
        Rows = self.sudo()
        if not employee:
            return Rows.browse()
        people = employee._asset_portal_twins()
        rows = Rows.search([("employee_id", "in", people.ids)])
        if rows:
            return rows
        number = _number(employee.employee_code)
        if not number:
            return Rows.browse()
        return Rows.search([("emp_code", "=ilike", "%" + number)]).filtered(
            lambda r: _number(r.emp_code) == number
            and (not r.company_code or employee._asset_matches_legacy_code(r.company_code))
        )

    @api.model
    def _is_office_employee(self, employee):
        """Is this employee (or another record of the same person) listed?"""
        return bool(self._office_rows(employee))

    @api.model
    def _access_types(self, employee):
        """Set of user categories of this employee (empty = normal user)."""
        return set(self._office_rows(employee).mapped("access_type"))

    @api.model
    def _is_commercial_maintenance(self, employee):
        return "commercial_maintenance" in self._access_types(employee)

    def _row_departments(self, employee):
        """Departments one row allows, or None for every department.
        A Department Secretary with no Allowed Departments gets the department
        of the line's Dept code, else their own department."""
        self.ensure_one()
        if self.department_ids:
            return self.department_ids
        if self.access_type == "dept_secretary":
            Department = self.env["hr.department"].sudo()
            company = employee._asset_portal_effective_company().company_id if employee else False
            department = Department._asset_find_by_code(self.dept_code, company) if self.dept_code else Department
            if not department and employee:
                department = employee._asset_portal_hr_department()
            return department
        return None

    @api.model
    def _office_allowed_departments(self, employee):
        """hr.department this employee may pick on "For Office", or None for
        every department. A Department Secretary with no Allowed Departments
        gets their own department."""
        rows = self._office_rows(employee)
        if not rows:
            return None
        allowed = self.env["hr.department"]
        for row in rows:
            depts = row._row_departments(employee)
            if depts is None:
                return None
            allowed |= depts
        return allowed

    @api.model
    def _secretary_scope(self, employee):
        """(department codes, hr.department) a Department Secretary may raise
        requests "For Someone Else" in, or None when not limited that way.
        Codes are legacy HR department codes: the line's Dept, else the
        secretary's own legacy department, plus the codes of the Allowed
        Departments."""
        rows = self._office_rows(employee)
        types = set(rows.mapped("access_type"))
        if "commercial_maintenance" in types or "dept_secretary" not in types:
            return None
        Approver = self.env["asset.portal.approver"]
        codes = set()
        departments = self.env["hr.department"]
        for row in rows.filtered(lambda r: r.access_type == "dept_secretary"):
            if row.department_ids:
                departments |= row.department_ids
                codes.update(Approver._normalize_dept_code(c)
                             for c in row.department_ids.mapped("code") if c)
            elif row.dept_code:
                codes.add(Approver._normalize_dept_code(row.dept_code))
            else:
                own, _name = employee._asset_legacy_department()
                if own:
                    codes.add(Approver._normalize_dept_code(own))
                departments |= employee._asset_portal_hr_department()
        return codes, departments

    @api.model
    def _secretary_allows(self, employee, beneficiary):
        """May this employee raise a request for ``beneficiary``?"""
        scope = self._secretary_scope(employee)
        if scope is None:
            return True
        codes, departments = scope
        code, _name = beneficiary._asset_legacy_department()
        if code and self.env["asset.portal.approver"]._normalize_dept_code(code) in codes:
            return True
        return bool(departments and beneficiary._asset_portal_hr_department() & departments)

    @api.model
    def _office_branch_unit_domain(self, employee):
        """Units a Branch Security user may pick on "For Office": every unit of
        the compounds whose City is one of their Branch Locations. None = not
        limited (any other category, or a Branch Security line without
        Branch Locations)."""
        rows = self._office_rows(employee)
        if not rows or any(r.access_type != "branch_security" or not r.branch_city_ids for r in rows):
            return None
        return [("property_project_id.city_id", "in", rows.mapped("branch_city_ids").ids)]
