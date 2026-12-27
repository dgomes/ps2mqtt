import json
import logging
import platform
import sched
import signal
import sys
import time
from pathlib import Path
from typing import Literal
from unittest.mock import Mock, call

import paho.mqtt.client as mqtt
import pytest
import yaml
from paho.mqtt.client import ConnectFlags
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

from ps2mqtt import __version__, daemon


def test_home_assistant_config_includes_topics_device_and_sensor_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(platform, "node", lambda: "Test Host")
    monkeypatch.setattr(platform, "platform", lambda: "Test Platform")
    monkeypatch.setattr(platform, "system", lambda: "Test OS")
    properties: dict[str, daemon.Sensor] = {
        "coretemp": {
            "call": lambda: 42,
            "device_class": "temperature",
            "icon": "mdi:thermometer",
            "state_class": "measurement",
            "unit_of_measurement": "°C",
        }
    }

    config = json.loads(daemon.gen_ha_config(properties, "hosts/test"))

    assert config == {
        "device": {
            "identifiers": ["Test Host_ps2mqtt"],
            "name": "Test Host",
            "sw_version": "Test Platform",
            "model": "Test OS",
            "manufacturer": "ps2mqtt",
        },
        "origin": {
            "name": "ps2mqtt",
            "sw_version": __version__,
            "support_url": "https://github.com/dgomes/ps2mqtt/issues",
        },
        "availability": [
            {
                "topic": "hosts/test/status",
                "payload_available": "online",
                "payload_not_available": "offline",
            }
        ],
        "components": {
            "coretemp": {
                "platform": "sensor",
                "name": "coretemp",
                "unique_id": "test-host-coretemp",
                "state_topic": "hosts/test/coretemp",
                "device_class": "temperature",
                "icon": "mdi:thermometer",
                "state_class": "measurement",
                "unit_of_measurement": "°C",
            },
        },
    }


def test_publish_home_assistant_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform, "node", lambda: "Test Host")
    client = Mock()
    client.publish.return_value.rc = mqtt.MQTT_ERR_SUCCESS
    properties: dict[str, daemon.SensorMetadata] = {
        "cpu_percent": {"unit_of_measurement": "%"},
        "uptime": {},
    }
    config: daemon.DiscoveryConfig = {
        "mqtt_base_topic": "hosts/test",
        "ha_discover_prefix": "discovery",
        "ha_status_topic": "homeassistant/status",
    }

    daemon.publish_ha_discovery(client, properties, config)

    (discovery,) = client.publish.call_args_list
    assert discovery.args[0] == "discovery/device/ps2mqtt_test-host/config"
    assert discovery.kwargs == {"qos": 1, "retain": True}
    components = json.loads(discovery.args[1])["components"]
    assert components["cpu_percent"]["unit_of_measurement"] == "%"
    uptime_config = components["uptime"]
    assert "unit_of_measurement" not in uptime_config
    assert "state_class" not in uptime_config
    assert "expire_after" not in components["cpu_percent"]
    assert "expire_after" not in uptime_config


@pytest.mark.parametrize("phase", ["prepare", "cleanup"])
def test_discovery_migration_orders_legacy_and_device_messages(
    monkeypatch: pytest.MonkeyPatch, phase: Literal["prepare", "cleanup"]
) -> None:
    monkeypatch.setattr(platform, "node", lambda: "Test Host")
    client = Mock()
    client.publish.return_value.rc = mqtt.MQTT_ERR_SUCCESS
    config: daemon.DiscoveryConfig = {
        "mqtt_base_topic": "hosts/test",
        "ha_discover_prefix": "discovery",
        "ha_status_topic": "homeassistant/status",
        "ha_discovery_migration": phase,
    }
    properties: dict[str, daemon.SensorMetadata] = {"cpu_percent": {}, "uptime": {}}
    legacy_prefix = "discovery/sensor/ps2mqtt_test-host"

    daemon.publish_ha_discovery(client, properties, config)

    device = call(
        "discovery/device/ps2mqtt_test-host/config",
        daemon.gen_ha_config(properties, "hosts/test"),
        qos=1,
        retain=True,
    )
    if phase == "prepare":
        assert client.publish.call_args_list == [
            call(
                f"{legacy_prefix}/cpu_percent/config",
                '{"migrate_discovery": true}',
                qos=1,
            ),
            call(
                f"{legacy_prefix}/uptime/config", '{"migrate_discovery": true}', qos=1
            ),
            device,
        ]
    else:
        assert client.publish.call_args_list == [
            device,
            call(f"{legacy_prefix}/cpu_percent/config", None, qos=1, retain=True),
            call(f"{legacy_prefix}/uptime/config", None, qos=1, retain=True),
        ]


