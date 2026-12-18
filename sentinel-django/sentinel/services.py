"""Business operations behind the API and the pages (ports of CameraService, DetectionService, SensorService,
IncidentService, DashboardService and DbSeeder)."""
import logging
import secrets
import sys
from datetime import datetime

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Exists, OuterRef, QuerySet
from django.http import Http404
from django.utils import timezone

from . import alerts, dto, events, validation
from .models import AppUser, CameraFeed, FeedType, IncidentAlert, IncidentLog, IncidentLogType, UserRole, rank
from .watchdog import watchdog

log = logging.getLogger("sentinel")


class Invalid(Exception):
    """Business-rule validation failure (400) with errors per field, like ASP.NET's ValidationProblemDetails."""

    def __init__(self, errors: dict[str, list[str]]):
        super().__init__("One or more validation errors occurred.")
        self.errors = errors


def invalid(field: str, message: str) -> Invalid:
    return Invalid({field: [message]})


def get_or_404(source, message: str, **lookup):
    """source: a model or a queryset (e.g. with select_related)."""
    query = source if isinstance(source, QuerySet) else source.objects
    obj = query.filter(**lookup).first()
    if obj is None:
        raise Http404(message)
    return obj


def _opt(key):
    return settings.SENTINEL[key]


# ---------------------------------------------------------------- cameras
# A deleted camera's id is remembered so its late frames (the AI drops it only at its next sync) are refused instead of
# opening "Unassigned" incidents. Ids that were never registered still alert (fail-safe).
# shortcut: in memory only, so a restart forgets it (audit D-12); the AI's 60 s camera sync is then the fallback.
DELETED_CAMERA_SECONDS = 600


def deleted_key(camera_id: str) -> str:
    return f"camera-deleted:{camera_id}"


def cameras():
    return CameraFeed.objects.order_by("feed_type", "name")


def save_camera(form, camera: CameraFeed | None = None) -> CameraFeed:
    """form: a valid CameraForm. Creates the camera when `camera` is None."""
    data = form.cleaned_data
    creating = camera is None
    camera = camera or CameraFeed(id=data["id"])
    camera.name, camera.location_zone, camera.stream_url = data["name"], data["location_zone"], data["stream_url"]
    camera.feed_type, camera.stream_format = data["feed_type"], data["stream_format"]
    camera.updated_at = timezone.now()
    camera.save(force_insert=creating)
    if creating:
        cache.delete(deleted_key(camera.id))  # re-added under the same id: accept its frames again
    if camera.stream_url:
        watchdog.camera_linked(camera.id)  # no-op for a camera already sending frames
    return camera


def delete_camera(camera: CameraFeed) -> None:
    camera_id = camera.id  # delete() clears the instance's primary key
    with alerts._lock_for(f"camera:{camera_id}"):  # see process_detection; a failed delete raises before the marker is set
        camera.delete()  # the database sets IncidentAlerts.CameraId to NULL; old incidents stay in the history
        cache.set(deleted_key(camera_id), True, DELETED_CAMERA_SECONDS)
        watchdog.forget(camera_id)


# ---------------------------------------------------------------- detections (the AI service posts here)
def process_detection(payload) -> tuple[dict, int | None]:
    frame = validation.validate(payload)
    # delete_camera holds the same lock, so a frame is handled wholly before a delete or refused after it: never evaluated
    # without its camera row ("Unassigned" incident) or with a row that is gone by the insert.
    with alerts._lock_for(f"camera:{frame['cameraId']}"):
        if cache.get(deleted_key(frame["cameraId"])):  # 404 tells the AI service to stop this camera
            raise Http404(f"Camera '{frame['cameraId']}' was deleted; frame ignored.")
        watchdog.frame_received(frame["cameraId"])
        if frame["simulated"]:
            watchdog.simulated_at = timezone.now()
        events.publish("detection", frame)  # overlay first: dashboards draw boxes before any database work
        incident = alerts.evaluate_detection(frame)
    return frame, incident.id if incident else None


# ---------------------------------------------------------------- incidents
def list_incidents(resolved: bool | None, min_severity: str | None, limit: int) -> list[dict]:
    query = incident_query()
    if resolved is not None:
        query = query.filter(is_resolved=resolved)
    if min_severity is not None:
        query = query.filter(severity__in=[s for s in ("Low", "Medium", "High", "Critical") if rank(s) >= rank(min_severity)])
    return [dto.incident(i) for i in query.order_by("-timestamp")[:max(1, min(limit, 500))]]


