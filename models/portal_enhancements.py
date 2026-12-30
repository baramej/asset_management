# -*- coding: utf-8 -*-
"""Portal / FM enhancements (Bahwan Group).

1. "For Someone Else": accommodation details of the looked-up employee
   (running occupy.details / tenancy.details from rental_management).
2. Flats under a Move In / Move Out inspection ticket are locked: no new
   occupy / rent contract can be created or activated on them, and the flat
   form shows its FM status (under inspection / under maintenance).
3. Requester-facing notes: "Note to Requester" on the ticket plus every
   public message ("Send message") of the FM team, shown on the portal.
"""
from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import html2plaintext
from odoo.tools.misc import format_date

# Inspection tickets stop locking the flat once they reach one of these
# stages (besides any folded stage: Solved / Closed / Cancelled).
FM_LOCK_RELEASE_STAGES = ("inspection complete",)


# ══════════════════════════════════════════════════════════════════════════
# 1. Accommodation of an employee
# ══════════════════════════════════════════════════════════════════════════
class HrEmployeeAccommodation(models.Model):
    _inherit = "hr.employee"

    @staticmethod
    def _asset_unit_payload(unit):
        sale_lease = dict(unit._fields["sale_lease"].selection).get(unit.sale_lease, "")
        return {
            "unit_id": unit.id,
            "compound_id": unit.property_project_id.id or 0,
            "building_id": unit.subproject_id.id or 0,
            "compound": unit.property_project_id.name or "",
            "building": unit.subproject_id.name or "",
            "unit": f"{unit.name} [{unit.property_seq}]" if unit.property_seq else (unit.name or ""),
            "accommodation_type": sale_lease,
            "fm_status": dict(unit._fields["fm_status"].selection).get(unit.fm_status, "")
            if unit.fm_status and unit.fm_status != "free" else "",
        }

    def _asset_portal_accommodation_details(self):
        """Running accommodation (occupy) and rent (tenancy) contracts of this
        employee - all records of the same person included."""
        self.ensure_one()
        people = self._asset_portal_twins()
        partners = people.mapped("work_contact_id") | people.mapped("user_id.partner_id")
        result = []

        if "occupy.details" in self.env:
            occupancies = self.env["occupy.details"].sudo().search([
                ("state", "=", "running"),
                "|", ("employee_id", "in", people.ids), ("occupant_id", "in", partners.ids),
            ], order="start_date desc")
            for occ in occupancies:
                vals = self._asset_unit_payload(occ.property_id)
                vals.update({
                    "kind": "occupy",
                    "kind_label": _("Staff Accommodation"),
                    "reference": occ.occupy_seq or "",
                    "bed": occ.bed_id.display_name or "",
                    "start_date": format_date(self.env, occ.start_date) if occ.start_date else "",
                    "end_date": format_date(self.env, occ.expected_end_date) if occ.expected_end_date else "",
                })
                result.append(vals)

        if "tenancy.details" in self.env and partners:
            tenancies = self.env["tenancy.details"].sudo().search([
                ("contract_type", "=", "running_contract"),
                ("tenancy_id", "in", partners.ids),
            ], order="start_date desc")
            for ten in tenancies:
                vals = self._asset_unit_payload(ten.property_id)
                vals.update({
                    "kind": "tenancy",
                    "kind_label": _("Rent Contract"),
                    "reference": ten.tenancy_seq or "",
                    "bed": "",
                    "start_date": format_date(self.env, ten.start_date) if ten.start_date else "",
                    "end_date": format_date(self.env, ten.end_date) if ten.end_date else "",
                })
                result.append(vals)
        return result


# ══════════════════════════════════════════════════════════════════════════
# 2. FM status / inspection lock on the flat
# ══════════════════════════════════════════════════════════════════════════
class HelpdeskTicketFmLock(models.Model):
    _inherit = "helpdesk.ticket"

    def _asset_fm_is_open(self):
        """Ticket still being worked on (not closed / cancelled / denied)."""
        self.ensure_one()
        return bool(
            self.stage_id
            and not self.stage_id.fold
            and self.manager_approval_state != "denied"
        )

    def _asset_fm_locks_unit(self):
        """Open Move In / Move Out inspection ticket: the flat is locked."""
        self.ensure_one()
        return bool(
            self.inspection_type
            and self._asset_fm_is_open()
            and (self.stage_id.name or "").strip().lower() not in FM_LOCK_RELEASE_STAGES
        )


