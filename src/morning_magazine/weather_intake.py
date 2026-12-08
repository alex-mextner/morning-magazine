"""Optional Open-Meteo forecasts; no LLM or built-in user location."""

import hashlib
import json
import logging
import math
import re
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

API = "https://api.open-meteo.com/v1/forecast"
FIELDS = (
    "temperature_2m_max",
    "temperature_2m_min",
    "precipitation_sum",
    "weather_code",
)
GROUPS = (
    ({71, 73, 75, 77, 85, 86}, "снег"),
    ({95, 96, 97, 99}, "гроза"),
    ({66, 67}, "ледяной дождь"),
    ({56, 57}, "ледяная морось"),
)
KNOWN = {
    0,
    1,
    2,
    3,
    45,
    48,
    51,
    53,
    55,
    56,
    57,
    61,
    63,
    65,
    66,
    67,
    71,
    73,
    75,
    77,
    80,
    81,
    82,
    85,
    86,
    95,
    96,
    97,
    99,
}


def finite(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def request_url(spec):
    audience = spec.get("audience")
    if (
        not isinstance(audience, str)
        or audience == "personal"
        or not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", audience)
    ):
        raise ValueError(
            "Weather audience must explicitly name a lowercase profile or public"
        )
    lat, lon = spec["latitude"], spec["longitude"]
    if not finite(lat) or not -90 <= lat <= 90:
        raise ValueError("Invalid weather latitude")
    if not finite(lon) or not -180 <= lon <= 180:
        raise ValueError("Invalid weather longitude")
    zone = spec.get("timezone", "UTC")
    ZoneInfo(zone)
    values = {
        "latitude": lat,
        "longitude": lon,
        "timezone": zone,
        "daily": ",".join(FIELDS),
        "past_days": 1,
        "forecast_days": 1,
        "temperature_unit": "celsius",
        "precipitation_unit": "mm",
    }
    return API + "?" + urllib.parse.urlencode(values)


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "MorningMagazine/0.1"})
    with urllib.request.urlopen(request, timeout=20) as response:
        raw = response.read(262_145)
    if len(raw) > 262_144:
        raise ValueError("Weather response exceeds 256 KiB")
    return json.loads(raw)


def valid_units(payload):
    units = payload.get("daily_units")
    if not isinstance(units, dict):
        return False
    return (
        units.get("temperature_2m_max") == "°C"
        and units.get("temperature_2m_min") == "°C"
        and units.get("precipitation_sum") == "mm"
        and str(units.get("weather_code", "")).lower() == "wmo code"
    )


def day_row(payload, day):
    daily = payload.get("daily")
    if not isinstance(daily, dict):
        return None
    dates = daily.get("time", [])
    if not isinstance(dates, list) or day not in dates:
        return None
    index, row = dates.index(day), {"date": day}
    for name in FIELDS:
        values = daily.get(name)
        if (
            not isinstance(values, list)
            or index >= len(values)
            or not finite(values[index])
        ):
            return None
        row[name] = values[index]
    if row["weather_code"] not in KNOWN:
        return None
    if (
        row["temperature_2m_min"] > row["temperature_2m_max"]
        or row["precipitation_sum"] < 0
    ):
        return None
    return row


def hazard(code):
    return next((name for codes, name in GROUPS if code in codes), None)


def number(value):
    return format(value, "g").replace(".", ",")


def copy_for(spec, today, yesterday, delta, new_hazard):
    body = (
        f"{spec.get('place_name', 'Погода')}: прогноз на {today['date']}: от "
        f"{number(today['temperature_2m_min'])} до {number(today['temperature_2m_max'])} °C; "
        f"осадки — {number(today['precipitation_sum'])} мм. "
    )
    if delta == 0:
        body += (
            "Дневной максимум не изменился по сравнению со значением "
            f"архивного прогноза за {yesterday['date']}."
        )
    else:
        direction = "выше" if delta > 0 else "ниже"
        body += (
            f"Дневной максимум на {number(abs(delta))} °C {direction} значения "
            f"архивного прогноза за {yesterday['date']}."
        )
    if new_hazard:
        return (
            f"В прогнозе — {new_hazard}",
            body + f" В суточном прогнозе теперь ожидается {new_hazard}.",
        )
    change = "потепление" if delta > 0 else "похолодание"
    return f"Прогноз: заметное {change}", body


