#!/usr/bin/env python3
"""gpsd-survey-mqtt: GPS position survey-in with MQTT + Home Assistant discovery.

Connects to gpsd, accumulates lat/lon/alt readings using Welford's online
algorithm for running mean/variance, tracks sidereal day coverage for
constellation geometry completeness, and publishes statistics to MQTT
with Home Assistant auto-discovery.

Features:
- Welford's online algorithm for numerically stable mean/variance
- Sidereal day completeness tracking (GPS constellation repeats ~23h56m)
- Convergence detection (accuracy + coverage thresholds)
- Reverse geocoding via Nominatim (OpenStreetMap)
- PLSS lookup via BLM ArcGIS (US Public Land Survey System)
- Persistent state survives restarts
- Home Assistant MQTT discovery

Environment variables:
    MQTT_HOST       MQTT broker hostname (default: localhost)
    MQTT_PORT       MQTT broker port (default: 1883)
    MQTT_USER       MQTT username (optional)
    MQTT_PASS       MQTT password (optional)
    GPSD_HOST       gpsd hostname (default: localhost)
    GPSD_PORT       gpsd port (default: 2947)
    DEVICE_ID       Device identifier for MQTT topics (default: gps_survey)
    DEVICE_NAME     Human-readable device name (default: GPS Survey)
    STATE_DIR       Directory for persistent state (default: /var/lib/gpsd-survey)
"""

import argparse
import json
import logging
import math
import os
import signal
import socket
import sys
import time
import urllib.request
import urllib.error
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Iterator, Optional, List, Dict, Any

import paho.mqtt.client as mqtt

__version__ = "1.0.0"

log = logging.getLogger(__name__)

# Earth radius in meters (for converting lat/lon variance to meters)
EARTH_RADIUS_M = 6_371_000

# Sidereal day in seconds (23h 56m 4.0905s)
# GPS constellation geometry repeats on this cycle, not solar day
SIDEREAL_DAY_S = 86164.0905

# Number of bins to divide the sidereal day into (96 = ~15-min bins)
SIDEREAL_BINS = 96

# Convergence thresholds
CONVERGE_ACCURACY_M = 5.0  # Horizontal 1σ threshold in meters
CONVERGE_COMPLETENESS_PCT = 80  # Minimum sidereal coverage percentage
CONVERGE_MIN_SAMPLES = 100  # Minimum samples for statistical significance

# Nominatim API (OSM reverse geocoding)
NOMINATIM_URL = "https://nominatim.openstreetmap.org/reverse"

# BLM PLSS API (Public Land Survey System - US only)
BLM_PLSS_TWP_URL = "https://gis.blm.gov/arcgis/rest/services/Cadastral/BLM_Natl_PLSS_CadNSDI/MapServer/1/query"
BLM_PLSS_SEC_URL = "https://gis.blm.gov/arcgis/rest/services/Cadastral/BLM_Natl_PLSS_CadNSDI/MapServer/2/query"


@dataclass
class GeoInfo:
    """Geocoded location information."""
    # Political hierarchy
    country: str = ""
    state: str = ""
    county: str = ""
    city: str = ""
    # PLSS (Public Land Survey System) - US only
    plss_meridian: str = ""
    plss_township: str = ""
    plss_range: str = ""
    plss_section: str = ""
    # Metadata
    geocoded_lat: float = 0.0
    geocoded_lon: float = 0.0
    geocoded_time: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "GeoInfo":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


def fetch_json(url: str, user_agent: str, timeout: float = 10.0) -> Optional[Dict[str, Any]]:
    """Fetch JSON from URL with timeout and error handling."""
    req = urllib.request.Request(url, headers={"User-Agent": user_agent})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except (urllib.error.URLError, json.JSONDecodeError, TimeoutError) as e:
        log.warning("fetch_json failed for %s: %s", url, e)
        return None


