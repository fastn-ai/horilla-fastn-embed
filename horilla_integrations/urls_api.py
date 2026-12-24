from django.urls import path

from horilla_integrations import api

app_name = "integrations-api"

urlpatterns = [
    path("events/", api.EventCatalogView.as_view()),
    path("webhooks/", api.WebhookListCreateView.as_view()),
    path("webhooks/<int:pk>/", api.WebhookDetailView.as_view()),
    path("webhooks/<int:pk>/test/", api.WebhookTestView.as_view()),
    path("employees/", api.EmployeeListView.as_view()),
    path("employees/upsert/", api.EmployeeUpsertView.as_view()),
    path("employees/<int:pk>/", api.EmployeeDetailView.as_view()),
    path("employees/<int:pk>/deactivate/", api.EmployeeDeactivateView.as_view()),
    path("departments/", api.DepartmentListView.as_view()),
    path("job-positions/", api.JobPositionListView.as_view()),
    path("leave-requests/", api.LeaveRequestListCreateView.as_view()),
    path("leave-requests/<int:pk>/", api.LeaveRequestDetailView.as_view()),
    path("leave-requests/<int:pk>/approve/", api.LeaveRequestApproveView.as_view()),
    path("leave-requests/<int:pk>/reject/", api.LeaveRequestRejectView.as_view()),
    path("candidates/", api.CandidateCreateView.as_view()),
]