def test_mqtt_callbacks_publish_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Mock()
    properties: dict[str, daemon.Sensor] = {}
    config: daemon.DiscoveryConfig = {
        "mqtt_base_topic": "hosts/test",
        "ha_discover_prefix": "discovery",
        "ha_status_topic": "custom-ha/status",
    }
    discovery = Mock()
    monkeypatch.setattr(daemon, "publish_ha_discovery", discovery)
    refresh = Mock()
    userdata = (properties, config, refresh)

    daemon.on_connect(
        client,
        userdata,
        ConnectFlags(session_present=False),
        ReasonCode(PacketTypes.CONNACK),
        None,
    )
    daemon.on_message(
        client, userdata, Mock(topic="custom-ha/status", payload=b"offline")
    )
    daemon.on_message(client, userdata, Mock(topic="other/status", payload=b"online"))
    daemon.on_message(
        client, userdata, Mock(topic="custom-ha/status", payload=b"online")
    )

    client.subscribe.assert_called_once_with("custom-ha/status")
    client.publish.assert_called_once_with(
        "hosts/test/status", "online", qos=1, retain=True
    )
    assert discovery.call_args_list == [call(client, properties, config)] * 2
    assert refresh.call_count == 2


def test_mqtt_connect_callback_handles_broker_refusal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = Mock()
    discovery = Mock()
    monkeypatch.setattr(daemon, "publish_ha_discovery", discovery)

    daemon.on_connect(
        client,
        (
            {},
            {
                "mqtt_base_topic": "hosts/test",
                "ha_discover_prefix": "discovery",
                "ha_status_topic": "custom-ha/status",
            },
            Mock(),
        ),
        ConnectFlags(session_present=False),
        ReasonCode(PacketTypes.CONNACK, "Not authorized"),
        None,
    )

    client.subscribe.assert_not_called()
    discovery.assert_not_called()
    assert "MQTT connection refused: Not authorized" in caplog.messages


def test_publish_readings_continues_after_sensor_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = Mock()
    properties: dict[str, daemon.Sensor] = {
        "cpu_percent": {"call": lambda: 21.5},
        "disk_usage": {"call": Mock(side_effect=OSError("disk unavailable"))},
        "virtual_memory": {"call": lambda: 43.0},
    }

    with caplog.at_level(logging.ERROR, logger=daemon.__name__):
        daemon.publish_readings(client, properties, "hosts/test")

    assert client.publish.call_args_list == [
        call("hosts/test/cpu_percent", 21.5),
        call("hosts/test/virtual_memory", 43.0),
    ]
    assert "Error publishing sensor disk_usage" in caplog.messages
    assert "disk unavailable" in caplog.text


def test_scheduler_refreshes_before_the_next_regular_poll() -> None:
    client = Mock()
    now = 0.0
    scheduler = sched.scheduler(lambda: now, Mock())
    properties: dict[str, daemon.Sensor] = {"cpu_percent": {"call": lambda: 21.5}}
    config: daemon.DaemonConfig = {
        "mqtt_server": "localhost",
        "mqtt_port": 1883,
        "mqtt_base_topic": "hosts/test",
        "ha_discover_prefix": "homeassistant",
        "ha_status_topic": "homeassistant/status",
        "period": 60,
        "storage_paths": "/",
    }

    refresh = daemon.schedule_polls(client, properties, config, scheduler)
    assert scheduler.empty()
    refresh()
    now = 1.0
    assert scheduler.run(blocking=False) == 60
    client.publish.assert_called_once_with("hosts/test/cpu_percent", 21.5)

    now = 5.0
    refresh()
    refresh()
    assert len(scheduler.queue) == 1
    assert scheduler.run(blocking=False) == 1
    now = 6.0
    assert scheduler.run(blocking=False) == 60
    assert client.publish.call_args_list == [call("hosts/test/cpu_percent", 21.5)] * 2


def test_run_mqtt_reconnects_with_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Mock()
    client.reconnect.side_effect = [
        OSError("broker unavailable"),
        mqtt.MQTT_ERR_SUCCESS,
    ]
    scheduler = Mock()
    scheduler.run.return_value = 0.25
    process_mqtt = Mock(
        side_effect=[
            mqtt.MQTT_ERR_CONN_LOST,
            mqtt.MQTT_ERR_NO_CONN,
            mqtt.MQTT_ERR_SUCCESS,
            KeyboardInterrupt,
        ]
    )
    delay = Mock()
    monkeypatch.setattr(daemon, "process_mqtt", process_mqtt)
    monkeypatch.setattr(time, "sleep", delay)

    with pytest.raises(KeyboardInterrupt):
        daemon.run_mqtt(client, scheduler)

    assert process_mqtt.call_args_list == [call(client, 0.25)] * 4
    assert delay.call_args_list == [call(1), call(2)]
    assert client.reconnect.call_count == 2


@pytest.fixture
def clean_config_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "PERIOD",
        "MQTT_SERVER",
        "MQTT_PORT",
        "MQTT_USERNAME",
        "MQTT_PASSWORD",
        "MQTT_BASE_TOPIC",
        "HA_DISCOVER_PREFIX",
        "HA_STATUS_TOPIC",
        "STORAGE_PATHS",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.usefixtures("clean_config_env")
