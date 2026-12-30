# -*- coding: utf-8 -*-
"""Team-restricted updates.

Once a ticket / maintenance task / job order is assigned to a Maintenance
Team, only that team (members, team leader, and the technicians assigned to
the task) may update it: issue materials, create the job order, start, end,
approve ... Other supervisors can still open and read it.

Always allowed: Asset Manager, Ticket Supervisor and Storekeeper (authority
over every team), portal flows and automated jobs (run as superuser), and
code that passes the context key ``asset_skip_team_check`` (the Schedule
Task wizard, which assigns the team in the first place).
"""
from odoo import _, api, models
from odoo.exceptions import AccessError

PRIVILEGED_GROUPS = (
    "asset_management.group_asset_manager",
    "asset_management.group_asset_ticket_manager",
    "asset_management.group_asset_storekeeper",
)
# Writes that only touch chatter / activities never need a team check.
IGNORED_PREFIXES = ("message_", "activity_", "website_message", "rating_")
IGNORED_FIELDS = {"__last_update", "write_date", "write_uid"}


def _team_check_needed(env, vals=None):
    if env.su or env.context.get("asset_skip_team_check"):
        return False
    user = env.user
    if not user._is_internal():
        return False
    if any(user.has_group(group) for group in PRIVILEGED_GROUPS):
        return False
    if vals is not None and all(
            key in IGNORED_FIELDS or key.startswith(IGNORED_PREFIXES) for key in vals):
        return False
    return True


def _check_team(records, what):
    """Raise unless the user belongs to each record's team."""
    env = records.env
    my_employees = env.user.sudo().employee_ids
    for rec in records.sudo():
        team, people = rec._asset_team_and_people()
        if not team:
            continue
        allowed = team.member_ids | team.team_leader_id | people
        if not (my_employees & allowed):
            raise AccessError(_(
                "%(what)s %(name)s is assigned to the maintenance team \"%(team)s\". "
                "Only members of that team (or an Asset Manager, Ticket Supervisor or "
                "Storekeeper) can update it.",
                what=what, name=rec.display_name, team=team.name,
            ))


class AssetMaintenanceTaskTeamAccess(models.Model):
    _inherit = "asset.maintenance.task"

    def _asset_team_and_people(self):
        self.ensure_one()
        return self.maintenance_team_id, self.assigned_user_id | self.responsible_employee_id

    def write(self, vals):
        if _team_check_needed(self.env, vals):
            _check_team(self, _("Maintenance task"))
        return super().write(vals)


class AssetJobOrderTeamAccess(models.Model):
    _inherit = "asset.job.order"

    def _asset_team_and_people(self):
        self.ensure_one()
        task = self.maintenance_task_id
        team = self.maintenance_team_id or task.maintenance_team_id
        return team, self.assigned_user_id | task.assigned_user_id | task.responsible_employee_id

    @api.model_create_multi
    def create(self, vals_list):
        if _team_check_needed(self.env):
            tasks = self.env["asset.maintenance.task"].browse(
                [v["maintenance_task_id"] for v in vals_list if v.get("maintenance_task_id")])
            _check_team(tasks, _("Maintenance task"))
        return super().create(vals_list)

    def write(self, vals):
        if _team_check_needed(self.env, vals):
            _check_team(self, _("Job order"))
        return super().write(vals)


class AssetJobMaterialLineTeamAccess(models.Model):
    _inherit = "asset.job.finding.material.line"

    @api.model_create_multi
    def create(self, vals_list):
        if _team_check_needed(self.env):
            jobs = self.env["asset.job.order"].browse(
                [v["job_order_id"] for v in vals_list if v.get("job_order_id")])
            _check_team(jobs, _("Job order"))
        return super().create(vals_list)

    def write(self, vals):
        if _team_check_needed(self.env, vals):
            _check_team(self.mapped("job_order_id"), _("Job order"))
        return super().write(vals)


class HelpdeskTicketTeamAccess(models.Model):
    _inherit = "helpdesk.ticket"

    def _asset_team_and_people(self):
        self.ensure_one()
        task = self.maintenance_task_id
        return task.maintenance_team_id, task.assigned_user_id | task.responsible_employee_id

    def write(self, vals):
        if _team_check_needed(self.env, vals):
            _check_team(self, _("Ticket"))
        return super().write(vals)
