import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from ps2mqtt import daemon


def test_rate_tracks_each_counter_independently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timestamps = iter([100, 101, 104, 105, 108])
    monkeypatch.setattr(daemon, "time", SimpleNamespace(time=lambda: next(timestamps)))
    monkeypatch.setattr(daemon, "last", {})

    assert daemon.rate("upload", 50) == 0
    assert daemon.rate("download", 100) == 0
    assert daemon.rate("upload", 60) == 2.5
    assert daemon.rate("download", 120) == 5
    assert daemon.rate("upload", 60) == 0


def test_load_properties_reads_host_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    boot_time = datetime(2025, 1, 1, tzinfo=UTC)
    host = SimpleNamespace(
        cpu_percent=Mock(return_value=12.5),
        virtual_memory=Mock(return_value=SimpleNamespace(percent=46.5)),
        boot_time=Mock(return_value=boot_time.timestamp()),
        net_io_counters=Mock(
            return_value={
                "en0": SimpleNamespace(bytes_sent=2_500_000, bytes_recv=7_800_000)
            }
        ),
    )
    rate = Mock(side_effect=[2.5, 5.5])
    monkeypatch.setattr(daemon, "psutil", host)
    monkeypatch.setattr(daemon, "rate", rate)

    properties = daemon.load_properties([])
    readings = {sensor: prop["call"]() for sensor, prop in properties.items()}

    uptime = readings.pop("uptime")
    assert isinstance(uptime, str)
    assert datetime.fromisoformat(uptime) == boot_time
    assert readings == {
        "cpu_percent": 12.5,
        "virtual_memory": 46.5,
        "bytes_sent": 2,
        "bytes_recv": 7,
        "upload": 2.5,
        "download": 5.5,
    }
    host.cpu_percent.assert_called_once_with(interval=None)
    assert rate.call_args_list == [call("upload", 2500), call("download", 7800)]
    assert properties["bytes_sent"]["unit_of_measurement"] == "MB"
    assert properties["bytes_recv"]["unit_of_measurement"] == "MB"
    assert properties["upload"]["unit_of_measurement"] == "kB/s"
    assert properties["download"]["unit_of_measurement"] == "kB/s"
    assert properties["bytes_sent"]["device_class"] == "data_size"
    assert properties["bytes_recv"]["device_class"] == "data_size"
    assert properties["upload"]["device_class"] == "data_rate"
    assert properties["download"]["device_class"] == "data_rate"
    assert {
        name: prop["state_class"]
        for name, prop in properties.items()
        if "state_class" in prop
    } == {
        "cpu_percent": "measurement",
        "virtual_memory": "measurement",
        "bytes_sent": "total_increasing",
        "bytes_recv": "total_increasing",
        "upload": "measurement",
        "download": "measurement",
    }


def test_network_totals_survive_interface_removal_and_counter_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def counters(sent: int, received: int) -> SimpleNamespace:
        return SimpleNamespace(
            bytes_sent=sent * 1_000_000, bytes_recv=received * 1_000_000
        )

    snapshot = {"en0": counters(2, 4), "tun0": counters(10, 15)}
    read = Mock(side_effect=lambda **_: snapshot)
    monkeypatch.setattr(daemon, "psutil", SimpleNamespace(net_io_counters=read))
    properties = daemon.load_properties([])

    def totals() -> tuple[int | float | str | None, int | float | str | None]:
        return properties["bytes_sent"]["call"](), properties["bytes_recv"]["call"]()

    assert totals() == (12, 19)
    snapshot.clear()
    assert totals() == (None, None)
    snapshot.update(en0=counters(3, 5))
    assert totals() == (13, 20)
    snapshot.update(en0=counters(1, 7), tun0=counters(20, 30))
    assert totals() == (14, 22)
    snapshot.update(tun0=counters(21, 33))
    assert totals() == (15, 25)
    assert read.call_args == call(pernic=True, nowrap=False)


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        pytest.param(["/"], {"root_disk_usage": 10, "root_disk_free": 2.5}, id="root"),
        pytest.param(
            ["/mnt/data"],
            {"mnt-data_disk_usage": 75, "mnt-data_disk_free": 0.125},
            id="mounted-disk",
        ),
        pytest.param(
            ["/", "/mnt/data"],
            {
                "root_disk_usage": 10,
                "root_disk_free": 2.5,
                "mnt-data_disk_usage": 75,
                "mnt-data_disk_free": 0.125,
            },
            id="multiple-disks",
        ),
    ],
)
def test_disk_usage_reads_the_configured_path(
    monkeypatch: pytest.MonkeyPatch, paths: list[str], expected: dict[str, float]
) -> None:
    disks = {
        "/": SimpleNamespace(percent=10, free=2_684_354_560),
        "/mnt/data": SimpleNamespace(percent=75, free=134_217_728),
    }
    host = SimpleNamespace(disk_usage=lambda path: disks[path])
    monkeypatch.setattr(daemon, "psutil", host)

    properties = daemon.load_properties(paths)
    readings = {
        name: prop["call"]()
        for name, prop in properties.items()
        if name.endswith(("_disk_usage", "_disk_free"))
    }

    assert readings == expected
    assert all(properties[name]["state_class"] == "measurement" for name in expected)
    assert all(
        prop["unit_of_measurement"] == "GiB"
        for name, prop in properties.items()
        if name.endswith("_disk_free")
    )
    assert all(
        prop["device_class"] == "data_size"
        for name, prop in properties.items()
        if name.endswith("_disk_free")
    )


