"""API behaviour on SQL Server. Ports of ApiIntegrationTests, CameraLostAndSimulatedTests, CameraDeletionTests,
CameraStatusTests and FloorPlanAndLogTests (.NET)."""
import base64
import json
import threading
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError
from django.http import Http404
from django.utils import timezone
from rest_framework.test import APIClient

from sentinel import alerts, events, services
from sentinel.models import CameraFeed, IncidentAlert, IncidentLog, IncidentLogType
from sentinel.watchdog import Watchdog, watchdog

from .base import ADMIN_EMAIL, PASSWORD, SentinelTestCase, fire

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


class ApiTests(SentinelTestCase):
    def test_login_returns_a_bearer_token_and_wrong_password_returns_401(self):
        anonymous = APIClient()
        self.assertEqual(anonymous.post("/api/auth/login", {"email": ADMIN_EMAIL, "password": "wrong-password"}, format="json").status_code, 401)
        r = anonymous.post("/api/auth/login", {"email": ADMIN_EMAIL.upper(), "password": PASSWORD}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["user"]["role"], "Admin")
        bearer = APIClient(HTTP_AUTHORIZATION=f"Bearer {r.json()['token']}")
        self.assertEqual(bearer.get("/api/auth/me").json()["email"], ADMIN_EMAIL)
        self.assertEqual(APIClient(HTTP_AUTHORIZATION="Bearer forged").get("/api/auth/me").status_code, 401)

    def test_snapshot_requires_login_and_returns_seeded_devices(self):
        self.assertEqual(APIClient().get("/api/dashboard/snapshot").status_code, 401)
        snapshot = self.op.get("/api/dashboard/snapshot").json()
        self.assertEqual(len(snapshot["cameras"]), 4)
        self.assertEqual(snapshot["system"], {"level": "nominal", "openIncidents": 0})

    def test_snapshot_keeps_an_old_open_incident_behind_50_newer_ones(self):
        """The dashboard derives its banner, KPIs and alarm from the snapshot's list; an open incident must never drop out."""
        old = IncidentAlert.objects.create(zone="Ground Floor - Lobby", severity="High", message="old open",
                                           timestamp=timezone.now() - timedelta(days=1))
        IncidentAlert.objects.bulk_create([IncidentAlert(zone="Ground Floor - Lobby", message=f"newer {n}", is_resolved=True)
                                           for n in range(55)])
        ids = [i["id"] for i in self.op.get("/api/dashboard/snapshot").json()["incidents"]]
        self.assertIn(old.id, ids)
        self.assertEqual(len(ids), 51)  # the 50 most recent plus the open one

    def test_wrong_device_key_is_rejected(self):
        self.assertEqual(APIClient(HTTP_X_DEVICE_KEY="nope").get("/api/cameras").status_code, 401)

    def test_detection_with_humans_in_danger_creates_critical_incident(self):
        r = self.post_frame(cameraId="cam-server", frameWidth=1280, frameHeight=720, fireSeverity="Medium", detections=[
            {"category": "Fire", "confidence": 0.9, "bbox": [100, 100, 200, 200]},
            {"category": "Human", "confidence": 0.95, "bbox": [150, 150, 40, 120], "atRisk": True}])
        self.assertEqual(r.status_code, 202)
        [incident] = [i for i in self.incidents() if i["cameraId"] == "cam-server"]
        self.assertEqual(incident["severity"], "Critical")
        self.assertEqual((incident["humanCount"], incident["dangerCount"]), (1, 1))

    def test_invalid_detection_returns_validation_problem(self):
        r = self.post_frame(cameraId="cam-lobby", detections=[{"bbox": [1.0, 2]}])
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r["Content-Type"], "application/problem+json")
        self.assertIn("detections[0].bbox", r.json()["errors"])

    def test_a_low_fire_right_after_smoke_still_marks_the_incident_as_fire(self):
        """D-18 (fixed; inherited from the .NET AlertEngine). Smoke alone is Medium; smoke + a Low fire is classified Low, so
        the 2 s evaluation throttle used to drop the fire frame: the incident never got FireDetected and no fire measurement
        was logged. Seen live with ai-service/samples/fire-test.avi. The first fire frame of a camera now passes the throttle."""
        smoke = {"category": "Smoke", "confidence": 0.6, "bbox": [10, 10, 200, 100]}
        self.post_frame(cameraId="cam-lobby", frameWidth=640, frameHeight=480, detections=[smoke])
        self.post_frame(cameraId="cam-lobby", frameWidth=640, frameHeight=480, fireSeverity="Low",
                        detections=[smoke, {"category": "Fire", "confidence": 0.7, "bbox": [300, 200, 40, 40]}])
        self.assertTrue(IncidentAlert.objects.get(camera_id="cam-lobby").fire_detected)

    @mock.patch.dict(settings.SENTINEL, VISION_EVALUATION_INTERVAL_SECONDS=60)  # a slow test database must not outlast the window
    def test_after_the_first_fire_frame_later_frames_follow_the_normal_throttle(self):
        """D-18 bypass is bounded: smoke -> fire -> fire -> smoke inside one throttle window evaluates only the first two frames."""
        smoke = {"category": "Smoke", "confidence": 0.6, "bbox": [10, 10, 200, 100]}

        def low_fire(width):
            self.post_frame(cameraId="cam-lobby", frameWidth=640, frameHeight=480, fireSeverity="Low",
                            detections=[smoke, {"category": "Fire", "confidence": 0.7, "bbox": [300, 200, width, 40]}])

        self.post_frame(cameraId="cam-lobby", frameWidth=640, frameHeight=480, detections=[smoke])
        low_fire(40)
        incident = IncidentAlert.objects.get(camera_id="cam-lobby")
        self.assertEqual((incident.fire_detected, incident.severity, incident.fire_severity), (True, "Medium", "Low"))

        low_fire(80)  # a bigger fire box would log a new measurement if it were evaluated
        self.post_frame(cameraId="cam-lobby", frameWidth=640, frameHeight=480, detections=[smoke])
        self.assertEqual(IncidentAlert.objects.get(pk=incident.pk).updated_at, incident.updated_at)  # both frames throttled
        self.assertEqual(IncidentLog.objects.filter(incident=incident, type=IncidentLogType.FIRE_MEASUREMENT).count(), 1)
        self.assertEqual(IncidentAlert.objects.count(), 1)

    def test_resolving_a_stale_copy_keeps_the_escalation_that_happened_since(self):
        """resolve_incident re-reads the incident under the alert engine's lock instead of saving an old copy over it."""
        self.post_frame(**fire("cam-server", "Medium"))
        stale = IncidentAlert.objects.get()
        self.post_frame(**fire("cam-server", "Critical"))  # escalates the same open incident
        services.resolve_incident(stale, "test")
        incident = IncidentAlert.objects.get()
        self.assertEqual((incident.is_resolved, incident.severity), (True, "Critical"))

    def _measurements(self, incident, points, now):
        IncidentLog.objects.bulk_create([IncidentLog(incident=incident, type=IncidentLogType.FIRE_MEASUREMENT, zone=incident.zone,
                                                     fire_area_percent=v, timestamp=now - timedelta(seconds=s)) for s, v in points])

    def test_fire_trend_from_noisy_unevenly_spaced_measurements(self):
        now = timezone.now()
        cases = {  # (seconds ago, % of frame): jumpy boxes, uneven gaps
            "Increasing": [(80, 1.0), (71, 1.6), (69, 1.1), (40, 2.0), (12, 2.4), (1, 3.0)],
            "Stable": [(80, 2.0), (71, 2.3), (69, 1.8), (40, 2.1), (12, 2.0), (1, 2.2)],
            "Decreasing": [(80, 4.0), (71, 3.5), (69, 3.8), (40, 3.0), (12, 2.2), (1, 2.0)],
            "Insufficient data": [(30, 1.0), (20, 2.0), (10, 3.0)],  # 3 points only
        }
        for expected, points in cases.items():
            incident = IncidentAlert.objects.create(zone="Ground Floor - Lobby", severity="Medium", message=expected, fire_detected=True)
            self._measurements(incident, points, now)
            with self.subTest(expected):
                self.assertEqual(alerts.fire_trend(incident, now)["trend"], expected)
        old = IncidentAlert.objects.create(zone="Ground Floor - Lobby", severity="Medium", message="old", fire_detected=True)
        self._measurements(old, [(400, 1.0), (380, 2.0), (360, 3.0), (340, 4.0)], now)  # no recent detection: not "Decreasing"
        self.assertEqual(alerts.fire_trend(old, now)["trend"], "Insufficient data")
        quick = IncidentAlert.objects.create(zone="Ground Floor - Lobby", severity="Medium", message="quick", fire_detected=True)
        self._measurements(quick, [(8, 1.0), (6, 2.0), (4, 3.0), (2, 4.0)], now)  # 4 points but only 6 s apart
        self.assertEqual(alerts.fire_trend(quick, now)["trend"], "Insufficient data")

    def test_sustained_fire_growth_warns_once_and_reading_the_trend_never_warns(self):
        def box(w):
            return {"cameraId": "cam-lobby", "frameWidth": 640, "frameHeight": 480, "fireSeverity": "Low",
                    "detections": [{"category": "Fire", "confidence": 0.9, "bbox": [100, 100, w, w]}]}

        self.post_frame(**box(60))  # 1.17 % of the frame
        incident = IncidentAlert.objects.get()
        self._measurements(incident, [(70, 0.5), (50, 0.7), (30, 0.9)], timezone.now())  # earlier, smaller boxes
        growth = IncidentLog.objects.filter(incident=incident, type=IncidentLogType.FIRE_GROWTH)
        for w in (150, 170):  # 7.3 %, then 9.4 %: a sustained increase
            cache.delete("vision-eval:cam-lobby")  # the 2 s evaluation throttle has passed
            self.post_frame(**box(w))
        self.assertEqual(growth.count(), 1)  # deduplicated: one warning per incident
        self.assertIn("not physical size", growth.get().details)
        for _ in range(3):  # the dashboard polls the trend
            self.assertEqual(self.op.get(f"/api/incidents/{incident.id}").json()["fireTrend"]["trend"], "Increasing")
        self.assertEqual(growth.count(), 1)

