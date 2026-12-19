# tests/test_bridge_controls.py
import contextlib
import io
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from unittest import TestCase, mock

import requests

from backend.mqtt import bridge as bridge_module
from backend.mqtt.bridge import HomeAssistantMQTTBridge
from backend.mqtt.config import (
    ATTRIBUTES_TOPIC,
    AVAILABILITY_TOPIC,
    DIAGNOSTICS_TOPIC,
    DOOR_AVAILABILITY_TOPIC,
    CALIBRATE_CLOSED_TOPIC,
    CALIBRATE_OPEN_TOPIC,
    COMMAND_TOPIC,
    POSITION_TOPIC,
    SCAN_TOPIC,
    SCRYPTED_MOTION_TOPICS,
    STATE_TOPIC,
    STATUS_DISABLED_SET_TOPIC,
    STATUS_DISABLED_STATE_TOPIC,
    TRIGGER_TOPIC,
)
from backend.state import GLOBAL_STATE
from backend.vision import detector
from backend.vision.door_state import Command, DoorState


class FakeMQTTClient:
    """Minimal stand-in for paho's client: records subscribes and publishes."""

    def __init__(self):
        self.subscribed = []
        self.published = []

    def subscribe(self, topic, qos=0):
        self.subscribed.append(topic)

    def publish(self, topic, payload=None, qos=0, retain=False):
        self.published.append((topic, payload))

    def loop_stop(self):
        pass

    def disconnect(self):
        pass


class FakeMessage:
    def __init__(self, topic, payload):
        self.topic = topic
        self.payload = payload.encode()


def _detection(valid: bool, open_percent: int | None = None):
    """A detect_garage_status result carrying only the keys the bridge reads.

    The detector computes open_percent only inside its valid branch
    (detector.py), so a valid result always carries one and an invalid
    result never does; the assert keeps the fixture from manufacturing the
    unreachable valid=True/open_percent=None combination.
    """
    assert not valid or open_percent is not None, (
        "the detector only produces open_percent for valid detections"
    )
    return {
        "valid": valid,
        "open_percent": open_percent,
        "confidence": 0.9,
        "inference_ms": 12.0,
        "tag_detected": valid,
        "status": "PARTIALLY OPEN" if valid else "UNKNOWN",
        "y_pos": 500 if valid else None,
    }


def _open_door_state(position_pct: int = 42) -> DoorState:
    """A DoorState the machine would return for one valid mid-travel frame."""
    return DoorState(
        state="OPEN",
        ha_state="open",
        position_pct=position_pct,
        motion="still",
    )


class HAControlsStillWorkTests(TestCase):
    """The dashboard being off must not remove any Home Assistant control path."""

    def _bridge(self):
        bridge = HomeAssistantMQTTBridge(enable_web=False)
        bridge.client = FakeMQTTClient()
        return bridge

    def test_command_topics_are_subscribed_with_dashboard_off(self):
        bridge = self._bridge()
        bridge._on_connect(bridge.client, None, None, 0)
        for topic in (
            COMMAND_TOPIC,
            TRIGGER_TOPIC,
            SCAN_TOPIC,
            CALIBRATE_CLOSED_TOPIC,
            CALIBRATE_OPEN_TOPIC,
            STATUS_DISABLED_SET_TOPIC,
        ):
            assert topic in bridge.client.subscribed, f"{topic} not subscribed"
        for topic in SCRYPTED_MOTION_TOPICS:
            assert topic in bridge.client.subscribed, f"motion topic {topic} not subscribed"

    def test_scan_command_wakes_the_loop_with_dashboard_off(self):
        bridge = self._bridge()
        bridge.wake_event.clear()
        bridge._on_message(bridge.client, None, FakeMessage(SCAN_TOPIC, "scan"))
        assert bridge.wake_event.is_set()

    def test_availability_and_disable_state_published_on_connect_with_dashboard_off(self):
        bridge = self._bridge()
        bridge._on_connect(bridge.client, None, None, 0)
        published = dict(bridge.client.published)
        assert published[AVAILABILITY_TOPIC] == "online"
        assert published[STATUS_DISABLED_STATE_TOPIC] in ("ON", "OFF")


class _RecordingMQTTClient:
    """A paho stand-in that records will_set registrations instead of sending them.

    Only the surface HomeAssistantMQTTBridge.__init__ touches, so a test can
    assert what last will the bridge asked the broker to hold.
    """

    def __init__(self, *args, **kwargs):
        self.wills = []

    def username_pw_set(self, *args, **kwargs):
        pass

    def will_set(self, topic, payload=None, qos=0, retain=False):
        self.wills.append((topic, payload, qos, retain))


