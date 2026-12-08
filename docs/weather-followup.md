# Material forecast changes

The optional `weather` source reads [Open-Meteo's forecast API](https://open-meteo.com/en/docs). There is no built-in home location. This example uses a public city-centre coordinate; replace it in private configuration.

Set `audience` explicitly to this profile ID (or `public`). It must use the supported lowercase profile identifier form (`[a-z][a-z0-9_-]{0,39}`). Missing scope, generic `personal`, uppercase identifiers and other unsupported forms are rejected before any weather request.

```json
{"type": "weather", "name": "Weather", "latitude": 52.52, "longitude": 13.41, "timezone": "Europe/Berlin", "place_name": "Берлин", "delta_threshold_c": 6, "audience": "reader"}
```

The collector compares today's forecast maximum with yesterday's archived forecast, using `past_days=1`. These are forecasts, not measured observations. It emits a story only when the maximum changes by at least the threshold or the daily code newly represents snow, thunder, freezing rain or freezing drizzle. Continuing snow by itself is not a new story. A daily code represents the most severe condition; it does not prove other conditions were absent.

The original numeric response, units and comparison remain in the event. Missing values produce no story; provider failures are visible optional failures. Receipts distinguish `missing_values`, `no_material_change` and `material_change`.

The Russian title and body are generated deterministically from those numbers. `copy_locked: true` preserves them through the editor without a model call. TextLint, Russian-language validation, glyph checks, layout and print-state gates still apply. The story is marked `official_alert: false` and never claims to be an official warning.

When a new weather condition is significant but the maximum temperature is unchanged, the copy states that it did not change; it never describes zero degrees as an increase. Condition wording works for snow, thunderstorm, freezing rain and freezing drizzle without a gender-dependent adjective.
