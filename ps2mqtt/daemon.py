"""Host Statistic Information to MQTT."""

import argparse
import json
import logging
import os
import platform
import sched
import signal
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal, getcontext
from functools import partial
from select import select
from types import FrameType
from typing import Any, Literal, NotRequired, Protocol, TypedDict, cast

import paho.mqtt.client as mqtt
import psutil
import yaml
from paho.mqtt.enums import CallbackAPIVersion, MQTTErrorCode
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode
from slugify import slugify
from yaml import Dumper

from . import __version__

getcontext().prec = 2

MQTT_BASE_TOPIC = f"ps2mqtt/{slugify(platform.node())}"
MQTT_PS2MQTT_STATUS = "{}/status"
MQTT_STATE_TOPIC = "{}/{}"
MQTT_AVAILABLE = "online"
MQTT_NOT_AVAILABLE = "offline"
HA_DEVICE_DISCOVERY = "{}/device/{}/config"
HA_LEGACY_DISCOVERY = "{}/sensor/{}/{}/config"
DISCOVERY_STATE_DELAY = 1
DEFAULT_POLL_PERIOD = 60

OPTIONAL_ATTR: tuple[
    Literal[
        "device_class", "expire_after", "icon", "state_class", "unit_of_measurement"
    ],
    ...,
] = (
    "device_class",
    "expire_after",
    "icon",
    "state_class",
    "unit_of_measurement",
)

log_format = "%(asctime)s %(levelname)s: %(message)s"
logging.basicConfig(format=log_format, level=os.environ.get("LOGLEVEL", "INFO"))
logger = logging.getLogger(__name__)

last: dict[str, tuple[float, float]] = {}


class SensorMetadata(TypedDict, total=False):
    device_class: str
    expire_after: int
    icon: str
    state_class: str
    unit_of_measurement: str


class Sensor(SensorMetadata):
    call: Callable[[], int | float | str | None]


class _HardwareReading[T](Protocol):
    @property
    def current(self) -> T: ...


type _ReadHardwareSensors[T] = Callable[[], Mapping[str, Sequence[_HardwareReading[T]]]]


class _BatteryReading(Protocol):
    @property
    def percent(self) -> float: ...


class DiscoveryConfig(TypedDict):
    mqtt_base_topic: str
    ha_discover_prefix: str
    ha_status_topic: str
    ha_discovery_migration: NotRequired[Literal["prepare", "cleanup"]]


class DaemonConfig(DiscoveryConfig):
    mqtt_server: str
    mqtt_port: int
    mqtt_username: NotRequired[str]
    mqtt_password: NotRequired[str]
    period: int
    storage_paths: str


type MqttUserData = tuple[Mapping[str, Sensor], DiscoveryConfig, Callable[[], None]]


def rate(key: str, value: float) -> float:
    """Calculate running rates."""
    reading_rate: int | Decimal = 0
    now = time.time()
    if key in last:
        ltime, lvalue = last[key]
        reading_rate = Decimal(value - lvalue) / Decimal(now - ltime)
    last[key] = now, value

    return float(reading_rate)


def _read_hardware_sensor[T](
    read_sensors: _ReadHardwareSensors[T], group: str, index: int
) -> T | None:
    readings = read_sensors().get(group, ())
    return readings[index].current if index < len(readings) else None


def _network_reader() -> Callable[[], tuple[int, int] | None]:
    """Track host totals even when an interface disappears between polls."""
    previous: dict[str, tuple[int, int]] | None = None
    sent = received = 0

    def read() -> tuple[int, int] | None:
        nonlocal previous, sent, received
        counters = psutil.net_io_counters(pernic=True, nowrap=False)
        if not counters:
            return None
        current = {
            interface: (counter.bytes_sent, counter.bytes_recv)
            for interface, counter in counters.items()
        }
        for interface, (new_sent, new_received) in current.items():
            old_sent, old_received = (
                (0, 0)
                if previous is None
                else previous.get(interface, (new_sent, new_received))
            )
            sent += new_sent - old_sent if new_sent >= old_sent else new_sent
            received += (
                new_received - old_received
                if new_received >= old_received
                else new_received
            )
        previous = current
        return sent, received

    return read