class CameraTests(SentinelTestCase):
    def lost(self) -> list[dict]:
        return [i for i in self.incidents() if i["source"] == "CameraLost"]

    def status(self, camera_id) -> str:
        return self.op.get(f"/api/cameras/{camera_id}").json()["status"]

    def test_admin_manages_cameras_and_stream_credentials_reach_only_devices(self):
        body = {"id": "cam-gate", "name": "Main Gate", "feedType": "CCTV", "streamUrl": "rtsp://admin:s3cret@10.0.0.20/live",
                "streamFormat": "Simulated", "locationZone": "Ground Floor - Gate"}
        admin = self.admin_client
        self.assertEqual(self.device.post("/api/cameras", body, format="json").status_code, 401)  # devices cannot add cameras
        self.assertEqual(self.op.post("/api/cameras", body, format="json").status_code, 403)       # operators cannot either
        self.assertEqual(admin.post("/api/cameras", body, format="json").status_code, 201)
        self.assertEqual(admin.post("/api/cameras", body, format="json").status_code, 400)          # same id twice
        for bad in ({"id": "bad id!", "name": "x", "locationZone": "A"}, {"id": "cam-x", "name": "x", "locationZone": "Block A"},
                    {"id": "cam-x", "name": "x", "locationZone": "A", "streamUrl": "ftp://x"}):
            self.assertEqual(admin.post("/api/cameras", bad, format="json").status_code, 400, bad)

        seen = next(c for c in admin.get("/api/cameras").json() if c["id"] == "cam-gate")
        self.assertEqual(seen["streamUrl"], "rtsp://***@10.0.0.20/live")
        self.assertEqual(next(c for c in self.device.get("/api/cameras").json() if c["id"] == "cam-gate")["streamUrl"],
                         "rtsp://admin:s3cret@10.0.0.20/live")
        # Renaming with the masked link sent back keeps the saved credentials.
        renamed = admin.put("/api/cameras/cam-gate", {**body, "name": "Front Gate", "streamUrl": seen["streamUrl"]}, format="json").json()
        self.assertEqual(renamed["name"], "Front Gate")
        self.assertEqual(self.device.get("/api/cameras/cam-gate").json()["streamUrl"], "rtsp://admin:s3cret@10.0.0.20/live")

        self.assertEqual(admin.delete("/api/cameras/cam-gate").status_code, 204)
        self.assertEqual(admin.get("/api/cameras/cam-gate").status_code, 404)

    def test_a_password_with_a_raw_at_sign_is_hidden_whole_and_kept_on_save(self):
        link = "rtsp://admin:p@ss@10.0.0.21:554/live"  # FFmpeg splits at the last "@": the password is "p@ss"
        body = {"id": "cam-at", "name": "At Gate", "feedType": "CCTV", "streamUrl": link, "streamFormat": "Simulated",
                "locationZone": "Ground Floor - Gate"}
        admin = self.admin_client
        self.assertEqual(admin.post("/api/cameras", body, format="json").status_code, 201)
        seen = admin.get("/api/cameras/cam-at").json()["streamUrl"]
        self.assertEqual(seen, "rtsp://***@10.0.0.21:554/live")  # was rtsp://***@ss@10.0.0.21:554/live
        self.client.force_login(self.admin)
        page = self.client.get("/devices").content.decode()
        self.assertNotIn("p@ss", page)
        self.assertIn("rtsp://***@10.0.0.21:554/live", page)
        admin.put("/api/cameras/cam-at", {**body, "name": "At Gate 2", "streamUrl": seen}, format="json")
        self.assertEqual(self.device.get("/api/cameras/cam-at").json()["streamUrl"], link)  # the masked link keeps the password

    def test_deleting_a_camera_keeps_its_incidents_in_the_history(self):
        self.post_frame(**fire("cam-warehouse"))
        self.assertEqual(self.admin_client.delete("/api/cameras/cam-warehouse").status_code, 204)
        incident = IncidentAlert.objects.get()
        self.assertIsNone(incident.camera_id)  # ON DELETE SET NULL in the database, as with EF Core
        self.assertEqual(incident.zone, "Ground Floor - Warehouse")

    def test_late_frames_of_a_deleted_camera_are_refused_but_unknown_cameras_still_alert(self):
        camera = {"id": "cam-gone", "name": "Gone", "feedType": "CCTV", "streamFormat": "Simulated", "locationZone": "Ground Floor - Store"}
        self.assertEqual(self.admin_client.post("/api/cameras", camera, format="json").status_code, 201)
        self.assertEqual(self.admin_client.delete("/api/cameras/cam-gone").status_code, 204)
        self.assertEqual(self.post_frame(**fire("cam-gone")).status_code, 404)  # 404 makes the AI service stop the camera
        self.assertEqual(self.post_frame(**fire("cam-never-added")).status_code, 202)  # fail-safe: never registered still alerts

        incidents = self.incidents(resolved="false")
        [unassigned] = [i for i in incidents if i["zone"] == "Unassigned"]
        self.assertIn("cam-never-added", unassigned["message"])
        self.assertFalse(any("cam-gone" in i["message"] for i in incidents))
        self.assertEqual(self.admin_client.post("/api/cameras", camera, format="json").status_code, 201)  # added again: frames count
        self.assertEqual(self.post_frame(**fire("cam-gone")).status_code, 202)

    # Delete/frame races (lifecycle check 11b). The threads touch no database: the frames carry no detections (nothing to
    # evaluate) and the deleted "camera" is a stub, so ordering is all that is tested.
    QUIET = {"cameraId": "cam-race", "frameWidth": 640, "frameHeight": 480, "detections": []}

    def test_a_delete_waits_for_the_frame_of_that_camera_being_handled(self):
        order, inside, release = [], threading.Event(), threading.Event()
        real_publish = events.publish

        def publish(kind, data):  # the frame has passed the deleted-camera check and is about to be evaluated
            if kind == "detection":
                inside.set()
                release.wait(10)
                order.append("frame")
            real_publish(kind, data)

        camera = mock.Mock(id="cam-race", delete=lambda: order.append("deleted"))
        with mock.patch.object(events, "publish", publish):
            frame = threading.Thread(target=services.process_detection, args=(self.QUIET,))
            frame.start()
            self.assertTrue(inside.wait(10))
            delete = threading.Thread(target=services.delete_camera, args=(camera,))
            delete.start()
            delete.join(0.5)
            self.assertTrue(delete.is_alive())  # blocked: the row cannot vanish under the frame
            release.set()
            frame.join(10)
            delete.join(10)
        self.assertEqual(order, ["frame", "deleted"])

    def test_a_frame_that_arrives_during_a_delete_is_refused_after_it(self):
        deleting, release, result = threading.Event(), threading.Event(), {}

        def slow_delete():
            deleting.set()
            release.wait(10)

        def post():
            try:
                result["frame"] = services.process_detection(self.QUIET)
            except Http404:
                result["frame"] = 404

        delete = threading.Thread(target=services.delete_camera, args=(mock.Mock(id="cam-race", delete=slow_delete),))
        delete.start()
        self.assertTrue(deleting.wait(10))
        frame = threading.Thread(target=post)
        frame.start()
        frame.join(0.5)
        self.assertTrue(frame.is_alive())  # waits for the delete instead of passing the check before the marker exists
        release.set()
        delete.join(10)
        frame.join(10)
        self.assertEqual(result["frame"], 404)  # never evaluated without its camera row ("Unassigned" incident)

    def test_a_failed_delete_leaves_the_camera_working(self):
        camera = CameraFeed.objects.get(pk="cam-lobby")
        with mock.patch.object(CameraFeed, "delete", side_effect=DatabaseError("boom")):
            with self.assertRaises(DatabaseError):
                services.delete_camera(camera)
        self.assertEqual(self.post_frame(**fire("cam-lobby")).status_code, 202)  # no stale marker, lock released
        self.assertEqual(IncidentAlert.objects.get().zone, "Ground Floor - Lobby")

    def test_status_goes_online_on_frames_offline_after_the_lost_timeout_and_back_online_on_reconnect(self):
        CameraFeed.objects.filter(pk="cam-lobby").update(status="Offline")  # e.g. left over from before
        self.assertEqual(self.post_frame(cameraId="cam-lobby", frameWidth=640, frameHeight=480).status_code, 202)
        now = timezone.now()
        watchdog.check(now)
        self.assertEqual(self.status("cam-lobby"), "Online")  # valid frames -> Online
        watchdog.check(now + timedelta(seconds=5))
        self.assertEqual(self.status("cam-lobby"), "Online")  # one late frame is not a lost camera
        watchdog.check(now + timedelta(seconds=31))
        self.assertEqual(self.status("cam-lobby"), "Offline")  # past CAMERA_LOST_SECONDS -> Offline
        self.post_frame(cameraId="cam-lobby", frameWidth=640, frameHeight=480)
        watchdog.check(timezone.now())
        self.assertEqual(self.status("cam-lobby"), "Online")  # reconnect -> Online

    def test_after_a_restart_a_stale_offline_status_is_corrected_by_the_first_frames(self):
        CameraFeed.objects.filter(pk="cam-server").update(status="Offline")
        restarted = Watchdog()  # a new process: nothing remembered
        restarted.check(timezone.now())
        self.assertEqual(self.status("cam-server"), "Offline")  # no frames yet: last known status kept
        restarted.frame_received("cam-server")
        restarted.check(timezone.now())
        self.assertEqual(self.status("cam-server"), "Online")

    def test_after_a_restart_a_watched_stream_camera_stays_offline_until_its_first_frame(self):
        self.assertEqual(self.admin_client.post("/api/cameras", {
            "id": "cam-dead", "name": "cam-dead", "feedType": "CCTV", "streamUrl": "rtsp://10.0.0.99/live", "streamFormat": "Simulated",
            "locationZone": "Ground Floor - Store"}, format="json").status_code, 201)
        CameraFeed.objects.filter(pk="cam-dead").update(status="Offline")
        restarted = Watchdog()
        start = timezone.now()
        restarted.watch_streaming_cameras(start)
        restarted.check(start + timedelta(seconds=5))  # inside the grace period, no frame yet
        self.assertEqual(self.status("cam-dead"), "Offline")
        restarted.frame_received("cam-dead")
        restarted.check(timezone.now())
        self.assertEqual(self.status("cam-dead"), "Online")

    def test_frames_from_an_unknown_camera_change_nothing_and_do_not_fail(self):
        watchdog.frame_received("cam-not-registered")
        watchdog.check(timezone.now())
        watchdog.check(timezone.now() + timedelta(seconds=31))
        self.assertFalse(CameraFeed.objects.filter(pk="cam-not-registered").exists())
        self.assertEqual(self.lost(), [])

    def test_a_silent_camera_does_not_affect_a_camera_that_keeps_sending(self):
        now = timezone.now()
        for camera_id in ("cam-lobby", "cam-server"):
            watchdog.frame_received(camera_id, now)
        watchdog.check(now)
        watchdog.frame_received("cam-server", now + timedelta(seconds=25))
        watchdog.check(now + timedelta(seconds=31))
        self.assertEqual((self.status("cam-lobby"), self.status("cam-server")), ("Offline", "Online"))

    def test_a_camera_that_reconnects_while_its_fire_burns_keeps_one_fire_incident(self):
        self.post_frame(**fire("cam-server"))
        watchdog.check(timezone.now() + timedelta(seconds=31))  # lost
        cache.delete("vision-eval:cam-server")  # the 2 s evaluation throttle has passed
        self.post_frame(**fire("cam-server"))  # back, the fire is still there
        watchdog.check(timezone.now())
        incidents = [i for i in self.incidents() if i["cameraId"] == "cam-server"]
        self.assertEqual(sorted(i["source"] for i in incidents), ["Vision"])
        self.assertEqual(self.status("cam-server"), "Online")


