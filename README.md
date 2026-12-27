[![PyPI version](https://badge.fury.io/py/ps2mqtt.svg)](https://badge.fury.io/py/ps2mqtt)

# ps2mqtt
Python daemon that gets information from [psutil](https://github.com/giampaolo/psutil) to an mqtt broker for integration with [Home Assistant](https://www.home-assistant.io).

When psutil exposes fan speeds, ps2mqtt publishes each fan's speed in RPM and advertises it through Home Assistant MQTT discovery.

For each configured storage path, ps2mqtt publishes used space as a percentage (`<path>_disk_usage`) and free space in GiB (`<path>_disk_free`). The root path `/` uses `root` in both topics.

Network totals are published in MB and upload and download rates in kB/s.
ps2mqtt starts with the host's current interface counters and accumulates
traffic while it runs, so removing an interface does not lower a reported
total. Restarting ps2mqtt starts a new reading from the interfaces present
at startup.

When psutil reports a battery at startup, ps2mqtt advertises `battery_percent` through Home Assistant MQTT discovery and publishes its percentage on polls with a reading.

Home Assistant marks battery, fan, and temperature sensors unavailable after
three polling intervals without a new reading. These readings are sent without
MQTT retention so a broker replay cannot refresh an expired reading.

## Install

ps2mqtt requires Python 3.15 or later.

You can install ps2mqtt from pypi:
```bash
$ pip install ps2mqtt
```

If you wish to run ps2mqtt through systemd, download the ps2mqtt.service file from this repository and edit according to your system.

Then just copy to systemd path and enable the service before starting:

```bash

$ sudo cp ps2mqtt.service /etc/systemd/system/

$ sudo systemctl enable ps2mqtt.service 

$ systemctl start ps2mqtt.service 

```

## Options

ps2mqtt has several command line options you should use when customizing ps2mqtt.service:

```txt
  -h, --help                                  show this help message and exit
  --config CONFIG                             configuration file, will be created if non existing
  --period PERIOD                             updates period in seconds
  --mqtt-server MQTT_SERVER                   MQTT server
  --mqtt-port MQTT_PORT                       MQTT port
  --mqtt-username MQTT_USERNAME               MQTT username
  --mqtt-password MQTT_PASSWORD               MQTT password
  --mqtt-base-topic MQTT_BASE_TOPIC           MQTT base topic
  --ha-discover-prefix HA_DISCOVER_PREFIX     HA discover mqtt prefix
  --ha-status-topic HA_STATUS_TOPIC           HA status mqtt topic
  --ha-discovery-migration {prepare,cleanup}  One-time Home Assistant discovery migration phase
  --storage-paths STORAGE_PATHS               Path(s) for storage usage monitoring (comma separated values)
  ```
  
You can also store all the options in a file, just run all your options plus the `--config /etc/ps2mqtt.yaml` to store all your parameters in a config file. Next time you run, just use `--config /etc/ps2mqtt.yaml`.

### Upgrading Home Assistant discovery

ps2mqtt now publishes one MQTT discovery message per host. If Home Assistant already
discovered this host with an earlier release, migrate it with Home Assistant online
and use the same hostname, MQTT configuration, and monitored paths throughout:

1. Stop the old ps2mqtt process and start the updated one with your normal options
   and `--ha-discovery-migration prepare`. This asks Home Assistant to unload the
   old individual configs while preserving the entity registry entries, then
   publishes the device config.
2. Check Home Assistant's logs for a successful migration and confirm that the
   device's existing entities are receiving updates.
3. Restart ps2mqtt with `--ha-discovery-migration cleanup` to clear the old retained
   configs for the migrated sensors. Remove the flag for normal operation.

The migration flag applies to the current process only and is never written to the
configuration file. New installs can start without the flag.
See the [Home Assistant MQTT migration documentation](https://www.home-assistant.io/integrations/mqtt/#migration-from-single-component-to-device-discovery).

## Tests

Run the test suite from the repository root in a Python virtual environment. The tests do not require an MQTT broker or Home Assistant.

```bash
python -m pip install -r requirements-test.txt
python -m pytest
```

## Releases

Update `__version__` in `ps2mqtt/__init__.py` before tagging a release. To build
and check the source distribution and wheel locally, run the following in a
virtual environment from a clean checkout.

```bash
python -m pip install build twine
python -m build
python -m twine check --strict dist/*
```

Publishing the GitHub release builds both distributions and uploads them to PyPI.