def load_properties(
    storage_path_list: Iterable[str], period: int = DEFAULT_POLL_PERIOD
) -> dict[str, Sensor]:
    """Define which properties to publish."""
    read_network = _network_reader()
    hardware_expiry = 3 * period

    def network_total(index: int) -> int | None:
        network = read_network()
        return None if network is None else network[index] // 1_000_000

    def network_rate(key: str, index: int) -> float | None:
        network = read_network()
        return None if network is None else rate(key, network[index] / 1_000)

    properties: dict[str, Sensor] = {
        "cpu_percent": {
            "unit_of_measurement": "%",
            "state_class": "measurement",
            "icon": "mdi:chip",
            "call": lambda: psutil.cpu_percent(interval=None),
        },
        "virtual_memory": {
            "unit_of_measurement": "%",
            "state_class": "measurement",
            "icon": "mdi:memory",
            "call": lambda: psutil.virtual_memory().percent,
        },
        "uptime": {
            "device_class": "timestamp",
            "call": lambda: (
                datetime.fromtimestamp(psutil.boot_time()).astimezone().isoformat()
            ),
        },
        "bytes_sent": {
            "unit_of_measurement": "MB",
            "device_class": "data_size",
            "state_class": "total_increasing",
            "icon": "mdi:upload-network",
            "call": partial(network_total, 0),
        },
        "bytes_recv": {
            "unit_of_measurement": "MB",
            "device_class": "data_size",
            "state_class": "total_increasing",
            "icon": "mdi:download-network",
            "call": partial(network_total, 1),
        },
        "upload": {
            "unit_of_measurement": "kB/s",
            "device_class": "data_rate",
            "state_class": "measurement",
            "icon": "mdi:upload-network",
            "call": partial(network_rate, "upload", 0),
        },
        "download": {
            "unit_of_measurement": "kB/s",
            "device_class": "data_rate",
            "state_class": "measurement",
            "icon": "mdi:download-network",
            "call": partial(network_rate, "download", 1),
        },
    }

    def disk_usage(path: str) -> float:
        return psutil.disk_usage(path).percent

    def disk_free(path: str) -> float:
        return psutil.disk_usage(path).free / (1024**3)

    for path in storage_path_list:
        disk_name = "root" if path == "/" else slugify(path)
        properties[f"{disk_name}_disk_usage"] = {
            "unit_of_measurement": "%",
            "state_class": "measurement",
            "icon": "mdi:harddisk",
            "call": partial(disk_usage, path),
        }
        properties[f"{disk_name}_disk_free"] = {
            "unit_of_measurement": "GiB",
            "device_class": "data_size",
            "state_class": "measurement",
            "icon": "mdi:harddisk",
            "call": partial(disk_free, path),
        }

    read_temperatures: _ReadHardwareSensors[float] | None = getattr(
        psutil, "sensors_temperatures", None
    )
    if read_temperatures is not None:
        for temp_sensor in read_temperatures():
            properties[temp_sensor] = {
                "unit_of_measurement": "°C",
                "device_class": "temperature",
                "state_class": "measurement",
                "expire_after": hardware_expiry,
                "call": partial(
                    _read_hardware_sensor, read_temperatures, temp_sensor, 0
                ),
            }

    read_fans: _ReadHardwareSensors[int] | None = getattr(psutil, "sensors_fans", None)
    if read_fans is not None:
        for fan_group, fans in read_fans().items():
            for index in range(len(fans)):
                properties[f"fan_{fan_group}_{index + 1}"] = {
                    "unit_of_measurement": "rpm",
                    "state_class": "measurement",
                    "expire_after": hardware_expiry,
                    "icon": "mdi:fan",
                    "call": partial(_read_hardware_sensor, read_fans, fan_group, index),
                }

    read_battery: Callable[[], _BatteryReading | None] | None = getattr(
        psutil, "sensors_battery", None
    )
    if read_battery is not None:

        def battery_percent() -> float | None:
            battery = read_battery()
            return None if battery is None else battery.percent

        if battery_percent() is not None:
            properties["battery_percent"] = {
                "unit_of_measurement": "%",
                "device_class": "battery",
                "state_class": "measurement",
                "expire_after": hardware_expiry,
                "call": battery_percent,
            }

    return properties