class PropertyDetailsFmStatus(models.Model):
    _inherit = "property.details"

    fm_ticket_ids = fields.One2many(
        "helpdesk.ticket", "property_id", string="Service Tickets")
    fm_status = fields.Selection(
        [("free", "No Open Ticket"),
         ("maintenance", "Under Maintenance"),
         ("inspection", "Under Inspection")],
        string="FM Status", compute="_compute_fm_status", store=True, default="free",
        help="Under Inspection: an open Move In / Move Out inspection ticket - "
             "the unit cannot be occupied or rented until it is completed.\n"
             "Under Maintenance: other open service tickets on this unit.",
    )
    fm_locked = fields.Boolean(
        string="Locked by Inspection", compute="_compute_fm_status", store=True)
    fm_lock_ticket_id = fields.Many2one(
        "helpdesk.ticket", string="Inspection Ticket",
        compute="_compute_fm_status", store=True)
    fm_open_ticket_count = fields.Integer(
        string="Open Tickets", compute="_compute_fm_status", store=True)
    fm_open_ticket_ids = fields.Many2many(
        "helpdesk.ticket", string="Open Service Tickets",
        compute="_compute_fm_open_ticket_ids")
    fm_status_info = fields.Char(
        string="FM Status Details", compute="_compute_fm_open_ticket_ids")

    @api.depends(
        "fm_ticket_ids",
        "fm_ticket_ids.stage_id",
        "fm_ticket_ids.stage_id.fold",
        "fm_ticket_ids.stage_id.name",
        "fm_ticket_ids.inspection_type",
        "fm_ticket_ids.manager_approval_state",
    )
    def _compute_fm_status(self):
        for unit in self:
            tickets = unit.sudo().fm_ticket_ids
            open_tickets = tickets.filtered(lambda t: t._asset_fm_is_open())
            locking = open_tickets.filtered(lambda t: t._asset_fm_locks_unit()).sorted("create_date", reverse=True)
            unit.fm_open_ticket_count = len(open_tickets)
            unit.fm_lock_ticket_id = locking[:1].id or False
            unit.fm_locked = bool(locking)
            unit.fm_status = "inspection" if locking else ("maintenance" if open_tickets else "free")

    def _compute_fm_open_ticket_ids(self):
        for unit in self:
            open_tickets = unit.sudo().fm_ticket_ids.filtered(lambda t: t._asset_fm_is_open())
            unit.fm_open_ticket_ids = open_tickets
            ticket = unit.fm_lock_ticket_id or open_tickets.sorted("create_date", reverse=True)[:1]
            if not ticket:
                unit.fm_status_info = False
                continue
            kind = (dict(ticket._fields["inspection_type"].selection).get(ticket.inspection_type)
                    if ticket.inspection_type else _("Maintenance"))
            unit.fm_status_info = _(
                "%(kind)s - ticket #%(id)s %(name)s (%(stage)s, since %(date)s)",
                kind=kind, id=ticket.id, name=ticket.name or "",
                stage=ticket.stage_id.name or "",
                date=format_date(self.env, ticket.create_date),
            )

    def _asset_fm_check_not_locked(self, action=None):
        """Raise when one of these units is under a Move In / Move Out
        inspection. Context key asset_fm_lock_bypass skips the check."""
        if self.env.context.get("asset_fm_lock_bypass"):
            return
        for unit in self.sudo():
            if not unit.fm_locked:
                continue
            ticket = unit.fm_lock_ticket_id
            raise UserError(_(
                "Unit %(unit)s is under %(type)s inspection (ticket #%(id)s - %(stage)s).\n"
                "It cannot be %(action)s until the inspection is completed or the ticket is closed.",
                unit=unit.display_name,
                type=dict(ticket._fields["inspection_type"].selection).get(ticket.inspection_type, ""),
                id=ticket.id,
                stage=ticket.stage_id.name or "",
                action=action or _("occupied or rented"),
            ))

    def action_view_fm_tickets(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Service Tickets - %s", self.display_name),
            "res_model": "helpdesk.ticket",
            "view_mode": "list,form",
            "domain": [("property_id", "=", self.id)],
            "context": {"create": False},
        }

    # Buttons of rental_management that put someone in the flat.
    def action_occupy_wizard(self):
        self._asset_fm_check_not_locked(_("occupied"))
        return super().action_occupy_wizard()


