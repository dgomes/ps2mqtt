from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from ps2mqtt import daemon


def test_rate_tracks_each_counter_independently(monkeypatch):
    timestamps = iter([100, 101, 104, 105, 108])
    monkeypatch.setattr(daemon, "time", SimpleNamespace(time=lambda: next(timestamps)))
    monkeypatch.setattr(daemon, "last", {})

    assert daemon.rate("upload", 50) == 0
    assert daemon.rate("download", 100) == 0
    assert daemon.rate("upload", 60) == 2.5
    assert daemon.rate("download", 120) == 5
    assert daemon.rate("upload", 60) == 0


def test_load_properties_reads_host_metrics(monkeypatch):
    boot_time = datetime(2025, 1, 1, tzinfo=timezone.utc)
    host = SimpleNamespace(
        cpu_percent=Mock(return_value=12.5),
        virtual_memory=Mock(return_value=SimpleNamespace(percent=46.5)),
        boot_time=Mock(return_value=boot_time.timestamp()),
        net_io_counters=Mock(
            return_value=SimpleNamespace(bytes_sent=2_500_000, bytes_recv=7_800_000)
        ),
    )
    rate = Mock(side_effect=[2.5, 5.5])
    monkeypatch.setattr(daemon, "psutil", host)
    monkeypatch.setattr(daemon, "rate", rate)

    properties = daemon.load_properties([])
    readings = {sensor: prop["call"]() for sensor, prop in properties.items()}

    assert datetime.fromisoformat(readings.pop("uptime")) == boot_time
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


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        pytest.param(["/"], {"root_disk_usage": 10}, id="root"),
        pytest.param(["/mnt/data"], {"mnt-data_disk_usage": 75}, id="mounted-disk"),
        pytest.param(
            ["/", "/mnt/data"],
            {"root_disk_usage": 10, "mnt-data_disk_usage": 75},
            id="multiple-disks",
        ),
    ],
)
def test_disk_usage_reads_the_configured_path(monkeypatch, paths, expected):
    usage = {"/": 10, "/mnt/data": 75}
    host = SimpleNamespace(disk_usage=lambda path: SimpleNamespace(percent=usage[path]))
    monkeypatch.setattr(daemon, "psutil", host)

    properties = daemon.load_properties(paths)
    readings = {
        name: prop["call"]()
        for name, prop in properties.items()
        if name.endswith("_disk_usage")
    }

    assert readings == expected


@pytest.mark.parametrize(
    "temperatures",
    [
        pytest.param({"coretemp": 42.5}, id="one-sensor"),
        pytest.param({"coretemp": 42.5, "nvme": 55.0}, id="multiple-sensors"),
    ],
)
def test_temperature_reads_the_named_sensor(monkeypatch, temperatures):
    sensors = {
        name: [SimpleNamespace(current=value)] for name, value in temperatures.items()
    }
    monkeypatch.setattr(
        daemon, "psutil", SimpleNamespace(sensors_temperatures=lambda: sensors)
    )

    properties = daemon.load_properties([])

    assert {name: properties[name]["call"]() for name in sensors} == temperatures


def test_fan_speed_reads_current_rpm_for_each_fan(monkeypatch):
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

    properties = daemon.load_properties([])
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
    assert properties["amdgpu"]["call"]() == 55.0
