"""REST API with the same paths, JSON shapes and status codes as the ASP.NET Core API it replaces.

Request serializers use the JSON wire names (camelCase) as field names, so validated_data matches the contract directly.
"""
import logging

from django.conf import settings
from django.contrib.auth import authenticate
from django.http import Http404
from django.utils import timezone
from rest_framework import exceptions, serializers, status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import exception_handler

from . import ai_client, alerts, dto, services
from . import health as health_checks  # api.health is the liveness route
from .forms import CameraForm
from .models import CameraFeed, IncidentAlert
from .security import AI_SERVICE, IsAdmin, actor, is_device, issue_token, operator_or
from .validation import PayloadError

log = logging.getLogger("sentinel.api")
SEVERITY_CHOICES = ["Low", "Medium", "High", "Critical"]


# ---------------------------------------------------------------- errors -> ProblemDetails-like JSON
def _flatten(detail, prefix="") -> dict[str, list[str]]:
    if isinstance(detail, dict):
        out = {}
        for key, value in detail.items():
            out.update(_flatten(value, f"{prefix}.{key}" if prefix else str(key)))
        return out
    if isinstance(detail, list) and detail and all(isinstance(d, (dict, list)) for d in detail):
        out = {}
        for i, value in enumerate(detail):
            out.update(_flatten(value, f"{prefix}[{i}]"))
        return out
    items = detail if isinstance(detail, list) else [detail]
    return {prefix or "body": [str(d) for d in items if str(d)]} if any(str(d) for d in items) else {}


def _problem(code: int, title: str, detail: str | None = None, errors: dict | None = None) -> Response:
    body = {"status": code, "title": title}
    if detail:
        body["detail"] = detail
    if errors is not None:
        body["errors"] = errors
    return Response(body, status=code, content_type="application/problem+json")


def problem_details(exc, context):
    if isinstance(exc, (services.Invalid, PayloadError)):
        return _problem(400, "One or more validation errors occurred.", errors=exc.errors)
    if isinstance(exc, ai_client.ImageRejected):
        return _problem(400, "One or more validation errors occurred.", errors={"file": [str(exc)]})
    if isinstance(exc, ai_client.AiError):
        log.warning("%s: %s", exc.title, exc.detail)  # expected operational state (e.g. AI service down): no stack trace
        return _problem(exc.status, exc.title, exc.detail)
    if isinstance(exc, Http404):
        return _problem(404, "Not found", str(exc) or "Not found.")
    if isinstance(exc, exceptions.ValidationError):
        return _problem(400, "One or more validation errors occurred.", errors=_flatten(exc.detail))
    response = exception_handler(exc, context)
    if response is not None:
        titles = {401: "Unauthorized", 403: "Forbidden", 404: "Not found", 405: "Method not allowed", 429: "Too many requests"}
        detail = response.data.get("detail") if isinstance(response.data, dict) else None
        problem = _problem(response.status_code, titles.get(response.status_code, "Bad request"), str(detail) if detail else None)
        for header in ("WWW-Authenticate", "Retry-After"):
            if header in response:
                problem[header] = response[header]
        return problem
    log.exception("Unhandled exception for %s", context["request"].path)
    return _problem(500, "An unexpected error occurred.")


# ---------------------------------------------------------------- request bodies
class LoginBody(serializers.Serializer):
    email = serializers.EmailField(max_length=256)
    password = serializers.CharField(min_length=6, max_length=128, trim_whitespace=False)


def body(serializer_class, request) -> dict:
    s = serializer_class(data=request.data)
    s.is_valid(raise_exception=True)
    return s.validated_data


def _int(value, name):
    try:
        return int(value)
    except (TypeError, ValueError):
        raise services.invalid(name, "Must be a whole number.")


# ---------------------------------------------------------------- auth
class WindowThrottle(SimpleRateThrottle):
    """Rate "N/S" = at most N requests per S seconds (the .NET config used arbitrary window seconds)."""

    def parse_rate(self, rate):
        limit, seconds = rate.split("/")
        return int(limit), int(seconds)


class LoginThrottle(WindowThrottle):
    scope = "login"  # per client IP

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


class AnalyzeThrottle(WindowThrottle):
    """Per user: test images queue on the single-threaded AI service. Live camera frames are never limited."""
    scope = "ai-analyze"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": request.user.pk}


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([LoginThrottle])
def login(request):
    """For scripts (e.g. ai-service/tools/live_test.py): returns a bearer token. The dashboard signs in on /login."""
    data = body(LoginBody, request)
    user = authenticate(request, username=data["email"], password=data["password"])
    if user is None:  # same message for "no such user" and "wrong password"
        raise exceptions.AuthenticationFailed("Invalid email or password.")
    user.last_login = timezone.now()
    user.save(update_fields=["last_login"])
    token, expires = issue_token(user)
    return Response({"token": token, "expiresAt": expires, "user": dto.user(user)})


