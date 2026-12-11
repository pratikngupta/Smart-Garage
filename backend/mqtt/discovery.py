"""Home Assistant MQTT Discovery payloads for Cover, Sensors, Buttons & Camera."""
import json

from .config import (
    AVAILABILITY_TOPIC,
    ATTRIBUTES_TOPIC,
    BASE_TOPIC,
    CALIBRATE_CLOSED_TOPIC,
    CALIBRATE_OPEN_TOPIC,
    COMMAND_TOPIC,
    CONFIDENCE_TOPIC,
    DIAGNOSTICS_TOPIC,
    DOOR_AVAILABILITY_TOPIC,
    IMAGE_TOPIC,
    INFERENCE_TOPIC,
    MOTION_TOPIC,
    POSITION_TOPIC,
    POLL_INTERVAL_TOPIC,
    SCRYPTED_MOTION_DEVICE_IDS,
    STATE_TOPIC,
    STATUS_DISABLED_SET_TOPIC,
    STATUS_DISABLED_STATE_TOPIC,
    SCAN_TOPIC,
)


def publish_discovery(client, discovery_prefix: str, publish_camera: bool = True) -> None:
    """Publishes Home Assistant MQTT Discovery payloads for Cover, Sensor & Camera."""
    device_info = {
        "identifiers": ["garage_camera_door_tracker"],
        "name": "Garage Door Camera Vision",
        "model": "Vision AI Door Tracker",
        "manufacturer": "Scrypted Vision",
        "sw_version": "1.0.0",
    }

    # 1. Cover Entity -> cover.garage_camera_vision
    cover_config = {
        "name": "Garage Camera Vision",
        "unique_id": "garage_camera_vision_door",
        "object_id": "garage_camera_vision",
        "device_class": "garage",
        "state_topic": STATE_TOPIC,
        "position_topic": POSITION_TOPIC,
        "command_topic": COMMAND_TOPIC,
        "payload_open": "OPEN",
        "payload_close": "CLOSE",
        "payload_stop": "STOP",
        "json_attributes_topic": ATTRIBUTES_TOPIC,
        "availability_topic": DOOR_AVAILABILITY_TOPIC,
        "payload_available": "online",
        "payload_not_available": "offline",
        "state_open": "open",
        "state_opening": "opening",
        "state_closed": "closed",
        "state_closing": "closing",
        "position_open": 100,
        "position_closed": 0,
        "device": device_info,
    }
    client.publish(
        f"{discovery_prefix}/cover/garage_camera/vision/config",
        json.dumps(cover_config),
        qos=1,
        retain=True,
    )

    # 2. Position Sensor -> sensor.garage_camera_door_position
    pos_sensor_config = {
        "name": "Garage Camera Door Position",
        "unique_id": "garage_camera_door_position",
        "object_id": "garage_camera_door_position",
        "state_topic": POSITION_TOPIC,
        "unit_of_measurement": "%",
        "state_class": "measurement",
        "icon": "mdi:garage-open-variant",
        "availability_topic": AVAILABILITY_TOPIC,
        "device": device_info,
    }
    client.publish(
        f"{discovery_prefix}/sensor/garage_camera/position/config",
        json.dumps(pos_sensor_config),
        qos=1,
        retain=True,
    )

    # 3. Confidence Sensor -> sensor.garage_camera_confidence
    sensor_config = {
        "name": "Garage Camera Detection Confidence",
        "unique_id": "garage_camera_door_confidence",
        "object_id": "garage_camera_confidence",
        "state_topic": CONFIDENCE_TOPIC,
        "unit_of_measurement": "%",
        "state_class": "measurement",
        "icon": "mdi:percent",
        "availability_topic": AVAILABILITY_TOPIC,
        "device": device_info,
    }
    client.publish(
        f"{discovery_prefix}/sensor/garage_camera/confidence/config",
        json.dumps(sensor_config),
        qos=1,
        retain=True,
    )

    # 4. Inference Time Sensor -> sensor.garage_camera_inference_time
    inf_sensor_config = {
        "name": "Garage Camera Inference Time",
        "unique_id": "garage_camera_door_inference_time",
        "object_id": "garage_camera_inference_time",
        "state_topic": INFERENCE_TOPIC,
        "unit_of_measurement": "ms",
        "state_class": "measurement",
        "entity_category": "diagnostic",
        "icon": "mdi:timer-outline",
        "availability_topic": AVAILABILITY_TOPIC,
        "device": device_info,
    }
    client.publish(
        f"{discovery_prefix}/sensor/garage_camera/inference_time/config",
        json.dumps(inf_sensor_config),
        qos=1,
        retain=True,
    )

    # 5. Camera Entity (Annotated Feed)
    if publish_camera:
        camera_config = {
            "name": "Garage Door Status Camera",
            "unique_id": "garage_camera_annotated_feed",
            "topic": IMAGE_TOPIC,
            "availability_topic": AVAILABILITY_TOPIC,
            "device": device_info,
        }
        client.publish(
            f"{discovery_prefix}/camera/garage_camera/annotated/config",
            json.dumps(camera_config),
            qos=1,
            retain=True,
        )

    # 6. Button Entity -> button.garage_camera_scan_now
    scan_button_config = {
        "name": "Garage Camera Scan Now",
        "unique_id": "garage_camera_scan_now_button",
        "object_id": "garage_camera_scan_now",
        "command_topic": SCAN_TOPIC,
        "payload_press": "SCAN",
        "icon": "mdi:camera-retake-outline",
        "availability_topic": AVAILABILITY_TOPIC,
        "device": device_info,
    }
    client.publish(
        f"{discovery_prefix}/button/garage_camera/scan/config",
        json.dumps(scan_button_config),
        qos=1,
        retain=True,
    )

    # 7. Button Entity -> button.garage_camera_calibrate_closed
    cal_closed_config = {
        "name": "Garage Camera Calibrate Closed",
        "unique_id": "garage_camera_calibrate_closed_button",
        "object_id": "garage_camera_calibrate_closed",
        "command_topic": CALIBRATE_CLOSED_TOPIC,
        "payload_press": "CALIBRATE",
        "icon": "mdi:camera-metering-spot",
        "availability_topic": AVAILABILITY_TOPIC,
        "device": device_info,
    }
    client.publish(
        f"{discovery_prefix}/button/garage_camera/calibrate_closed/config",
        json.dumps(cal_closed_config),
        qos=1,
        retain=True,
    )

    # 8. Button Entity -> button.garage_camera_calibrate_open
    cal_open_config = {
        "name": "Garage Camera Calibrate Open",
        "unique_id": "garage_camera_calibrate_open_button",
        "object_id": "garage_camera_calibrate_open",
        "command_topic": CALIBRATE_OPEN_TOPIC,
        "payload_press": "CALIBRATE",
        "icon": "mdi:arrow-up-bold-box-outline",
        "availability_topic": AVAILABILITY_TOPIC,
        "device": device_info,
    }
    client.publish(
        f"{discovery_prefix}/button/garage_camera/calibrate_open/config",
        json.dumps(cal_open_config),
        qos=1,
        retain=True,
    )

    # 9. Switch Entity -> switch.garage_camera_disable_status
    disable_switch_config = {
        "name": "Garage Camera Disable Status",
        "unique_id": "garage_camera_disable_status_switch",
        "object_id": "garage_camera_disable_status",
        "command_topic": STATUS_DISABLED_SET_TOPIC,
        "state_topic": STATUS_DISABLED_STATE_TOPIC,
        "payload_on": "ON",
        "payload_off": "OFF",
        "state_on": "ON",
        "state_off": "OFF",
        "icon": "mdi:eye-off-outline",
        "availability_topic": AVAILABILITY_TOPIC,
        "device": device_info,
    }
    client.publish(
        f"{discovery_prefix}/switch/garage_camera/disable_status/config",
        json.dumps(disable_switch_config),
        qos=1,
        retain=True,
    )

    # 10. Sensor Entity -> sensor.garage_camera_polling_interval
    poll_sensor_config = {
        "name": "Garage Camera Polling Interval",
        "unique_id": "garage_camera_door_polling_interval",
        "object_id": "garage_camera_polling_interval",
        "state_topic": POLL_INTERVAL_TOPIC,
        "unit_of_measurement": "s",
        "state_class": "measurement",
        "entity_category": "diagnostic",
        "icon": "mdi:timer-sand",
        "availability_topic": AVAILABILITY_TOPIC,
        "device": device_info,
    }
    client.publish(
        f"{discovery_prefix}/sensor/garage_camera/polling_interval/config",
        json.dumps(poll_sensor_config),
        qos=1,
        retain=True,
    )

    # 11. Binary Sensor -> binary_sensor.garage_camera_motion
    motion_sensor_config = {
        "name": "Garage Camera Motion",
        "unique_id": "garage_camera_motion_sensor",
        "object_id": "garage_camera_motion",
        "state_topic": MOTION_TOPIC,
        "payload_on": "detected",
        "payload_off": "clear",
        "device_class": "motion",
        "availability_topic": AVAILABILITY_TOPIC,
        "payload_available": "online",
        "payload_not_available": "offline",
        "device": device_info,
    }
    client.publish(
        f"{discovery_prefix}/binary_sensor/garage_camera/motion/config",
        json.dumps(motion_sensor_config),
        qos=1,
        retain=True,
    )

    # 12. Diagnostics Sensor -> sensor.garage_camera_diagnostics
    # Bridge-wide, not door-specific, so it stays on the shared availability topic.
    diagnostics_config = {
        "name": "Garage Camera Diagnostics",
        "unique_id": "garage_camera_diagnostics",
        "object_id": "garage_camera_diagnostics",
        "state_topic": DIAGNOSTICS_TOPIC,
        "value_template": "{{ value_json.door_state }}",
        "json_attributes_topic": DIAGNOSTICS_TOPIC,
        "entity_category": "diagnostic",
        "icon": "mdi:stethoscope",
        "availability_topic": AVAILABILITY_TOPIC,
        "device": device_info,
    }
    client.publish(
        f"{discovery_prefix}/sensor/garage_camera/diagnostics/config",
        json.dumps(diagnostics_config),
        qos=1,
        retain=True,
    )

    # 13+. Per-Scrypted-device Binary Sensor -> binary_sensor.garage_camera_motion_{deviceId}
    for did in SCRYPTED_MOTION_DEVICE_IDS:
        motion_device_config = {
            "name": f"Garage Camera Motion (Camera {did})",
            "unique_id": f"garage_camera_motion_device_{did}",
            "object_id": f"garage_camera_motion_device_{did}",
            "state_topic": f"{BASE_TOPIC}/motion/device/{did}",
            "payload_on": "detected",
            "payload_off": "clear",
            "device_class": "motion",
            "availability_topic": AVAILABILITY_TOPIC,
            "payload_available": "online",
            "payload_not_available": "offline",
            "device": device_info,
        }
        client.publish(
            f"{discovery_prefix}/binary_sensor/garage_camera/motion_{did}/config",
            json.dumps(motion_device_config),
            qos=1,
            retain=True,
        )
        print(f"[+] Published HA binary sensor for Scrypted camera {did}: binary_sensor.garage_camera_motion_{did}", flush=True)

    print("Home Assistant MQTT discovery published.", flush=True)