class FireMeasurementTests(SentinelTestCase):
    def test_overlapping_and_partly_outside_fire_boxes_are_measured_once(self):
        box = {"category": "Fire", "confidence": 0.9, "bbox": [100, 100, 200, 200]}
        self.post_frame(cameraId="cam-server", frameWidth=1280, frameHeight=720, fireSeverity="Medium",
                        detections=[box, box, {"category": "Fire", "confidence": 0.8, "bbox": [200, 100, 200, 200]}])
        self.post_frame(cameraId="cam-lobby", frameWidth=640, frameHeight=480, fireSeverity="Low",
                        detections=[{"category": "Fire", "confidence": 0.8, "bbox": [600, 400, 100, 100]}])
        area = {m.incident.camera_id: m.fire_area_percent for m in IncidentLog.objects.filter(type=IncidentLogType.FIRE_MEASUREMENT)}
        self.assertEqual(area["cam-server"], 6.51)  # union 300x200 of 1280x720; the old sum of boxes gave 13.02
        self.assertEqual(area["cam-lobby"], 1.04)  # only the 40x80 inside 640x480; the old sum gave 3.26

    def test_a_brief_fire_keeps_one_open_incident_until_an_operator_resolves_it(self):
        self.post_frame(**fire("cam-server"))
        for _ in range(3):  # the AI stops reporting the fire
            self.post_frame(cameraId="cam-server", frameWidth=1280, frameHeight=720, detections=[])
        cache.delete("vision-eval:cam-server")
        self.post_frame(**fire("cam-server"))  # seen again inside the merge window
        [incident] = IncidentAlert.objects.all()
        self.assertFalse(incident.is_resolved)  # never closed by missing detections: no proof the fire is out
        self.assertEqual(IncidentLog.objects.filter(incident=incident, type=IncidentLogType.OPENED).count(), 1)

    def test_smoke_stays_apart_from_fire_repeats_merge_and_a_fire_after_resolving_opens_a_new_incident(self):
        self.post_frame(cameraId="cam-lobby", frameWidth=1280, frameHeight=720,
                        detections=[{"category": "Smoke", "confidence": 0.8, "bbox": [100, 100, 200, 200]}])
        for _ in range(5):  # one ongoing fire, frame after frame, each past the 2 s evaluation throttle
            cache.delete("vision-eval:cam-server")
            self.post_frame(**fire("cam-server"))
        smoke, first = IncidentAlert.objects.get(camera_id="cam-lobby"), IncidentAlert.objects.get(camera_id="cam-server")
        self.assertEqual((smoke.fire_detected, smoke.fire_severity, smoke.severity, smoke.zone),
                         (False, None, "Medium", "Ground Floor - Lobby"))  # smoke only: never a fire incident
        self.assertTrue(smoke.message.startswith("Smoke detected on Main Lobby"), smoke.message)
        self.assertEqual((first.fire_detected, first.fire_severity, first.zone), (True, "Medium", "First Floor - Server Hall"))
        self.assertEqual(IncidentLog.objects.filter(incident=first, type=IncidentLogType.OPENED).count(), 1)
        self.assertGreater(first.updated_at, first.timestamp)  # merged frames refresh it; the opening time stays

        self.op.post(f"/api/incidents/{first.id}/resolve")
        cache.delete("vision-eval:cam-server")
        self.post_frame(**fire("cam-server"))  # the fire is back after the operator resolved it
        first.refresh_from_db()
        second = IncidentAlert.objects.exclude(pk__in=[smoke.pk, first.pk]).get()
        self.assertTrue(first.is_resolved)
        self.assertEqual((second.camera_id, second.fire_detected, second.is_resolved), ("cam-server", True, False))
        self.assertGreaterEqual(second.timestamp, first.resolved_at)
        history = list(IncidentLog.objects.filter(incident=first).order_by("id").values_list("type", flat=True))
        self.assertEqual((history[0], history[-1]), (IncidentLogType.OPENED, IncidentLogType.RESOLVED))
        self.assertEqual(IncidentLog.objects.filter(incident=second, type=IncidentLogType.OPENED).count(), 1)


