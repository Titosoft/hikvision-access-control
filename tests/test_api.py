"""Tests for the local ISAPI client without importing Home Assistant."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from datetime import datetime
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import requests
from requests.auth import HTTPDigestAuth

COMPONENT_PATH = (
    Path(__file__).parents[1] / "custom_components" / "hikvision_access_control"
)
PACKAGE_NAME = "hikvision_access_control_test"
PACKAGE = ModuleType(PACKAGE_NAME)
PACKAGE.__path__ = [str(COMPONENT_PATH)]
sys.modules.setdefault(PACKAGE_NAME, PACKAGE)


def _load_module(name: str) -> ModuleType:
    qualified_name = f"{PACKAGE_NAME}.{name}"
    module = sys.modules.get(qualified_name)
    if module is not None:
        return module
    spec = spec_from_file_location(qualified_name, COMPONENT_PATH / f"{name}.py")
    assert spec and spec.loader
    module = module_from_spec(spec)
    sys.modules[qualified_name] = module
    spec.loader.exec_module(module)
    return module


_load_module("const")
_load_module("parser")
API_MODULE = _load_module("api")
HikvisionAccessAPI = API_MODULE.HikvisionAccessAPI
HikvisionApiError = API_MODULE.HikvisionApiError
HikvisionAuthError = API_MODULE.HikvisionAuthError


class FakeResponse:
    """Small requests.Response substitute for deterministic stream tests."""

    def __init__(
        self,
        *,
        status_code: int = 200,
        content: bytes = b"",
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
    ) -> None:
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}
        self.chunks = chunks or []
        self.text = content.decode("utf-8", "replace")
        self.closed = False

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size: int) -> list[bytes]:
        return self.chunks

    def close(self) -> None:
        self.closed = True


class FakeSession:
    """Record the arguments used to open an alert stream."""

    def __init__(self, response: FakeResponse) -> None:
        self.response = response
        self.get_kwargs: dict[str, Any] | None = None
        self.closed = False

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.get_kwargs = {"url": url, **kwargs}
        return self.response

    def close(self) -> None:
        self.closed = True


class InlineLoop:
    """Run callbacks immediately, like a live Home Assistant loop would schedule."""

    def is_closed(self) -> bool:
        return False

    def call_soon_threadsafe(self, callback) -> None:
        callback()


class ControlledTimer:
    """Timer substitute that only runs when a test explicitly fires it."""

    created: list[ControlledTimer] = []

    def __init__(self, interval: float, function, args: tuple[Any, ...]) -> None:
        self.interval = interval
        self.function = function
        self.args = args
        self.daemon = False
        self.started = False
        self.cancelled = False
        self.created.append(self)

    def start(self) -> None:
        self.started = True

    def cancel(self) -> None:
        self.cancelled = True

    def fire(self) -> None:
        self.function(*self.args)


def _controlled_timer(interval: float) -> ControlledTimer:
    return next(
        timer for timer in ControlledTimer.created if timer.interval == interval
    )


def _api(*, call_status_poll_interval: int = 2) -> Any:
    return HikvisionAccessAPI(
        host="192.168.1.100",
        port=443,
        username="isapi-user",
        password="not-a-real-password",
        use_https=True,
        verify_ssl=False,
        configured_name="Gate",
        call_status_poll_interval=call_status_poll_interval,
    )


def _multipart_payload() -> tuple[bytes, bytes, bytes]:
    event = (
        b'{"eventType":"AccessControllerEvent","dateTime":"2026-09-02T12:00:00-03:00",'
        b'"AccessControllerEvent":{"majorEventType":5,"subEventType":75,'
        b'"serialNo":42,"name":"Example User","employeeNoString":"123",'
        b'"currentVerifyMode":"face","picturesNumber":1}}'
    )
    jpeg = b"\xff\xd8synthetic-jpeg\xff\xd9"
    payload = (
        b"--stream-boundary\r\nContent-Type: application/json\r\nContent-Length: "
        + str(len(event)).encode()
        + b"\r\n\r\n"
        + event
        + b'\r\n--stream-boundary\r\nContent-Disposition: form-data; name="Picture"\r\n'
        b"Content-Type: image/jpeg\r\nContent-Length: "
        + str(len(jpeg)).encode()
        + b"\r\n\r\n"
        + jpeg
        + b"\r\n--stream-boundary--\r\n"
    )
    return payload, event, jpeg


def test_device_info_uses_digest_auth(monkeypatch) -> None:
    device_response = FakeResponse(
        content=(
            b'<DeviceInfo xmlns="http://www.isapi.org/ver20/XMLSchema">'
            b"<deviceName>Terminal</deviceName><model>DS-K1T344MX-E1</model>"
            b"<serialNumber>TEST-SERIAL</serialNumber>"
            b"<firmwareVersion>V1.0.0</firmwareVersion></DeviceInfo>"
        )
    )
    capability_response = FakeResponse(
        content=(
            b'<RemoteControlDoorCap xmlns="http://www.isapi.org/ver20/XMLSchema">'
            b"<isSupport>true</isSupport></RemoteControlDoorCap>"
        )
    )
    captured: list[dict[str, Any]] = []

    def fake_request(method: str, url: str, **kwargs: Any) -> FakeResponse:
        captured.append({"method": method, "url": url, **kwargs})
        if url.endswith("/ISAPI/System/deviceInfo"):
            return device_response
        return capability_response

    monkeypatch.setattr(API_MODULE.requests, "request", fake_request)
    api = _api()

    api.get_device_info()

    assert captured[0]["method"] == "GET"
    assert captured[0]["url"].endswith("/ISAPI/System/deviceInfo")
    assert isinstance(captured[0]["auth"], HTTPDigestAuth)
    assert captured[0]["auth"].username == "isapi-user"
    assert captured[1]["url"].endswith(
        "/ISAPI/AccessControl/RemoteControl/door/capabilities"
    )
    assert api.door_control_supported is True
    assert api.unique_id == "TEST-SERIAL"
    assert api.model == "DS-K1T344MX-E1"


def test_missing_door_capability_is_recorded(monkeypatch) -> None:
    device_response = FakeResponse(
        content=(
            b'<DeviceInfo xmlns="http://www.isapi.org/ver20/XMLSchema">'
            b"<serialNumber>TEST-SERIAL</serialNumber></DeviceInfo>"
        )
    )

    def fake_request(method: str, url: str, **kwargs: Any) -> FakeResponse:
        if url.endswith("/ISAPI/System/deviceInfo"):
            return device_response
        return FakeResponse(status_code=404)

    monkeypatch.setattr(API_MODULE.requests, "request", fake_request)
    api = _api()

    api.get_device_info()

    assert api.door_control_supported is False


def test_authentication_error_is_distinct(monkeypatch) -> None:
    monkeypatch.setattr(
        API_MODULE.requests,
        "request",
        lambda *args, **kwargs: FakeResponse(status_code=401),
    )

    try:
        _api().get_device_info()
    except HikvisionAuthError:
        pass
    else:
        raise AssertionError("HTTP 401 must raise HikvisionAuthError")


def test_open_door_validates_isapi_response_status(monkeypatch) -> None:
    response = FakeResponse(
        content=(
            b'<ResponseStatus xmlns="http://www.isapi.org/ver20/XMLSchema">'
            b"<statusCode>4</statusCode>"
            b"<statusString>Invalid Operation</statusString>"
            b"<subStatusCode>methodNotAllowed</subStatusCode>"
            b"</ResponseStatus>"
        )
    )
    monkeypatch.setattr(
        API_MODULE.requests, "request", lambda *args, **kwargs: response
    )

    with pytest.raises(HikvisionApiError, match="methodNotAllowed"):
        _api().open_door()


def test_open_door_accepts_successful_isapi_response(monkeypatch) -> None:
    response = FakeResponse(
        content=(
            b'<ResponseStatus xmlns="http://www.isapi.org/ver20/XMLSchema">'
            b"<statusCode>1</statusCode><statusString>OK</statusString>"
            b"<subStatusCode>ok</subStatusCode></ResponseStatus>"
        )
    )
    monkeypatch.setattr(
        API_MODULE.requests, "request", lambda *args, **kwargs: response
    )

    _api().open_door()


def test_fragmented_alert_stream_decodes_json_and_jpeg(monkeypatch) -> None:
    payload, _, jpeg = _multipart_payload()
    response = FakeResponse(
        headers={"Content-Type": "multipart/mixed; boundary=stream-boundary"},
        chunks=[payload[index : index + 3] for index in range(0, len(payload), 3)],
    )
    session = FakeSession(response)
    monkeypatch.setattr(API_MODULE.requests, "Session", lambda: session)
    api = _api()
    api._loop = InlineLoop()
    updates: list[bool] = []
    api.add_listener(lambda: updates.append(True))

    api._consume_stream()

    assert api.available is True
    assert api.last_result == "authorized"
    assert api.last_auth["name"] == "Example User"
    assert api.latest_picture == jpeg
    assert isinstance(session.get_kwargs["auth"], HTTPDigestAuth)
    assert session.get_kwargs["stream"] is True
    assert response.closed is True
    assert session.closed is True
    assert updates


def test_only_confirmed_major_and_sub_event_pairs_are_classified() -> None:
    api = _api()
    api._handle_event(
        {
            "eventType": "AccessControllerEvent",
            "AccessControllerEvent": {"majorEventType": 4, "subEventType": 75},
        }
    )
    assert api.last_event["event"] == "unknown_access_event"
    assert api.last_auth is None

    api._handle_event(
        {
            "eventType": "AccessControllerEvent",
            "AccessControllerEvent": {"majorEventType": 5, "subEventType": 21},
        }
    )
    assert api.last_event["event"] == "door_unlocked"
    assert api.relay_unlocked is True


@pytest.mark.parametrize(
    ("major", "minor", "expected"),
    [
        (1, 0x400, "alarm_input_short_circuit"),
        ("0x5", "0x19", "door_opened"),
        (5, 26, "door_closed"),
        (5, 29, "alarm_output_on"),
        (5, 30, "alarm_output_off"),
        (5, 27, "door_forced_open"),
        (5, 28, "door_open_too_long"),
        (5, 143, "stay_event"),
        (5, 76, "authentication_failed"),
        (1, "0x404", "device_tamper_alarm"),
        (1, "0x40f", "security_module_tamper_alarm"),
        (2, 39, "network_disconnected"),
        (2, 1031, "network_restored"),
        (2, 1040, "security_module_online"),
        (3, 214, "remote_alarm_output_on"),
        (3, 1024, "remote_door_open"),
        (3, 112, "remote_login"),
    ],
)
def test_documented_access_and_security_events_are_classified(
    major, minor, expected
) -> None:
    api = _api()

    api._handle_event(
        {
            "eventType": "AccessControllerEvent",
            "AccessControllerEvent": {
                "majorEventType": major,
                "subEventType": minor,
            },
        }
    )

    assert api.last_event["event"] == expected


def test_documented_card_and_pin_events_are_authorized() -> None:
    api = _api()

    api._handle_event(
        {
            "eventType": "AccessControllerEvent",
            "AccessControllerEvent": {"majorEventType": 5, "subEventType": 1},
        }
    )
    assert api.last_auth["event"] == "card_authenticated"

    api._handle_event(
        {
            "eventType": "AccessControllerEvent",
            "AccessControllerEvent": {"majorEventType": 5, "subEventType": 101},
        }
    )
    assert api.last_auth["event"] == "pin_authenticated"


def test_xml_access_event_is_decoded() -> None:
    api = _api()
    body = (
        b'<EventNotificationAlert xmlns="http://www.isapi.org/ver20/XMLSchema">'
        b"<dateTime>2026-09-02T12:00:00-03:00</dateTime>"
        b"<eventType>AccessControllerEvent</eventType>"
        b"<AccessControllerEvent><majorEventType>5</majorEventType>"
        b"<subEventType>75</subEventType><employeeNoString>123</employeeNoString>"
        b"<name>Example User</name><picturesNumber>1</picturesNumber>"
        b"</AccessControllerEvent></EventNotificationAlert>"
    )

    api._handle_part({"content-type": "application/xml"}, body)

    assert api.last_auth["event"] == "face_authenticated"
    assert api.last_auth["employee_id"] == "123"
    assert api.last_auth["name"] == "Example User"


def test_non_access_json_event_is_exposed_for_diagnostics() -> None:
    api = _api()
    body = (
        b'{"eventType":"VideoIntercomEvent","eventState":"active",'
        b'"eventDescription":"Video intercom event",'
        b'"VideoIntercomEvent":{"eventType":1,"callType":2}}'
    )

    api._handle_part({"content-type": "text/json"}, body)

    assert api.last_event == {
        "event": "unknown_isapi_event",
        "raw_event_type": "VideoIntercomEvent",
        "event_state": "active",
        "event_description": "Video intercom event",
        "date_time": None,
        "active_post_count": None,
        "event_data": {"VideoIntercomEvent": {"eventType": 1, "callType": 2}},
    }


def test_debug_log_records_every_payload_and_redacts_sensitive_data(caplog) -> None:
    api = _api()
    payload = {
        "eventType": "AccessControllerEvent",
        "ipAddress": "10.0.0.25",
        "AccessControllerEvent": {
            "majorEventType": 5,
            "subEventType": 75,
            "name": "Private Person",
            "employeeNoString": "secret-employee",
            "cardNo": "secret-card",
        },
    }
    caplog.set_level(logging.DEBUG, logger=API_MODULE.__name__)

    api._handle_event_payload(payload)

    messages = "\n".join(caplog.messages)
    assert "Received Hikvision ISAPI event payload" in messages
    assert "AccessControllerEvent" in messages
    assert "**REDACTED**" in messages
    assert "Private Person" not in messages
    assert "secret-employee" not in messages
    assert "secret-card" not in messages
    assert "10.0.0.25" not in messages


def test_unknown_events_are_logged_as_warnings(caplog) -> None:
    api = _api()
    caplog.set_level(logging.WARNING, logger=API_MODULE.__name__)

    api._handle_event_payload(
        {
            "eventType": "AccessControllerEvent",
            "eventState": "active",
            "AccessControllerEvent": {
                "majorEventType": 5,
                "subEventType": 999,
            },
        }
    )
    api._handle_event_payload(
        {"eventType": "UnexpectedIntercomEvent", "eventState": "active"}
    )

    messages = "\n".join(caplog.messages)
    assert "unclassified Hikvision access event" in messages
    assert "major=5, minor=999" in messages
    assert "unclassified Hikvision ISAPI event" in messages
    assert "type=UnexpectedIntercomEvent" in messages


def test_unsupported_multipart_part_is_visible_in_debug_log(caplog) -> None:
    api = _api()
    caplog.set_level(logging.DEBUG, logger=API_MODULE.__name__)

    api._handle_part({"content-type": "application/octet-stream"}, b"unknown")

    assert any(
        "Ignored unsupported Hikvision multipart part" in message
        and "size=7" in message
        for message in caplog.messages
    )


def test_non_access_xml_event_preserves_nested_diagnostic_fields() -> None:
    api = _api()
    body = (
        b'<EventNotificationAlert xmlns="http://www.isapi.org/ver20/XMLSchema">'
        b"<dateTime>2026-09-07T14:00:00-03:00</dateTime>"
        b"<eventType>VideoIntercomEvent</eventType><eventState>active</eventState>"
        b"<VideoIntercomEvent><callType>visitor</callType>"
        b"<keyNo>1</keyNo></VideoIntercomEvent></EventNotificationAlert>"
    )

    api._handle_part({"content-type": "application/xml"}, body)

    assert api.last_event["event"] == "unknown_isapi_event"
    assert api.last_event["raw_event_type"] == "VideoIntercomEvent"
    assert api.last_event["event_data"] == {
        "VideoIntercomEvent": {"callType": "visitor", "keyNo": "1"}
    }


@pytest.mark.parametrize("content_type", ["application/json", "text/json"])
def test_changed_call_status_ring_becomes_doorbell_event(
    monkeypatch, content_type
) -> None:
    ControlledTimer.created.clear()
    monkeypatch.setattr(API_MODULE.threading, "Timer", ControlledTimer)
    api = _api()
    body = (
        b'{"dateTime":"2026-09-08T08:00:00-03:00","activePostCount":1,'
        b'"eventType":"changedCallStatus","eventState":"active",'
        b'"ChangedCallStatus":{"CallStatus":{"callerId":"1",'
        b'"cmd":"request","status":"ring"}}}'
    )

    api._handle_part({"content-type": content_type}, body)

    assert api.last_event["event"] == "doorbell_ringing"
    assert api.last_event["raw_event_type"] == "changedCallStatus"
    assert api.last_event["call_status"] == "ring"
    assert api.last_event["call_command"] == "request"
    assert api.doorbell_ringing is True
    assert len(ControlledTimer.created) == 2


def test_changed_call_status_xml_ring_becomes_doorbell_event(monkeypatch) -> None:
    ControlledTimer.created.clear()
    monkeypatch.setattr(API_MODULE.threading, "Timer", ControlledTimer)
    api = _api()
    body = (
        b'<EventNotificationAlert xmlns="http://www.isapi.org/ver20/XMLSchema">'
        b"<dateTime>2026-09-08T08:00:00-03:00</dateTime>"
        b"<eventType>changedCallStatus</eventType><eventState>active</eventState>"
        b"<ChangedCallStatus><CallStatus><callerId>1</callerId>"
        b"<cmd>request</cmd><status>ring</status></CallStatus>"
        b"</ChangedCallStatus></EventNotificationAlert>"
    )

    api._handle_part({"content-type": "application/xml"}, body)

    assert api.last_event["event"] == "doorbell_ringing"
    assert api.last_event["call_status"] == "ring"
    assert api.doorbell_ringing is True
    assert len(ControlledTimer.created) == 2


def test_changed_call_status_idle_clears_ringing_without_new_event(monkeypatch) -> None:
    ControlledTimer.created.clear()
    monkeypatch.setattr(API_MODULE.threading, "Timer", ControlledTimer)
    api = _api()
    api._handle_event_payload(
        {
            "eventType": "changedCallStatus",
            "ChangedCallStatus": {"CallStatus": {"cmd": "request", "status": "ring"}},
        }
    )
    ring_event = api.last_event
    api._handle_event_payload(
        {
            "eventType": "changedCallStatus",
            "ChangedCallStatus": {"CallStatus": {"cmd": "hangUp", "status": "idle"}},
        }
    )

    assert api.doorbell_ringing is False
    assert api.last_event is ring_event


def test_heartbeat_is_not_exposed_as_diagnostic_event() -> None:
    api = _api()
    api._handle_event_payload({"eventType": "heartBeat", "eventState": "active"})

    assert api.last_event is None


@pytest.mark.parametrize("content_type", ["application/json", "application/xml"])
@pytest.mark.parametrize(
    ("event_type", "event_state"),
    [("videoloss", "inactive"), ("VideoLoss", "Inactive"), ("heartBeat", "active")],
)
def test_stream_heartbeat_preserves_access_event_and_pending_picture(
    content_type, event_type, event_state
) -> None:
    api = _api()
    api._loop = InlineLoop()
    api._handle_event_payload(
        {
            "eventType": "AccessControllerEvent",
            "AccessControllerEvent": {
                "majorEventType": 5,
                "subEventType": 75,
                "picturesNumber": 1,
            },
        }
    )
    last_event = api.last_event
    updates = []
    api.add_listener(lambda: updates.append(True))
    payload = {
        "eventType": event_type,
        "eventState": event_state,
        "eventDescription": "videoloss alarm",
        "dateTime": "2026-09-09T10:34:16-03:00",
        "activePostCount": 1,
        "channelID": 1,
    }
    if content_type == "application/json":
        body = json.dumps(payload).encode()
    else:
        body = (
            '<EventNotificationAlert xmlns="http://www.isapi.org/ver20/XMLSchema">'
            + "".join(f"<{key}>{value}</{key}>" for key, value in payload.items())
            + "</EventNotificationAlert>"
        ).encode()

    for _ in range(3):
        api._handle_part({"content-type": content_type}, body)

    assert api.last_event is last_event
    assert updates == []
    api._handle_part({"content-type": "image/jpeg"}, b"access-picture")
    assert api.latest_picture == b"access-picture"
    assert updates == [True]


@pytest.mark.parametrize("content_type", ["application/json", "application/xml"])
@pytest.mark.parametrize("event_type", ["tamperdetection", "shelteralarm"])
@pytest.mark.parametrize(
    ("event_state", "expected"),
    [("Active", "camera_tamper_alarm"), ("Inactive", "camera_tamper_restored")],
)
def test_camera_obstruction_reports_tamper_and_restoration(
    content_type, event_type, event_state, expected
) -> None:
    api = _api()
    api._loop = InlineLoop()
    updates = []
    api.add_listener(lambda: updates.append(True))
    api._handle_event_payload(
        {
            "eventType": "AccessControllerEvent",
            "AccessControllerEvent": {"majorEventType": 5, "subEventType": 75},
        }
    )
    last_auth = api.last_auth
    api._pending_picture_parts = 1
    api._pending_picture_target = "access"
    payload = {
        "eventType": event_type.upper(),
        "eventState": event_state,
        "channelID": 1,
        "dateTime": "2026-10-08T10:00:00-03:00",
    }
    if content_type == "application/json":
        body = json.dumps(payload).encode()
    else:
        body = (
            '<EventNotificationAlert xmlns="http://www.isapi.org/ver20/XMLSchema">'
            + "".join(f"<{key}>{value}</{key}>" for key, value in payload.items())
            + "</EventNotificationAlert>"
        ).encode()
    updates.clear()

    api._handle_part({"content-type": content_type}, body)

    assert api.last_event["event"] == expected
    assert api.last_event["raw_event_type"] == event_type.upper()
    assert api.last_event["event_state"] == event_state
    assert api.last_event["date_time"] == payload["dateTime"]
    channel_id = 1 if content_type == "application/json" else "1"
    assert api.last_event["event_data"] == {"channelID": channel_id}
    assert api.last_auth is last_auth
    assert api._pending_picture_parts == 0
    assert api._pending_picture_target is None
    assert updates == [True]


@pytest.mark.parametrize("event_type", ["tamperdetection", "shelteralarm"])
@pytest.mark.parametrize("event_state", [None, "unexpected"])
def test_camera_obstruction_without_known_state_remains_diagnostic(
    event_type, event_state
) -> None:
    api = _api()
    api._handle_event_payload(
        {"eventType": event_type, "eventState": event_state, "channelID": 1}
    )

    assert api.last_event["event"] == "unknown_isapi_event"
    assert api.last_event["raw_event_type"] == event_type
    assert api.last_event["event_state"] == event_state


@pytest.mark.parametrize(
    ("alarm", "restored", "source"),
    [
        (0x404, 0x405, "device"),
        (0x406, 0x407, "card_reader"),
        (0x40F, 0x410, "security_module"),
        (0x41E, 0x41F, "sub_controller"),
        (0x422, 0x423, "channel_controller"),
    ],
)
def test_physical_tamper_remains_active_until_matching_restoration(
    alarm, restored, source
) -> None:
    api = _api()
    assert api.tamper_detected is None
    for minor, active in [(alarm, True), (75, True), (restored, False)]:
        api._handle_event_payload(
            {
                "eventType": "AccessControllerEvent",
                "AccessControllerEvent": {
                    "majorEventType": 5 if minor == 75 else 1,
                    "subEventType": minor,
                },
            }
        )
        assert api.tamper_detected is active
        assert api.tamper_sources == ((source,) if active else ())


def test_tamper_restoration_only_clears_the_matching_source() -> None:
    api = _api()
    api._handle_event_payload(
        {
            "eventType": "AccessControllerEvent",
            "AccessControllerEvent": {"majorEventType": 1, "subEventType": 0x40F},
        }
    )
    for channel in (1, 2):
        api._handle_event_payload(
            {"eventType": "shelteralarm", "eventState": "active", "channelID": channel}
        )
    api._handle_event_payload(
        {"eventType": "tamperdetection", "eventState": "inactive", "channelID": "1"}
    )
    assert api.tamper_detected is True
    assert api.tamper_sources == ("camera:2", "security_module")

    api._handle_event_payload(
        {"eventType": "shelteralarm", "eventState": "unexpected", "channelID": 2}
    )
    assert api.tamper_sources == ("camera:2", "security_module")
    api._handle_event_payload(
        {
            "eventType": "AccessControllerEvent",
            "AccessControllerEvent": {"majorEventType": 1, "subEventType": 0x410},
        }
    )
    assert api.tamper_detected is True
    assert api.tamper_sources == ("camera:2",)
    api._handle_event_payload(
        {"eventType": "shelteralarm", "eventState": "inactive", "channelID": 2}
    )
    assert api.tamper_detected is False
    assert api.tamper_sources == ()


def test_reader_tamper_is_tracked_per_reader() -> None:
    api = _api()
    for reader, minor in [(1, 0x406), (2, 0x406), ("1", 0x407)]:
        api._handle_event_payload(
            {
                "eventType": "AccessControllerEvent",
                "AccessControllerEvent": {
                    "majorEventType": 1,
                    "subEventType": minor,
                    "cardReaderNo": reader,
                },
            }
        )
    assert api.tamper_detected is True
    assert api.tamper_sources == ("card_reader:2",)


def test_first_camera_restoration_establishes_clear_state() -> None:
    api = _api()
    api._handle_event_payload({"eventType": "heartBeat", "eventState": "active"})
    assert api.tamper_detected is None
    api._handle_event_payload({"eventType": "shelteralarm", "eventState": "inactive"})
    assert api.tamper_detected is False


@pytest.mark.parametrize("event_state", ["active", None, "unexpected"])
def test_videoloss_without_inactive_state_remains_diagnostic(event_state) -> None:
    api = _api()
    api._handle_event_payload(
        {"eventType": "videoloss", "eventState": event_state, "channelID": 1}
    )

    assert api.last_event["event"] == "unknown_isapi_event"
    assert api.last_event["raw_event_type"] == "videoloss"
    assert api.last_event["event_state"] == event_state
    assert api.last_event["event_data"] == {"channelID": 1}


def test_thermal_image_does_not_replace_visible_access_picture() -> None:
    api = _api()
    api._handle_event(
        {
            "eventType": "AccessControllerEvent",
            "AccessControllerEvent": {
                "majorEventType": 5,
                "subEventType": 75,
                "picturesNumber": 2,
            },
        }
    )
    visible = b"visible-jpeg"
    thermal = b"thermal-jpeg"

    api._handle_part(
        {
            "content-type": "image/jpeg",
            "content-disposition": 'form-data; name="Picture"',
            "content-id": "pictureImage",
        },
        visible,
    )
    api._handle_part(
        {
            "content-type": "image/jpeg",
            "content-disposition": 'form-data; name="Thermal"',
            "content-id": "thermal_image",
        },
        thermal,
    )

    assert api.latest_picture == visible


def test_doorbell_attachment_becomes_visitor_picture(monkeypatch) -> None:
    ControlledTimer.created.clear()
    monkeypatch.setattr(API_MODULE.threading, "Timer", ControlledTimer)
    api = _api()
    api._loop = InlineLoop()
    updates: list[bool] = []
    api.add_listener(lambda: updates.append(True))

    api._handle_event(
        {
            "eventType": "AccessControllerEvent",
            "dateTime": "2026-09-07T12:00:00-03:00",
            "AccessControllerEvent": {
                "majorEventType": 5,
                "subEventType": 37,
                "serialNo": 100,
                "picturesNumber": 1,
            },
        }
    )

    assert api.last_event["event"] == "doorbell_ringing"
    assert api.doorbell_ringing is True
    assert updates == [True]
    assert len(ControlledTimer.created) == 2

    jpeg = b"\xff\xd8visitor-from-event\xff\xd9"
    api._handle_part(
        {
            "content-type": "image/jpeg",
            "content-disposition": 'form-data; name="Picture"',
        },
        jpeg,
    )

    assert api.latest_visitor_picture == jpeg
    assert api.latest_picture is None
    assert api.last_event["picture_available"] is True
    assert api.last_event["picture_source"] == "event_attachment"
    assert _controlled_timer(API_MODULE.DOORBELL_SNAPSHOT_DELAY_SECONDS).cancelled
    assert updates == [True, True]


def test_call_center_access_event_is_treated_as_doorbell(monkeypatch) -> None:
    ControlledTimer.created.clear()
    monkeypatch.setattr(API_MODULE.threading, "Timer", ControlledTimer)
    api = _api()

    api._handle_event(
        {
            "eventType": "AccessControllerEvent",
            "dateTime": "2026-09-08T08:01:00-03:00",
            "AccessControllerEvent": {
                "majorEventType": 5,
                "subEventType": 51,
                "serialNo": 200,
            },
        }
    )

    assert api.last_event["event"] == "doorbell_ringing"
    assert api.doorbell_ringing is True
    assert len(ControlledTimer.created) == 2


def test_doorbell_without_attachment_uses_snapshot_fallback(monkeypatch) -> None:
    ControlledTimer.created.clear()
    monkeypatch.setattr(API_MODULE.threading, "Timer", ControlledTimer)
    captured: list[dict[str, Any]] = []
    jpeg = b"\xff\xd8visitor-from-snapshot\xff\xd9"

    def fake_request(method: str, url: str, **kwargs: Any) -> FakeResponse:
        captured.append({"method": method, "url": url, **kwargs})
        return FakeResponse(content=jpeg, headers={"Content-Type": "image/jpeg"})

    monkeypatch.setattr(API_MODULE.requests, "request", fake_request)
    api = _api()
    api._loop = InlineLoop()
    updates: list[bool] = []
    api.add_listener(lambda: updates.append(True))

    api._handle_event(
        {
            "eventType": "AccessControllerEvent",
            "dateTime": "2026-09-07T12:00:01-03:00",
            "AccessControllerEvent": {
                "majorEventType": 5,
                "subEventType": 37,
                "serialNo": 101,
                "picturesNumber": 0,
            },
        }
    )
    _controlled_timer(API_MODULE.DOORBELL_SNAPSHOT_DELAY_SECONDS).fire()

    assert captured[0]["method"] == "GET"
    assert captured[0]["url"].endswith("/Streaming/channels/101/picture")
    assert isinstance(captured[0]["auth"], HTTPDigestAuth)
    assert api.latest_visitor_picture == jpeg
    assert api.last_event["picture_available"] is True
    assert api.last_event["picture_source"] == "snapshot"
    assert updates == [True, True]


def test_doorbell_is_published_when_snapshot_fails(monkeypatch) -> None:
    ControlledTimer.created.clear()
    monkeypatch.setattr(API_MODULE.threading, "Timer", ControlledTimer)
    monkeypatch.setattr(
        API_MODULE.requests,
        "request",
        lambda *args, **kwargs: FakeResponse(status_code=404),
    )
    api = _api()
    api._loop = InlineLoop()
    updates: list[bool] = []
    api.add_listener(lambda: updates.append(True))

    api._handle_event(
        {
            "eventType": "AccessControllerEvent",
            "dateTime": "2026-09-07T12:00:03-03:00",
            "AccessControllerEvent": {
                "majorEventType": 5,
                "subEventType": 37,
                "serialNo": 103,
            },
        }
    )
    _controlled_timer(API_MODULE.DOORBELL_SNAPSHOT_DELAY_SECONDS).fire()

    assert api.last_event["event"] == "doorbell_ringing"
    assert api.last_event["picture_available"] is False
    assert api.last_event["picture_source"] is None
    assert api.latest_visitor_picture is None
    assert updates == [True, True]


def test_duplicate_doorbell_notification_is_suppressed(monkeypatch) -> None:
    ControlledTimer.created.clear()
    monkeypatch.setattr(API_MODULE.threading, "Timer", ControlledTimer)
    api = _api()
    event = {
        "eventType": "AccessControllerEvent",
        "dateTime": "2026-09-07T12:00:02-03:00",
        "activePostCount": 1,
        "AccessControllerEvent": {
            "majorEventType": 5,
            "subEventType": 37,
            "serialNo": 102,
        },
    }

    api._handle_event(event)
    first_event = api.last_event
    event["activePostCount"] = 2
    api._handle_event(event)

    assert api.last_event is first_event
    assert len(ControlledTimer.created) == 2


def test_call_status_poll_uses_digest_isapi_and_parses_json(monkeypatch) -> None:
    captured: list[dict[str, Any]] = []

    def fake_request(method: str, url: str, **kwargs: Any) -> FakeResponse:
        captured.append({"method": method, "url": url, **kwargs})
        return FakeResponse(content=b'{"CallStatus":{"status":"ring"}}')

    monkeypatch.setattr(API_MODULE.requests, "request", fake_request)
    api = _api()

    assert api._get_call_status() == "ring"
    assert captured[0]["method"] == "GET"
    assert captured[0]["url"].endswith("/ISAPI/VideoIntercom/callStatus?format=json")
    assert isinstance(captured[0]["auth"], HTTPDigestAuth)
    assert captured[0]["timeout"] == API_MODULE.CALL_STATUS_REQUEST_TIMEOUT


def test_call_status_poll_accepts_xml_response(monkeypatch) -> None:
    monkeypatch.setattr(
        API_MODULE.requests,
        "request",
        lambda *args, **kwargs: FakeResponse(
            content=(
                b'<CallStatus xmlns="http://www.isapi.org/ver20/XMLSchema">'
                b"<status>idle</status></CallStatus>"
            )
        ),
    )

    assert _api()._get_call_status() == "idle"


def test_call_status_poll_rejects_response_without_status(monkeypatch) -> None:
    monkeypatch.setattr(
        API_MODULE.requests,
        "request",
        lambda *args, **kwargs: FakeResponse(content=b'{"CallStatus":{}}'),
    )

    with pytest.raises(HikvisionApiError, match="no status"):
        _api()._get_call_status()


def test_call_status_poll_uses_configured_interval() -> None:
    api = _api(call_status_poll_interval=7)
    waits: list[float] = []

    class StopAfterFirstWait:
        def is_set(self) -> bool:
            return False

        def wait(self, delay: float) -> bool:
            waits.append(delay)
            return True

    api._stop = StopAfterFirstWait()
    api._get_call_status = lambda: "idle"

    api._poll_call_status_forever()

    assert waits == [7]
    assert api.call_status == "idle"
    assert api.call_status_poll_available is True
    assert api.call_status_poll_error is None


def test_call_status_poll_exposes_safe_error_code() -> None:
    api = _api()
    waits: list[float] = []

    class StopAfterFirstWait:
        def is_set(self) -> bool:
            return False

        def wait(self, delay: float) -> bool:
            waits.append(delay)
            return True

    def fail_call_status() -> str:
        raise HikvisionApiError("ISAPI returned HTTP 404", http_status=404)

    api._stop = StopAfterFirstWait()
    api._get_call_status = fail_call_status

    api._poll_call_status_forever()

    assert waits == [4]
    assert api.call_status_poll_available is False
    assert api.call_status_poll_error == "http_404"


def test_call_status_poll_retries_after_unexpected_error() -> None:
    api = _api()
    waits: list[float] = []

    class StopAfterFirstWait:
        def is_set(self) -> bool:
            return False

        def wait(self, delay: float) -> bool:
            waits.append(delay)
            return True

    def fail_call_status() -> str:
        raise ValueError("synthetic unexpected failure")

    api._stop = StopAfterFirstWait()
    api._get_call_status = fail_call_status

    api._poll_call_status_forever()

    assert waits == [API_MODULE.CALL_STATUS_RETRY_MAX_SECONDS]
    assert api.call_status_poll_available is False
    assert api.call_status_poll_error == "internal_error"


def test_polled_call_status_emits_only_on_transitions(monkeypatch) -> None:
    ControlledTimer.created.clear()
    monkeypatch.setattr(API_MODULE.threading, "Timer", ControlledTimer)
    api = _api()
    api._loop = InlineLoop()
    updates: list[bool] = []
    api.add_listener(lambda: updates.append(True))

    api._handle_polled_call_status("idle")
    assert api.last_event is None

    api._handle_polled_call_status("ring")
    ring_event = api.last_event
    assert api.doorbell_ringing is True
    assert ring_event["event"] == "doorbell_ringing"
    assert ring_event["raw_event_type"] == "changedCallStatus"
    assert ring_event["call_status"] == "ring"
    assert ring_event["call_command"] == "poll"
    assert updates == [True]

    api._handle_polled_call_status("ring")
    assert api.last_event is ring_event
    assert updates == [True]

    api._handle_polled_call_status("idle")
    assert api.doorbell_ringing is False
    assert api.last_event is ring_event
    assert updates == [True, True]


def test_unrelated_jpeg_is_not_used_as_access_picture() -> None:
    api = _api()

    api._handle_part({"content-type": "image/jpeg"}, b"unrelated-jpeg")

    assert api.latest_picture is None


def test_stream_reconnects_after_disconnect() -> None:
    api = _api()
    calls = 0
    waits: list[float] = []

    class FastStop:
        stopped = False

        def is_set(self) -> bool:
            return self.stopped

        def set(self) -> None:
            self.stopped = True

        def clear(self) -> None:
            self.stopped = False

        def wait(self, delay: float) -> bool:
            waits.append(delay)
            return self.stopped

    stop = FastStop()
    api._stop = stop

    def consume() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise HikvisionApiError("synthetic disconnect")
        stop.set()

    api._consume_stream = consume
    api._stream_forever()

    assert calls == 2
    assert waits == [2]


def test_stream_retries_after_runtime_authentication_rejection() -> None:
    api = _api()
    calls = 0
    waits: list[float] = []

    class FastStop:
        stopped = False

        def is_set(self) -> bool:
            return self.stopped

        def wait(self, delay: float) -> bool:
            waits.append(delay)
            return self.stopped

    stop = FastStop()
    api._stop = stop

    def consume() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise HikvisionAuthError("synthetic authentication rejection")
        stop.stopped = True

    api._consume_stream = consume
    api._stream_forever()

    assert calls == 2
    assert waits == [2]


def test_stop_closes_active_stream_resources() -> None:
    api = _api()
    response = FakeResponse()
    session = FakeSession(response)
    api._response = response
    api._session = session
    api.available = True

    api.stop()

    assert response.closed is True
    assert session.closed is True
    assert api.available is False


def test_stop_ignores_resource_close_error() -> None:
    api = _api()

    class BrokenResource:
        def close(self) -> None:
            raise RuntimeError("synthetic close failure")

    api._response = BrokenResource()

    api.stop()

    assert api.available is False


def test_stop_has_one_bounded_deadline_for_all_workers(monkeypatch) -> None:
    api = _api()
    timeouts: list[float] = []

    class StuckThread:
        def is_alive(self) -> bool:
            return True

        def join(self, timeout: float) -> None:
            timeouts.append(timeout)

    monkeypatch.setattr(API_MODULE, "BACKGROUND_STOP_TIMEOUT_SECONDS", 0)
    api._thread = StuckThread()
    api._call_status_thread = StuckThread()
    api._status_thread = StuckThread()

    api.stop()

    assert timeouts == [0, 0, 0]


def test_started_stream_thread_stops_cleanly() -> None:
    api = _api()
    loop = asyncio.new_event_loop()
    api._stream_forever = lambda: api._stop.wait()
    api._poll_call_status_forever = lambda: api._stop.wait()
    api._poll_observability_forever = lambda: api._stop.wait()

    try:
        api.start(loop)
        api.stop()
        assert api._thread is None
        assert api._call_status_thread is None
        assert api._status_thread is None
    finally:
        loop.close()


def test_optional_probes_only_store_documented_fields(monkeypatch) -> None:
    api = _api()
    samples = {
        "access_status": b"""{"AcsWorkStatus": {"magneticStatus": [1],
            "doorLockStatus": [2], "doorStatus": [4], "batteryVoltage": 128,
            "batteryLowVoltage": false, "powerSupplyStatus": "BatteryPowerSupply",
            "sipStatus": "connect", "voipStatus": "unregistered",
            "alarmInStatus": [2, "1", 0], "userName": "private"}}""",
        "system_status": b"""<DeviceStatus xmlns="http://www.isapi.org/ver20/XMLSchema">
            <deviceUpTime>1234</deviceUpTime>
            <CPUList><CPU><cpuUtilization>10.5</cpuUtilization></CPU></CPUList>
            <MemoryList><Memory><memoryUsage>80</memoryUsage></Memory></MemoryList>
            <TemperatureList><Temperature><temperature>nan</temperature></Temperature>
            </TemperatureList></DeviceStatus>""",
        "user_count": b'{"UserInfoCount":{"userNumber":0}}',
        "intercom_capabilities": b"""<VideoIntercomCap>
            <isSupportCallStatus>true</isSupportCallStatus>
            <isSupportCallSignal>false</isSupportCallSignal>
            <password>private</password></VideoIntercomCap>""",
        "two_way_audio": b"""<TwoWayAudioChannelList>
            <TwoWayAudioChannel><id>1</id></TwoWayAudioChannel>
            <TwoWayAudioChannel><id>2</id></TwoWayAudioChannel>
            </TwoWayAudioChannelList>""",
    }
    responses = {
        API_MODULE.STATUS_PROBES[key][0]: body for key, body in samples.items()
    }

    def request(method, path, **kwargs):
        assert method == "GET"
        return FakeResponse(content=responses[path])

    monkeypatch.setattr(api, "_request", request)
    for key in samples:
        api._read_observability_probe(key)

    assert api.observations.readings == {
        "door_contact": True,
        "door_contact_circuit": "open",
        "door_relay_circuit": "short_circuit",
        "door_mode": "normal",
        "battery_voltage_raw": 128,
        "battery_low": False,
        "power_supply": "battery",
        "sip_registration": "connected",
        "voip_registration": "unregistered",
        "active_alarm_inputs": [1, 2],
        "uptime": 1234,
        "cpu_usage": 10.5,
        "memory_used": 80.0,
        "user_count": 0,
    }
    assert api.observations.diagnostics["capabilities"] == {
        "intercom_capabilities": {
            "isSupportCallStatus": True,
            "isSupportCallSignal": False,
        },
        "two_way_audio": {"channels": [1, 2]},
    }
    assert "private" not in str(api.observations.diagnostics)


@pytest.mark.parametrize(
    ("status_code", "body", "error", "next_interval"),
    [
        (403, b"", "permission_denied", API_MODULE.STATUS_PERMISSION_RETRY_SECONDS),
        (404, b"", "not_supported", None),
        (
            200,
            b'{"statusCode":4,"statusString":"Invalid Operation"}',
            "not_supported",
            None,
        ),
        (
            200,
            b'{"Unexpected":{}}',
            "invalid_response",
            API_MODULE.STATUS_RETRY_SECONDS,
        ),
        (503, b"", "http_503", API_MODULE.STATUS_RETRY_SECONDS),
    ],
)
def test_optional_probe_failure_does_not_disable_live_features(
    monkeypatch, status_code, body, error, next_interval
) -> None:
    api = _api()
    api.available = True
    api.call_status_poll_available = True
    api.observations.record_probe("system_status", 0, {"uptime": 30}, None)
    monkeypatch.setattr(
        API_MODULE.requests,
        "request",
        lambda *args, **kwargs: FakeResponse(status_code=status_code, content=body),
    )

    assert api._read_observability_probe("system_status") == next_interval
    assert "uptime" not in api.observations.readings
    assert api.observations.diagnostics["probes"]["system_status"]["error"] == error
    assert api.available is True
    assert api.call_status_poll_available is True


def test_contact_event_wins_over_poll_and_survives_failed_probe() -> None:
    api = _api()
    observations = api.observations
    observations.record_probe("access_status", 0, {"door_contact": False}, None)
    stale_request_start = API_MODULE.time.monotonic()
    api._handle_event(
        {
            "AccessControllerEvent": {
                "majorEventType": 5,
                "subEventType": 25,
                "doorNo": 1,
            }
        }
    )
    observations.record_probe(
        "access_status", stale_request_start, {"door_contact": False}, None
    )
    assert observations.readings["door_contact"] is True
    assert api.relay_unlocked is None

    observations.record_probe("access_status", 0, {}, "cannot_connect")
    assert observations.readings["door_contact"] is True
    api._set_available(False)
    assert "door_contact" not in observations.readings


def test_open_confirmation_can_arrive_before_http_response(monkeypatch) -> None:
    api = _api()

    def request(*args, **kwargs):
        api._handle_event(
            {
                "AccessControllerEvent": {
                    "majorEventType": 5,
                    "subEventType": 25,
                    "doorNo": 1,
                }
            }
        )
        return FakeResponse()

    monkeypatch.setattr(api, "_request", request)
    api.open_door(1)

    observation = api.observations.last_command
    assert observation["door_no"] == 1
    assert "accepted_at" in observation
    assert "contact_observed_at" in observation


def test_latest_denial_preserves_the_last_authorized_user() -> None:
    api = _api()
    api._handle_event(
        {
            "AccessControllerEvent": {
                "majorEventType": 5,
                "subEventType": 75,
                "name": "Authorized User",
            }
        }
    )
    api._handle_event(
        {
            "AccessControllerEvent": {
                "majorEventType": 5,
                "subEventType": 76,
                "name": "Denied User",
            }
        }
    )
    assert api.last_result == "denied"
    assert api.last_event["result"] == "denied"
    assert api.last_auth["name"] == "Authorized User"
    assert api.observations.diagnostics["authentication_counts_since_startup"] == {
        "authorized": 1,
        "denied": 1,
    }


def test_access_history_paginates_without_replaying_or_exposing_user_data(monkeypatch):
    api = _api()
    queries = []

    def request(method, path, **kwargs):
        assert method == "POST"
        assert path == API_MODULE.HISTORY_PATH
        query = dict(kwargs["json"]["AcsEventCond"])
        queries.append(query)
        index = query["searchResultPosition"]
        page = {
            "responseStatusStrg": "MORE",
            "totalMatches": 3,
            "InfoList": [
                {
                    "major": 5,
                    "minor": 75 + index,
                    "serialNo": 61 + index,
                    "currentVerifyMode": "face",
                    "name": "Private name",
                    "cardNo": "123",
                    "pictureURL": "private",
                }
            ],
        }
        return FakeResponse(content=json.dumps({"AcsEvent": page}).encode())

    monkeypatch.setattr(api, "_request", request)
    response = api.get_access_history(
        datetime.fromisoformat("2026-09-10T00:00:00-03:00"),
        datetime.fromisoformat("2026-09-10T01:00:00-03:00"),
        2,
    )

    assert len(queries) == 2
    assert queries[0]["searchID"] == queries[1]["searchID"]
    assert queries[0]["startTime"] == "2026-09-10T03:00:00+00:00"
    assert queries[0]["picEnable"] is False
    assert queries[1]["searchResultPosition"] == 1
    assert response["truncated"] is True
    assert response["total_matches"] == 3
    assert [record["event_code"] for record in response["events"]] == [
        "face_authenticated",
        "authentication_failed",
    ]
    assert response["authentication_counts"] == {"authorized": 1, "denied": 1}
    assert response["authentication_counts_by_method"] == {
        "face": {"authorized": 1, "denied": 1}
    }
    assert "private" not in str(response).lower()
    assert api.last_event is None


def test_sip_stage_requires_the_same_call_and_does_not_export_its_id() -> None:
    api = _api()
    api.report_sip_call("old-call", "ended")
    assert api.observations.sip_call == {}
    api.report_sip_call("new-call", "received")
    first_observation = api.observations.sip_call
    api.report_sip_call("new-call", "received")
    api.report_sip_call("old-call", "ended")
    assert api.observations.sip_call == first_observation
    api.report_sip_call("new-call", "connected")
    api.report_sip_call("new-call", "ended")
    api.report_sip_call("new-call", "connected")
    assert set(api.observations.sip_call) == {
        "stage",
        "received_at",
        "connected_at",
        "ended_at",
    }
    assert api.observations.readings["sip_call_stage"] == "ended"
    assert "new-call" not in str(api.observations.diagnostics)


def test_sip_immediate_answer_then_unanswered_call(monkeypatch) -> None:
    api = _api()
    updates = []
    monkeypatch.setattr(
        api, "_notify", lambda: updates.append(api.observations.sip_call)
    )

    # An auto-answer account can connect without a ringing indication.
    api.report_sip_call("auto", "received")
    api.report_sip_call("auto", "connected")
    api.report_sip_call("auto", "connected")
    api.report_sip_call("auto", "ended")
    assert [update["stage"] for update in updates] == ["received", "connected", "ended"]
    assert updates[2]["received_at"] == updates[0]["received_at"]
    assert updates[2]["connected_at"] == updates[1]["connected_at"]
    assert updates[2]["ended_at"]

    api.report_sip_call("missed", "received")
    api.report_sip_call("auto", "ended")
    api.report_sip_call("missed", "ended")
    assert [update["stage"] for update in updates[3:]] == ["received", "ended"]
    assert set(updates[3]) == {"stage", "received_at"}
    assert set(updates[4]) == {"stage", "received_at", "ended_at"}
    assert updates[4]["received_at"] == updates[3]["received_at"]


def test_call_signal_is_not_overwritten_by_an_in_flight_poll() -> None:
    api = _api()
    started = API_MODULE.time.monotonic()
    api._handle_event_payload(
        {
            "eventType": "changedCallStatus",
            "ChangedCallStatus": {"CallStatus": {"status": "connected"}},
        }
    )
    api._handle_polled_call_status("idle", started=started)
    assert api.observations.intercom["status"] == "connected"
    assert api.observations.intercom["source"] == "stream"