def make_item(payload, spec, now, url, today, yesterday, delta, new_hazard):
    title, body = copy_for(spec, today, yesterday, delta, new_hazard)
    identity = f"open-meteo:{spec['latitude']}:{spec['longitude']}:{today['date']}"
    opaque_id = hashlib.sha256(identity.encode()).hexdigest()[:20]
    return {
        "id": opaque_id,
        "event_id": "weather:" + opaque_id,
        "event_at": now.isoformat(),
        "category": "weather",
        "title": title,
        "body": body,
        "audience": spec["audience"],
        "source": {
            "url": url,
            "author": "Open-Meteo · прогноз",
            "observed_at": now.isoformat(),
            "text": json.dumps(payload, ensure_ascii=False),
        },
        "temperature_delta_c": delta,
        "forecast_change": True,
        "official_alert": False,
        "evidence_kind": "forecast",
        "copy_locked": True,
        "editorial_state": "deterministic_forecast",
        "forecast": {
            "today": today,
            "yesterday_archived_forecast": yesterday,
            "units": payload["daily_units"],
            "new_hazard": new_hazard,
        },
    }


def interpret(payload, spec, now, url):
    if not isinstance(payload, dict) or payload.get("error"):
        raise ValueError("Weather provider did not return a forecast object")
    if payload.get("timezone") != spec.get("timezone", "UTC") or not valid_units(
        payload
    ):
        raise ValueError("Weather timezone or units do not match the request")
    today = day_row(payload, now.date().isoformat())
    yesterday = day_row(payload, (now.date() - timedelta(days=1)).isoformat())
    if today is None or yesterday is None:
        return {
            "items": [],
            "collection_failures": [],
            "weather_check": {"status": "missing_values"},
        }
    delta = round(today["temperature_2m_max"] - yesterday["temperature_2m_max"], 6)
    current = hazard(today["weather_code"])
    new_hazard = current if current != hazard(yesterday["weather_code"]) else None
    threshold = spec.get("delta_threshold_c", 6)
    if not finite(threshold) or threshold <= 0:
        raise ValueError("Weather change threshold must be positive")
    check = {
        "today": today,
        "yesterday_archived_forecast": yesterday,
        "units": payload["daily_units"],
        "temperature_delta_c": delta,
        "new_hazard": new_hazard,
        "source_url": url,
    }
    if abs(delta) < threshold and not new_hazard:
        return {
            "items": [],
            "collection_failures": [],
            "weather_check": {"status": "no_material_change", **check},
        }
    item = make_item(payload, spec, now, url, today, yesterday, delta, new_hazard)
    return {
        "items": [item],
        "collection_failures": [],
        "weather_check": {"status": "material_change", **check},
    }


def collect(spec, now=None, fetcher=fetch):
    url = API
    try:
        url = request_url(spec)
        zone = ZoneInfo(spec.get("timezone", "UTC"))
        now = now or datetime.now(zone)
        if now.tzinfo is None:
            raise ValueError("Weather intake needs a timezone-aware timestamp")
        return interpret(fetcher(url), spec, now.astimezone(zone), url)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logging.getLogger(__name__).warning(
            "Optional weather intake unavailable: %s", type(exc).__name__
        )
        return {
            "items": [],
            "collection_failures": [
                {
                    "source": "Open-Meteo forecast",
                    "url": url,
                    "error": (
                        str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                    ),
                    "optional": True,
                }
            ],
        }
