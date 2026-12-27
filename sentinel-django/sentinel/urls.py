from django.urls import path
from django.views.generic import RedirectView

from . import api, views

urlpatterns = [
    # pages
    path("", views.dashboard, name="dashboard"),
    path("login", views.login, name="login"),
    path("logout", views.logout, name="logout"),
    path("incidents", views.section, {"page": "incidents"}, name="incidents"),
    path("ai", views.ai, name="ai"),
    path("cameras", views.cameras, name="cameras"),
    path("devices", RedirectView.as_view(pattern_name="cameras", query_string=True)),  # the old Settings page
    path("notifications", views.notifications_page, name="notifications"),
    path("api/events", views.event_stream, name="events"),
    path("health", api.health, name="health"),

    # REST API: same paths as the ASP.NET Core API
    path("api/auth/login", api.login, name="api_login"),
    path("api/auth/me", api.me, name="api_me"),
    path("api/cameras", api.cameras, name="api_cameras"),
    path("api/cameras/<str:camera_id>", api.camera, name="api_camera"),
    path("api/cameras/<str:camera_id>/stream", views.camera_stream, name="api_camera_stream"),
    path("api/dashboard/snapshot", api.snapshot, name="api_snapshot"),
    path("api/detections", api.detections, name="api_detections"),
    path("api/incidents", api.incidents, name="api_incidents"),
    path("api/incidents/<int:incident_id>", api.incident, name="api_incident"),
    path("api/incidents/<int:incident_id>/resolve", api.resolve, name="api_resolve"),
    path("api/ai/status", api.ai_status, name="api_ai_status"),
    path("api/system/health", api.system_health, name="api_system_health"),
    path("api/ai/analyze", api.ai_analyze, name="api_ai_analyze"),
]