class DoorAvailabilityDeathSignalTests(TestCase):
    """The cover's own topic must carry a death signal, or HA never learns it died.

    The cover left the bridge-wide AVAILABILITY_TOPIC, which is the topic that
    carries the last will. A topic with no will stays retained at "online"
    through a crash, a kill -9 and a lost broker connection.
    """

    def test_cover_availability_topic_has_an_offline_last_will(self):
        with mock.patch.object(bridge_module.mqtt, "Client", _RecordingMQTTClient):
            bridge = HomeAssistantMQTTBridge(enable_web=False)
        wills = {
            topic: (payload, qos, retain)
            for topic, payload, qos, retain in bridge.client.wills
        }
        assert DOOR_AVAILABILITY_TOPIC in wills, (
            f"no last will on {DOOR_AVAILABILITY_TOPIC}; the cover would stay "
            "retained online after a crash"
        )
        payload, qos, retain = wills[DOOR_AVAILABILITY_TOPIC]
        assert payload == "offline"
        # QoS 1 and retained, so the broker can deliver it and HA can read it
        # back after a restart -- the same contract as the bridge-wide will.
        assert qos == 1 and retain is True

    def test_clean_shutdown_publishes_offline_on_the_cover_topic(self):
        bridge = HomeAssistantMQTTBridge(enable_web=False)
        bridge.client = FakeMQTTClient()
        bridge.stop()
        published = dict(bridge.client.published)
        assert published[DOOR_AVAILABILITY_TOPIC] == "offline"
        assert published[AVAILABILITY_TOPIC] == "offline"