@pytest.mark.parametrize(
    "config_exists", [False, True], ids=["new-yaml", "existing-yaml"]
)
def test_main_starts_daemon_with_effective_configuration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_exists: bool
) -> None:
    config_path = tmp_path / "ps2mqtt.yaml"
    if config_exists:
        config_path.write_text(
            "mqtt_port: 1884\nperiod: 120\nmqtt_username: sensor\nmqtt_password: secret\n",
            encoding="utf-8",
        )
    monkeypatch.setenv("MQTT_SERVER", "broker.example")
    monkeypatch.setenv("STORAGE_PATHS", str(tmp_path))
    monkeypatch.setattr(platform, "node", lambda: "Test Host")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ps2mqtt",
            "--config",
            str(config_path),
            "--period",
            "15",
            "--mqtt-base-topic",
            "hosts/test",
        ]
        + (["--ha-discovery-migration", "prepare"] if config_exists else []),
    )
    properties = {"cpu_percent": {"call": lambda: 21.5}}
    load_properties = Mock(return_value=properties)
    mqtt_factory = Mock()
    run_mqtt = Mock(side_effect=KeyboardInterrupt)
    process_mqtt = Mock(return_value=mqtt.MQTT_ERR_SUCCESS)
    monkeypatch.setattr(daemon, "load_properties", load_properties)
    monkeypatch.setattr(mqtt, "Client", mqtt_factory)
    monkeypatch.setattr(daemon, "run_mqtt", run_mqtt)
    monkeypatch.setattr(daemon, "process_mqtt", process_mqtt)
    client = mqtt_factory.return_value
    offline = client.publish.return_value
    offline.rc = mqtt.MQTT_ERR_SUCCESS
    offline.is_published.side_effect = [False, True, True]

    sigterm_handler = signal.getsignal(signal.SIGTERM)
    daemon.main()
    assert signal.getsignal(signal.SIGTERM) == sigterm_handler

    expected_config = {
        "mqtt_server": "broker.example",
        "mqtt_port": 1884 if config_exists else 1883,
        "mqtt_base_topic": "hosts/test",
        "ha_discover_prefix": "homeassistant",
        "ha_status_topic": "homeassistant/status",
        "period": 15,
        "storage_paths": str(tmp_path),
    }
    if config_exists:
        expected_config.update(mqtt_username="sensor", mqtt_password="secret")
    assert yaml.safe_load(config_path.read_text(encoding="utf-8")) == expected_config
    runtime_config = expected_config.copy()
    if config_exists:
        runtime_config["ha_discovery_migration"] = "prepare"
    load_properties.assert_called_once_with([str(tmp_path)], 15)
    (userdata,) = client.user_data_set.call_args.args
    assert userdata[:2] == (properties, runtime_config)
    assert callable(userdata[2])
    mqtt_factory.assert_called_once_with(
        callback_api_version=CallbackAPIVersion.VERSION2,
        client_id="ps2mqtt-test-host",
    )
    client.will_set.assert_called_once_with(
        "hosts/test/status", "offline", qos=1, retain=True
    )
    assert client.on_connect is daemon.on_connect
    assert client.on_message is daemon.on_message
    if config_exists:
        client.username_pw_set.assert_called_once_with("sensor", "secret")
    else:
        client.username_pw_set.assert_not_called()
    client.connect.assert_called_once_with(
        "broker.example", expected_config["mqtt_port"], 60
    )
    client.loop_start.assert_not_called()
    (mqtt_client, scheduler) = run_mqtt.call_args.args
    assert mqtt_client is client
    assert isinstance(scheduler, sched.scheduler)
    client.publish.assert_called_once_with(
        "hosts/test/status", "offline", qos=1, retain=True
    )
    process_mqtt.assert_called_once()
    client.disconnect.assert_called_once_with()
    client.loop_stop.assert_not_called()


@pytest.mark.usefixtures("clean_config_env")
def test_main_rejects_an_invalid_storage_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    missing = tmp_path / "missing"
    monkeypatch.setattr(sys, "argv", ["ps2mqtt", "--storage-paths", str(missing)])
    mqtt_factory = Mock()
    monkeypatch.setattr(mqtt, "Client", mqtt_factory)

    with pytest.raises(SystemExit):
        daemon.main()

    assert (
        f"Storage path {missing} is an invalid configuration option" in caplog.messages
    )
    mqtt_factory.assert_not_called()


@pytest.mark.usefixtures("clean_config_env")
def test_main_logs_connection_failure_without_polling(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(sys, "argv", ["ps2mqtt"])
    monkeypatch.setattr(daemon, "load_properties", Mock(return_value={}))
    client = Mock()
    client.connect.side_effect = ConnectionRefusedError("broker unavailable")
    monkeypatch.setattr(mqtt, "Client", Mock(return_value=client))
    run_mqtt = Mock()
    monkeypatch.setattr(daemon, "run_mqtt", run_mqtt)

    daemon.main()

    client.connect.assert_called_once_with("localhost", 1883, 60)
    client.loop_start.assert_not_called()
    run_mqtt.assert_not_called()
    assert "While connecting to localhost:1883" in caplog.messages
    assert "broker unavailable" in caplog.text