class OccupyDetailsFmLock(models.Model):
    _inherit = "occupy.details"

    @api.model_create_multi
    def create(self, vals_list):
        unit_ids = [v["property_id"] for v in vals_list if v.get("property_id")]
        self.env["property.details"].browse(unit_ids)._asset_fm_check_not_locked(_("occupied"))
        return super().create(vals_list)

    def write(self, vals):
        if vals.get("property_id"):
            self.env["property.details"].browse(vals["property_id"])._asset_fm_check_not_locked(_("occupied"))
        if vals.get("state") == "running":
            self.filtered(lambda r: r.state != "running").mapped("property_id")._asset_fm_check_not_locked(
                _("occupied"))
        return super().write(vals)


class TenancyDetailsFmLock(models.Model):
    _inherit = "tenancy.details"

    @api.model_create_multi
    def create(self, vals_list):
        unit_ids = [v["property_id"] for v in vals_list if v.get("property_id")]
        self.env["property.details"].browse(unit_ids)._asset_fm_check_not_locked(_("rented"))
        return super().create(vals_list)

    def write(self, vals):
        if vals.get("property_id"):
            self.env["property.details"].browse(vals["property_id"])._asset_fm_check_not_locked(_("rented"))
        if vals.get("contract_type") == "running_contract":
            self.filtered(lambda r: r.contract_type != "running_contract").mapped(
                "property_id")._asset_fm_check_not_locked(_("rented"))
        return super().write(vals)


# ══════════════════════════════════════════════════════════════════════════
# 3. Notes for the requester on the portal
# ══════════════════════════════════════════════════════════════════════════
class HelpdeskTicketPortalUpdates(models.Model):
    _inherit = "helpdesk.ticket"

    portal_status_reason = fields.Text(
        string="Note to Requester", tracking=True,
        help="Shown to the requester on the portal (My Service Requests) next to "
             "the status: why the request was cancelled, put on hold, accepted ...",
    )

    def _asset_portal_outsource_status(self):
        """Outsourced job step shown to the requester on the portal
        (Awaiting Quotation from P&C, Awaiting Audit Approval ...)."""
        self.ensure_one()
        job = self.sudo().maintenance_task_id.job_order_id
        if not job or job.state != "waiting_outsource" or not job.outsource_stage:
            return ""
        selection = job._fields["outsource_stage"]._description_selection(self.env)
        return dict(selection).get(job.outsource_stage, "")

    def action_manager_deny(self, reason=""):
        res = super().action_manager_deny(reason=reason)
        if reason:
            self.sudo().portal_status_reason = _("Not approved by %(name)s: %(reason)s",
                                                 name=self._approver_display_name(), reason=reason)
        return res

    def _asset_portal_updates(self, limit=None):
        """Public messages of the ticket ("Send message" in the chatter, and
        e-mail replies). Internal notes and tracking are never shown."""
        self.ensure_one()
        subtype = self.env.ref("mail.mt_comment", raise_if_not_found=False)
        if not subtype:
            return self.env["mail.message"]
        return self.env["mail.message"].sudo().search([
            ("model", "=", self._name),
            ("res_id", "=", self.id),
            ("message_type", "in", ("comment", "email")),
            ("subtype_id", "=", subtype.id),
            ("is_internal", "=", False),
        ], order="date desc, id desc", limit=limit)

    def _asset_portal_last_update(self):
        """{'text', 'author', 'date'} shown under the status in the list."""
        self.ensure_one()
        if self.portal_status_reason:
            return {"text": self.portal_status_reason, "author": "", "date": False}
        message = self._asset_portal_updates(limit=1)
        if not message:
            return {}
        text = " ".join(html2plaintext(message.body or "").split())
        return {
            "text": text[:160] + ("…" if len(text) > 160 else ""),
            "author": message.author_id.name or message.email_from or "",
            "date": message.date,
        }