class BridgeDoorStateIntegrationTests(TestCase):
    """The bridge feeds the door state machine; it no longer smooths on its own."""

    def _bridge(self):
        bridge = HomeAssistantMQTTBridge(enable_web=False)
        bridge.client = FakeMQTTClient()
        return bridge

    def test_no_detection_smoother_attribute(self):
        bridge = self._bridge()
        assert not hasattr(bridge, "_smoother"), "DetectionSmoother is gone from the bridge"

    def test_bridge_uses_monotonic_clock(self):
        """The machine's clock is time.monotonic(), never the wall clock."""
        bridge = self._bridge()
        with mock.patch.object(
            bridge._state_machine, "update", return_value=_open_door_state()
        ) as update, mock.patch("time.monotonic", return_value=1234.5):
            bridge._track_frame(_detection(valid=True, open_percent=42))
        assert update.call_count == 1
        assert update.call_args.args[0].now == 1234.5

    def test_invalid_detection_stays_invalid_despite_a_held_median(self):
        """valid comes from the detector, not from the estimator returning a number.

        PositionEstimator holds its window median indefinitely, so the position
        below is stale -- but valid=False is what routes the frame into
        DoorStateMachine._handle_miss instead of being trusted as a fresh read.
        """
        bridge = self._bridge()
        with mock.patch.object(
            bridge._state_machine, "update", return_value=_open_door_state()
        ) as update:
            bridge._estimator.push(40)
            bridge._track_frame(_detection(valid=False))
        observation = update.call_args.args[0]
        assert observation.valid is False
        assert observation.position_pct == 40

    def _bridge_with_temp_calibration(self):
        """Build a bridge against a temp calibration.json, cache reset both ways.

        The detector's module cache is global: it is cleared before the
        bridge loads the temp file and again on cleanup so no other suite
        inherits our temp cache or sees anyone else's.
        """
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        calib_file = Path(tmp.name) / "calibration.json"
        calib_file.write_text(json.dumps({"y_closed": 796, "y_open": 240}))
        env_patch = mock.patch.dict(os.environ, {"CALIBRATION_FILE": str(calib_file)})
        env_patch.start()
        self.addCleanup(env_patch.stop)

        def reset_detector_cache():
            detector._CALIBRATION_CACHE.clear()
            detector._CALIBRATION_MTIME = 0.0

        reset_detector_cache()
        self.addCleanup(reset_detector_cache)

        bridge = HomeAssistantMQTTBridge(enable_web=False)
        bridge.client = FakeMQTTClient()
        return bridge

    def test_in_place_save_that_moves_the_ruler_resets_position_history(self):
        """A real save mutates the cached dict in place; the bridge must still notice.

        load_calibration() returns the module cache by reference and
        save_calibration() mutates that same object, so a bridge that stored
        the reference instead of a snapshot would compare an object to itself
        and never rebuild. Against reference-storing code this test fails on
        both assertions: the stale 50 survives the next median, and the
        machine is never swapped.
        """
        bridge = self._bridge_with_temp_calibration()
        assert bridge._estimator.push(50) == 50
        machine_before = bridge._state_machine
        # The real save path: mutates the cached mapping in place and rebinds
        # the cache to the same mutated object.
        detector.save_calibration({"y_closed": 800})
        bridge._refresh_calibration()
        # Ruler moved: the stale 50 must not survive into the next median.
        assert bridge._estimator.push(None) is None
        assert bridge._state_machine is not machine_before

    def test_in_place_save_that_leaves_the_ruler_alone_keeps_state(self):
        """Any save stamps updated_at; that alone must not rebuild the machine.

        save_calibration() stamps updated_at on every save and
        handle_status_disabled writes calibration itself, so comparing the
        whole mapping would wipe confirmed state, the command window and the
        miss ladder on every save. Only the keys in _RULER_KEYS move the
        ruler. This fails against a snapshot fix that still compares the
        whole mapping.
        """
        bridge = self._bridge_with_temp_calibration()
        assert bridge._estimator.push(50) == 50
        machine_before = bridge._state_machine
        detector.save_calibration({"status_disabled": True})
        bridge._refresh_calibration()
        assert bridge._state_machine is machine_before
        assert bridge._estimator.push(None) == 50

    def test_recibration_change_resets_position_history(self):
        """Re-declaring reference_resolution clears the estimator like any ruler move.

        reference_resolution is the calibration's declared reference size, not
        the camera's live frame size: the detector does not report frame
        dimensions, so a recalibration is the only way a resolution change ever
        reaches the bridge (see the _RULER_KEYS comment). This covers the key's
        membership in _RULER_KEYS, which the y_closed test does not.
        """
        bridge = self._bridge_with_temp_calibration()
        assert bridge._estimator.push(50) == 50
        machine_before = bridge._state_machine
        detector.save_calibration({"reference_resolution": [1920, 1080]})
        bridge._refresh_calibration()
        assert bridge._estimator.push(None) is None
        assert bridge._state_machine is not machine_before

    def test_position_window_change_rebuilds_the_estimator(self):
        """position_window is watched, so it must also be re-applied.

        PositionEstimator fixes its maxlen at construction, so clearing the
        window is not enough: the next pushes have to honour the new size. The
        median of [10, 20, 30] over a window of 2 is 25, not 20.
        """
        bridge = self._bridge_with_temp_calibration()
        detector.save_calibration({"position_window": 2})
        bridge._refresh_calibration()
        bridge._estimator.push(10)
        bridge._estimator.push(20)
        assert bridge._estimator.push(30) == 25

    def test_misordered_stall_config_keeps_the_previous_ruler(self):
        """A bad calibration must not escape into the per-frame poll path.

        DoorStateConfig.from_calibration raises on stall_frames <= a
        confirmation run, and _refresh_calibration runs every frame from a loop
        with no generic handler, so an escaping raise would kill the tracking
        thread for good. A hand-edited file that also moves a ruler key is what
        reaches the rebuild: stall_frames alone is not in _RULER_KEYS, so the
        change would return early and never validate.
        """
        bridge = self._bridge_with_temp_calibration()
        assert bridge._estimator.push(50) == 50
        config_before = bridge._state_config
        machine_before = bridge._state_machine
        detector.save_calibration({"y_closed": 800, "stall_frames": 2})
        bridge._refresh_calibration()
        # The whole adoption is refused, not half-applied: no new machine, and
        # the snapshot still describes the ruler the machine was built from.
        assert bridge._state_config is config_before
        assert bridge._state_machine is machine_before
        assert bridge._calibration["y_closed"] == 796
        assert bridge._estimator.push(None) == 50

    def test_bad_position_window_keeps_the_previous_ruler_intact(self):
        """A bad position_window must be refused whole, not half-applied.

        DoorStateMachine and PositionEstimator are both constructed while
        adopting a calibration, and a hand-edited position_window of "5" or -1
        raises from deque(maxlen=...) rather than from from_calibration. Both
        constructions have to sit inside the same guard: if the estimator
        raised after the state machine had already been assigned, the bridge
        would keep holding a new machine and calibration against an old
        estimator -- the exact half-committed drift the rejection exists to
        prevent. Asserting all three pieces of state together is what catches
        that mistake; an estimator-only assertion would not.
        """
        bridge = self._bridge_with_temp_calibration()
        assert bridge._estimator.push(50) == 50
        calibration_before = dict(bridge._calibration)
        config_before = bridge._state_config
        machine_before = bridge._state_machine
        estimator_before = bridge._estimator
        # y_closed moves the ruler so the change is not skipped by the early
        # return, and position_window is the key that raises.
        detector.save_calibration({"y_closed": 800, "position_window": "5"})
        bridge._refresh_calibration()
        assert bridge._state_config is config_before
        assert bridge._state_machine is machine_before
        assert bridge._estimator is estimator_before
        assert bridge._calibration == calibration_before
        # The previous ruler still works: the survivor is a live estimator, not
        # a stranded one.
        assert bridge._estimator.push(None) == 50

    def test_negative_position_window_is_refused_too(self):
        """A negative window raises ValueError from deque, a different type.

        The guard catches (ValueError, TypeError); this pins the ValueError
        arm, which a only-TypeError guard would let escape into the poll loop.
        """
        bridge = self._bridge_with_temp_calibration()
        machine_before = bridge._state_machine
        detector.save_calibration({"y_closed": 800, "position_window": -1})
        bridge._refresh_calibration()
        assert bridge._state_machine is machine_before
        assert bridge._calibration["y_closed"] == 796

    def test_cold_start_holds_state_and_position_until_first_valid_detection(self):
        """The cold-start gate holds on STATE/POSITION; stale/degraded reach ATTRIBUTES.

        Telemetry topics (CONFIDENCE, INFERENCE, POLL_INTERVAL) do publish on the
        invalid frame by design, so this pins the two topics that must not
        fabricate a position, plus the attributes payload.

        Drives the real poll loop with one invalid frame then one valid
        frame: nothing may reach the client before the valid detection, and
        the ATTRIBUTES payload must carry the machine's stale/degraded flags.
        """
        bridge = HomeAssistantMQTTBridge(enable_web=False, publish_camera=False)
        bridge.client = FakeMQTTClient()
        detections = iter(
            [_detection(valid=False), _detection(valid=True, open_percent=42)]
        )
        frames = [0]

        def fake_wait(timeout=None):
            frames[0] += 1
            if frames[0] >= 2:
                bridge.running = False

        previous_disabled = GLOBAL_STATE.status_disabled
        GLOBAL_STATE.status_disabled = False
        try:
            with mock.patch.object(
                bridge_module, "take_snapshot", return_value="snapshots/ha_live.jpg"
            ), mock.patch.object(
                bridge_module,
                "detect_garage_status",
                side_effect=lambda **kwargs: next(detections),
            ), mock.patch.object(
                bridge.wake_event, "wait", side_effect=fake_wait
            ):
                bridge.run()
        finally:
            GLOBAL_STATE.status_disabled = previous_disabled

        state_pubs = [p for t, p in bridge.client.published if t == STATE_TOPIC]
        position_pubs = [p for t, p in bridge.client.published if t == POSITION_TOPIC]
        # The invalid cold-start frame published nothing rather than
        # fabricating closed at 0%. The valid frame publishes POSITION but no
        # STATE: at 42% the door is mid-travel, and the machine maps only near
        # the endpoints, so ha_state is None there. Publishing it would put
        # "unknown" on STATE_TOPIC, which is not one of the cover's declared
        # state values (open/opening/closed/closing) and has no Home Assistant
        # mapping. Do not "restore" this to 1 without knowing that is exactly
        # what the `ha_state != UNMAPPED_STATE` term in the publish_state gate
        # removed -- the availability publish is unrelated and still runs.
        assert len(state_pubs) == 0
        assert position_pubs == ["42"]
        attrs = json.loads(dict(bridge.client.published)[ATTRIBUTES_TOPIC])
        assert "stale" in attrs and "degraded" in attrs
        assert attrs["stale"] is False and attrs["degraded"] is False

    def test_status_disabled_before_first_valid_detection_reports_closed(self):
        """A disabled door reports closed/0% before any valid detection.

        The cold-start gate is ``(self._seen_valid or GLOBAL_STATE.status_disabled)``,
        so disabling status deliberately bypasses the hold: an operator who
        turns the door off is asserting its state, and that assertion must not
        wait on a detection. This pins both halves of the availability pairing
        in that window -- STATE/POSITION carry the overridden closed/0, and
        DOOR_AVAILABILITY stays online.

        It also pins why the state gate keys on the resolved ha_state rather
        than door_state.ha_state: the machine has nothing to map at cold start
        (ha_state is None), but the override resolves it to "closed", which is
        a declared cover state and must not be withheld.
        """
        bridge = HomeAssistantMQTTBridge(enable_web=False, publish_camera=False)
        bridge.client = FakeMQTTClient()
        detections = iter([_detection(valid=False)])
        frames = [0]

        def fake_wait(timeout=None):
            frames[0] += 1
            if frames[0] >= 1:
                bridge.running = False

        previous_disabled = GLOBAL_STATE.status_disabled
        GLOBAL_STATE.status_disabled = True
        try:
            with mock.patch.object(
                bridge_module, "take_snapshot", return_value="snapshots/ha_live.jpg"
            ), mock.patch.object(
                bridge_module,
                "detect_garage_status",
                side_effect=lambda **kwargs: next(detections),
            ), mock.patch.object(
                bridge.wake_event, "wait", side_effect=fake_wait
            ):
                bridge.run()
        finally:
            GLOBAL_STATE.status_disabled = previous_disabled

        published = dict(bridge.client.published)
        assert published[STATE_TOPIC] == "closed"
        assert published[POSITION_TOPIC] == "0"
        # The frame said online; run()'s finally block then publishes the
        # clean-shutdown "offline". A dict() collapses repeats to the last,
        # so read the ordered publishes to tell the two apart.
        door_avail = [
            p for t, p in bridge.client.published if t == DOOR_AVAILABILITY_TOPIC
        ]
        assert door_avail == ["online", "offline"]
        # The machine really had nothing to map here, which is the whole point:
        # the published "closed" comes from the override, not the machine.
        assert bridge._seen_valid is False

    def _run_one_frame(self, detection, status_disabled=False):
        """Drive the real poll loop for a single frame and return what published."""
        bridge = HomeAssistantMQTTBridge(enable_web=False, publish_camera=False)
        bridge.client = FakeMQTTClient()
        detections = iter([detection])
        frames = [0]

        def fake_wait(timeout=None):
            frames[0] += 1
            if frames[0] >= 1:
                bridge.running = False

        previous_disabled = GLOBAL_STATE.status_disabled
        GLOBAL_STATE.status_disabled = status_disabled
        try:
            with mock.patch.object(
                bridge_module, "take_snapshot", return_value="snapshots/ha_live.jpg"
            ), mock.patch.object(
                bridge_module,
                "detect_garage_status",
                side_effect=lambda **kwargs: next(detections),
            ), mock.patch.object(
                bridge.wake_event, "wait", side_effect=fake_wait
            ):
                bridge.run()
        finally:
            GLOBAL_STATE.status_disabled = previous_disabled
        return bridge

    def test_a_detection_error_costs_one_frame_not_the_loop(self):
        """A raising detector is survived, and is not counted as a camera failure.

        detect_garage_status reads five calibration keys per frame and the loop's
        only handler for that call is the one under test, so a hand-edited value
        of the wrong type would otherwise end tracking for good. The frame after
        the error must publish normally.

        The counter is the sharper assertion: a detection error says nothing about
        the camera, so it must leave _consecutive_snapshot_failures alone. If the
        detection boundary were allowed to feed that counter, a bad calibration
        value would take the cover offline -- two unrelated failures sharing one
        budget.
        """
        bridge = HomeAssistantMQTTBridge(enable_web=False, publish_camera=False)
        bridge.client = FakeMQTTClient()
        calls = [0]

        def detect(**kwargs):
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("bad calibration value")
            # Clear running on the frame that succeeds. The detection handler ends
            # in sleep(IDLE_INTERVAL) then continue, back to an unbounded
            # `while self.running`, so this flag is the only way out: a stub that
            # raises every frame never returns, and the handler catches Exception,
            # so a sentinel exception cannot escape it either.
            bridge.running = False
            return _detection(valid=True, open_percent=42)

        with mock.patch.object(
            bridge_module, "take_snapshot", return_value="snapshots/ha_live.jpg"
        ), mock.patch.object(
            bridge_module, "detect_garage_status", side_effect=detect
        ), mock.patch("time.sleep"), mock.patch.object(
            bridge.wake_event, "wait"
        ):
            bridge.run()

        positions = [
            payload
            for topic, payload in bridge.client.published
            if topic == POSITION_TOPIC
        ]
        assert positions == ["42"]
        assert bridge._consecutive_snapshot_failures == 0

    def test_mid_travel_publishes_position_and_no_undeclared_state(self):
        """Mid-travel publishes POSITION and stays online, but publishes no STATE.

        The state machine maps a door only near the endpoints: driven with a
        fixed 42% it stays ha_state=None for hundreds of consecutive valid
        frames. Mid-travel is therefore the steady state for a moving door,
        not a cold-start edge case, and the gate has to hold for the whole
        journey.

        So a mid-travel frame must publish the position (the sensor is useless
        if it goes dark while the door moves) and must not publish STATE:
        "unknown" is not one of the cover's declared state values
        (open/opening/closed/closing) and has no Home Assistant mapping.
        Availability keys on evidence rather than on the mapping, so the cover
        stays online for the whole journey.
        """
        bridge = self._run_one_frame(_detection(valid=True, open_percent=42))
        published = dict(bridge.client.published)

        assert published[POSITION_TOPIC] == "42"
        assert STATE_TOPIC not in published
        # Ordered, because run()'s finally block appends the clean-shutdown
        # "offline" behind the frame's "online" (see the cold-start test).
        door_avail = [
            p for t, p in bridge.client.published if t == DOOR_AVAILABILITY_TOPIC
        ]
        assert door_avail == ["online", "offline"]

    def test_no_evidence_takes_the_cover_offline(self):
        """Before any valid detection the cover is unavailable, not merely silent.

        With no evidence there is no position to publish either, so an
        unavailable cover is the honest representation: the last retained
        state stays behind it rather than being replaced by a fabrication.
        """
        bridge = self._run_one_frame(_detection(valid=False))
        published = dict(bridge.client.published)

        assert STATE_TOPIC not in published
        assert POSITION_TOPIC not in published
        assert published[DOOR_AVAILABILITY_TOPIC] == "offline"

    def test_diagnostics_payload_carries_the_health_fields_and_rejection_reason(self):
        """The diagnostics sensor reports bridge health on every frame.

        Mid-travel is the frame used here because it is the case that proves
        the sensor is bridge-wide rather than door-scoped: the cover has no
        mapped state at all, yet diagnostics still reports. The field set is
        pinned exactly, so an eighth field cannot ride along unnoticed.
        """
        bridge = self._run_one_frame(_detection(valid=True, open_percent=42))
        published = dict(bridge.client.published)
        diagnostics = json.loads(published[DIAGNOSTICS_TOPIC])
        assert set(diagnostics) == {
            "door_state",
            "stale",
            "degraded",
            "fault",
            "detection_rate",
            "last_confirmed_at",
            "rejection_reason",
        }

    def test_rejection_reason_reaches_the_published_payloads(self):
        """A rejected detection must say why on the wire, not only in the return.

        The detector has always produced rejection_reason, but no production
        code read it, so an operator whose marker shrank past the size gate saw
        valid=false and degraded=true with no way to tell "marker not found"
        from implausible_size from out_of_travel. This is the seam that makes
        the branch's most likely field failure diagnosable.
        """
        detection = _detection(valid=False)
        detection["rejection_reason"] = "implausible_size"
        bridge = self._run_one_frame(detection)
        published = dict(bridge.client.published)
        attrs = json.loads(published[ATTRIBUTES_TOPIC])
        diagnostics = json.loads(published[DIAGNOSTICS_TOPIC])
        assert attrs["rejection_reason"] == "implausible_size"
        assert diagnostics["rejection_reason"] == "implausible_size"

    def test_status_disabled_still_overrides(self):
        """The disabled override applies after the state machine, not before."""
        bridge = self._bridge()
        door_state = DoorState(
            state="OPEN", ha_state="open", position_pct=100, motion="still"
        )
        GLOBAL_STATE.status_disabled = True
        try:
            ha_state, pct, motion = bridge._resolve_publish(door_state)
        finally:
            GLOBAL_STATE.status_disabled = False
        assert ha_state == "closed"
        assert pct == 0
        assert motion == "disabled"