def reverse_geocode(lat: float, lon: float, user_agent: str) -> Optional[Dict[str, str]]:
    """Reverse geocode lat/lon using Nominatim (OSM)."""
    url = f"{NOMINATIM_URL}?lat={lat}&lon={lon}&format=jsonv2&addressdetails=1"
    data = fetch_json(url, user_agent)
    if not data or "address" not in data:
        return None
    addr = data["address"]
    return {
        "country": addr.get("country", ""),
        "state": addr.get("state", ""),
        "county": addr.get("county", ""),
        "city": addr.get("city") or addr.get("town") or addr.get("village") or addr.get("hamlet", ""),
    }


def lookup_plss(lat: float, lon: float, user_agent: str) -> Optional[Dict[str, str]]:
    """Look up PLSS (township/range/section) from BLM for a lat/lon.

    PLSS (Public Land Survey System) covers most of the US west of the
    original 13 colonies. Returns None for locations outside PLSS coverage.
    """
    result = {
        "plss_meridian": "",
        "plss_township": "",
        "plss_range": "",
        "plss_section": "",
    }

    # Query township layer first
    params = (
        f"geometry={lon},{lat}"
        "&geometryType=esriGeometryPoint"
        "&spatialRel=esriSpatialRelIntersects"
        "&outFields=PRINMER,TWNSHPNO,TWNSHPDIR,RANGENO,RANGEDIR"
        "&returnGeometry=false"
        "&f=json"
        "&inSR=4326"
    )
    url = f"{BLM_PLSS_TWP_URL}?{params}"
    data = fetch_json(url, user_agent)

    if data and "features" in data and data["features"]:
        attrs = data["features"][0].get("attributes", {})
        result["plss_meridian"] = (attrs.get("PRINMER") or "").replace(" Meridian", "")
        twp_num = (attrs.get("TWNSHPNO") or "").lstrip("0") or "0"
        twp_dir = attrs.get("TWNSHPDIR") or ""
        result["plss_township"] = f"{twp_num}{twp_dir}"
        rng_num = (attrs.get("RANGENO") or "").lstrip("0") or "0"
        rng_dir = attrs.get("RANGEDIR") or ""
        result["plss_range"] = f"{rng_num}{rng_dir}"
    else:
        log.debug("No PLSS township data for %.6f, %.6f", lat, lon)
        return None

    # Query section layer
    params = (
        f"geometry={lon},{lat}"
        "&geometryType=esriGeometryPoint"
        "&spatialRel=esriSpatialRelIntersects"
        "&outFields=FRSTDIVNO"
        "&returnGeometry=false"
        "&f=json"
        "&inSR=4326"
    )
    url = f"{BLM_PLSS_SEC_URL}?{params}"
    data = fetch_json(url, user_agent)

    if data and "features" in data and data["features"]:
        attrs = data["features"][0].get("attributes", {})
        sec_num = (attrs.get("FRSTDIVNO") or "").lstrip("0") or ""
        result["plss_section"] = sec_num

    return result


def sidereal_bin(timestamp: float) -> int:
    """Map a Unix timestamp to a sidereal day bin (0 to SIDEREAL_BINS-1).

    Uses J2000 epoch as reference for consistent bin alignment across days.
    The GPS constellation returns to approximately the same geometry every
    sidereal day, so tracking coverage across all bins ensures the survey
    samples the full range of satellite geometries.
    """
    # J2000.0 epoch: 2000-01-01 12:00:00 TT (approximately 2000-01-01 11:58:55.816 UTC)
    j2000_unix = 946727935.816
    sidereal_seconds = (timestamp - j2000_unix) % SIDEREAL_DAY_S
    return int(sidereal_seconds / SIDEREAL_DAY_S * SIDEREAL_BINS) % SIDEREAL_BINS


