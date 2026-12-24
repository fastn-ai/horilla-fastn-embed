"""
The event catalog and the outbox recorder.

Events only ever change additively: a new field is added to ``data``, never
renamed or removed. A breaking change would be a new ``version``.
"""

import logging

from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

_EMPLOYEE_SAMPLE = {
    "id": 42,
    "badge_id": "ACME-042",
    "first_name": "Jane",
    "last_name": "Doe",
    "personal_email": "jane@example.com",
    "work_email": "jane.doe@acme.test",
    "phone": "+15550100",
    "is_active": True,
    "department": {"id": 3, "name": "Engineering"},
    "job_position": {"id": 7, "name": "Software Engineer"},
    "reporting_manager_id": 12,
    "date_joining": "2027-01-04",
    "company_id": 1,
}
_LEAVE_SAMPLE = {
    "id": 310,
    "employee_id": 42,
    "leave_type": {"id": 1, "name": "Annual Leave"},
    "start_date": "2027-02-01",
    "start_date_breakdown": "full_day",
    "end_date": "2027-02-03",
    "end_date_breakdown": "full_day",
    "requested_days": 3.0,
    "status": "requested",
    "description": "Family trip",
    "created_at": "2027-01-10T09:30:00+00:00",
}
_CANDIDATE_SAMPLE = {
    "id": 88,
    "name": "Sam Lee",
    "email": "sam.lee@example.com",
    "mobile": "+15550111",
    "recruitment_id": 5,
    "job_position": {"id": 7, "name": "Software Engineer"},
    "stage": {"id": 19, "name": "Hired"},
    "hired": True,
    "joining_date": "2027-03-01",
    "converted_employee_id": None,
}

CATALOG = {
    "employee.created": {
        "object_type": "employee",
        "description": "An employee was added.",
        "sample": _EMPLOYEE_SAMPLE,
    },
    "employee.updated": {
        "object_type": "employee",
        "description": "An employee's name, email, phone, department, job "
        "position, manager or joining date changed.",
        "sample": _EMPLOYEE_SAMPLE,
    },
    "employee.deactivated": {
        "object_type": "employee",
        "description": "An employee was archived, including by offboarding.",
        "sample": {**_EMPLOYEE_SAMPLE, "is_active": False},
    },
    "employee.reactivated": {
        "object_type": "employee",
        "description": "An archived employee was made active again.",
        "sample": _EMPLOYEE_SAMPLE,
    },
    "leave_request.created": {
        "object_type": "leave_request",
        "description": "A leave request was submitted.",
        "sample": _LEAVE_SAMPLE,
    },
    "leave_request.approved": {
        "object_type": "leave_request",
        "description": "A leave request was approved.",
        "sample": {**_LEAVE_SAMPLE, "status": "approved"},
    },
    "leave_request.rejected": {
        "object_type": "leave_request",
        "description": "A leave request was rejected.",
        "sample": {**_LEAVE_SAMPLE, "status": "rejected"},
    },
    "leave_request.cancelled": {
        "object_type": "leave_request",
        "description": "An approved leave request was cancelled.",
        "sample": {**_LEAVE_SAMPLE, "status": "cancelled"},
    },
    "candidate.hired": {
        "object_type": "candidate",
        "description": "A candidate was marked as hired.",
        "sample": _CANDIDATE_SAMPLE,
    },
}

EVENT_VERSION = 1


def envelope(event):
    """The JSON body delivered for ``event``."""
    return {
        "id": str(event.id),
        "type": event.event_type,
        "version": event.version,
        "timestamp": event.created_at.isoformat(),
        "company": {"id": event.company_id_id, "name": event.company_id.company},
        "data": event.payload,
    }


def catalog():
    return [
        {
            "type": name,
            "version": EVENT_VERSION,
            "object_type": spec["object_type"],
            "description": spec["description"],
            "sample": {
                "id": "6f1c1f4e-5d0b-4a52-9d8e-2b7f0c8e1a11",
                "type": name,
                "version": EVENT_VERSION,
                "timestamp": "2027-01-10T09:30:00+00:00",
                "company": {"id": 1, "name": "Acme"},
                "data": spec["sample"],
            },
        }
        for name, spec in CATALOG.items()
    ]


def record(event_type, company, object_id, payload):
    """
    Write an event to the outbox, inside the caller's transaction.

    The write runs in its own savepoint and every error is swallowed: an
    integration hook must never fail the HR change that triggered it.
    Delivery is scheduled for after the commit, so a rolled-back change sends
    nothing. Events are kept even when no endpoint exists yet, because the
    list endpoints' ``updated_since`` filter reads them.
    """
    from horilla_integrations.models import OutboundEvent

    if company is None or event_type not in CATALOG:
        return None
    try:
        with transaction.atomic():
            event = OutboundEvent.objects.create(
                company_id=company,
                event_type=event_type,
                version=EVENT_VERSION,
                object_type=CATALOG[event_type]["object_type"],
                object_id=str(object_id),
                payload=payload,
                created_at=timezone.now(),
            )
    except Exception:
        logger.exception("Could not record %s for company %s", event_type, company)
        return None

    def _dispatch():
        from horilla_integrations.delivery import dispatch_in_background

        dispatch_in_background(event.pk)

    transaction.on_commit(_dispatch)
    return event