class DeadCameraAvailabilityTests(TestCase):
    """A dead camera must reach the cover's availability topic.

    The failure path now feeds the state machine a miss observation, so the
    miss ladder does see a dead camera -- but it fires on every miss (camera
    failure or detection miss alike) and so cannot carry this policy:
    availability stays counter-driven. The bridge keeps its own
    consecutive-failure counter for that, and a single transient blip must not
    flap the cover.
    """

    def _bridge_over_snapshot_outcomes(self, outcomes):
        """Drive the poll loop over ``outcomes`` then stop.

        Each "fail" raises out of take_snapshot; anything else returns a usable
        path. The loop is stopped from inside both mocks, because the two paths
        leave run() differently: a failure continues before the
        wake_event.wait a success frame ends on, so neither stub alone stops
        the loop and the other one spins forever.
        """
        bridge = HomeAssistantMQTTBridge(enable_web=False, publish_camera=False)
        bridge.client = FakeMQTTClient()
        calls = [0]

        def snapshot(**kwargs):
            calls[0] += 1
            if calls[0] <= len(outcomes) and outcomes[calls[0] - 1] == "fail":
                raise RuntimeError("camera unreachable")
            return "snapshots/ha_live.jpg"

        def stop_after_outcomes(*_args, **_kwargs):
            """Clear running once every outcome has been consumed.

            Both exit points need it: a failing frame continues before the
            wake_event.wait a successful frame ends on, so a stub covering only
            one path leaves the other spinning forever.
            """
            if calls[0] >= len(outcomes):
                bridge.running = False

        with mock.patch.object(
            bridge_module, "take_snapshot", side_effect=snapshot
        ), mock.patch.object(
            bridge_module,
            "detect_garage_status",
            return_value=_detection(valid=True, open_percent=42),
        ), mock.patch.object(
            bridge.wake_event, "wait", side_effect=stop_after_outcomes
        ), mock.patch("time.sleep", side_effect=stop_after_outcomes):
            bridge.run()
        return bridge

    def _loop_availability_publishes(self, bridge):
        """The DOOR_AVAILABILITY payloads the loop itself published.

        run()'s finally block calls stop(), which publishes a final "offline";
        that is shutdown noise, not part of the sequence under test.
        """
        return [
            payload
            for topic, payload in bridge.client.published
            if topic == DOOR_AVAILABILITY_TOPIC
        ][:-1]

    def test_a_single_snapshot_blip_does_not_take_the_cover_offline(self):
        bridge = self._bridge_over_snapshot_outcomes(["fail"])
        assert self._loop_availability_publishes(bridge) == []

    def test_consecutive_snapshot_failures_take_the_cover_offline(self):
        """Exactly one "offline", on the limit'th failure -- not one per frame."""
        limit = bridge_module.SNAPSHOT_FAILURE_LIMIT
        bridge = self._bridge_over_snapshot_outcomes(["fail"] * limit)
        assert self._loop_availability_publishes(bridge) == ["offline"]

    def test_the_first_successful_snapshot_brings_the_cover_back(self):
        limit = bridge_module.SNAPSHOT_FAILURE_LIMIT
        bridge = self._bridge_over_snapshot_outcomes(["fail"] * limit + ["ok"])
        # The counter recovering republishes what the evidence says, not
        # "online" unconditionally: this frame is the first to reach the camera
        # again but still no valid detection has been seen, so the recovery
        # publish is another "offline". The third "online" is the ordinary
        # per-frame publish later in that same frame, once the valid detection
        # has produced the evidence. Gating both on evidence is what stops the
        # recovery path from claiming "online" on a cover with nothing to show.
        assert self._loop_availability_publishes(bridge) == [
            "offline",
            "offline",
            "online",
        ]
        assert bridge._consecutive_snapshot_failures == 0

    def test_recovery_with_existing_evidence_brings_the_cover_back_online(self):
        """A healthy camera that fails up to the limit then recovers goes online.

        This is the sequence a healthy camera actually runs: a valid detection
        on the opening frame sets _seen_valid before any failure begins, so the
        counter's recovery publish -- which keys on evidence, not on the
        counter -- is "online". The trailing "online" is the ordinary per-frame
        publish of that same recovery frame. The False-side sibling test above
        pins the cold-start case; this one pins the path that runs in the field.
        """
        limit = bridge_module.SNAPSHOT_FAILURE_LIMIT
        bridge = self._bridge_over_snapshot_outcomes(
            ["ok"] + ["fail"] * limit + ["ok"]
        )
        assert self._loop_availability_publishes(bridge) == [
            "online",
            "offline",
            "online",
            "online",
        ]
        assert bridge._consecutive_snapshot_failures == 0


