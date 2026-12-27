"""Host Statistic Information to MQTT."""

import argparse
import json
import logging
import os
import platform
import sched
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal, getcontext
from functools import partial
from typing import Any, Literal, NotRequired, Protocol, TypedDict, cast

import paho.mqtt.client as mqtt
import psutil
import yaml
from paho.mqtt.enums import CallbackAPIVersion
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
HA_DISCOVERY_PREFIX = "{}/sensor/ps2mqtt_{}/{}/config"

OPTIONAL_ATTR: tuple[
    Literal["device_class", "icon", "state_class", "unit_of_measurement"], ...
] = (
    "device_class",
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


class DaemonConfig(DiscoveryConfig):
    mqtt_server: str
    mqtt_port: int
    mqtt_username: NotRequired[str]
    mqtt_password: NotRequired[str]
    period: int
    storage_paths: str


type MqttUserData = tuple[Mapping[str, Sensor], DiscoveryConfig]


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
) -> T:
    return read_sensors()[group][index].current


def load_properties(storage_path_list: Iterable[str]) -> dict[str, Sensor]:
    """Define which properties to publish."""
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
            "icon": "mdi:upload-network",
            "call": lambda: int(psutil.net_io_counters().bytes_sent / 1000000),
        },
        "bytes_recv": {
            "unit_of_measurement": "MB",
            "icon": "mdi:download-network",
            "call": lambda: int(psutil.net_io_counters().bytes_recv / 1000000),
        },
        "upload": {
            "unit_of_measurement": "kB/s",
            "state_class": "measurement",
            "icon": "mdi:upload-network",
            "call": lambda: rate("upload", psutil.net_io_counters().bytes_sent / 1000),
        },
        "download": {
            "unit_of_measurement": "kB/s",
            "state_class": "measurement",
            "icon": "mdi:download-network",
            "call": lambda: rate(
                "download", psutil.net_io_counters().bytes_recv / 1000
            ),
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
                "call": battery_percent,
            }

    return properties


def gen_ha_config(
    sensor: str, properties: Mapping[str, SensorMetadata], base_topic: str
) -> str:
    """Generate Home Assistant Configuration."""
    json_config: dict[str, str | dict[str, str]] = {
        "name": sensor,
        "unique_id": slugify(f"{platform.node()} {sensor}"),
        "state_topic": MQTT_STATE_TOPIC.format(base_topic, sensor),
        "availability_topic": MQTT_PS2MQTT_STATUS.format(base_topic),
        "payload_available": MQTT_AVAILABLE,
        "payload_not_available": MQTT_NOT_AVAILABLE,
        "device": {
            "identifiers": f"{platform.node()}_ps2mqtt",
            "name": f"{platform.node()}",
            "sw_version": platform.platform(),
            "model": platform.system(),
            "manufacturer": f"ps2mqtt {__version__}",
        },
    }
    for attr in OPTIONAL_ATTR:
        if attr in properties[sensor]:
            json_config[attr] = properties[sensor][attr]

    return json.dumps(json_config)


def status(
    mqttc: mqtt.Client,
    properties: Mapping[str, Sensor],
    status_scheduler: sched.scheduler,
    period: int,
    base_topic: str,
) -> None:
    """Publish status and schedule the next."""
    for sensor, prop in properties.items():
        try:
            reading = prop["call"]()
            if reading is not None:
                mqttc.publish(MQTT_STATE_TOPIC.format(base_topic, sensor), reading)
        except Exception:
            logger.exception("Error publishing sensor %s", sensor)
    status_scheduler.enter(
        period, 1, status, (mqttc, properties, status_scheduler, period, base_topic)
    )

    mqttc.publish(
        MQTT_PS2MQTT_STATUS.format(base_topic),
        MQTT_AVAILABLE,
    )


def publish_ha_discovery(
    client: mqtt.Client,
    properties: Mapping[str, SensorMetadata],
    config: DiscoveryConfig,
) -> None:
    """Publish HA discovery information."""

    client.publish(
        MQTT_PS2MQTT_STATUS.format(config["mqtt_base_topic"]),
        MQTT_AVAILABLE,
        retain=False,
    )
    for p in properties:
        logger.debug("HA Discovery configuration for %s", p)
        client.publish(
            HA_DISCOVERY_PREFIX.format(
                config["ha_discover_prefix"], slugify(platform.node()), p
            ),
            gen_ha_config(p, properties, config["mqtt_base_topic"]),
            retain=True,
        )


def on_message(
    client: mqtt.Client, userdata: MqttUserData, _message: mqtt.MQTTMessage
) -> None:
    """MQTT Message callback."""
    publish_ha_discovery(client, *userdata)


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

    properties, config = userdata
    client.subscribe(config["ha_status_topic"])
    publish_ha_discovery(client, properties, config)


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
        default=_integer_option_default("PERIOD", 60),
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
    properties = load_properties(config["storage_paths"].split(","))

    logger.debug("Connecting to %s:%s", config["mqtt_server"], config["mqtt_port"])
    mqttc = mqtt.Client(
        callback_api_version=CallbackAPIVersion.VERSION2,
        client_id=slugify(f"ps2mqtt {platform.node()}"),
        userdata=(properties, config),
    )
    mqttc.will_set(
        MQTT_PS2MQTT_STATUS.format(config["mqtt_base_topic"]),
        MQTT_NOT_AVAILABLE,
        retain=True,
    )
    mqttc.on_message = on_message
    mqttc.on_connect = on_connect

    if "mqtt_username" in config and "mqtt_password" in config:
        mqttc.username_pw_set(config["mqtt_username"], config["mqtt_password"])

    try:
        mqttc.connect(config["mqtt_server"], config["mqtt_port"], 60)
        mqttc.loop_start()

        status_scheduler = sched.scheduler(time.time, time.sleep)
        status(
            mqttc,
            properties,
            status_scheduler,
            config["period"],
            config["mqtt_base_topic"],
        )

        status_scheduler.run()  # block indefinitely

    except Exception:
        logger.exception(
            "While connecting to %s:%s",
            config["mqtt_server"],
            config["mqtt_port"],
        )


if __name__ == "__main__":
    main()
