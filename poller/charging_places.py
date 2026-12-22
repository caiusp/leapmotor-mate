"""Private charging places. Pure SQLite/domain helpers shared by web and poller.

Places are per vehicle; each charge keeps a name/rate snapshot. No global tariff,
wallbox connection, recorded GPS or historical charge is changed by editing a place.
"""
import math
import time


# Kept in step with web/db_reader.py's CHARGE_TYPES — a place's type is written straight into
# charges.location_type on assignment, so it can only ever be one of these five.
CHARGE_TYPES = ("HOME", "AC", "FAST", "HPC", "FREE")


def validate(name, latitude, longitude, radius_m, rate, charge_type='HOME'):
    name = str(name or '').strip()
    if not name or len(name) > 80:
        raise ValueError('place_invalid')
    charge_type = str(charge_type or 'HOME').upper()
    if charge_type not in CHARGE_TYPES:
        raise ValueError('place_invalid')
    try:
        lat, lon, radius, price = map(float, (latitude, longitude, radius_m, rate))
    except (TypeError, ValueError):
        raise ValueError('place_invalid') from None
    if (not all(math.isfinite(x) for x in (lat, lon, radius, price))
            or not -90 <= lat <= 90 or not -180 <= lon <= 180
            or (lat == 0 and lon == 0) or not 25 <= radius <= 500 or not 0 <= price <= 100):
        raise ValueError('place_invalid')
    return name, lat, lon, radius, price, charge_type


def distance_m(lat, lon, other_lat, other_lon):
    a, b = math.radians(lat), math.radians(other_lat)
    h = math.sin((b-a)/2)**2 + math.cos(a)*math.cos(b)*math.sin(math.radians(other_lon-lon)/2)**2
    return 6371000 * 2 * math.asin(math.sqrt(min(1, max(0, h))))


FUTURE_CLOCK_S = 300.0
FALLBACK_ODO_DELTA_KM = 1.0


def valid_coords(latitude, longitude):
    """Return (lat, lon) as finite floats if within valid WGS84 bounds and not (0, 0), else None."""
    try:
        lat, lon = float(latitude), float(longitude)
    except (TypeError, ValueError):
        return None
    if (not all(math.isfinite(x) for x in (lat, lon))
            or not -90 <= lat <= 90 or not -180 <= lon <= 180
            or (lat == 0 and lon == 0)):
        return None
    return lat, lon


def _valid_odo(raw):
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v > 0 else None


def fallback_position(db, vehicle_id, odometer_km, max_odo_delta_km=FALLBACK_ODO_DELTA_KM):
    """Last valid GPS fix for this vehicle at the same odometer reading (positions, then trips)."""
    odo = _valid_odo(odometer_km)
    if odo is None or db is None:
        return None
    for query in (
        "SELECT latitude, longitude FROM positions "
        "WHERE vehicle_id=? AND latitude IS NOT NULL AND longitude IS NOT NULL "
        "AND NOT (latitude = 0 AND longitude = 0) "
        "AND odometer_km IS NOT NULL AND ABS(odometer_km - ?) <= ? "
        "ORDER BY id DESC LIMIT 1",
        "SELECT end_lat AS latitude, end_lon AS longitude FROM trips "
        "WHERE vehicle_id=? AND end_lat IS NOT NULL AND end_lon IS NOT NULL "
        "AND NOT (end_lat = 0 AND end_lon = 0) "
        "AND end_odometer_km IS NOT NULL AND ABS(end_odometer_km - ?) <= ? "
        "ORDER BY id DESC LIMIT 1",
    ):
        try:
            row = db.execute(query, (vehicle_id, odo, max_odo_delta_km)).fetchone()
        except Exception:
            continue
        if row:
            coords = valid_coords(row[0], row[1])
            if coords is not None:
                return coords
    return None


def resolve_position(db, vehicle_id, data):
    """Return (lat, lon, source) from `data`, falling back to same-odometer DB history if missing."""
    coords = valid_coords(getattr(data, 'latitude', None), getattr(data, 'longitude', None))
    if coords is not None:
        return coords[0], coords[1], 'live'
    fb = fallback_position(db, vehicle_id, getattr(data, 'odometer_km', None))
    if fb is not None:
        return fb[0], fb[1], 'fallback'
    return None


def match_coords(db, vehicle_id, latitude, longitude):
    """Match an enabled charging place for `vehicle_id` using already-validated coordinates."""
    coords = valid_coords(latitude, longitude)
    if coords is None:
        return None
    lat, lon = coords
    hits = [dict(p) for p in db.execute(
        'SELECT * FROM charging_places WHERE vehicle_id=? AND enabled=1', (vehicle_id,))
        if distance_m(lat, lon, p['latitude'], p['longitude']) <= p['radius_m']]
    return hits[0] if len(hits) == 1 else None


def match(db, vehicle_id, data, now=None):
    # Moving car or explicit DC fast-charge gun: leave it to the owner.
    # When parked, stale GPS frames (e.g. garage/scheduled charge) are allowed, `dc_gun_connected`
    # being None/unknown is treated as valid AC, and missing/0,0 GPS falls back to the last valid
    # fix recorded at the same odometer reading.
    try:
        gear = getattr(data, 'gear', None)
        if gear is not None and gear != 'P':
            return None
        speed = getattr(data, 'speed_kmh', None)
        if speed is not None:
            speed_val = float(speed)
            if not math.isfinite(speed_val) or speed_val != 0:
                return None
        if getattr(data, 'dc_gun_connected', None) is True:
            return None
        ts_raw = getattr(data, 'timestamp_ms', None)
        if ts_raw is not None:
            ts = float(ts_raw)
            if not math.isfinite(ts) or ts <= 0:
                return None
            age = (time.time() if now is None else now) - ts / 1000.0
            if not math.isfinite(age) or age < -FUTURE_CLOCK_S:
                return None
    except (AttributeError, TypeError, ValueError):
        return None
    pos = resolve_position(db, vehicle_id, data)
    if pos is None:
        return None
    return match_coords(db, vehicle_id, pos[0], pos[1])


def snapshot(db, charge_id, place, source):
    db.execute('UPDATE charges SET charging_place_id=?, charging_place_name=?, '
               'charging_place_rate=?, charging_place_source=? WHERE id=?',
               (place['id'], place['name'], place['rate'], source, charge_id))


def cost(charge, billed=None):
    """Frozen place tariff; caller owns manual overrides, FREE and energy validation."""
    energy = billed if billed is not None and billed > 0 else (charge.get('energy_added_kwh') or 0)
    if charge.get('is_free') or charge.get('location_type') == 'FREE':
        return 0.0
    if energy <= 0:
        return None
    return round(energy * charge['charging_place_rate'], 2)