@api_view(["GET"])
def me(request):
    return Response(dto.user(request.user))


# ---------------------------------------------------------------- cameras
def _camera_form(request, camera=None) -> CameraForm:
    d = request.data if isinstance(request.data, dict) else {}
    form = CameraForm({"id": d.get("id") or "", "name": d.get("name") or "", "feed_type": d.get("feedType") or "CCTV",
                       "location_zone": d.get("locationZone") or "", "stream_url": d.get("streamUrl") or "",
                       "stream_format": d.get("streamFormat") or "Simulated"}, camera=camera)
    if not form.is_valid():
        names = {"feed_type": "feedType", "location_zone": "locationZone", "stream_url": "streamUrl", "stream_format": "streamFormat"}
        raise services.Invalid({names.get(k, k): list(v) for k, v in form.errors.items()})
    return form


@api_view(["GET", "POST"])
@permission_classes([operator_or(AI_SERVICE)])
def cameras(request):
    if request.method == "GET":  # only devices (the AI service) get the real stream link; people see credentials masked
        return Response([dto.camera(c, reveal_credentials=is_device(request.user)) for c in services.cameras()])
    if not IsAdmin().has_permission(request, None):
        raise exceptions.PermissionDenied()
    return Response(dto.camera(services.save_camera(_camera_form(request))), status=status.HTTP_201_CREATED)


@api_view(["GET", "PUT", "DELETE"])
@permission_classes([operator_or(AI_SERVICE)])
def camera(request, camera_id):
    cam = services.get_or_404(CameraFeed, f"Camera '{camera_id}' not found.", pk=camera_id)
    if request.method == "GET":
        return Response(dto.camera(cam, reveal_credentials=is_device(request.user)))
    if not IsAdmin().has_permission(request, None):
        raise exceptions.PermissionDenied()
    if request.method == "PUT":
        return Response(dto.camera(services.save_camera(_camera_form(request, cam), cam)))
    services.delete_camera(cam)
    return Response(status=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------- dashboard, detections
@api_view(["GET"])
def snapshot(request):
    return Response(services.snapshot())


@api_view(["POST"])
@permission_classes([operator_or(AI_SERVICE)])
def detections(request):
    """One AI inference frame. 202 = accepted; 400 = invalid; 404 = the camera was deleted (the AI service stops it)."""
    frame, incident_id = services.process_detection(request.data)
    return Response({"accepted": True, "cameraId": frame["cameraId"], "fireDetected": frame["fireDetected"],
                     "humanCount": frame["humanCount"], "dangerCount": frame["dangerCount"], "incidentId": incident_id},
                    status=status.HTTP_202_ACCEPTED)


# ---------------------------------------------------------------- incidents
def _severity_param(value):
    if value is None:
        return None
    match = next((s for s in SEVERITY_CHOICES if s.lower() == value.lower()), None)
    if match is None:
        raise services.invalid("minSeverity", "Unknown severity.")
    return match


@api_view(["GET"])
def incidents(request):
    q = request.query_params
    resolved = {"true": True, "false": False}.get(q.get("resolved", "").lower()) if "resolved" in q else None
    return Response(services.list_incidents(resolved, _severity_param(q.get("minSeverity")), _int(q.get("limit", 50), "limit")))


def _incident(incident_id) -> IncidentAlert:
    return services.get_or_404(services.incident_query(), f"Incident #{incident_id} not found.", pk=incident_id)


@api_view(["GET"])
def incident(request, incident_id):
    found = _incident(incident_id)
    return Response({**dto.incident(found), "fireTrend": alerts.fire_trend(found)})  # read-only: never creates a warning


@api_view(["POST"])
def resolve(request, incident_id):
    return Response(dto.incident(services.resolve_incident(_incident(incident_id), actor(request))))


# ---------------------------------------------------------------- AI service
@api_view(["GET"])
def ai_status(request):
    return Response(ai_client.status())


@api_view(["POST"])
@throttle_classes([AnalyzeThrottle])
def ai_analyze(request):
    """Multipart field "file": PNG/JPG. 503 = service/model unavailable, 504 = timeout, 502 = malformed result."""
    return Response(ai_client.analyze(ai_client.read_upload(request, settings.SENTINEL["AI_MAX_IMAGE_BYTES"])))





@api_view(["GET"])
@permission_classes([AllowAny])
def health(request):
    return Response({"status": "ok", "time": timezone.now()})


@api_view(["GET"])
def system_health(request):
    """Every component from a real check (sentinel/health.py); operators only, it names cameras and sensors."""
    return Response(health_checks.system_health())

