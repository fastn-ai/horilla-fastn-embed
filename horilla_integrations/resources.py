"""
The public shape of each object, shared by the API and by event payloads.

These are deliberately hand-written rather than ``fields = "__all__"``: a
field added to a model later must not leak to every connected app.
"""


def _iso(value):
    return value.isoformat() if value else None


def _ref(obj, label_attr):
    if obj is None:
        return None
    return {"id": obj.pk, "name": getattr(obj, label_attr, None)}


def company_of_employee(employee):
    work_info = getattr(employee, "employee_work_info", None)
    return getattr(work_info, "company_id", None) if work_info else None


def employee_data(employee):
    work_info = getattr(employee, "employee_work_info", None)
    manager = getattr(work_info, "reporting_manager_id", None) if work_info else None
    company = company_of_employee(employee)
    return {
        "id": employee.pk,
        "badge_id": employee.badge_id,
        "first_name": employee.employee_first_name,
        "last_name": employee.employee_last_name,
        "personal_email": employee.email,
        "work_email": getattr(work_info, "email", None) if work_info else None,
        "phone": employee.phone or None,
        "is_active": employee.is_active,
        "department": _ref(getattr(work_info, "department_id", None), "department"),
        "job_position": _ref(
            getattr(work_info, "job_position_id", None), "job_position"
        ),
        "reporting_manager_id": manager.pk if manager else None,
        "date_joining": _iso(getattr(work_info, "date_joining", None)),
        "company_id": company.pk if company else None,
    }


def department_data(department):
    return {"id": department.pk, "name": department.department}


def job_position_data(position):
    return {
        "id": position.pk,
        "name": position.job_position,
        "department_id": position.department_id_id,
    }


def leave_request_data(leave_request):
    return {
        "id": leave_request.pk,
        "employee_id": leave_request.employee_id_id,
        "leave_type": _ref(leave_request.leave_type_id, "name"),
        "start_date": _iso(leave_request.start_date),
        "start_date_breakdown": leave_request.start_date_breakdown,
        "end_date": _iso(leave_request.end_date),
        "end_date_breakdown": leave_request.end_date_breakdown,
        "requested_days": leave_request.requested_days,
        "status": leave_request.status,
        "description": leave_request.description,
        "created_at": _iso(getattr(leave_request, "created_at", None)),
    }


def candidate_data(candidate):
    return {
        "id": candidate.pk,
        "name": candidate.name,
        "email": candidate.email,
        "mobile": candidate.mobile or None,
        "recruitment_id": candidate.recruitment_id_id,
        "job_position": _ref(candidate.job_position_id, "job_position"),
        "stage": _ref(candidate.stage_id, "stage"),
        "hired": candidate.hired,
        "joining_date": _iso(candidate.joining_date),
        "converted_employee_id": candidate.converted_employee_id_id,
    }