def gen_ha_config(properties: Mapping[str, SensorMetadata], base_topic: str) -> str:
    """Generate one Home Assistant discovery payload for the host."""
    hostname = platform.node()
    components: dict[str, dict[str, str | int]] = {}
    for sensor, metadata in properties.items():
        component: dict[str, str | int] = {
            "platform": "sensor",
            "name": sensor,
            "unique_id": slugify(f"{hostname} {sensor}"),
            "state_topic": MQTT_STATE_TOPIC.format(base_topic, sensor),
        }
        for attr in OPTIONAL_ATTR:
            if attr in metadata:
                component[attr] = metadata[attr]
        components[sensor] = component

    return json.dumps(
        {
            "device": {
                "identifiers": [f"{hostname}_ps2mqtt"],
                "name": hostname,
                "sw_version": platform.platform(),
                "model": platform.system(),
                "manufacturer": "ps2mqtt",
            },
            "origin": {
                "name": "ps2mqtt",
                "sw_version": __version__,
                "support_url": "https://github.com/dgomes/ps2mqtt/issues",
            },
            "availability": [
                {
                    "topic": MQTT_PS2MQTT_STATUS.format(base_topic),
                    "payload_available": MQTT_AVAILABLE,
                    "payload_not_available": MQTT_NOT_AVAILABLE,
                }
            ],
            "components": components,
        }
    )


def publish_readings(
    client: mqtt.Client, properties: Mapping[str, Sensor], base_topic: str
) -> None:
    """Read each sensor and publish its current value."""
    for sensor, prop in properties.items():
        try:
            reading = prop["call"]()
            if reading is not None:
                client.publish(MQTT_STATE_TOPIC.format(base_topic, sensor), reading)
        except Exception:
            logger.exception("Error publishing sensor %s", sensor)


def schedule_polls(
    client: mqtt.Client,
    properties: Mapping[str, Sensor],
    config: DaemonConfig,
    scheduler: sched.scheduler,
) -> Callable[[], None]:
    """Return a callback that brings the next scheduled poll forward."""
    pending: sched.Event | None = None

    def poll() -> None:
        nonlocal pending
        if client.is_connected():
            publish_readings(client, properties, config["mqtt_base_topic"])
        pending = scheduler.enter(config["period"], 1, poll)

    def refresh() -> None:
        nonlocal pending
        if pending is not None:
            scheduler.cancel(pending)
        pending = scheduler.enter(DISCOVERY_STATE_DELAY, 1, poll)

    return refresh


def process_mqtt(client: mqtt.Client, timeout: float) -> MQTTErrorCode:
    """Wait for MQTT traffic or the next scheduler deadline on the main thread."""
    sock = client.socket()
    if sock is None:
        return mqtt.MQTT_ERR_NO_CONN
    readable, writable, _ = select(
        [sock], [sock] if client.want_write() else [], [], timeout
    )
    if readable:
        result = client.loop_read()
        if result != mqtt.MQTT_ERR_SUCCESS:
            return result
    if writable:
        result = client.loop_write()
        if result != mqtt.MQTT_ERR_SUCCESS:
            return result
    return client.loop_misc()


def run_mqtt(client: mqtt.Client, scheduler: sched.scheduler) -> None:
    """Run scheduled polls and service the broker connection in the same loop."""
    reconnect_delay = 1
    while True:
        next_poll = scheduler.run(blocking=False)
        timeout = min(next_poll, 1) if next_poll is not None else 1
        result = process_mqtt(client, timeout)
        if result == mqtt.MQTT_ERR_SUCCESS:
            if client.is_connected():
                reconnect_delay = 1
            continue

        time.sleep(reconnect_delay)
        reconnect_delay = min(reconnect_delay * 2, 120)
        try:
            client.reconnect()
        except OSError as exc:
            logger.warning("MQTT reconnect failed: %s", exc)


