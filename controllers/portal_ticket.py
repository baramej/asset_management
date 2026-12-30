import json
import logging

from odoo import http, _
from odoo.exceptions import UserError
from odoo.http import request

_logger = logging.getLogger(__name__)

# Employees this browser session looked up on "For Someone Else". Only these
# may be posted back as beneficiary_id, so ids cannot be guessed.
SESSION_BENEFICIARIES = "asset_portal_beneficiary_ids"
PRIORITY_LABELS = {"0": "Normal", "1": "Low", "2": "High", "3": "Very High"}


class HelpdeskPortalTicketController(http.Controller):

    # ══════════════════════════════════════════════════════════════════════
    # Who is asking
    # ══════════════════════════════════════════════════════════════════════

    def _get_employee(self, user):
        """hr.employee linked to this portal/internal user, if any."""
        return user._asset_portal_employee()

    def _portal_company(self, employee):
        """asset.portal.company of the employee (falls back on the legacy
        company code / default company when "Actual Company" is empty)."""
        if not employee:
            return request.env["asset.portal.company"]
        return employee._asset_portal_effective_company()

    def _get_company(self, user, employee):
        """Company that scopes assets and picks the helpdesk team: the portal
        company's Default Company (e.g. SBA for Auto Arab), then the
        employee's own company (e.g. SBG), then the user's."""
        portal_company = self._portal_company(employee)
        if portal_company.company_id:
            return portal_company.company_id
        if employee and employee.company_id:
            return employee.company_id
        return user.company_id

    def _full_access(self, employee):
        """See every location, compound, unit and asset: the employee's
        portal company has "See All", or the user is an internal asset /
        helpdesk manager (e.g. Administrator)."""
        user = request.env.user
        if user._is_internal() and (
            user.has_group("asset_management.group_asset_manager")
            or user.has_group("helpdesk.group_helpdesk_manager")
        ):
            return True
        return bool(self._portal_company(employee).portal_full_access)

    @staticmethod
    def _mode(value):
        return value if value in ("other", "office") else "self"

    def _can_raise_for_office(self, employee):
        """"For Office" tab: every category on the Portal User Access list
        (Asset Management > Configuration)."""
        return bool(employee) and request.env["asset.portal.office.user"].sudo()._is_office_employee(employee)

    def _access_types(self, employee):
        """User categories (Portal User Access) of this employee."""
        if not employee:
            return set()
        return request.env["asset.portal.office.user"].sudo()._access_types(employee)

    def _is_commercial_maintenance(self, employee):
        """Commercial & Maintenance Staff (or a full-access user)."""
        return "commercial_maintenance" in self._access_types(employee) or self._full_access(employee)

    def _secretary_departments(self, employee):
        """Departments a Department Secretary may raise requests for others
        in, or None when not limited (delegate, full access, C&M staff)."""
        if not employee or self._is_delegate() or self._full_access(employee):
            return None
        return request.env["asset.portal.office.user"].sudo()._secretary_departments(employee)

    def _beneficiary_allowed(self, employee, beneficiary):
        """A Department Secretary may only raise requests for colleagues of
        their department(s)."""
        allowed = self._secretary_departments(employee)
        if allowed is None:
            return True
        return bool(beneficiary._asset_portal_hr_department() & allowed)

    def _office_branch_ids(self, employee, mode):
        """Branch Security on "For Office": allowed location ids, else None."""
        if self._mode(mode) != "office" or not employee or self._full_access(employee):
            return None
        return request.env["asset.portal.office.user"].sudo()._office_branch_location_ids(employee)

    def _location_ids_for(self, user, employee, beneficiary, mode):
        """Location ids offered on this tab, or None for every location."""
        branch = self._office_branch_ids(employee, mode)
        if branch is not None:
            return branch
        return self._allowed_location_ids(self._get_scope_company(user, employee, beneficiary, mode))

    def _effective_mode(self, employee, value):
        """The tab asked for, if this user may use it; otherwise "self"."""
        mode = self._mode(value)
        if mode == "other" and self._can_raise_for_others(employee):
            return "other"
        if mode == "office" and self._can_raise_for_office(employee):
            return "office"
        return "self"

    def _is_delegate(self):
        """User ticked "Raise Requests for Others" (Settings > Users)."""
        return bool(request.env.user.sudo().asset_portal_delegate)

    def _wide(self, employee, mode="self"):
        """Everything visible: full access anywhere, a delegate on the
        "For Someone Else" tab, or an office user on the "For Office" tab.
        Their own "For Myself" tab keeps the normal limits."""
        if self._full_access(employee):
            return True
        mode = self._mode(mode)
        if mode == "other":
            return self._is_delegate() or "commercial_maintenance" in self._access_types(employee)
        if mode == "office":
            return self._can_raise_for_office(employee)
        return False

    def _can_raise_for_others(self, employee):
        """The "For Someone Else" tab: delegates and full-access users, or
        everyone of a portal company with "Can Raise Requests for Others"."""
        if not employee:
            return False
        if self._is_delegate() or self._full_access(employee):
            return True
        if self._access_types(employee) & {"dept_secretary", "commercial_maintenance"}:
            return True
        return bool(self._portal_company(employee).allow_on_behalf)

    def _get_scope_company(self, user, employee, beneficiary=None, mode="self"):
        """Company that limits the assets offered, or False for no limit.
        Requests for a colleague show the colleague's company's assets."""
        if self._wide(employee, mode):
            return False
        return self._get_company(user, beneficiary or employee)

    # ── Beneficiary ("For Someone Else") ─────────────────────────────────

    def _remember_beneficiary(self, employee):
        ids = list(request.session.get(SESSION_BENEFICIARIES) or [])
        if employee.id not in ids:
            ids = (ids + [employee.id])[-20:]
        request.session[SESSION_BENEFICIARIES] = ids

    def _get_beneficiary(self, value):
        Employee = request.env["hr.employee"].sudo()
        try:
            employee_id = int(value or 0)
        except (TypeError, ValueError):
            return Employee
        if not employee_id or employee_id not in (request.session.get(SESSION_BENEFICIARIES) or []):
            return Employee
        return Employee.browse(employee_id).exists()

    def _beneficiary_payload(self, beneficiary, scope_units):
        manager = beneficiary.parent_id
        approvers = request.env["asset.portal.approver"]._portal_selectable(beneficiary)
        own_units = beneficiary._asset_portal_occupied_units()
        if scope_units is not None:
            own_units &= scope_units
        return {
            "id": beneficiary.id,
            "name": beneficiary.name,
            "code": beneficiary.employee_code or "",
            "company": self._portal_company(beneficiary).name or beneficiary.company_id.name or "",
            "department": beneficiary._asset_portal_department_label() or "—",
            "designation": beneficiary.job_title or "",
            "manager": manager.name or "",
            "hod": ", ".join(n for n in approvers.mapped(lambda a: a.name or a.eg_name) if n),
            "approvers": [{"id": a.id, "label": a.display_name} for a in approvers],
            "units": [self._unit_payload(u) for u in own_units],
            # Running rent / occupy contracts from rental_management
            "accommodation": beneficiary._asset_portal_accommodation_details(),
        }

    # ══════════════════════════════════════════════════════════════════════
    # Property scope
    # ══════════════════════════════════════════════════════════════════════

    def _unit_scope(self, employee, beneficiary=None, mode="self"):
        """Units this user may raise requests for, or None for every unit.

        Full access ("See All" / asset or helpdesk manager): every unit, in
        any status. Everyone else: only the unit(s) they occupy or rent, plus
        those of the colleague they raise a request for - possibly none.
        """
        if self._wide(employee, mode):
            return None
        units = request.env["property.details"].sudo()
        if employee:
            units |= employee._asset_portal_occupied_units()
        if beneficiary:
            units |= beneficiary._asset_portal_occupied_units()
        return units

    def _asset_section_visible(self, employee, mode="self"):
        """Occupants (without full access) only get their accommodation."""
        if self._wide(employee, mode):
            return True
        if self._mode(mode) == "office" and self._can_raise_for_office(employee):
            return True
        return not (employee and employee._asset_portal_occupied_units())

    def _unit_domain(self, scope):
        """Every unit, whatever its status (draft, available, on rent ...)."""
        if scope is None:
            return []
        return [("id", "in", scope.ids)]

    @staticmethod
    def _unit_label(unit):
        return f"{unit.name} [{unit.property_seq}]" if unit.property_seq else unit.name

    def _unit_payload(self, unit):
        return {
            "id": unit.id,
            "name": self._unit_label(unit),
            "compound_id": unit.property_project_id.id or 0,
            "building_id": unit.subproject_id.id or 0,
        }

    def _scope_for_request(self, user, beneficiary_id=None, mode="self"):
        employee = self._get_employee(user)
        mode = self._effective_mode(employee, mode)
        beneficiary = self._get_beneficiary(beneficiary_id) if beneficiary_id and mode == "other" else None
        return employee, beneficiary, self._unit_scope(employee, beneficiary, mode)

    def _posted_unit(self, post, scope):
        value = post.get("property_id")
        if not (value and str(value).isdigit()):
            return request.env["property.details"]
        return request.env["property.details"].sudo().search(
            self._unit_domain(scope) + [("id", "=", int(value))], limit=1
        )

    def _posted_property_assets(self, unit):
        Asset = request.env["property.unit.asset"].sudo()
        ids = [int(v) for v in request.httprequest.form.getlist("property_asset_ids") if str(v).isdigit()]
        if not unit or not ids:
            return Asset
        return Asset.search([("id", "in", ids), ("property_id", "=", unit.id)])

    # ══════════════════════════════════════════════════════════════════════
    # Asset locations (unchanged behaviour)
    # ══════════════════════════════════════════════════════════════════════

    def _allowed_location_ids(self, scope_company):
        """Location ids offered, or None for all (full access).

        Without full access: locations of the company (asset.location's
        Company) with everything under them, plus the locations holding the
        company's assets - each with its parents, so the tree can be walked
        down from the top (WATTAYAH > SBG CORPORATE CENTER)."""
        if not scope_company:
            return None
        Location = request.env["asset.location"].sudo()
        company_locs = Location.search([("company_id", "=", scope_company.id)])
        asset_locs = request.env["account.asset"].sudo().search(
            self._asset_domain(scope_company.id) + [("location_id", "!=", False)]
        ).mapped("location_id")
        ids = set(Location.search([("id", "child_of", company_locs.ids)]).ids) if company_locs else set()
        for loc in company_locs | asset_locs:
            ids.update(int(x) for x in (loc.parent_path or "").split("/") if x)
        return ids

    def _top_locations(self, allowed_ids=None):
        """First level of the location picker (e.g. WATTAYAH, RUWI ...)."""
        domain = [("parent_id", "=", False)]
        if allowed_ids is not None:
            domain.append(("id", "in", list(allowed_ids)))
        return request.env["asset.location"].sudo().search(domain, order="name")

    def _user_location_scope(self, user, beneficiary_id=None, mode="self"):
        """(allowed ids or None, top locations) for this user / colleague."""
        employee, beneficiary, _units = self._scope_for_request(user, beneficiary_id, mode)
        mode = self._effective_mode(employee, mode)
        allowed = self._location_ids_for(user, employee, beneficiary, mode)
        return allowed, self._top_locations(allowed)

    def _user_top_locations(self, mode="self"):
        return self._user_location_scope(request.env.user, mode=mode)[1]

    @staticmethod
    def _location_chain(location, tops):
        """WATTAYAH / FORD SHOWROOM / BOILER ROOM -> [WATTAYAH, FORD SHOWROOM, BOILER ROOM]."""
        if not location:
            return location
        ids = [int(x) for x in (location.parent_path or "").split("/") if x] or [location.id]
        chain = location.browse(ids)
        for index, loc in enumerate(chain):
            if loc in tops:
                return chain[index:]
        return location.browse()

    def _get_or_create_manager_approval_stage(self):
        Stage = request.env["helpdesk.stage"].sudo()
        stage = Stage.search([("name", "ilike", "Waiting Manager Approval")], limit=1)
        if not stage:
            stage = Stage.create({"name": "Waiting Manager Approval", "sequence": 0, "fold": False})
        return stage

    def _asset_domain(self, company_id=None):
        """Assets of a company: held in its books, or with the company as the
        asset's "Customer / Company" (e.g. WATER COOLERS -> SBG)."""
        if not company_id:
            return []
        company = request.env["res.company"].sudo().browse(company_id)
        return ["|", ("company_id", "=", company.id),
                ("customer_id", "child_of", company.partner_id.id)]

    def _get_assets_for_user(self, company_id=None):
        return request.env["account.asset"].sudo().search(
            self._asset_domain(company_id), order="name asc"
        )

    def _posted_locations(self, post, allowed_ids=None, tops=None):
        """(top, deepest) locations from the form, checked against the tree."""
        Location = request.env["asset.location"].sudo()
        tops = tops if tops is not None else self._top_locations(allowed_ids)
        top = leaf = Location
        top_id, leaf_id = post.get("location_id"), post.get("sublocation_id")
        if top_id and str(top_id).isdigit():
            top = Location.browse(int(top_id)).exists()
            if top and top not in tops:
                top = Location
        if top and leaf_id and str(leaf_id).isdigit():
            leaf = Location.search([("id", "=", int(leaf_id)), ("id", "child_of", top.id)], limit=1)
            if leaf == top or (allowed_ids is not None and leaf.id not in allowed_ids):
                leaf = Location
        return top, leaf

    def _posted_asset(self, post, scope_company):
        """Equipment from the form, only if it is one this user may pick."""
        value = post.get("asset_id")
        if not (value and str(value).isdigit()):
            return request.env["account.asset"]
        return request.env["account.asset"].sudo().search(
            self._asset_domain(scope_company.id if scope_company else None) + [("id", "=", int(value))],
            limit=1,
        )

    # ══════════════════════════════════════════════════════════════════════
    # Departments ("For Office" + billing)
    # ══════════════════════════════════════════════════════════════════════

    def _office_department_domain(self, employee):
        """Departments this office user may pick: their Allowed Departments
        (Office Request Users), or every department when that is empty."""
        allowed = request.env["asset.portal.office.user"].sudo()._office_allowed_departments(employee)
        return [] if allowed is None else [("id", "in", allowed.ids)]

    def _office_departments(self, employee=None):
        """Departments offered on "For Office" (Employees > Departments)."""
        return request.env["hr.department"].sudo().search(
            self._office_department_domain(employee), order="code, name")

    def _posted_office_department(self, post, employee=None):
        value = post.get("office_department_id")
        if not (value and str(value).isdigit()):
            return request.env["hr.department"]
        return request.env["hr.department"].sudo().search(
            self._office_department_domain(employee) + [("id", "=", int(value))], limit=1)

    # ══════════════════════════════════════════════════════════════════════
    # Approvers
    # ══════════════════════════════════════════════════════════════════════

    def _last_approver(self, partner, approvers):
        last_ticket = request.env["helpdesk.ticket"].sudo().search(
            [("partner_id", "=", partner.id), ("portal_approver_id", "!=", False)],
            order="create_date desc", limit=1,
        )
        approver = last_ticket.portal_approver_id
        return approver if approver and approver in approvers else False

    def _resolve_approver(self, value, employee=None):
        """Approver for a posted id, only if it is on this employee's list."""
        try:
            approver_id = int(value or 0)
        except (TypeError, ValueError):
            return False
        if not approver_id:
            return False
        approvers = request.env["asset.portal.approver"]._portal_selectable(employee)
        return approvers.filtered(lambda a: a.id == approver_id) or False

    # ══════════════════════════════════════════════════════════════════════
    # Form context
    # ══════════════════════════════════════════════════════════════════════

    def _get_form_context(self, user, partner, mode="self", post=None, error=None, error_message=None):
        post = post or {}
        employee = self._get_employee(user)
        can_other = self._can_raise_for_others(employee)
        can_office = self._can_raise_for_office(employee)
        mode = self._effective_mode(employee, mode)
        beneficiary = self._get_beneficiary(post.get("beneficiary_id")) if mode == "other" else None
        subject = beneficiary or employee  # whose department / approvers

        Approver = request.env["asset.portal.approver"]
        if mode != "other" or beneficiary:
            approvers = Approver._portal_selectable(subject)
        else:
            approvers = Approver.browse()
        if post.get("portal_approver_id"):
            selected_approver_id = str(post.get("portal_approver_id"))
        else:
            last = self._last_approver(partner, approvers) if mode != "other" else False
            selected_approver_id = str(last.id) if last else ""

        # ── asset locations ──
        show_asset_section = self._asset_section_visible(employee, mode)
        scope_company = self._get_scope_company(user, employee, beneficiary, mode)
        allowed_location_ids = self._location_ids_for(user, employee, beneficiary, mode)
        locations = (self._top_locations(allowed_location_ids)
                     if show_asset_section else request.env["asset.location"])
        assets = (self._get_assets_for_user(scope_company.id if scope_company else None)
                  if show_asset_section else request.env["account.asset"])
        if self._office_branch_ids(employee, mode) is not None:
            assets = assets.filtered(lambda a: a.location_id.id in allowed_location_ids)
        asset_location_paths = {
            a.id: ",".join(str(i) for i in self._location_chain(a.location_id, locations).ids)
            for a in assets
        }
        initial_location = request.env["asset.location"]
        leaf_id = post.get("sublocation_id") or post.get("location_id")
        if leaf_id and str(leaf_id).isdigit():
            initial_location = initial_location.sudo().browse(int(leaf_id)).exists()
        initial_location_path = ",".join(
            str(i) for i in self._location_chain(initial_location, locations).ids
        )

        # ── property ──
        unit_scope = self._unit_scope(employee, beneficiary, mode)
        beneficiary_info = self._beneficiary_payload(beneficiary, unit_scope) if beneficiary else {}
        own_units = employee._asset_portal_occupied_units() if employee else request.env["property.details"]
        initial_unit = self._posted_unit(post, unit_scope)
        if not initial_unit and not post.get("location_type"):
            candidates = (beneficiary._asset_portal_occupied_units() if beneficiary
                          else own_units if mode == "self" else request.env["property.details"])
            if unit_scope is not None:
                candidates &= unit_scope
            initial_unit = candidates[:1]
        initial_property_path = ",".join(str(i) for i in [
            initial_unit.property_project_id.id or 0,
            initial_unit.subproject_id.id or 0,
            initial_unit.id,
        ]) if initial_unit else ""
        selected_property_asset_ids = ",".join(
            v for v in request.httprequest.form.getlist("property_asset_ids") if str(v).isdigit()
        ) if post else ""

        location_type = post.get("location_type")
        if location_type not in ("asset", "property"):
            location_type = "property" if (initial_unit or not show_asset_section) else "asset"
        if not show_asset_section:
            location_type = "property"

        return {
            "mode": mode,
            "can_raise_for_others": can_other,
            "can_raise_for_office": can_office,
            "office_departments": self._office_departments(employee) if mode == "office" else request.env["hr.department"],
            "selected_office_department_id": str(post.get("office_department_id") or ""),
            "employee": employee,
            "user_company": self._get_company(user, employee),
            "display_company_name": (
                self._portal_company(employee).name or self._get_company(user, employee).name
            ),
            "full_access": self._wide(employee, mode),
            "display_department_name": (employee._asset_portal_department_label() if employee else "") or "—",
            "portal_companies": request.env["asset.portal.company"]._asset_portal_selectable(),
            "beneficiary": beneficiary,
            "beneficiary_info": beneficiary_info,
            "beneficiary_accommodation_json": json.dumps(beneficiary_info.get("accommodation") or []),
            # locations
            "show_asset_section": show_asset_section,
            "restricted_units": unit_scope if unit_scope is not None else request.env["property.details"],
            "location_type": location_type,
            "locations": locations,
            "assets": assets,
            "asset_location_paths": asset_location_paths,
            "initial_location_path": initial_location_path,
            "initial_property_path": initial_property_path,
            "selected_property_asset_ids": selected_property_asset_ids,
            # request
            "job_categories": request.env["helpdesk.job.category"].sudo().search(
                request.env["helpdesk.job.category"]._asset_portal_domain(
                    self._is_commercial_maintenance(employee)),
                order="sequence, name"),
            "approvers": approvers,
            "selected_approver_id": selected_approver_id,
            "page_name": "new_ticket",
            "error": error or {},
            "error_message": error_message or [],
            "post": post,
        }

    # ══════════════════════════════════════════════════════════════════════
    # GET
    # ══════════════════════════════════════════════════════════════════════

    @http.route("/my/tickets/new", auth="user", website=True, methods=["GET"])
    def portal_new_ticket(self, mode="self", **kwargs):
        user = request.env.user
        employee = self._get_employee(user)
        if not employee:
            return request.redirect("/my/employee/link?redirect=/my/tickets/new")
        # Department / designation come from the legacy HR system: refresh
        # them when the last sync is older than a day (best effort).
        employee._asset_portal_refresh_from_legacy(max_age_hours=24)
        ctx = self._get_form_context(user, user.partner_id, mode=mode)
        return request.render("asset_management.portal_helpdesk_ticket_form", ctx)

    def _get_helpdesk_team(self, company):
        Team = request.env["helpdesk.team"].sudo()
        team = Team.search([("company_id", "=", company.id)], limit=1)
        if not team:
            team = Team.search([("company_id", "=", False)], limit=1)
        return team

    def _align_partner_company(self, partner, team):
        """Helpdesk refuses a customer of another company than the ticket's."""
        ticket_company = team.company_id
        if partner.company_id and ticket_company and partner.company_id != ticket_company:
            _logger.info(
                "Portal ticket: clearing company %s on contact %s (ticket company %s).",
                partner.company_id.name, partner.display_name, ticket_company.name,
            )
            partner.sudo().company_id = False

    # ══════════════════════════════════════════════════════════════════════
    # POST
    # ══════════════════════════════════════════════════════════════════════

    @http.route("/my/tickets/new", auth="user", website=True, methods=["POST"], csrf=True)
    def portal_new_ticket_submit(self, **post):
        user = request.env.user
        partner = user.partner_id
        employee = self._get_employee(user)
        if not employee:
            return request.redirect("/my/employee/link?redirect=/my/tickets/new")

        mode = self._effective_mode(employee, post.get("mode"))
        errors, error_message = {}, []

        beneficiary = request.env["hr.employee"]
        if mode == "other":
            beneficiary = self._get_beneficiary(post.get("beneficiary_id"))
            if not beneficiary:
                errors["beneficiary"] = True
                error_message.append(_("Look up the employee you are raising this request for."))
            elif beneficiary in employee._asset_portal_twins():
                errors["beneficiary"] = True
                error_message.append(_("Use the 'For Myself' tab for your own requests."))
            elif not self._beneficiary_allowed(employee, beneficiary):
                errors["beneficiary"] = True
                error_message.append(_("You can only raise requests for employees of your department."))
        subject = beneficiary or employee

        if not post.get("name", "").strip():
            errors["name"] = True
            error_message.append(_("Subject is required."))
        if not post.get("description", "").strip():
            errors["description"] = True
            error_message.append(_("Description is required."))
        category = request.env["helpdesk.job.category"].sudo().browse(
            int(post["job_category_id"]) if str(post.get("job_category_id", "")).isdigit() else []
        ).exists()
        if not category:
            errors["job_category_id"] = True
            error_message.append(_("Job Category is required."))
        elif category.cm_only and not self._is_commercial_maintenance(employee):
            errors["job_category_id"] = True
            error_message.append(_("This job category is not available to you."))

        approver = self._resolve_approver(post.get("portal_approver_id"), subject) if (
            mode != "other" or beneficiary) else False
        if (mode != "other" or beneficiary) and not approver and \
                request.env["asset.portal.approver"]._portal_selectable(subject):
            errors["portal_approver_id"] = True
            error_message.append(_("Please select an approver from the list."))

        # ── location (or department, on "For Office") ──
        show_asset_section = self._asset_section_visible(employee, mode)
        location_type = post.get("location_type")
        if location_type not in ("asset", "property") or not show_asset_section:
            location_type = "asset" if show_asset_section and location_type != "property" else "property"

        unit_scope = self._unit_scope(employee, beneficiary or None, mode)
        unit = request.env["property.details"]
        property_assets = request.env["property.unit.asset"]
        top_location = leaf_location = request.env["asset.location"]
        asset = request.env["account.asset"]
        department = subject._asset_portal_hr_department()
        if mode == "office":
            # Office requests: the department to bill + where the work is.
            department = self._posted_office_department(post, employee)
            if not department:
                errors["office_department_id"] = True
                error_message.append(_("Please select the department."))
        if location_type == "property":
            unit = self._posted_unit(post, unit_scope)
            if not unit:
                errors["property_id"] = True
                error_message.append(_("Please select the unit / property."))
            property_assets = self._posted_property_assets(unit)
        else:
            asset_scope = self._get_scope_company(user, employee, beneficiary or None, mode)
            allowed_locations = self._location_ids_for(user, employee, beneficiary or None, mode)
            top_location, leaf_location = self._posted_locations(post, allowed_locations)
            asset = self._posted_asset(post, asset_scope)
            if asset and allowed_locations is not None and self._office_branch_ids(employee, mode) is not None \
                    and asset.location_id.id not in allowed_locations:
                asset = request.env["account.asset"]
            if post.get("asset_id") and not asset:
                errors["asset_id"] = True
                error_message.append(_("The selected equipment is not available to you."))
            if mode == "office" and not top_location and not asset:
                errors["location_id"] = True
                error_message.append(_("Please select the location."))

        if errors:
            ctx = self._get_form_context(user, partner, mode=mode, post=post,
                                         error=errors, error_message=error_message)
            return request.render("asset_management.portal_helpdesk_ticket_form", ctx)

        # ── build the ticket ──
        company = self._get_company(user, subject)
        team = self._get_helpdesk_team(company)
        self._align_partner_company(partner, team)

        priority = post.get("priority", "0")
        if priority not in PRIORITY_LABELS:
            priority = "0"

        if location_type == "property":
            location_display = " / ".join(
                p for p in [unit.property_project_id.name, unit.subproject_id.name, unit.name] if p)
        else:
            leaf = leaf_location or top_location or asset.location_id
            location_display = " / ".join(
                self._location_chain(leaf, self._top_locations()).mapped("name")) or (leaf.name or "")
        if post.get("building", "").strip():
            location_display = f"{location_display} — {post['building'].strip()}" if location_display \
                else post["building"].strip()

        ticket_vals = {
            "name": post["name"].strip(),
            "description": post.get("description", "").strip(),
            "team_id": team.id,
            "partner_id": partner.id,
            "priority": priority,
            "portal_location_type": location_type,
            "portal_location_display": location_display or False,
            "portal_requested_by_id": employee.id,
            "portal_beneficiary_id": beneficiary.id or False,
            "portal_on_behalf": bool(beneficiary),
            "portal_request_type": mode,
            "asset_department_id": department.id or False,
        }
        if asset:
            ticket_vals["asset_id"] = asset.id
        if unit:
            ticket_vals["property_id"] = unit.id
            ticket_vals["property_asset_ids"] = [(6, 0, property_assets.ids)]
        if approver:
            ticket_vals["portal_approver_id"] = approver.id

        # create() routes to the approver (or the beneficiary's / requester's
        # line manager), moves to "Waiting Manager Approval" and emails them.
        ticket = request.env["helpdesk.ticket"].sudo().create(ticket_vals)

        dept_code, dept_name = subject._asset_legacy_department()
        line_vals = {
            "ticket_id": ticket.id,
            "company_id": company.id,
            "department_id": department.id or False,
            "dept_code": (department.code if mode == "office" else dept_code) or False,
            "dept_name": (department.name if mode == "office" else dept_name) or False,
            "location_type": location_type,
            "request_type": mode,
            "requested_by_id": employee.id,
            "beneficiary_id": beneficiary.id or False,
            "job_category_id": category.id,
            "approver_id": ticket.manager_id.id or False,
        }
        if post.get("building", "").strip():
            line_vals["building"] = post["building"].strip()
        if location_type == "property":
            line_vals.update({
                "property_id": unit.id,
                "property_project_id": unit.property_project_id.id or False,
                "property_subproject_id": unit.subproject_id.id or False,
                "property_asset_ids": [(6, 0, property_assets.ids)],
            })
        elif location_type == "asset":
            line_vals.update({
                "location_id": top_location.id or False,
                "sublocation_id": leaf_location.id or False,
                "asset_id": asset.id or False,
            })
        request.env["helpdesk.portal.ticket.line"].sudo().create(line_vals)

        # The colleague gets the updates too.
        if beneficiary and beneficiary.work_contact_id:
            ticket.message_subscribe(partner_ids=beneficiary.work_contact_id.ids)

        ticket.message_post(
            body=_(
                "Ticket submitted via portal.<br/>"
                "<b>Requested For:</b> %(beneficiary)s<br/>"
                "<b>Department:</b> %(dept)s<br/>"
                "<b>Job Category:</b> %(cat)s<br/>"
                "<b>Location:</b> %(loc)s<br/>"
                "<b>Asset / Equipment:</b> %(asset)s<br/>"
                "<b>Priority:</b> %(priority)s<br/>"
                "<b>Approver:</b> %(approver)s",
                beneficiary=(f"{beneficiary.name} ({beneficiary.employee_code or ''}) — raised by {employee.name}"
                             if beneficiary else
                             f"Office — raised by {employee.name}" if mode == "office" else employee.name),
                dept=department._asset_portal_label() if department else "—",
                cat=category.name,
                loc=location_display or "—",
                asset=", ".join((asset | property_assets).mapped("name")) if (asset or property_assets) else "—",
                priority=PRIORITY_LABELS[priority],
                approver=ticket._approver_display_name(),
            ),
            subtype_xmlid="mail.mt_note",
        )
        return request.redirect(f"/my/tickets/submitted?ticket_id={ticket.id}")

    # ══════════════════════════════════════════════════════════════════════
    # My Service Requests
    # ══════════════════════════════════════════════════════════════════════

    REQUEST_FILTERS = {
        "all": ("All", []),
        "pending": ("Waiting Approval", [("manager_approval_state", "=", "waiting_manager_approval")]),
        "open": ("In Progress", [("manager_approval_state", "!=", "waiting_manager_approval"),
                                 ("manager_approval_state", "!=", "denied"),
                                 ("stage_id.fold", "=", False)]),
        "closed": ("Closed / Denied", ["|", ("stage_id.fold", "=", True),
                                       ("manager_approval_state", "=", "denied")]),
    }

    def _my_service_requests(self, user, extra_domain=None):
        """Read with sudo on purpose: Helpdesk's own portal only shows tickets
        the user follows on portal-visible teams."""
        Ticket = request.env["helpdesk.ticket"].sudo()
        return Ticket.search(
            Ticket._asset_portal_my_requests_domain(user) + (extra_domain or []),
            order="create_date desc",
        )

    @http.route("/my/service-requests", auth="user", website=True)
    def portal_my_service_requests(self, filterby="all", **kwargs):
        if filterby not in self.REQUEST_FILTERS:
            filterby = "all"
        tickets = self._my_service_requests(request.env.user, self.REQUEST_FILTERS[filterby][1])
        return request.render("asset_management.portal_my_service_requests", {
            "tickets": tickets,
            "last_updates": {t.id: t._asset_portal_last_update() for t in tickets},
            "filterby": filterby,
            "filters": [(k, v[0]) for k, v in self.REQUEST_FILTERS.items()],
            "page_name": "service_requests",
        })

    @http.route("/my/service-requests/<int:ticket_id>", auth="user", website=True)
    def portal_my_service_request(self, ticket_id, **kwargs):
        ticket = self._my_service_requests(request.env.user, [("id", "=", ticket_id)])
        if not ticket:
            return request.redirect("/my/service-requests")
        return request.render("asset_management.portal_my_service_request", {
            "ticket": ticket,
            "line": ticket.portal_line_ids[:1],
            "updates": ticket._asset_portal_updates(),
            "page_name": "service_requests",
        })

    @http.route("/my/tickets/submitted", auth="user", website=True)
    def portal_ticket_submitted(self, ticket_id=None, **kwargs):
        ticket = request.env["helpdesk.ticket"]
        if ticket_id and str(ticket_id).isdigit():
            ticket = self._my_service_requests(request.env.user, [("id", "=", int(ticket_id))])
        return request.render("asset_management.portal_helpdesk_ticket_submitted", {"ticket": ticket})

    # ══════════════════════════════════════════════════════════════════════
    # AJAX
    # ══════════════════════════════════════════════════════════════════════

    @http.route("/my/tickets/sublocations", auth="user", type="json", methods=["POST"])
    def sublocations(self, parent_id=None, beneficiary_id=None, mode=None, **kwargs):
        """Children of a location, or the top level when parent_id is empty."""
        user = request.env.user
        employee, _beneficiary, _units = self._scope_for_request(user, beneficiary_id, mode)
        if not self._asset_section_visible(employee, self._effective_mode(employee, mode)):
            return []
        allowed, tops = self._user_location_scope(user, beneficiary_id, mode)
        if not parent_id:
            locs = tops
        else:
            domain = [("parent_id", "=", int(parent_id))]
            if allowed is not None:
                domain.append(("id", "in", list(allowed)))
            locs = request.env["asset.location"].sudo().search(domain, order="name")
        return [{
            "id": l.id,
            "name": l.name,
            "has_children": bool(l.child_ids if allowed is None
                                 else l.child_ids.filtered(lambda c: c.id in allowed)),
        } for l in locs]

    def _assets_payload(self, assets, tops=None):
        tops = tops if tops is not None else self._user_top_locations()
        payload = []
        for a in assets:
            chain = self._location_chain(a.location_id, tops)
            payload.append({
                "id": a.id,
                "name": a.name,
                "location_id": a.location_id.id or False,
                "location_name": " / ".join(chain.mapped("name")) or a.location_id.name or "",
                "location_path": ",".join(str(i) for i in chain.ids),
            })
        return payload

    @http.route("/my/tickets/assets_by_location", auth="user", type="json", methods=["POST"])
    def assets_by_location(self, location_id=None, sublocation_id=None, beneficiary_id=None,
                           mode=None, **kwargs):
        """Assets at the deepest selected location and below it, limited to
        the company of the person the request is for (unless "See All")."""
        user = request.env.user
        employee, beneficiary, _scope = self._scope_for_request(user, beneficiary_id, mode)
        mode = self._effective_mode(employee, mode)
        if not self._asset_section_visible(employee, mode):
            return []
        scope_company = self._get_scope_company(user, employee, beneficiary, mode)
        domain = self._asset_domain(scope_company.id if scope_company else None)
        leaf_id = sublocation_id or location_id
        if leaf_id:
            domain.append(("location_id", "child_of", int(leaf_id)))
        allowed = self._location_ids_for(user, employee, beneficiary, mode)
        if self._office_branch_ids(employee, mode) is not None:
            domain.append(("location_id", "in", list(allowed)))
        assets = request.env["account.asset"].sudo().search(domain, order="name asc")
        return self._assets_payload(assets, self._top_locations(allowed))

    # ── Property cascade: Compound > Building > Unit > Unit assets ───────

    @http.route("/my/tickets/property/compounds", auth="user", type="json", methods=["POST"])
    def property_compounds(self, beneficiary_id=None, mode=None, **kwargs):
        _employee, _beneficiary, scope = self._scope_for_request(request.env.user, beneficiary_id, mode)
        Unit = request.env["property.details"].sudo()
        groups = Unit._read_group(self._unit_domain(scope), ["property_project_id"])
        compounds = [g for (g,) in groups if g]
        result = [{"id": c.id, "name": c.name} for c in sorted(compounds, key=lambda c: c.name or "")]
        if any(not g for (g,) in groups):
            result.append({"id": 0, "name": _("Other Units")})
        return result

    @http.route("/my/tickets/property/buildings", auth="user", type="json", methods=["POST"])
    def property_buildings(self, compound_id=0, beneficiary_id=None, mode=None, **kwargs):
        _employee, _beneficiary, scope = self._scope_for_request(request.env.user, beneficiary_id, mode)
        domain = self._unit_domain(scope) + [("property_project_id", "=", int(compound_id or 0) or False)]
        groups = request.env["property.details"].sudo()._read_group(domain, ["subproject_id"])
        buildings = sorted((g for (g,) in groups if g), key=lambda b: b.name or "")
        return {
            "buildings": [{"id": b.id, "name": b.name} for b in buildings],
            # units straight under the compound (villas, no building)
            "has_direct_units": any(not g for (g,) in groups),
        }

    @http.route("/my/tickets/property/units", auth="user", type="json", methods=["POST"])
    def property_units(self, compound_id=0, building_id=0, beneficiary_id=None, mode=None, **kwargs):
        employee, beneficiary, scope = self._scope_for_request(request.env.user, beneficiary_id, mode)
        domain = self._unit_domain(scope) + [
            ("property_project_id", "=", int(compound_id or 0) or False),
            ("subproject_id", "=", int(building_id or 0) or False),
        ]
        units = request.env["property.details"].sudo().search(domain, order="name")
        mine = employee._asset_portal_occupied_units() if employee else units.browse()
        theirs = beneficiary._asset_portal_occupied_units() if beneficiary else units.browse()
        result = []
        for u in units:
            name = self._unit_label(u)
            if u in theirs:
                name += " — " + _("their accommodation")
            elif u in mine:
                name += " — " + _("your accommodation")
            result.append({"id": u.id, "name": name})
        return result

    @http.route("/my/tickets/property/assets", auth="user", type="json", methods=["POST"])
    def property_unit_assets(self, property_id=None, beneficiary_id=None, mode=None, **kwargs):
        _employee, _beneficiary, scope = self._scope_for_request(request.env.user, beneficiary_id, mode)
        unit = self._posted_unit({"property_id": property_id}, scope)
        if not unit:
            return []
        assets = request.env["property.unit.asset"].sudo().search([("property_id", "=", unit.id)])
        return [{
            "id": a.id,
            "name": a.name,
            "category": a.category_id.name or "",
            "serial": a.serial_no or "",
            "brand": " ".join(p for p in [a.brand, a.model_no] if p),
            "condition": dict(a._fields["condition"].selection).get(a.condition, ""),
        } for a in assets]

    # ── "For Someone Else": employee lookup ──────────────────────────────

    @http.route("/my/tickets/lookup_employee", auth="user", type="json", methods=["POST"])
    def lookup_employee(self, portal_company_id=None, employee_code=None, **kwargs):
        user = request.env.user
        employee = self._get_employee(user)
        if not self._can_raise_for_others(employee):
            return {"error": _("You cannot raise requests for other employees.")}
        try:
            company_id = int(portal_company_id or 0)
        except (TypeError, ValueError):
            company_id = 0
        portal_company = request.env["asset.portal.company"]._asset_portal_selectable().filtered(
            lambda c: c.id == company_id)
        try:
            beneficiary = request.env["hr.employee"].sudo()._asset_portal_fetch_employee(
                portal_company, employee_code)
        except UserError as e:
            return {"error": e.args[0]}
        if beneficiary in employee._asset_portal_twins():
            return {"error": _("That is your own code — use the 'For Myself' tab.")}
        if not self._beneficiary_allowed(employee, beneficiary):
            return {"error": _("You can only raise requests for employees of your department.")}
        self._remember_beneficiary(beneficiary)
        scope = self._unit_scope(employee, beneficiary, "other")
        return {"employee": self._beneficiary_payload(beneficiary, scope)}
