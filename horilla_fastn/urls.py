"""
urls.py

This module is used to map url path with view methods.
"""

from django.urls import path

from horilla_fastn import views

urlpatterns = [
    path("settings/integrations/", views.integrations_view, name="fastn-integrations"),
    path("settings/integrations/token/", views.token_view, name="fastn-token"),
]