def publish_ha_discovery(
    client: mqtt.Client,
    properties: Mapping[str, SensorMetadata],
    config: DiscoveryConfig,
) -> None:
    """Publish device discovery and run an explicitly requested migration phase."""
    prefix = config["ha_discover_prefix"]
    node_id = f"ps2mqtt_{slugify(platform.node())}"
    migration = config.get("ha_discovery_migration")
    legacy_topics = (
        HA_LEGACY_DISCOVERY.format(prefix, node_id, sensor) for sensor in properties
    )
    if migration == "prepare":
        for topic in legacy_topics:
            result = client.publish(topic, '{"migrate_discovery": true}', qos=1)
            if result.rc != mqtt.MQTT_ERR_SUCCESS:
                logger.warning("Could not publish discovery migration to %s", topic)
                return

    topic = HA_DEVICE_DISCOVERY.format(prefix, node_id)
    result = client.publish(
        topic, gen_ha_config(properties, config["mqtt_base_topic"]), qos=1, retain=True
    )
    if result.rc != mqtt.MQTT_ERR_SUCCESS:
        logger.warning("Could not publish device discovery to %s", topic)
        return

    if migration == "cleanup":
        for topic in legacy_topics:
            result = client.publish(topic, None, qos=1, retain=True)
            if result.rc != mqtt.MQTT_ERR_SUCCESS:
                logger.warning("Could not clear legacy discovery topic %s", topic)


def on_message(
    client: mqtt.Client, userdata: MqttUserData, message: mqtt.MQTTMessage
) -> None:
    """Refresh discovery and readings when Home Assistant comes online."""
    properties, config, refresh = userdata
    if message.topic == config["ha_status_topic"] and message.payload == b"online":
        publish_ha_discovery(client, properties, config)
        refresh()


def on_connect(
    client: mqtt.Client,
    userdata: MqttUserData,
    _flags: mqtt.ConnectFlags,
    reason_code: ReasonCode,
    _properties: Properties | None,
) -> None:
    """MQTT Connect callback."""

    if reason_code.is_failure:
        logger.error("MQTT connection refused: %s", reason_code)
        return

    properties, config, refresh = userdata
    client.subscribe(config["ha_status_topic"])
    client.publish(
        MQTT_PS2MQTT_STATUS.format(config["mqtt_base_topic"]),
        MQTT_AVAILABLE,
        qos=1,
        retain=True,
    )
    publish_ha_discovery(client, properties, config)
    refresh()


def disconnect(client: mqtt.Client, status_topic: str) -> None:
    """Acknowledge the retained offline state before suppressing the MQTT Will."""
    if not client.is_connected():
        return
    offline = client.publish(status_topic, MQTT_NOT_AVAILABLE, qos=1, retain=True)
    if offline.rc == mqtt.MQTT_ERR_SUCCESS:
        deadline = time.monotonic() + 5
        while not offline.is_published():
            remaining = deadline - time.monotonic()
            if (
                remaining <= 0
                or process_mqtt(client, remaining) != mqtt.MQTT_ERR_SUCCESS
            ):
                break
        if offline.is_published():
            client.disconnect()
            return
    logger.warning("Broker did not acknowledge the offline status")


def _handle_sigterm(_signum: int, _frame: FrameType | None) -> None:
    raise KeyboardInterrupt


def _integer_option_default(name: str, fallback: int) -> str | int:
    value = os.getenv(name)
    return fallback if value is None else value