@pytest.mark.parametrize(
    "temperatures",
    [
        pytest.param({"coretemp": 42.5}, id="one-sensor"),
        pytest.param({"coretemp": 42.5, "nvme": 55.0}, id="multiple-sensors"),
    ],
)
def test_temperature_reads_the_named_sensor(
    monkeypatch: pytest.MonkeyPatch, temperatures: dict[str, float]
) -> None:
    sensors = {
        name: [SimpleNamespace(current=value)] for name, value in temperatures.items()
    }
    monkeypatch.setattr(
        daemon, "psutil", SimpleNamespace(sensors_temperatures=lambda: sensors)
    )

    properties = daemon.load_properties([])

    assert {name: properties[name]["call"]() for name in sensors} == temperatures
    assert all(properties[name]["state_class"] == "measurement" for name in sensors)
    assert all(properties[name]["expire_after"] == 180 for name in sensors)

    sensors.clear()
    assert all(properties[name]["call"]() is None for name in temperatures)


def test_fan_speed_reads_current_rpm_for_each_fan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sensors = {
        "nct6798": [
            SimpleNamespace(label="", current=1200),
            SimpleNamespace(label="", current=900),
        ],
        "amdgpu": [SimpleNamespace(label="GPU", current=600)],
    }
    temperatures = {"amdgpu": [SimpleNamespace(current=55.0)]}
    monkeypatch.setattr(
        daemon,
        "psutil",
        SimpleNamespace(
            sensors_fans=lambda: sensors,
            sensors_temperatures=lambda: temperatures,
        ),
    )

    properties = daemon.load_properties([], 20)
    sensors["nct6798"][0] = SimpleNamespace(label="", current=1350)
    sensors["amdgpu"][0] = SimpleNamespace(label="GPU", current=0)

    fan_properties = {
        name: prop for name, prop in properties.items() if name.startswith("fan_")
    }
    assert {name: prop["call"]() for name, prop in fan_properties.items()} == {
        "fan_nct6798_1": 1350,
        "fan_nct6798_2": 900,
        "fan_amdgpu_1": 0,
    }
    assert all(prop["unit_of_measurement"] == "rpm" for prop in fan_properties.values())
    assert all(prop["state_class"] == "measurement" for prop in fan_properties.values())
    assert all(prop["expire_after"] == 60 for prop in fan_properties.values())
    assert properties["amdgpu"]["call"]() == 55.0
    sensors["nct6798"].pop()
    assert fan_properties["fan_nct6798_2"]["call"]() is None


@pytest.mark.parametrize(
    "battery_api", [False, True], ids=["unsupported", "no-battery"]
)
def test_battery_sensor_requires_a_startup_reading(
    monkeypatch: pytest.MonkeyPatch, battery_api: bool
) -> None:
    host = SimpleNamespace()
    if battery_api:
        host.sensors_battery = Mock(return_value=None)
    monkeypatch.setattr(daemon, "psutil", host)

    assert "battery_percent" not in daemon.load_properties([])


def test_battery_publishes_current_percentage_when_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_battery = Mock(
        side_effect=[
            SimpleNamespace(percent=95.0),
            SimpleNamespace(percent=81.5),
            None,
            SimpleNamespace(percent=0.0),
        ]
    )
    monkeypatch.setattr(daemon, "psutil", SimpleNamespace(sensors_battery=read_battery))
    properties = {"battery_percent": daemon.load_properties([], 30)["battery_percent"]}
    config = json.loads(daemon.gen_ha_config(properties, "hosts/test"))["components"][
        "battery_percent"
    ]
    assert config["device_class"] == "battery"
    assert config["state_class"] == "measurement"
    assert config["unit_of_measurement"] == "%"
    assert config["expire_after"] == 90

    client = Mock()
    for _ in range(3):
        daemon.publish_readings(client, properties, "hosts/test")

    assert client.publish.call_args_list == [
        call("hosts/test/battery_percent", 81.5),
        call("hosts/test/battery_percent", 0.0),
    ]
