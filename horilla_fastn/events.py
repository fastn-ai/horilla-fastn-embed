"""Which fastn customer a Horilla company is."""


def default_company():
    from base.models import Company

    return Company.objects.filter(hq=True).first() or Company.objects.first()


def customer_for_company(company):
    """One fastn customer per Horilla company."""
    company = company or default_company()
    if company is not None:
        return f"horilla-{company.pk}", company.company
    return "horilla-default", "Horilla"


def company_for_request(request):
    """
    The company the signed-in user is working in: the company picked in the
    company switcher, else their own, else none.
    """
    from base.models import Company

    selected = request.session.get("selected_company")
    if selected and selected != "all":
        company = Company.objects.filter(pk=selected).first()
        if company is not None:
            return company
    employee = getattr(request.user, "employee_get", None)
    work_info = getattr(employee, "employee_work_info", None)
    return getattr(work_info, "company_id", None)
