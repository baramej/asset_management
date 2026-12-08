# -*- coding: utf-8 -*-
"""Portal service requests: property locations, occupancy scope and
requests raised on behalf of another employee (Bahwan Group).

* An employee with a running accommodation (occupy.details) or a running
  tenancy (tenancy.details) only sees that unit on the portal, unless their
  portal company has "See All Locations & Assets".
* The Property Location section lets the employee pick
  Compound (property.project) > Building (property.sub.project) > Unit
  (property.details) and the assets registered in that unit
  (property.unit.asset).
* "For Someone Else": the employee looks up a colleague by company + code,
  the legacy HR service is called for that colleague, and the request is
  routed to the colleague's department approvers / line manager.
"""
import logging
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# Seconds the portal waits for the legacy HR service before giving up.
PORTAL_LEGACY_TIMEOUT = 8


class AssetPortalCompany(models.Model):
    _inherit = "asset.portal.company"

    allow_on_behalf = fields.Boolean(
        string="Can Raise Requests for Others",
        default=True,
        help="Employees of this company get a 'For Someone Else' tab on the "
             "service request form.",
    )


class HrEmployee(models.Model):
    _inherit = "hr.employee"

    # ------------------------------------------------------------------ #
    # Same person, several records (synced record + portal sign-up record)
    # ------------------------------------------------------------------ #
    def _asset_portal_twins(self):
        """This employee plus other records of the same person (same code,
        same real company)."""
        self.ensure_one()
        if not self.employee_code:
            return self
        twins = self.sudo().search([("employee_code", "=", self.employee_code)])
        company_code = self.portal_company_id.code or (
            self.emp_company_code if "emp_company_code" in self._fields else False)
        if company_code:
            twins = twins.filtered(lambda e: e._asset_matches_legacy_code(company_code))
        return self | twins

    # ------------------------------------------------------------------ #
    # Portal company, even when "Actual Company" was never filled in
    # ------------------------------------------------------------------ #
    def _asset_portal_effective_company(self):
        """asset.portal.company this employee belongs to: the "Actual
        Company" field, else the portal company with the employee's legacy
        company code, else the only portal company whose Default Company is
        the employee's company."""
        self.ensure_one()
        if self.portal_company_id:
            return self.portal_company_id
        PortalCompany = self.env["asset.portal.company"].sudo()
        code = self._legacy_company_code() if hasattr(self, "_legacy_company_code") else ""
        portal_company = self._asset_portal_company_for_code(code) if code else PortalCompany
        if not portal_company and self.company_id:
            candidates = PortalCompany.search([("company_id", "=", self.company_id.id)])
            if len(candidates) == 1:
                portal_company = candidates
        return portal_company

    # ------------------------------------------------------------------ #
    # Occupancy
    # ------------------------------------------------------------------ #
    def _asset_portal_occupied_units(self):
        """property.details this employee currently lives in / rents:
        running accommodation contracts (occupy.details) and running tenancy
        contracts (tenancy.details). Dual accommodation gives two units."""
        self.ensure_one()
        Unit = self.env["property.details"].sudo()
        people = self._asset_portal_twins()
        partners = (people.mapped("work_contact_id") | people.mapped("user_id.partner_id"))
        units = Unit.browse()
        if "occupy.details" in self.env:
            occupancies = self.env["occupy.details"].sudo().search([
                ("state", "=", "running"),
                "|", ("employee_id", "in", people.ids), ("occupant_id", "in", partners.ids),
            ])
            units |= occupancies.mapped("property_id")
        if "tenancy.details" in self.env and partners:
            tenancies = self.env["tenancy.details"].sudo().search([
                ("contract_type", "=", "running_contract"),
                ("tenancy_id", "in", partners.ids),
            ])
            units |= tenancies.mapped("property_id")
        return units

    # ------------------------------------------------------------------ #
    # Department shown on the portal (legacy HR one)
    # ------------------------------------------------------------------ #
    def _asset_portal_department_label(self):
        self.ensure_one()
        code, name = self._asset_legacy_department()
        if code or name:
            return f"{name} ({code})" if name and code else (name or code)
        return self.department_id.name or ""

    # ------------------------------------------------------------------ #
    # Legacy HR refresh
    # ------------------------------------------------------------------ #
    def _asset_portal_refresh_from_legacy(self, max_age_hours=24):
        """Refresh this employee from the legacy HR service (department,
        designation, email, photo ...). Best effort: never raises, and skipped
        when the last sync is more recent than max_age_hours (0 = always)."""
        self.ensure_one()
        employee = self.sudo()
        if not hasattr(employee, "_run_legacy_sync") or not employee.employee_code:
            return False
        if max_age_hours and employee.legacy_sync_date and (
            employee.legacy_sync_date > fields.Datetime.now() - timedelta(hours=max_age_hours)
        ):
            return False
        settings = dict(employee._legacy_sync_settings())
        if not settings["base_url"]:
            return False
        settings["timeout"] = min(settings["timeout"] or PORTAL_LEGACY_TIMEOUT, PORTAL_LEGACY_TIMEOUT)
        try:
            employee._run_legacy_sync(settings)
        except Exception:  # the portal must keep working when HR is down
            _logger.exception("Portal: legacy HR refresh failed for employee %s", employee.id)
            return False
        return employee.legacy_sync_status == "synced"

    @api.model
    def _asset_portal_fetch_employee(self, portal_company, raw_code):
        """Employee picked on "For Someone Else": refreshed from the legacy HR
        service, or created from it when Odoo does not have them yet."""
        if not portal_company:
            raise UserError(_("Please select the employee's company."))
        if not (raw_code or "").strip():
            raise UserError(_("Please enter the employee code."))

        employee = self._asset_portal_find_by_code(portal_company, raw_code)
        if employee:
            if not employee.active:
                raise UserError(_(
                    "Employee %(code)s is no longer active. Please contact HR.", code=raw_code))
            employee._asset_portal_refresh_from_legacy(max_age_hours=1)
            return employee

        status, values = self._asset_portal_legacy_lookup(portal_company, raw_code)
        if status == "not_found":
            raise UserError(_(
                "Employee code %(code)s was not found in the HR system for %(company)s.",
                code=raw_code, company=portal_company.name,
            ))
        if status != "found" or not (values or {}).get("name"):
            raise UserError(_(
                "Employee code %(code)s is not known yet and the HR system cannot be "
                "reached right now. Please try again later.", code=raw_code,
            ))
        company = self._asset_hr_employee_company() or portal_company.company_id
        code = self._asset_portal_canonical_code(portal_company, raw_code)
        vals = dict(
            values,
            employee_code=code,
            company_id=company.id,
            portal_company_id=portal_company.id,
            legacy_sync_date=fields.Datetime.now(),
            legacy_sync_status="synced",
        )
        employee = self.sudo().with_company(company).create(vals)
        employee.message_post(body=_(
            "Created from the legacy HR system when a colleague raised a portal "
            "service request for them (%(company)s, code %(code)s).",
            company=portal_company.name, code=code,
        ))
        return employee