class CameraFailureMissLadderTests(TestCase):
    """A camera failure must reach the state machine, and must not eat commands.

    The snapshot-failure path used to continue before the state machine, so
    the miss ladder and health window never saw a dead camera. It now feeds
    the machine a miss observation. The two mechanisms stay independent and
    both run: the SNAPSHOT_FAILURE_LIMIT counter still owns
    DOOR_AVAILABILITY_TOPIC (counter-driven, not ladder-driven), and the
    ladder only gates per-frame state. The mailbox is deliberately NOT
    drained on a failure frame: a command issued during an outage is held,
    not consumed, and applies on the first recovered frame.
    """

    def _drive_snapshot_outcomes(self, outcomes):
        """Run the poll loop over ``outcomes`` via the existing driver.

        DeadCameraAvailabilityTests._bridge_over_snapshot_outcomes builds and
        runs its own bridge and never reads ``self``, so calling it unbound
        on this test's ``self`` is safe.
        """
        return DeadCameraAvailabilityTests._bridge_over_snapshot_outcomes(self, outcomes)

    def test_camera_failure_feeds_the_miss_ladder(self):
        """One failing frame must leave one miss on the ladder and one False."""
        bridge = self._drive_snapshot_outcomes(["fail"])
        assert bridge._state_machine._miss_count == 1
        assert bridge._state_machine._health[-1] is False

    def test_camera_failure_does_not_touch_availability_counter(self):
        """Both mechanisms ran: the counter counted, the ladder saw a miss.

        The state-machine call on the failure path must not leak into the
        SNAPSHOT_FAILURE_LIMIT counter: one failure leaves the counter at
        exactly 1 (unchanged behavior), while the machine also sees a miss.
        """
        bridge = self._drive_snapshot_outcomes(["fail"])
        assert bridge._consecutive_snapshot_failures == 1
        assert bridge._state_machine._miss_count == 1

    def test_command_during_camera_outage_applies_on_recovery(self):
        """Review Focus #1: a command issued during an outage is held, not lost.

        The failure frame must not drain the mailbox -- the OPEN queued while
        the camera is down has to survive the failing frame -- and the first
        recovered frame must consume it.
        """
        open_command = Command(kind="open", direction="opening", at=time.monotonic())
        pending_after_the_failure = []
        original_note_success = HomeAssistantMQTTBridge._note_snapshot_success

        def queue_command_before_the_loop(bridge):
            # The operator issues OPEN while the camera is down: the command
            # is in the mailbox before the first (failing) frame runs.
            # _start_web_server is the only pre-loop hook in run() that the
            # loop driver does not patch.
            bridge._command_mailbox.submit(open_command)
            return None

        def record_before_the_recovery_frame_drains(bridge):
            # _note_snapshot_success runs on the recovery frame, after the
            # snapshot succeeded and before _track_frame drains the mailbox:
            # whatever still sits in the mailbox is what the failure frame
            # left behind. Single-threaded test, so reading the slot directly
            # is a safe non-consuming peek.
            pending_after_the_failure.append(bridge._command_mailbox._item)
            original_note_success(bridge)

        with mock.patch.object(
            HomeAssistantMQTTBridge,
            "_start_web_server",
            autospec=True,
            side_effect=queue_command_before_the_loop,
        ), mock.patch.object(
            HomeAssistantMQTTBridge,
            "_note_snapshot_success",
            autospec=True,
            side_effect=record_before_the_recovery_frame_drains,
        ):
            bridge = self._drive_snapshot_outcomes(["fail", "ok"])

        # The failure frame must not have consumed the queued command...
        assert pending_after_the_failure == [open_command], (
            "the failure frame drained the mailbox; the queued command was "
            "consumed during the outage instead of being held"
        )
        # ...and the recovered frame must have consumed it.
        assert bridge._command_mailbox.drain() is None


