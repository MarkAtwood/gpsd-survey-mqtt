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

## Home Assistant Dashboard

Example Lovelace cards for your dashboard. Replace `my_gps` with your `device_id`.

### Status Glance Card

Quick at-a-glance view of survey status:

```yaml
type: glance
title: GPS Survey Status
columns: 3
entities:
  - entity: binary_sensor.gpsd_survey_my_gps_survey_converged
    name: Converged
  - entity: sensor.gpsd_survey_my_gps_survey_samples
    name: Samples
  - entity: sensor.gpsd_survey_my_gps_survey_completeness
    name: Coverage
  - entity: sensor.gpsd_survey_my_gps_survey_accuracy_1s
    name: Accuracy
  - entity: sensor.gpsd_survey_my_gps_survey_duration
    name: Duration
  - entity: sensor.gpsd_survey_my_gps_location_city
    name: City
```

### Survey Details Card

Full survey statistics:

```yaml
type: entities
title: Position Survey
state_color: true
entities:
  - entity: binary_sensor.gpsd_survey_my_gps_survey_converged
    name: Converged
  - entity: sensor.gpsd_survey_my_gps_survey_completeness
    name: Completeness
  - entity: sensor.gpsd_survey_my_gps_survey_samples
    name: Samples
  - entity: sensor.gpsd_survey_my_gps_survey_duration
    name: Duration
  - entity: sensor.gpsd_survey_my_gps_survey_accuracy_1s
    name: Accuracy (1σ)
  - entity: sensor.gpsd_survey_my_gps_survey_altitude_s
    name: Altitude σ
  - type: divider
  - entity: sensor.gpsd_survey_my_gps_survey_latitude
    name: Latitude
  - entity: sensor.gpsd_survey_my_gps_survey_longitude
    name: Longitude
  - entity: sensor.gpsd_survey_my_gps_survey_altitude
    name: Altitude
  - type: divider
  - entity: button.gpsd_survey_my_gps_survey_reset
    name: Reset survey
```

### Political Location Card

```yaml
type: entities
title: Political Location
entities:
  - entity: sensor.gpsd_survey_my_gps_location_country
    name: Country
  - entity: sensor.gpsd_survey_my_gps_location_state
    name: State
  - entity: sensor.gpsd_survey_my_gps_location_county
    name: County
  - entity: sensor.gpsd_survey_my_gps_location_city
    name: City
  - type: divider
  - entity: button.gpsd_survey_my_gps_survey_geocode
    name: Refresh geocode
```

### PLSS Card (US Only)

```yaml
type: entities
title: PLSS (Survey Grid)
entities:
  - entity: sensor.gpsd_survey_my_gps_plss_meridian
    name: Meridian
  - entity: sensor.gpsd_survey_my_gps_plss_township
    name: Township
  - entity: sensor.gpsd_survey_my_gps_plss_range
    name: Range
  - entity: sensor.gpsd_survey_my_gps_plss_section
    name: Section
```

### Gauge Card for Completeness

Visual progress toward full sidereal coverage:

```yaml
type: gauge
entity: sensor.gpsd_survey_my_gps_survey_completeness
name: Sidereal Coverage
min: 0
max: 100
severity:
  green: 80
  yellow: 50
  red: 0
```

### Gauge Card for Accuracy

Visual indicator of position accuracy:

```yaml
type: gauge
entity: sensor.gpsd_survey_my_gps_survey_accuracy_1s
name: Position Accuracy (1σ)
min: 0
max: 20
severity:
  green: 0
  yellow: 5
  red: 10
unit: m
```

### Full Dashboard Example

Complete dashboard YAML combining all cards:

```yaml
title: GPS Survey
views:
  - title: Survey
    path: survey
    icon: mdi:crosshairs-gps
    cards:
      - type: glance
        title: Status
        columns: 3
        entities:
          - entity: binary_sensor.gpsd_survey_my_gps_survey_converged
            name: Converged
          - entity: sensor.gpsd_survey_my_gps_survey_samples
            name: Samples
          - entity: sensor.gpsd_survey_my_gps_survey_completeness
            name: Coverage
          - entity: sensor.gpsd_survey_my_gps_survey_accuracy_1s
            name: Accuracy
          - entity: sensor.gpsd_survey_my_gps_survey_duration
            name: Duration
          - entity: sensor.gpsd_survey_my_gps_location_city
            name: City

      - type: entities
        title: Position Survey
        state_color: true
        entities:
          - entity: binary_sensor.gpsd_survey_my_gps_survey_converged
            name: Converged
          - entity: sensor.gpsd_survey_my_gps_survey_completeness
            name: Completeness
          - entity: sensor.gpsd_survey_my_gps_survey_samples
            name: Samples
          - entity: sensor.gpsd_survey_my_gps_survey_duration
            name: Duration
          - entity: sensor.gpsd_survey_my_gps_survey_accuracy_1s
            name: Accuracy (1σ)
          - entity: sensor.gpsd_survey_my_gps_survey_altitude_s
            name: Altitude σ
          - type: divider
          - entity: sensor.gpsd_survey_my_gps_survey_latitude
            name: Latitude
          - entity: sensor.gpsd_survey_my_gps_survey_longitude
            name: Longitude
          - entity: sensor.gpsd_survey_my_gps_survey_altitude
            name: Altitude
          - type: divider
          - entity: button.gpsd_survey_my_gps_survey_reset
            name: Reset survey

      - type: entities
        title: Political Location
        entities:
          - entity: sensor.gpsd_survey_my_gps_location_country
            name: Country
          - entity: sensor.gpsd_survey_my_gps_location_state
            name: State
          - entity: sensor.gpsd_survey_my_gps_location_county
            name: County
          - entity: sensor.gpsd_survey_my_gps_location_city
            name: City
          - type: divider
          - entity: button.gpsd_survey_my_gps_survey_geocode
            name: Refresh geocode

      - type: entities
        title: PLSS (Survey Grid)
        entities:
          - entity: sensor.gpsd_survey_my_gps_plss_meridian
            name: Meridian
          - entity: sensor.gpsd_survey_my_gps_plss_township
            name: Township
          - entity: sensor.gpsd_survey_my_gps_plss_range
            name: Range
          - entity: sensor.gpsd_survey_my_gps_plss_section
            name: Section
```

### Recorder Exclusion (Optional)

If you're publishing frequently and want to reduce database size, exclude high-frequency sensors:

```yaml
# In configuration.yaml or a package
recorder:
  exclude:
    entities:
      - sensor.gpsd_survey_my_gps_survey_samples
      - sensor.gpsd_survey_my_gps_survey_duration
```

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