@mock.patch.dict(settings.SENTINEL, VISION_EVALUATION_INTERVAL_SECONDS=60)  # every frame below falls inside one throttle window
class PersonInDangerTests(SentinelTestCase):
    ZONE = {"label": "Fuel store", "level": "Danger", "polygon": [[0, 200], [640, 200], [640, 300], [0, 300]]}

    def frame(self, *people):
        """people: (trackId, x, inside) -> a person whose feet are inside the zone (y 250) or outside it (y 400)."""
        return self.post_frame(cameraId="cam-lobby", frameWidth=640, frameHeight=480, simulated=True, dangerZones=[self.ZONE],
                               detections=[{"category": "Human", "confidence": 0.9, "trackId": t,
                                            "bbox": [x, 100 if inside else 250, 40, 150]} for t, x, inside in people])

    def logged(self) -> list:
        return list(IncidentLog.objects.filter(type=IncidentLogType.PERSON_IN_DANGER).order_by("id")
                    .values_list("person_track_id", "person_x"))

    def test_a_second_person_entering_inside_the_throttle_window_is_logged_at_once(self):
        self.frame(("p1", 100, True))
        self.frame(("p1", 100, True), ("p2", 300, True))
        self.frame(("p1", 100, True), ("p2", 300, True))  # nothing new
        self.assertEqual(self.logged(), [("p1", 120.0), ("p2", 320.0)])

    def test_untracked_people_are_logged_one_per_person_seen_at_once(self):
        self.frame((None, 100, True), (None, 300, True))
        self.frame((None, 100, True), (None, 300, True))
        cache.clear()  # past the throttle: only the log check stops a repeat
        self.frame((None, 110, True), (None, 310, True))
        self.assertEqual(len(self.logged()), 2)
        self.frame((None, 100, True), (None, 300, True), (None, 500, True))  # a third one at the same time
        self.assertEqual(len(self.logged()), 3)

    def test_enter_stay_leave_and_reenter_gives_one_alert_per_person_and_zone(self):
        self.assertEqual(self.frame(("p1", 100, True)).json()["dangerCount"], 1)
        self.frame(("p1", 100, True))
        self.assertEqual(self.frame(("p1", 100, False)).json()["dangerCount"], 0)
        cache.clear()
        self.assertEqual(self.frame(("p1", 100, True)).json()["dangerCount"], 1)
        self.assertEqual(self.logged(), [("p1", 120.0)])  # one alert per person, zone and incident (alerts._log_frame)
        [incident] = IncidentAlert.objects.all()
        self.assertEqual((incident.severity, incident.danger_count, incident.is_resolved), ("High", 1, False))