class HelpdeskTicket(models.Model):
    _inherit = "helpdesk.ticket"

    portal_location_type = fields.Selection(
        [("asset", "Asset Location"), ("property", "Property")],
        string="Location Type", readonly=True,
    )
    portal_location_display = fields.Char(
        string="Service Location", readonly=True,
        help="Location as picked on the portal, e.g. WATTAYAH / FORD SHOWROOM "
             "or AL KHUWAIR COMPOUND / BLOCK A / FLAT 12.",
    )
    portal_requested_by_id = fields.Many2one(
        "hr.employee", string="Submitted By (Employee)", readonly=True,
        index="btree_not_null",
    )
    portal_beneficiary_id = fields.Many2one(
        "hr.employee", string="Requested For", readonly=True,
        index="btree_not_null",
        help="Set when the request was raised on behalf of another employee. "
             "Approval goes to this employee's department / manager.",
    )
    portal_on_behalf = fields.Boolean(string="Raised on Behalf", readonly=True)
    portal_request_type = fields.Selection(
        [("self", "For Myself"), ("other", "For Someone Else"), ("office", "For Office")],
        string="Request Type", readonly=True, index=True,
        help="Portal tab the request was raised from.",
    )
    property_project_id = fields.Many2one(
        related="property_id.property_project_id", string="Compound", store=True)
    property_subproject_id = fields.Many2one(
        related="property_id.subproject_id", string="Building", store=True)
    property_asset_ids = fields.Many2many(
        "property.unit.asset", "helpdesk_ticket_property_unit_asset_rel",
        "ticket_id", "asset_id", string="Unit Assets", readonly=True,
    )

    def _get_requester_employee(self):
        """Approval follows the person the request is for."""
        self.ensure_one()
        if self.portal_beneficiary_id:
            return self.portal_beneficiary_id
        return super()._get_requester_employee()

    @api.model
    def _asset_portal_my_requests_domain(self, user):
        """Requests a portal user may see: raised by them, or raised for them."""
        domain = [("partner_id", "=", user.partner_id.id)]
        employee = user._asset_portal_employee()
        if employee:
            people = employee._asset_portal_twins()
            domain = ["|", "|"] + domain + [
                ("portal_beneficiary_id", "in", people.ids),
                ("portal_requested_by_id", "in", people.ids),
            ]
        return domain


