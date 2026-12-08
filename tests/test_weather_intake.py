import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
from morning_magazine import weather_intake as weather

SPEC = {
    "latitude": 52.52,
    "longitude": 13.41,
    "timezone": "Europe/Berlin",
    "audience": "reader",
}
NOW = datetime(2026, 12, 6, 3, 30, tzinfo=ZoneInfo("Europe/Berlin"))


def forecast(maximum=15, code=3, previous_code=3):
    return {
        "timezone": "Europe/Berlin",
        "daily_units": {
            "temperature_2m_max": "°C",
            "temperature_2m_min": "°C",
            "precipitation_sum": "mm",
            "weather_code": "wmo code",
        },
        "daily": {
            "time": ["2026-12-05", "2026-12-06"],
            "temperature_2m_max": [10, maximum],
            "temperature_2m_min": [0, 1],
            "precipitation_sum": [0, 2.1],
            "weather_code": [previous_code, code],
        },
    }


class WeatherTests(unittest.TestCase):
    def run_payload(self, payload):
        return weather.collect(SPEC, NOW, lambda url: payload)

    def test_threshold_and_preserved_values(self):
        self.assertEqual(self.run_payload(forecast())["items"], [])
        item = self.run_payload(forecast(16))["items"][0]
        self.assertEqual(item["temperature_delta_c"], 6)
        self.assertIn("архивного прогноза", item["body"])
        self.assertIs(item["official_alert"], False)
        self.assertIs(item["copy_locked"], True)
        self.assertEqual(item["forecast"]["today"]["precipitation_sum"], 2.1)
        self.assertEqual(
            self.run_payload(forecast(4))["items"][0]["temperature_delta_c"], -6
        )

    def test_new_conditions_and_continuing_snow(self):
        for code in (71, 77, 85, 95, 97, 99, 66, 67, 56):
            with self.subTest(code=code):
                self.assertEqual(len(self.run_payload(forecast(code=code))["items"]), 1)
        self.assertEqual(
            self.run_payload(forecast(code=75, previous_code=71))["items"], []
        )

    def test_null_and_wrong_units(self):
        self.assertEqual(self.run_payload(forecast(None))["items"], [])
        payload = forecast(20)
        payload["daily_units"]["temperature_2m_max"] = "°F"
        result = self.run_payload(payload)
        self.assertEqual(result["items"], [])
        self.assertIs(result["collection_failures"][0]["optional"], True)

    def test_network_failure_is_optional(self):
        def unavailable(url):
            raise TimeoutError("network timeout")

        result = weather.collect(SPEC, NOW, unavailable)
        self.assertEqual(result["items"], [])
        self.assertIs(result["collection_failures"][0]["optional"], True)

    def test_timezone(self):
        result = weather.collect(
            SPEC, NOW.astimezone(ZoneInfo("UTC")), lambda url: forecast(16)
        )
        self.assertEqual(result["items"][0]["forecast"]["today"]["date"], "2026-12-06")

    def test_duplicate_identity_does_not_disclose_precise_coordinates(self):
        item = self.run_payload(forecast(16))["items"][0]
        repeat = self.run_payload(forecast(16))["items"][0]
        self.assertEqual(item["event_id"], repeat["event_id"])
        self.assertTrue(item["event_id"].startswith("weather:"))
        for coordinate in (str(SPEC["latitude"]), str(SPEC["longitude"])):
            self.assertNotIn(coordinate, item["id"])
            self.assertNotIn(coordinate, item["event_id"])