class CommandMailboxHandoffTests(TestCase):
    """The MQTT thread and the poll loop must not lose a command between them.

    The old single-slot ``_pending_command`` was read-then-cleared in two
    unsynchronized steps by _track_frame, so a command submitted between the
    read and the clear was silently dropped. The Mailbox puts submit and drain
    under one lock: the newest submission wins and drain is atomic, so no
    command can fall into that window.
    """

    def _bridge(self):
        # ha_url/ha_token default from the environment, so pin them empty
        # (mirrors OffThreadExternalCallTests._bridge): a stray HA_URL must
        # not let these tests reach the real HA endpoint.
        bridge = HomeAssistantMQTTBridge(enable_web=False, ha_url="", ha_token="")
        bridge.client = FakeMQTTClient()
        return bridge

    def test_on_message_open_submits_a_command_to_the_mailbox(self):
        bridge = self._bridge()
        # COMMAND_TOPIC carries the OPEN payload through the command branch.
        # (TRIGGER_TOPIC would not do: the "trigger" in topic branch fires
        # afterwards and overwrites the open command with a trigger command.)
        bridge._on_message(bridge.client, None, FakeMessage(COMMAND_TOPIC, "OPEN"))
        command = bridge._command_mailbox.drain()
        assert command is not None, "the OPEN command never reached the mailbox"
        assert command.kind == "open"
        assert command.direction == "opening"
        # Drain takes the slot: a second drain must find nothing.
        assert bridge._command_mailbox.drain() is None

    def test_last_command_wins_across_the_read_clear_window(self):
        """Two commands queued before the loop drains: the newest must survive.

        This is the window the old slot lost commands in: a STOP arriving
        while an OPEN is still pending must not be dropped, and the loop must
        act on the newest intent.
        """
        bridge = self._bridge()
        bridge._on_message(bridge.client, None, FakeMessage(COMMAND_TOPIC, "OPEN"))
        bridge._on_message(bridge.client, None, FakeMessage(COMMAND_TOPIC, "STOP"))
        command = bridge._command_mailbox.drain()
        assert command is not None, "the queued command vanished instead of winning"
        assert command.kind == "stop"

    def test_track_frame_consumes_exactly_one_command(self):
        bridge = self._bridge()
        bridge._on_message(bridge.client, None, FakeMessage(COMMAND_TOPIC, "OPEN"))
        bridge._track_frame(_detection(valid=True, open_percent=42))
        # The frame drained the command; the slot must not hand it out twice.
        assert bridge._command_mailbox.drain() is None


