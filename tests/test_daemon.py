import json
import logging
import platform
import sched
import sys
from pathlib import Path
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

    config = json.loads(daemon.gen_ha_config("coretemp", properties, "hosts/test"))

    assert config == {
        "name": "coretemp",
        "unique_id": "test-host-coretemp",
        "state_topic": "hosts/test/coretemp",
        "availability_topic": "hosts/test/status",
        "payload_available": "online",
        "payload_not_available": "offline",
        "device": {
            "identifiers": "Test Host_ps2mqtt",
            "name": "Test Host",
            "sw_version": "Test Platform",
            "model": "Test OS",
            "manufacturer": f"ps2mqtt {__version__}",
        },
        "device_class": "temperature",
        "icon": "mdi:thermometer",
        "state_class": "measurement",
        "unit_of_measurement": "°C",
    }


def test_publish_home_assistant_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform, "node", lambda: "Test Host")
    client = Mock()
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

    availability, cpu, uptime = client.publish.call_args_list
    assert availability == call("hosts/test/status", "online", retain=False)
    assert cpu.args[0] == "discovery/sensor/ps2mqtt_test-host/cpu_percent/config"
    assert uptime.args[0] == "discovery/sensor/ps2mqtt_test-host/uptime/config"
    assert cpu.kwargs == uptime.kwargs == {"retain": True}
    assert json.loads(cpu.args[1])["unit_of_measurement"] == "%"
    uptime_config = json.loads(uptime.args[1])
    assert "unit_of_measurement" not in uptime_config
    assert "state_class" not in uptime_config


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

    daemon.on_connect(
        client,
        (properties, config),
        ConnectFlags(session_present=False),
        ReasonCode(PacketTypes.CONNACK),
        None,
    )
    daemon.on_message(client, (properties, config), Mock())

    client.subscribe.assert_called_once_with("custom-ha/status")
    assert discovery.call_args_list == [call(client, properties, config)] * 2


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
        ),
        ConnectFlags(session_present=False),
        ReasonCode(PacketTypes.CONNACK, "Not authorized"),
        None,
    )

    client.subscribe.assert_not_called()
    discovery.assert_not_called()
    assert "MQTT connection refused: Not authorized" in caplog.messages


def test_status_publishes_remaining_sensors_and_reschedules_after_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = Mock()
    scheduler = Mock()
    properties: dict[str, daemon.Sensor] = {
        "cpu_percent": {"call": lambda: 21.5},
        "disk_usage": {"call": Mock(side_effect=OSError("disk unavailable"))},
        "virtual_memory": {"call": lambda: 43.0},
    }

    with caplog.at_level(logging.ERROR, logger=daemon.__name__):
        daemon.status(client, properties, scheduler, 30, "hosts/test")

    assert client.publish.call_args_list == [
        call("hosts/test/cpu_percent", 21.5),
        call("hosts/test/virtual_memory", 43.0),
        call("hosts/test/status", "online"),
    ]
    scheduler.enter.assert_called_once_with(
        30, 1, daemon.status, (client, properties, scheduler, 30, "hosts/test")
    )
    assert "Error publishing sensor disk_usage" in caplog.messages
    assert "disk unavailable" in caplog.text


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
        ],
    )
    properties = {"cpu_percent": {"call": lambda: 21.5}}
    load_properties = Mock(return_value=properties)
    mqtt_factory = Mock()
    scheduler_factory = Mock()
    monkeypatch.setattr(daemon, "load_properties", load_properties)
    monkeypatch.setattr(mqtt, "Client", mqtt_factory)
    monkeypatch.setattr(sched, "scheduler", scheduler_factory)

    daemon.main()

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
    load_properties.assert_called_once_with([str(tmp_path)])
    mqtt_factory.assert_called_once_with(
        callback_api_version=CallbackAPIVersion.VERSION2,
        client_id="ps2mqtt-test-host",
        userdata=(properties, expected_config),
    )
    client = mqtt_factory.return_value
    client.will_set.assert_called_once_with("hosts/test/status", "offline", retain=True)
    assert client.on_connect is daemon.on_connect
    assert client.on_message is daemon.on_message
    if config_exists:
        client.username_pw_set.assert_called_once_with("sensor", "secret")
    else:
        client.username_pw_set.assert_not_called()
    client.connect.assert_called_once_with(
        "broker.example", expected_config["mqtt_port"], 60
    )
    client.loop_start.assert_called_once_with()
    assert client.publish.call_args_list == [
        call("hosts/test/cpu_percent", 21.5),
        call("hosts/test/status", "online"),
    ]
    scheduler = scheduler_factory.return_value
    scheduler.enter.assert_called_once_with(
        15, 1, daemon.status, (client, properties, scheduler, 15, "hosts/test")
    )
    scheduler.run.assert_called_once_with()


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
def test_main_logs_connection_failure_without_starting_scheduler(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(sys, "argv", ["ps2mqtt"])
    monkeypatch.setattr(daemon, "load_properties", Mock(return_value={}))
    client = Mock()
    client.connect.side_effect = ConnectionRefusedError("broker unavailable")
    monkeypatch.setattr(mqtt, "Client", Mock(return_value=client))
    scheduler_factory = Mock()
    monkeypatch.setattr(sched, "scheduler", scheduler_factory)

    daemon.main()

    client.connect.assert_called_once_with("localhost", 1883, 60)
    client.loop_start.assert_not_called()
    scheduler_factory.assert_not_called()
    assert "While connecting to localhost:1883" in caplog.messages
    assert "broker unavailable" in caplog.text
