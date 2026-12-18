"""東京湾2地点の風・波高・海面水温を Open-Meteo から取得して表示する。"""

from __future__ import annotations

import sys
import unicodedata
from collections import defaultdict
from datetime import datetime

import requests

LOCATIONS = (
    {"name": "観音崎・走水沖", "latitude": 35.26, "longitude": 139.75},
    {"name": "横浜・本牧沖", "latitude": 35.43, "longitude": 139.68},
)

FORECAST_DAYS = 3
FISHING_HOURS = range(7, 15)  # 07:00〜14:00
WEEKDAYS = ("月", "火", "水", "木", "金", "土", "日")
WIND_16 = (
    "北",
    "北北東",
    "北東",
    "東北東",
    "東",
    "東南東",
    "南東",
    "南南東",
    "南",
    "南南西",
    "南西",
    "西南西",
    "西",
    "西北西",
    "北西",
    "北北西",
)

WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
MARINE_URL = "https://marine-api.open-meteo.com/v1/marine"
TIMEOUT = 30


def configure_stdio() -> None:
    """Windows コンソールでも日本語が化けないよう UTF-8 で出す。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


def wind_direction_ja(degrees: float | None) -> str:
    if degrees is None:
        return "—"
    index = int((degrees + 11.25) // 22.5) % 16
    return f"{WIND_16[index]}（{degrees:.0f}°）"


def fmt_num(value: float | None, unit: str, digits: int = 1) -> str:
    if value is None:
        return "—"
    return f"{value:.{digits}f}{unit}"


def display_width(text: str) -> int:
    width = 0
    for char in text:
        width += 2 if unicodedata.east_asian_width(char) in {"F", "W"} else 1
    return width


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))


def get_json(url: str, params: dict) -> dict:
    response = requests.get(url, params=params, timeout=TIMEOUT)
    response.raise_for_status()
    return response.json()


def fetch_location(location: dict) -> list[dict]:
    common = {
        "latitude": location["latitude"],
        "longitude": location["longitude"],
        "timezone": "Asia/Tokyo",
        "forecast_days": FORECAST_DAYS,
    }
    weather = get_json(
        WEATHER_URL,
        {
            **common,
            "hourly": "wind_speed_10m,wind_direction_10m",
            "wind_speed_unit": "ms",
        },
    )
    marine = get_json(
        MARINE_URL,
        {
            **common,
            "hourly": "wave_height,sea_surface_temperature",
        },
    )

    wind_hours = weather["hourly"]
    marine_hours = marine["hourly"]
    marine_by_time = {
        time: index for index, time in enumerate(marine_hours["time"])
    }

    rows = []
    for index, time_text in enumerate(wind_hours["time"]):
        moment = datetime.fromisoformat(time_text)
        if moment.hour not in FISHING_HOURS:
            continue
        marine_index = marine_by_time.get(time_text)
        wave = sst = None
        if marine_index is not None:
            wave = marine_hours["wave_height"][marine_index]
            sst = marine_hours["sea_surface_temperature"][marine_index]
        rows.append(
            {
                "time": moment,
                "wind_speed": wind_hours["wind_speed_10m"][index],
                "wind_direction": wind_hours["wind_direction_10m"][index],
                "wave_height": wave,
                "sst": sst,
            }
        )
    return rows


def summarize(values: list[float | None]) -> str:
    numbers = [round(value, 1) for value in values if value is not None]
    if not numbers:
        return "データなし"
    low, high = min(numbers), max(numbers)
    average = sum(numbers) / len(numbers)
    if low == high:
        return f"{low:.1f}（平均 {average:.1f}）"
    return f"{low:.1f}〜{high:.1f}（平均 {average:.1f}）"


def print_location(location: dict, rows: list[dict]) -> None:
    print()
    print("=" * 72)
    print(
        f"■ {location['name']}"
        f"（緯度 {location['latitude']:.2f} / 経度 {location['longitude']:.2f}）"
    )
    print("=" * 72)
    if not rows:
        print("  07:00〜14:00 の予報データがありません。")
        return

    by_date: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_date[row["time"].date().isoformat()].append(row)

    for date_text, day_rows in by_date.items():
        day = day_rows[0]["time"]
        print()
        print(f"【{day.strftime('%Y-%m-%d')}（{WEEKDAYS[day.weekday()]}）】")
        header = (
            "  "
            + pad("時刻", 8)
            + pad("風速", 12)
            + pad("風向", 18)
            + pad("波高", 10)
            + "海面水温"
        )
        print(header)
        print("  " + "-" * (display_width(header) - 2))
        for row in day_rows:
            print(
                "  "
                + pad(row["time"].strftime("%H:%M"), 8)
                + pad(fmt_num(row["wind_speed"], " m/s"), 12)
                + pad(wind_direction_ja(row["wind_direction"]), 18)
                + pad(fmt_num(row["wave_height"], " m"), 10)
                + fmt_num(row["sst"], " ℃")
            )
        print(
            "  この時間帯: "
            f"風速 {summarize([row['wind_speed'] for row in day_rows])} m/s / "
            f"波高 {summarize([row['wave_height'] for row in day_rows])} m / "
            f"水温 {summarize([row['sst'] for row in day_rows])} ℃"
        )


def main() -> int:
    configure_stdio()
    print("東京湾 気象・海況予報（Open-Meteo / APIキー不要）")
    print("対象時間: 出船〜沖上がり 07:00〜14:00 / 今後3日間")
    print("風速は地上10m、波高・海面水温は Marine API。")

    failed = False
    for location in LOCATIONS:
        try:
            rows = fetch_location(location)
        except requests.RequestException as exc:
            failed = True
            print()
            print(f"■ {location['name']} の取得に失敗しました: {exc}")
            continue
        except (KeyError, TypeError, ValueError) as exc:
            failed = True
            print()
            print(f"■ {location['name']} の応答を解釈できませんでした: {exc}")
            continue
        print_location(location, rows)

    print()
    print("出典: Open-Meteo Weather API / Marine API（タイムゾーン Asia/Tokyo）")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