class OffThreadExternalCallTests(TestCase):
    """Blocking external calls must not run on the MQTT callback thread.

    The callback thread used to run the HA garage-button press and the
    calibration handlers inline, so one slow Home Assistant endpoint or
    camera stalled every other command until it finished. Both now leave
    through the bridge's TaskRunner, and a transient press failure is
    retried while a permanent one is reported loudly without retrying.
    """

    def _bridge(self, **kwargs):
        # ha_url/ha_token default from the environment, so pin them empty
        # unless a test opts in: a stray HA_URL must not let a test reach
        # the real HA endpoint.
        kwargs.setdefault("ha_url", "")
        kwargs.setdefault("ha_token", "")
        bridge = HomeAssistantMQTTBridge(enable_web=False, **kwargs)
        bridge.client = FakeMQTTClient()
        return bridge

    def test_calibration_handlers_run_off_the_callback_thread(self):
        """The handler must run on the TaskRunner worker, not the callback thread.

        The real TaskRunner executes the task -- submit is deliberately NOT
        mocked -- so the assertion is that the handler's thread is the
        worker's, and that _on_message did not wait for it.
        """
        bridge = self._bridge()
        ran_on = []
        done = threading.Event()

        def fake_calibrate_closed(client, webhook_url, wake_event):
            ran_on.append(threading.current_thread().name)
            done.set()

        with mock.patch.object(
            bridge_module.cal, "calibrate_closed", fake_calibrate_closed
        ):
            bridge._on_message(
                bridge.client, None, FakeMessage(CALIBRATE_CLOSED_TOPIC, "x")
            )
            # _on_message returns without waiting; the worker runs the handler.
            assert done.wait(timeout=5), "calibrate_closed never ran"
        assert ran_on and ran_on[0] != threading.current_thread().name, (
            f"calibrate_closed ran on the MQTT callback thread: {ran_on}"
        )

    def test_ha_button_press_raises_on_transient_and_retries(self):
        """A timeout is transient: retry the press and succeed on attempt two."""
        bridge = self._bridge(ha_url="http://ha.local:8123", ha_token="tok")
        ok = mock.Mock(status_code=200, text="")
        with mock.patch.object(
            bridge_module.requests,
            "post",
            side_effect=[requests.exceptions.Timeout("read timed out"), ok],
        ) as post, mock.patch("time.sleep") as sleep:
            bridge.trigger_garage_button()
        assert post.call_count == 2, post.call_args_list
        sleep.assert_called_once()

    def test_ha_button_press_does_not_retry_a_4xx(self):
        """A 401 is permanent: report loudly, do not retry, do not raise.

        A bad token fails every attempt identically, so retrying only
        delays the inevitable (Review Focus #4).
        """
        bridge = self._bridge(ha_url="http://ha.local:8123", ha_token="bad-token")
        unauthorized = mock.Mock(status_code=401, text="Unauthorized")
        stderr = io.StringIO()
        with mock.patch.object(
            bridge_module.requests, "post", return_value=unauthorized
        ) as post, mock.patch("time.sleep") as sleep, contextlib.redirect_stderr(stderr):
            bridge.trigger_garage_button()  # must not raise
        assert post.call_count == 1, post.call_args_list
        sleep.assert_not_called()
        assert "401" in stderr.getvalue(), stderr.getvalue()