@dataclass
class SurveyState:
    """Welford online statistics for lat/lon/alt with sidereal completeness.

    Uses Welford's algorithm for numerically stable online computation of
    mean and variance. This avoids catastrophic cancellation that can occur
    with naive sum-of-squares approaches.
    """
    n: int = 0
    mean_lat: float = 0.0
    mean_lon: float = 0.0
    mean_alt: float = 0.0
    m2_lat: float = 0.0  # Sum of squared differences for variance
    m2_lon: float = 0.0
    m2_alt: float = 0.0
    start_time: float = 0.0
    last_update: float = 0.0
    # Sidereal day bin coverage: list of bools, True if bin has samples
    sidereal_bins: List[bool] = field(default_factory=lambda: [False] * SIDEREAL_BINS)

    def update(self, lat: float, lon: float, alt: float) -> None:
        """Add a sample using Welford's online algorithm."""
        now = time.time()
        if self.n == 0:
            self.start_time = now
        self.last_update = now
        self.n += 1

        # Mark this sidereal bin as sampled
        bin_idx = sidereal_bin(now)
        self.sidereal_bins[bin_idx] = True

        # Welford update for lat
        delta_lat = lat - self.mean_lat
        self.mean_lat += delta_lat / self.n
        delta2_lat = lat - self.mean_lat
        self.m2_lat += delta_lat * delta2_lat

        # Welford update for lon
        delta_lon = lon - self.mean_lon
        self.mean_lon += delta_lon / self.n
        delta2_lon = lon - self.mean_lon
        self.m2_lon += delta_lon * delta2_lon

        # Welford update for alt
        delta_alt = alt - self.mean_alt
        self.mean_alt += delta_alt / self.n
        delta2_alt = alt - self.mean_alt
        self.m2_alt += delta_alt * delta2_alt

    @property
    def var_lat(self) -> float:
        return self.m2_lat / self.n if self.n > 1 else 0.0

    @property
    def var_lon(self) -> float:
        return self.m2_lon / self.n if self.n > 1 else 0.0

    @property
    def var_alt(self) -> float:
        return self.m2_alt / self.n if self.n > 1 else 0.0

    @property
    def std_lat(self) -> float:
        return math.sqrt(self.var_lat)

    @property
    def std_lon(self) -> float:
        return math.sqrt(self.var_lon)

    @property
    def std_alt(self) -> float:
        return math.sqrt(self.var_alt)

    @property
    def std_lat_m(self) -> float:
        """Latitude 1σ in meters."""
        return self.std_lat * (math.pi / 180) * EARTH_RADIUS_M

    @property
    def std_lon_m(self) -> float:
        """Longitude 1σ in meters (at current latitude)."""
        cos_lat = math.cos(math.radians(self.mean_lat)) if self.mean_lat else 1.0
        return self.std_lon * (math.pi / 180) * EARTH_RADIUS_M * cos_lat

    @property
    def std_horizontal_m(self) -> float:
        """Horizontal 1σ in meters (combined lat/lon)."""
        return math.sqrt(self.std_lat_m**2 + self.std_lon_m**2)

    @property
    def duration_s(self) -> float:
        if self.n == 0:
            return 0.0
        return self.last_update - self.start_time

    @property
    def completeness_pct(self) -> float:
        """Percentage of sidereal day bins that have samples."""
        return sum(self.sidereal_bins) / SIDEREAL_BINS * 100

    @property
    def bins_sampled(self) -> int:
        """Number of sidereal bins with samples."""
        return sum(self.sidereal_bins)

    @property
    def converged(self) -> bool:
        """True if survey has converged (good accuracy + sufficient coverage)."""
        return (
            self.std_horizontal_m < CONVERGE_ACCURACY_M
            and self.completeness_pct >= CONVERGE_COMPLETENESS_PCT
            and self.n >= CONVERGE_MIN_SAMPLES
        )

    def reset(self) -> None:
        self.n = 0
        self.mean_lat = 0.0
        self.mean_lon = 0.0
        self.mean_alt = 0.0
        self.m2_lat = 0.0
        self.m2_lon = 0.0
        self.m2_alt = 0.0
        self.start_time = 0.0
        self.last_update = 0.0
        self.sidereal_bins = [False] * SIDEREAL_BINS

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "SurveyState":
        return cls(**d)