def resolve_incident(incident: IncidentAlert, actor: str) -> IncidentAlert:
    # The alert engine updates open incidents under this lock with a full save: without it (and a fresh copy) a frame
    # arriving during the resolve wrote is_resolved=False back, and a stale copy undid the frame's escalation.
    with alerts._lock_for(f"{incident.source}:{incident.zone}:{incident.camera_id or incident.sensor_id or '-'}"):
        incident.refresh_from_db()
        if incident.is_resolved:
            return incident
        incident.is_resolved = True
        incident.resolved_at = incident.updated_at = timezone.now()
        incident.save()
    events.publish("incident", {"action": "resolved", "incident": dto.incident(incident)})
    events.activity("success", f"Incident #{incident.id} resolved by {actor}", incident.zone)
    alerts.add_log(IncidentLog(incident=incident, type=IncidentLogType.RESOLVED, zone=incident.zone, details=f"Resolved by {actor}"))
    return incident


def incident_query() -> QuerySet:
    """Incidents with their camera and the false-alarm, corroborated and smoke flags in one query (dto.incident reads them)."""
    return IncidentAlert.objects.select_related("camera").annotate(
        false_alarm=Exists(IncidentLog.objects.filter(incident=OuterRef("pk"), type=IncidentLogType.FALSE_ALARM)),
        corroborated=Exists(IncidentLog.objects.filter(incident=OuterRef("pk"), type=IncidentLogType.CORROBORATED)),
        smoke_detected=Exists(IncidentLog.objects.filter(incident=OuterRef("pk"), type=IncidentLogType.SMOKE_MEASUREMENT)))


def is_false_alarm(incident: IncidentAlert) -> bool:
    return IncidentLog.objects.filter(incident=incident, type=IncidentLogType.FALSE_ALARM).exists()


# ---------------------------------------------------------------- dashboard
def snapshot() -> dict:
    """The whole dashboard state in one call (first load and every reconnect)."""
    open_severities = list(IncidentAlert.objects.filter(is_resolved=False).values_list("severity", flat=True))
    level = ("critical" if any(rank(s) >= rank("High") for s in open_severities) else "elevated" if open_severities else "nominal")
    # Every open incident (the dashboard derives its banner, KPIs and alarm from this list) plus the 50 most recent ones.
    q = incident_query().order_by("-timestamp")
    incidents = {i.id: i for i in [*q.filter(is_resolved=False), *q[:50]]}
    return {
        "cameras": [dto.camera(c) for c in cameras()],
        "incidents": [dto.incident(i) for i in sorted(incidents.values(), key=lambda i: i.timestamp, reverse=True)],
        "system": {"level": level, "openIncidents": len(open_severities)},
        "serverTime": timezone.now(),
    }


# ---------------------------------------------------------------- first-run data


def seed() -> None:
    """The first admin account (when Users is empty) and, if enabled, demo cameras."""
    if not AppUser.objects.exists():
        # A generated password goes to an interactive console only, never through logging: under the supervisor (or any
        # redirect) stderr is a log file, so no admin is made there rather than one whose password nobody can read safely.
        if not _opt("SEED_ADMIN_PASSWORD") and not sys.stderr.isatty():
            log.warning("No admin account created: Seed__AdminPassword is not set and the output is not an interactive console "
                        "(a generated password would be written to a log). Set Seed__AdminPassword and restart.")
        else:
            password = _opt("SEED_ADMIN_PASSWORD") or secrets.token_urlsafe(12)
            admin = AppUser(email=_opt("SEED_ADMIN_EMAIL").strip().lower(), display_name="Administrator", role=UserRole.ADMIN)
            admin.set_password(password)
            admin.save(force_insert=True)
            log.info("Created admin account %s", admin.email)
            if not _opt("SEED_ADMIN_PASSWORD"):
                print(f"Admin {admin.email} GENERATED password: {password}  (set Seed__AdminPassword to choose your own; "
                      "shown only once)", file=sys.stderr, flush=True)
    if not _opt("SEED_DEMO_DATA") or CameraFeed.objects.exists():
        return
    # Zones are "Floor - Area" so an alert says where to go.
    with transaction.atomic():
        CameraFeed.objects.bulk_create([
            CameraFeed(id="cam-lobby", name="Main Lobby", location_zone="Ground Floor - Lobby"),
            CameraFeed(id="cam-warehouse", name="Warehouse Floor", location_zone="Ground Floor - Warehouse"),
            CameraFeed(id="cam-server", name="Server Hall", location_zone="First Floor - Server Hall"),
            CameraFeed(id="drone-01", name="Perimeter Drone 01", feed_type=FeedType.DRONE, location_zone="Ground Floor - Warehouse")])
    log.info("Seeded demo data: 4 cameras")