class HelpdeskPortalTicketLine(models.Model):
    _inherit = "helpdesk.portal.ticket.line"

    location_type = fields.Selection(
        [("asset", "Asset Location"), ("property", "Property")], string="Location Type")
    property_project_id = fields.Many2one("property.project", string="Compound")
    property_subproject_id = fields.Many2one("property.sub.project", string="Building")
    property_id = fields.Many2one("property.details", string="Unit / Property")
    property_asset_ids = fields.Many2many(
        "property.unit.asset", "helpdesk_portal_line_property_asset_rel",
        "line_id", "asset_id", string="Unit Assets",
    )
    requested_by_id = fields.Many2one("hr.employee", string="Submitted By")
    request_type = fields.Selection([("self", "For Myself"), ("other", "For Someone Else"), ("office", "For Office")], string="Request Type")
    beneficiary_id = fields.Many2one("hr.employee", string="Requested For")
    dept_code = fields.Char(string="Legacy Dept Code")
    dept_name = fields.Char(string="Legacy Department")

    @api.depends("location_type", "location_id", "sublocation_id", "sublocation_id.parent_path",
                 "property_id", "property_project_id", "property_subproject_id")
    def _compute_location_display(self):
        property_lines = self.filtered(lambda l: l.location_type == "property")
        for rec in property_lines:
            parts = [rec.property_project_id.name, rec.property_subproject_id.name, rec.property_id.name]
            rec.location_display = " / ".join(p for p in parts if p) or False
        super(HelpdeskPortalTicketLine, self - property_lines)._compute_location_display()


class HelpdeskTicketApprovalEmail(models.Model):
    _inherit = "helpdesk.ticket"

    def _approval_email_extra_rows(self):
        """Extra rows for the manager approval email: who it is for, where."""
        self.ensure_one()
        from markupsafe import escape
        rows = []
        if self.portal_beneficiary_id:
            rows.append((_("Requested For"), "%s (%s)" % (
                self.portal_beneficiary_id.name, self.portal_beneficiary_id.employee_code or "")))
        if self.asset_department_id:
            rows.append((_("Department"), self.asset_department_id._asset_portal_label()))
        if self.portal_location_display:
            rows.append((_("Location"), self.portal_location_display))
        items = self.asset_id.mapped("name") + self.property_asset_ids.mapped("name")
        if items:
            rows.append((_("Asset / Items"), ", ".join(items)))
        cell = "padding:8px 12px;border:1px solid #ddd;"
        head = cell + "background:#f5f5f5;font-weight:bold;"
        return "".join(
            f'<tr><td style="{head}">{escape(label)}</td><td style="{cell}">{escape(value)}</td></tr>'
            for label, value in rows
        )


class ResUsers(models.Model):
    _inherit = "res.users"

    asset_portal_delegate = fields.Boolean(
        string="Raise Service Requests for Others",
        help="Gives this user the 'For Someone Else' tab on the portal service "
             "request form. On that tab they see every location, compound, unit "
             "and asset. Their own 'For Myself' tab keeps the normal limits "
             "(their company's locations / their own accommodation).",
    )