class OpenCommandDebounceTests(TestCase):
    """The trigger is a toggle: a duplicate OPEN must not press it twice.

    20:57 incident: a second door/set OPEN while the door was opening at
    43% pressed the wall-button trigger again and reversed the door back
    down. OPEN is ignored while the door is open and debounced against
    fast retries; a genuine retry after the debounce window still goes.
    """

    def _bridge(self):
        bridge = HomeAssistantMQTTBridge(enable_web=False, ha_url="", ha_token="")
        bridge.client = FakeMQTTClient()
        return bridge

    def test_duplicate_open_within_debounce_presses_once(self):
        bridge = self._bridge()
        bridge._seen_valid = True  # past cold start; this test is about debounce
        clock = [1000.0]
        presses = []
        with mock.patch("time.monotonic", side_effect=lambda: clock[0]), mock.patch.object(
            bridge, "trigger_garage_button", side_effect=lambda: presses.append(1)
        ), mock.patch.object(bridge._task_runner, "submit", side_effect=lambda fn: fn()):
            bridge._on_message(bridge.client, None, FakeMessage(COMMAND_TOPIC, "OPEN"))
            clock[0] += 5.0
            bridge._on_message(bridge.client, None, FakeMessage(COMMAND_TOPIC, "OPEN"))
            clock[0] += 30.0
            bridge._on_message(bridge.client, None, FakeMessage(COMMAND_TOPIC, "OPEN"))
        assert len(presses) == 2, presses

    def test_open_before_any_valid_frame_is_ignored(self):
        # Cold start with the door parked open must not blindly toggle:
        # no valid frame means no evidence of door position.
        bridge = self._bridge()
        presses = []
        with mock.patch.object(
            bridge, "trigger_garage_button", side_effect=lambda: presses.append(1)
        ), mock.patch.object(bridge._task_runner, "submit", side_effect=lambda fn: fn()):
            bridge._on_message(bridge.client, None, FakeMessage(COMMAND_TOPIC, "OPEN"))
        assert presses == []