def main() -> None:
    """Start main daemon."""
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--config", help="configuration file, will be created if non existing"
    )
    parser.add_argument(
        "--period",
        help="updates period in seconds",
        type=int,
        default=_integer_option_default("PERIOD", DEFAULT_POLL_PERIOD),
    )
    parser.add_argument(
        "--mqtt-server",
        help="MQTT server",
        default=os.environ.get("MQTT_SERVER", "localhost"),
    )
    parser.add_argument(
        "--mqtt-port",
        help="MQTT port",
        type=int,
        default=_integer_option_default("MQTT_PORT", 1883),
    )
    parser.add_argument(
        "--mqtt-username",
        help="MQTT username",
        default=os.environ.get("MQTT_USERNAME", None),
    )
    parser.add_argument(
        "--mqtt-password",
        help="MQTT password",
        default=os.environ.get("MQTT_PASSWORD", None),
    )
    parser.add_argument(
        "--mqtt-base-topic",
        help="MQTT base topic",
        default=os.environ.get("MQTT_BASE_TOPIC", MQTT_BASE_TOPIC),
    )
    parser.add_argument(
        "--ha-discover-prefix",
        help="HA discover mqtt prefix",
        default=os.environ.get("HA_DISCOVER_PREFIX", "homeassistant"),
    )
    parser.add_argument(
        "--ha-status-topic",
        help="HA status mqtt topic",
        default=os.environ.get("HA_STATUS_TOPIC", "homeassistant/status"),
    )
    parser.add_argument(
        "--ha-discovery-migration",
        choices=("prepare", "cleanup"),
        help="one-time MQTT discovery migration phase for existing Home Assistant entities",
    )
    parser.add_argument(
        "--storage-paths",
        help="Path(s) for storage usage monitoring (comma separated values)",
        default=os.environ.get("STORAGE_PATHS", "/"),
    )
    args = parser.parse_args()

    config_file: dict[str, Any] = {}

    try:
        if args.config:
            with open(args.config, "r") as infile:
                logger.debug("Loading configuration from <%s>", args.config)
                config_file = yaml.safe_load(infile)
    except FileNotFoundError:
        logger.info(
            "Configuration file %s not found. Using default values", args.config
        )
    finally:
        options = {
            "mqtt_server": config_file.get("mqtt_server", args.mqtt_server),
            "mqtt_port": config_file.get("mqtt_port", args.mqtt_port),
            "mqtt_username": config_file.get("mqtt_username", args.mqtt_username),
            "mqtt_password": config_file.get("mqtt_password", args.mqtt_password),
            "mqtt_base_topic": config_file.get("mqtt_base_topic", args.mqtt_base_topic),
            "ha_discover_prefix": config_file.get(
                "ha_discover_prefix", args.ha_discover_prefix
            ),
            "ha_status_topic": config_file.get("ha_status_topic", args.ha_status_topic),
            "period": config_file.get("period", args.period),
            "storage_paths": config_file.get("storage_paths", args.storage_paths),
        }

        # validate storage path provided
        for path in options["storage_paths"].split(","):
            if not os.path.isdir(path):
                logger.error(
                    "Storage path %s is an invalid configuration option",
                    path,
                )
                sys.exit()

        for key in list(options):
            if args.__dict__[key] != parser.get_default(
                key
            ):  # update config_file from args if not default
                logger.debug("Updating %s with %s", key, args.__dict__[key])
                options[key] = args.__dict__[key]
            if options[key] is None:  # remove keys which are None
                del options[key]

        period = options["period"]
        if type(period) is not int or period <= 0:
            parser.error("--period must be a positive number of seconds")

        if args.config:
            with open(args.config, "w", encoding="utf8") as outfile:
                yaml.dump(
                    options,
                    outfile,
                    default_flow_style=False,
                    allow_unicode=True,
                    Dumper=Dumper,
                )
                logger.info("Saving configuration in %s", args.config)

    config = cast(DaemonConfig, options)
    if args.ha_discovery_migration:
        config["ha_discovery_migration"] = args.ha_discovery_migration
    properties = load_properties(config["storage_paths"].split(","), config["period"])
    scheduler = sched.scheduler(time.monotonic)
    status_topic = MQTT_PS2MQTT_STATUS.format(config["mqtt_base_topic"])

    logger.debug("Connecting to %s:%s", config["mqtt_server"], config["mqtt_port"])
    mqttc = mqtt.Client(
        callback_api_version=CallbackAPIVersion.VERSION2,
        client_id=slugify(f"ps2mqtt {platform.node()}"),
    )
    refresh = schedule_polls(mqttc, properties, config, scheduler)
    mqttc.user_data_set((properties, config, refresh))
    mqttc.will_set(
        status_topic,
        MQTT_NOT_AVAILABLE,
        qos=1,
        retain=True,
    )
    mqttc.on_message = on_message
    mqttc.on_connect = on_connect

    if "mqtt_username" in config and "mqtt_password" in config:
        mqttc.username_pw_set(config["mqtt_username"], config["mqtt_password"])

    old_sigterm_handler = signal.signal(signal.SIGTERM, _handle_sigterm)
    try:
        mqttc.connect(config["mqtt_server"], config["mqtt_port"], 60)
        try:
            run_mqtt(mqttc, scheduler)
        finally:
            disconnect(mqttc, status_topic)

    except KeyboardInterrupt:
        pass
    except Exception:
        logger.exception(
            "While connecting to %s:%s",
            config["mqtt_server"],
            config["mqtt_port"],
        )
    finally:
        signal.signal(signal.SIGTERM, old_sigterm_handler)


if __name__ == "__main__":
    main()
