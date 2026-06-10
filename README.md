# gpsd-survey-mqtt

GPS position survey-in service with MQTT publishing and Home Assistant auto-discovery.

Connects to [gpsd](https://gpsd.io/), accumulates position fixes using Welford's online algorithm for numerically stable mean/variance computation, and publishes survey statistics to MQTT with Home Assistant discovery.

## Features

- **Welford's algorithm** for numerically stable online mean/variance
- **Sidereal day completeness** tracking — GPS constellation geometry repeats every ~23h56m, so full coverage requires sampling across a sidereal day
- **Convergence detection** — flags when accuracy and coverage thresholds are met
- **Reverse geocoding** via [Nominatim](https://nominatim.org/) (OpenStreetMap)
- **PLSS lookup** via [BLM ArcGIS](https://www.blm.gov/) (US Public Land Survey System — Township/Range/Section)
- **Persistent state** survives restarts
- **Home Assistant MQTT discovery** — sensors appear automatically

## Why Survey-In?

Consumer GPS receivers report position fixes that wander over time due to:
- Atmospheric delays (ionosphere, troposphere)
- Multipath reflections
- Satellite geometry changes (DOP variation)
- Receiver noise

For a stationary receiver (like a stratum-1 NTP server), averaging fixes over time yields a more accurate position. The GPS constellation repeats its geometry every sidereal day (~23h56m), so a complete survey should sample across this full cycle to average out geometry-dependent biases.

## Installation

### pip

```bash
pip install paho-mqtt
./gpsd_survey_mqtt.py --mqtt-host broker.local --device-id my_gps
```

### Docker

```bash
docker build -t gpsd-survey-mqtt .
docker run -d \
  -e MQTT_HOST=broker.local \
  -e GPSD_HOST=gps-server.local \
  -e DEVICE_ID=my_gps \
  -v gpsd-survey-data:/var/lib/gpsd-survey \
  gpsd-survey-mqtt
```

### Docker Compose

```yaml
services:
  gpsd-survey:
    build: .
    environment:
      MQTT_HOST: broker.local
      MQTT_USER: mqtt_user
      MQTT_PASS: mqtt_pass
      GPSD_HOST: localhost
      DEVICE_ID: my_gps
      DEVICE_NAME: "My GPS Survey"
    volumes:
      - gpsd-survey-data:/var/lib/gpsd-survey
    restart: unless-stopped

volumes:
  gpsd-survey-data:
```

### systemd

```bash
sudo cp gpsd_survey_mqtt.py /usr/local/bin/gpsd-survey-mqtt
sudo chmod +x /usr/local/bin/gpsd-survey-mqtt
sudo cp gpsd-survey-mqtt.service /etc/systemd/system/
sudo cp gpsd-survey-mqtt.default /etc/default/gpsd-survey-mqtt
# Edit /etc/default/gpsd-survey-mqtt with your settings
sudo systemctl daemon-reload
sudo systemctl enable --now gpsd-survey-mqtt
```

## Configuration

All options can be set via environment variables or command-line arguments:

| Env Variable | CLI Flag | Default | Description |
|--------------|----------|---------|-------------|
| `MQTT_HOST` | `--mqtt-host` | `localhost` | MQTT broker hostname |
| `MQTT_PORT` | `--mqtt-port` | `1883` | MQTT broker port |
| `MQTT_USER` | `--mqtt-user` | (none) | MQTT username |
| `MQTT_PASS` | `--mqtt-pass` | (none) | MQTT password |
| `GPSD_HOST` | `--gpsd-host` | `localhost` | gpsd hostname |
| `GPSD_PORT` | `--gpsd-port` | `2947` | gpsd port |
| `DEVICE_ID` | `--device-id` | `gps_survey` | Device identifier (used in MQTT topics) |
| `DEVICE_NAME` | `--device-name` | `GPS Survey` | Human-readable name (shown in HA) |
| `STATE_DIR` | `--state-dir` | `/var/lib/gpsd-survey` | Directory for persistent state |
| — | `--interval` | `5` | MQTT publish interval (seconds) |
| — | `--no-plss` | (flag) | Disable PLSS lookup (for non-US) |

## MQTT Topics

| Topic | Description |
|-------|-------------|
| `gpsd_survey/{device_id}/state` | Survey statistics (JSON, retained) |
| `gpsd_survey/{device_id}/geo` | Geocoded location (JSON, retained) |
| `gpsd_survey/{device_id}/command` | Commands: `reset`, `geocode` |

## Home Assistant Entities

Sensors appear automatically via MQTT discovery:

### Survey State
- `sensor.gpsd_survey_{device_id}_survey_samples` — Sample count
- `sensor.gpsd_survey_{device_id}_survey_latitude` — Mean latitude
- `sensor.gpsd_survey_{device_id}_survey_longitude` — Mean longitude
- `sensor.gpsd_survey_{device_id}_survey_altitude` — Mean altitude (m)
- `sensor.gpsd_survey_{device_id}_survey_accuracy_1s` — Horizontal 1σ (m)
- `sensor.gpsd_survey_{device_id}_survey_altitude_s` — Altitude 1σ (m)
- `sensor.gpsd_survey_{device_id}_survey_duration` — Survey duration (s)
- `sensor.gpsd_survey_{device_id}_survey_completeness` — Sidereal coverage (%)
- `binary_sensor.gpsd_survey_{device_id}_survey_converged` — Convergence flag

### Location
- `sensor.gpsd_survey_{device_id}_location_country`
- `sensor.gpsd_survey_{device_id}_location_state`
- `sensor.gpsd_survey_{device_id}_location_county`
- `sensor.gpsd_survey_{device_id}_location_city`

### PLSS (US only)
- `sensor.gpsd_survey_{device_id}_plss_meridian`
- `sensor.gpsd_survey_{device_id}_plss_township`
- `sensor.gpsd_survey_{device_id}_plss_range`
- `sensor.gpsd_survey_{device_id}_plss_section`

### Buttons
- `button.gpsd_survey_{device_id}_survey_reset` — Reset survey
- `button.gpsd_survey_{device_id}_survey_geocode` — Refresh geocode

## Convergence Criteria

The survey is considered "converged" when all conditions are met:
- Horizontal 1σ accuracy < 5 meters
- Sidereal day completeness ≥ 80%
- Sample count ≥ 100

## PLSS (Public Land Survey System)

PLSS divides land into a grid of townships, ranges, and sections. It covers most of the US west of the original 13 colonies. The lookup uses the BLM's ArcGIS service.

Example: `Willamette T26N R2E Sec 33` means:
- Willamette Meridian (Pacific Northwest reference)
- Township 26 North
- Range 2 East
- Section 33

Use `--no-plss` to disable this lookup for non-US locations.

## License

MIT License. See [LICENSE](LICENSE).