def gpsd_stream(host: str = "localhost", port: int = 2947) -> Iterator[dict]:
    """Connect to gpsd and yield JSON reports."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(10)
    sock.connect((host, port))
    sock.sendall(b'?WATCH={"enable":true,"json":true}\n')

    buf = b""
    while True:
        try:
            data = sock.recv(4096)
        except socket.timeout:
            continue
        if not data:
            break
        buf += data
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            if not line.strip():
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                log.warning("bad JSON from gpsd: %s", line[:100])


class GpsdSurvey:
    """GPS survey-in service with MQTT publishing."""

    def __init__(
        self,
        mqtt_host: str,
        mqtt_port: int,
        mqtt_user: Optional[str],
        mqtt_pass: Optional[str],
        gpsd_host: str,
        gpsd_port: int,
        device_id: str,
        device_name: str,
        state_dir: Path,
        publish_interval: float = 5.0,
        enable_plss: bool = True,
    ):
        self.mqtt_host = mqtt_host
        self.mqtt_port = mqtt_port
        self.mqtt_user = mqtt_user
        self.mqtt_pass = mqtt_pass
        self.gpsd_host = gpsd_host
        self.gpsd_port = gpsd_port
        self.device_id = device_id
        self.device_name = device_name
        self.state_dir = state_dir
        self.publish_interval = publish_interval
        self.enable_plss = enable_plss

        self.state_file = state_dir / "state.json"
        self.geo_file = state_dir / "geo.json"

        self.user_agent = f"gpsd-survey-mqtt/{__version__}"

        # MQTT topics
        self.topic_state = f"gpsd_survey/{device_id}/state"
        self.topic_geo = f"gpsd_survey/{device_id}/geo"
        self.topic_command = f"gpsd_survey/{device_id}/command"

        self.state = SurveyState()
        self.geo = GeoInfo()
        self.client: Optional[mqtt.Client] = None
        self.running = True

        self._load_state()
        self._load_geo()

    def _load_state(self) -> None:
        if self.state_file.exists():
            try:
                with open(self.state_file) as f:
                    self.state = SurveyState.from_dict(json.load(f))
                log.info("loaded state: %d samples", self.state.n)
            except Exception as e:
                log.warning("failed to load state: %s", e)

    def _save_state(self) -> None:
        try:
            tmp = self.state_file.with_suffix(".tmp")
            with open(tmp, "w") as f:
                json.dump(self.state.to_dict(), f)
            tmp.rename(self.state_file)
        except Exception as e:
            log.warning("failed to save state: %s", e)

    def _load_geo(self) -> None:
        if self.geo_file.exists():
            try:
                with open(self.geo_file) as f:
                    self.geo = GeoInfo.from_dict(json.load(f))
                log.info("loaded geo: %s, %s", self.geo.state, self.geo.county)
            except Exception as e:
                log.warning("failed to load geo: %s", e)

    def _save_geo(self) -> None:
        try:
            tmp = self.geo_file.with_suffix(".tmp")
            with open(tmp, "w") as f:
                json.dump(self.geo.to_dict(), f)
            tmp.rename(self.geo_file)
        except Exception as e:
            log.warning("failed to save geo: %s", e)

    def _do_geocode(self) -> bool:
        """Perform reverse geocoding and PLSS lookup on current survey position."""
        if self.state.n == 0:
            log.warning("cannot geocode: no survey samples")
            return False

        lat, lon = self.state.mean_lat, self.state.mean_lon
        log.info("geocoding %.6f, %.6f", lat, lon)

        # Reverse geocode for political boundaries
        geo_result = reverse_geocode(lat, lon, self.user_agent)
        if geo_result:
            self.geo.country = geo_result.get("country", "")
            self.geo.state = geo_result.get("state", "")
            self.geo.county = geo_result.get("county", "")
            self.geo.city = geo_result.get("city", "")
            log.info("geocoded: %s, %s, %s", self.geo.country, self.geo.state, self.geo.county)
        else:
            log.warning("reverse geocode failed")

        # PLSS lookup (US only)
        if self.enable_plss:
            plss_result = lookup_plss(lat, lon, self.user_agent)
            if plss_result:
                self.geo.plss_meridian = plss_result.get("plss_meridian", "")
                self.geo.plss_township = plss_result.get("plss_township", "")
                self.geo.plss_range = plss_result.get("plss_range", "")
                self.geo.plss_section = plss_result.get("plss_section", "")
                log.info("PLSS: %s T%s R%s Sec %s",
                         self.geo.plss_meridian, self.geo.plss_township,
                         self.geo.plss_range, self.geo.plss_section)
            else:
                log.info("no PLSS data (outside PLSS coverage or lookup failed)")

        self.geo.geocoded_lat = lat
        self.geo.geocoded_lon = lon
        self.geo.geocoded_time = time.time()

        self._save_geo()
        self._publish_geo()
        return True

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        log.info("MQTT connected (rc=%s)", rc)
        client.subscribe(self.topic_command)
        self._publish_discovery()
        self._publish_state()
        self._publish_geo()

    def _on_message(self, client, userdata, msg):
        cmd = msg.payload.decode().strip().lower()
        log.info("command received: %s", cmd)
        if cmd == "reset":
            self.state.reset()
            self._save_state()
            self._publish_state()
            log.info("survey reset")
        elif cmd == "geocode":
            self._do_geocode()

    def _publish_discovery(self) -> None:
        """Publish Home Assistant MQTT discovery configs."""
        device = {
            "identifiers": [f"gpsd_survey_{self.device_id}"],
            "name": self.device_name,
            "model": "gpsd-survey-mqtt",
            "manufacturer": "gpsd",
            "sw_version": __version__,
        }

        entity_prefix = f"gpsd_survey_{self.device_id}"
        discovery_prefix = "homeassistant"

        # Survey state sensors
        sensors = [
            ("samples", "Survey samples", None, "mdi:counter", "{{ value_json.n }}"),
            ("latitude", "Survey latitude", None, "mdi:latitude", "{{ value_json.mean_lat | round(7) }}"),
            ("longitude", "Survey longitude", None, "mdi:longitude", "{{ value_json.mean_lon | round(7) }}"),
            ("altitude", "Survey altitude", "m", "mdi:altimeter", "{{ value_json.mean_alt | round(2) }}"),
            ("accuracy_1s", "Survey accuracy (1σ)", "m", "mdi:crosshairs-gps", "{{ value_json.std_horizontal_m | round(3) }}"),
            ("altitude_s", "Survey altitude σ", "m", "mdi:arrow-expand-vertical", "{{ value_json.std_alt_m | round(3) }}"),
            ("duration", "Survey duration", "s", "mdi:timer-outline", "{{ value_json.duration_s | round(0) }}"),
            ("completeness", "Survey completeness", "%", "mdi:circle-slice-8", "{{ value_json.completeness_pct | round(1) }}"),
        ]

        for sensor_id, name, unit, icon, template in sensors:
            unique_id = f"{entity_prefix}_survey_{sensor_id}"
            config = {
                "name": name,
                "unique_id": unique_id,
                "object_id": unique_id,
                "state_topic": self.topic_state,
                "value_template": template,
                "icon": icon,
                "device": device,
            }
            if unit:
                config["unit_of_measurement"] = unit
            topic = f"{discovery_prefix}/sensor/{unique_id}/config"
            self.client.publish(topic, json.dumps(config), retain=True)
            log.debug("discovery: %s", topic)

        # Binary sensor for convergence
        unique_id = f"{entity_prefix}_survey_converged"
        converged_config = {
            "name": "Survey converged",
            "unique_id": unique_id,
            "object_id": unique_id,
            "state_topic": self.topic_state,
            "value_template": "{{ 'ON' if value_json.converged else 'OFF' }}",
            "payload_on": "ON",
            "payload_off": "OFF",
            "device_class": "running",
            "icon": "mdi:check-circle",
            "device": device,
        }
        self.client.publish(
            f"{discovery_prefix}/binary_sensor/{unique_id}/config",
            json.dumps(converged_config),
            retain=True,
        )

        # Button for reset
        unique_id = f"{entity_prefix}_survey_reset"
        btn_config = {
            "name": "Survey reset",
            "unique_id": unique_id,
            "object_id": unique_id,
            "command_topic": self.topic_command,
            "payload_press": "reset",
            "icon": "mdi:restart",
            "device": device,
        }
        self.client.publish(
            f"{discovery_prefix}/button/{unique_id}/config",
            json.dumps(btn_config),
            retain=True,
        )

        # Button for geocode
        unique_id = f"{entity_prefix}_survey_geocode"
        geocode_btn_config = {
            "name": "Survey geocode",
            "unique_id": unique_id,
            "object_id": unique_id,
            "command_topic": self.topic_command,
            "payload_press": "geocode",
            "icon": "mdi:map-marker-radius",
            "device": device,
        }
        self.client.publish(
            f"{discovery_prefix}/button/{unique_id}/config",
            json.dumps(geocode_btn_config),
            retain=True,
        )

        # Geocoding sensors (political + PLSS)
        geo_sensors = [
            ("location_country", "Location country", "mdi:earth"),
            ("location_state", "Location state", "mdi:map"),
            ("location_county", "Location county", "mdi:map-outline"),
            ("location_city", "Location city", "mdi:city"),
        ]

        if self.enable_plss:
            geo_sensors.extend([
                ("plss_meridian", "PLSS meridian", "mdi:compass"),
                ("plss_township", "PLSS township", "mdi:grid"),
                ("plss_range", "PLSS range", "mdi:grid"),
                ("plss_section", "PLSS section", "mdi:grid-large"),
            ])

        for sensor_id, name, icon in geo_sensors:
            unique_id = f"{entity_prefix}_{sensor_id}"
            # Map sensor_id to geo field name
            field_name = sensor_id.replace("location_", "")
            config = {
                "name": name,
                "unique_id": unique_id,
                "object_id": unique_id,
                "state_topic": self.topic_geo,
                "value_template": f"{{{{ value_json.{field_name} or 'unknown' }}}}",
                "icon": icon,
                "device": device,
            }
            topic = f"{discovery_prefix}/sensor/{unique_id}/config"
            self.client.publish(topic, json.dumps(config), retain=True)

    def _publish_geo(self) -> None:
        """Publish geocoded location info."""
        payload = self.geo.to_dict()
        self.client.publish(self.topic_geo, json.dumps(payload), retain=True)

    def _publish_state(self) -> None:
        """Publish current survey state."""
        payload = {
            "n": self.state.n,
            "mean_lat": self.state.mean_lat,
            "mean_lon": self.state.mean_lon,
            "mean_alt": self.state.mean_alt,
            "std_lat_m": self.state.std_lat_m,
            "std_lon_m": self.state.std_lon_m,
            "std_alt_m": self.state.std_alt,
            "std_horizontal_m": self.state.std_horizontal_m,
            "duration_s": self.state.duration_s,
            "completeness_pct": self.state.completeness_pct,
            "bins_sampled": self.state.bins_sampled,
            "converged": self.state.converged,
        }
        self.client.publish(self.topic_state, json.dumps(payload), retain=True)

    def run(self) -> None:
        """Main run loop."""
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        if self.mqtt_user:
            self.client.username_pw_set(self.mqtt_user, self.mqtt_pass)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self.client.connect(self.mqtt_host, self.mqtt_port)
        self.client.loop_start()

        # Auto-geocode on startup if we have samples but no geo data
        if self.state.n > 0 and not self.geo.country:
            log.info("auto-geocoding on startup (have %d samples, no geo)", self.state.n)
            time.sleep(1)  # Let MQTT connect first
            self._do_geocode()

        last_publish = 0.0
        last_save = 0.0

        try:
            for report in gpsd_stream(self.gpsd_host, self.gpsd_port):
                if not self.running:
                    break

                if report.get("class") != "TPV":
                    continue

                lat = report.get("lat")
                lon = report.get("lon")
                alt = report.get("altHAE", report.get("alt"))  # prefer HAE

                if lat is None or lon is None:
                    continue
                if alt is None:
                    alt = 0.0

                self.state.update(lat, lon, alt)

                now = time.monotonic()
                if now - last_publish >= self.publish_interval:
                    self._publish_state()
                    last_publish = now

                # Save state every 60s
                if now - last_save >= 60:
                    self._save_state()
                    last_save = now

        finally:
            self._save_state()
            self.client.loop_stop()
            self.client.disconnect()

    def stop(self) -> None:
        """Signal the run loop to stop."""
        self.running = False


def main():
    parser = argparse.ArgumentParser(
        description="GPS survey-in service with MQTT and Home Assistant discovery",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--mqtt-host", default=os.environ.get("MQTT_HOST", "localhost"),
                        help="MQTT broker hostname (env: MQTT_HOST)")
    parser.add_argument("--mqtt-port", type=int, default=int(os.environ.get("MQTT_PORT", "1883")),
                        help="MQTT broker port (env: MQTT_PORT)")
    parser.add_argument("--mqtt-user", default=os.environ.get("MQTT_USER"),
                        help="MQTT username (env: MQTT_USER)")
    parser.add_argument("--mqtt-pass", default=os.environ.get("MQTT_PASS"),
                        help="MQTT password (env: MQTT_PASS)")
    parser.add_argument("--gpsd-host", default=os.environ.get("GPSD_HOST", "localhost"),
                        help="gpsd hostname (env: GPSD_HOST)")
    parser.add_argument("--gpsd-port", type=int, default=int(os.environ.get("GPSD_PORT", "2947")),
                        help="gpsd port (env: GPSD_PORT)")
    parser.add_argument("--device-id", default=os.environ.get("DEVICE_ID", "gps_survey"),
                        help="Device identifier for MQTT topics (env: DEVICE_ID)")
    parser.add_argument("--device-name", default=os.environ.get("DEVICE_NAME", "GPS Survey"),
                        help="Human-readable device name (env: DEVICE_NAME)")
    parser.add_argument("--state-dir", default=os.environ.get("STATE_DIR", "/var/lib/gpsd-survey"),
                        help="Directory for persistent state (env: STATE_DIR)")
    parser.add_argument("--interval", type=float, default=5.0,
                        help="Publish interval in seconds (default: 5)")
    parser.add_argument("--no-plss", action="store_true",
                        help="Disable PLSS lookup (for non-US locations)")
    parser.add_argument("--log-level", default="INFO",
                        help="Log level (default: INFO)")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    state_dir = Path(args.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)

    survey = GpsdSurvey(
        mqtt_host=args.mqtt_host,
        mqtt_port=args.mqtt_port,
        mqtt_user=args.mqtt_user,
        mqtt_pass=args.mqtt_pass,
        gpsd_host=args.gpsd_host,
        gpsd_port=args.gpsd_port,
        device_id=args.device_id,
        device_name=args.device_name,
        state_dir=state_dir,
        publish_interval=args.interval,
        enable_plss=not args.no_plss,
    )

    def _shutdown(signum, frame):
        log.info("signal %d, shutting down", signum)
        survey.stop()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    log.info("starting gpsd-survey-mqtt %s", __version__)
    survey.run()
    log.info("stopped")


if __name__ == "__main__":
    main()