class HumanConfirmationTests(SentinelTestCase):
    """A person counts as in danger only once the AI tracker saw them in 3 frames (hits); payloads without hits keep the old rule."""
    ZONE = {"label": "AI fire area F1", "level": "Danger", "polygon": [[0, 0], [640, 0], [640, 480], [0, 480]]}
    NO_HITS = object()

    def frame(self, camera, hits, fire_severity="Medium"):
        person = {"category": "Human", "confidence": 0.9, "bbox": [100, 100, 40, 150], "trackId": "P1"}
        if hits is not self.NO_HITS:
            person["hits"] = hits
        return self.post_frame(cameraId=camera, frameWidth=640, frameHeight=480, simulated=True, fireSeverity=fire_severity,
                               dangerZones=[self.ZONE], detections=[{"category": "Fire", "confidence": 0.9, "bbox": [300, 100, 100, 100]}, person])

    def test_only_a_confirmed_or_legacy_person_is_in_danger(self):
        cases = (("cam-lobby", 1, 0, "High"), ("cam-warehouse", 2, 0, "High"), ("cam-server", 3, 1, "Critical"),
                 ("drone-01", self.NO_HITS, 1, "Critical"))
        for camera, hits, danger, severity in cases:
            with self.subTest(hits=hits):
                r = self.frame(camera, hits)
                self.assertEqual((r.status_code, r.json()["dangerCount"], r.json()["humanCount"]), (202, danger, 1))
                incident = IncidentAlert.objects.get(camera_id=camera)
                self.assertEqual((incident.severity, incident.fire_detected), (severity, True))  # the fire alert is there either way
                self.assertEqual(IncidentLog.objects.filter(incident=incident, type=IncidentLogType.PERSON_IN_DANGER).count(), danger)

    def test_a_person_becomes_in_danger_on_the_third_tracked_frame(self):
        self.assertEqual([self.frame("cam-lobby", hits).json()["dangerCount"] for hits in (1, 2, 3)], [0, 0, 1])
        [incident] = IncidentAlert.objects.all()
        self.assertEqual(incident.severity, "Critical")
        self.assertEqual(IncidentLog.objects.filter(type=IncidentLogType.ESCALATED).count(), 1)  # opened High, then escalated once
        self.assertEqual(IncidentLog.objects.filter(type=IncidentLogType.PERSON_IN_DANGER).count(), 1)

    def test_malformed_hits_never_confirm_and_never_hide_the_fire(self):
        for hits in (0, -1, 2.5, True, "abc", [3]):
            with self.subTest(hits=hits):
                cache.clear()
                r = self.frame("cam-lobby", hits, fire_severity="Critical")
                self.assertEqual((r.status_code, r.json()["dangerCount"], r.json()["fireDetected"]), (202, 0, True))
        incident = IncidentAlert.objects.get(camera_id="cam-lobby")
        self.assertEqual(incident.severity, "Critical")  # a Critical fire stays an immediate Critical emergency
        self.assertFalse(IncidentLog.objects.filter(type=IncidentLogType.PERSON_IN_DANGER).exists())
        self.assertEqual(self.frame("cam-server", "3").json()["dangerCount"], 1)  # numeric strings are read like other numbers

