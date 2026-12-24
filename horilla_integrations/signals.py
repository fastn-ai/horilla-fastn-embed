"""
Model hooks that record outbound events.

Each hook compares the row before and after the save, so an event is recorded
for a business moment (an employee archived, a leave approved), not for every
save. Recording never raises; see ``events.record``.
"""

import logging

from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from employee.models import Employee, EmployeeWorkInformation
from horilla_integrations import resources
from horilla_integrations.events import record

logger = logging.getLogger(__name__)

EMPLOYEE_FIELDS = ("employee_first_name", "employee_last_name", "email", "phone")
WORK_INFO_FIELDS = (
    "email",
    "department_id_id",
    "job_position_id_id",
    "reporting_manager_id_id",
    "date_joining",
    "company_id_id",
)
LEAVE_STATUS_EVENTS = {
    "approved": "leave_request.approved",
    "rejected": "leave_request.rejected",
    "cancelled": "leave_request.cancelled",
}


def _before(sender, instance, fields):
    """Remember the stored values of ``fields`` on the instance."""
    previous = None
    if instance.pk:
        previous = sender._base_manager.filter(pk=instance.pk).values(*fields).first()
    instance._integration_before = previous


def _changed(instance, fields):
    previous = getattr(instance, "_integration_before", None)
    if previous is None:
        return False
    return any(previous[f] != getattr(instance, f) for f in fields)


def _employee_event(event_type, employee):
    employee = (
        Employee._base_manager.select_related(
            "employee_work_info__company_id",
            "employee_work_info__department_id",
            "employee_work_info__job_position_id",
            "employee_work_info__reporting_manager_id",
        )
        .filter(pk=employee.pk)
        .first()
    )
    if employee is None:
        return
    record(
        event_type,
        resources.company_of_employee(employee),
        employee.pk,
        resources.employee_data(employee),
    )


@receiver(pre_save, sender=Employee)
def employee_pre_save(sender, instance, **kwargs):
    try:
        _before(sender, instance, EMPLOYEE_FIELDS + ("is_active",))
    except Exception:
        logger.exception("Integration hook failed (employee pre_save)")


@receiver(post_save, sender=Employee)
def employee_post_save(sender, instance, created, **kwargs):
    try:
        if created:
            # Work info, and with it the company, is written after the
            # employee row; employee.created is recorded from there.
            return
        previous = getattr(instance, "_integration_before", None)
        if previous is None:
            return
        if previous["is_active"] and not instance.is_active:
            _employee_event("employee.deactivated", instance)
        elif not previous["is_active"] and instance.is_active:
            _employee_event("employee.reactivated", instance)
        elif _changed(instance, EMPLOYEE_FIELDS):
            _employee_event("employee.updated", instance)
    except Exception:
        logger.exception("Integration hook failed (employee post_save)")


@receiver(pre_save, sender=EmployeeWorkInformation)
def work_info_pre_save(sender, instance, **kwargs):
    try:
        _before(sender, instance, WORK_INFO_FIELDS)
    except Exception:
        logger.exception("Integration hook failed (work info pre_save)")


@receiver(post_save, sender=EmployeeWorkInformation)
def work_info_post_save(sender, instance, created, **kwargs):
    try:
        if instance.employee_id_id is None:
            return
        previous = getattr(instance, "_integration_before", None)
        first_company = instance.company_id_id and (
            created or (previous is not None and previous["company_id_id"] is None)
        )
        if first_company:
            # The first moment the employee belongs to a company.
            _employee_event("employee.created", instance.employee_id)
        elif _changed(instance, WORK_INFO_FIELDS):
            _employee_event("employee.updated", instance.employee_id)
    except Exception:
        logger.exception("Integration hook failed (work info post_save)")


def _connect_leave():
    from leave.models import LeaveRequest

    def leave_pre_save(sender, instance, **kwargs):
        try:
            _before(sender, instance, ("status",))
        except Exception:
            logger.exception("Integration hook failed (leave pre_save)")

    def leave_post_save(sender, instance, created, **kwargs):
        try:
            if created:
                event_type = "leave_request.created"
            else:
                previous = getattr(instance, "_integration_before", None)
                if previous is None or previous["status"] == instance.status:
                    return
                event_type = LEAVE_STATUS_EVENTS.get(instance.status)
                if event_type is None:
                    return
            employee = instance.employee_id
            record(
                event_type,
                resources.company_of_employee(employee),
                instance.pk,
                resources.leave_request_data(instance),
            )
        except Exception:
            logger.exception("Integration hook failed (leave post_save)")

    pre_save.connect(leave_pre_save, sender=LeaveRequest, weak=False)
    post_save.connect(leave_post_save, sender=LeaveRequest, weak=False)


def _connect_recruitment():
    from recruitment.models import Candidate

    def candidate_pre_save(sender, instance, **kwargs):
        try:
            _before(sender, instance, ("hired",))
        except Exception:
            logger.exception("Integration hook failed (candidate pre_save)")

    def candidate_post_save(sender, instance, created, **kwargs):
        try:
            previous = getattr(instance, "_integration_before", None)
            was_hired = bool(previous and previous["hired"])
            if not instance.hired or was_hired:
                return
            company = getattr(instance.recruitment_id, "company_id", None)
            record(
                "candidate.hired",
                company,
                instance.pk,
                resources.candidate_data(instance),
            )
        except Exception:
            logger.exception("Integration hook failed (candidate post_save)")

    pre_save.connect(candidate_pre_save, sender=Candidate, weak=False)
    post_save.connect(candidate_post_save, sender=Candidate, weak=False)


def connect_optional():
    """Hook the apps that may not be installed."""
    from django.apps import apps

    if apps.is_installed("leave"):
        _connect_leave()
    if apps.is_installed("recruitment"):
        _connect_recruitment()
