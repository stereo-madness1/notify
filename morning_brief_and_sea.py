import datetime as dt
import json
import os
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

NTFY_TOPIC_URL = os.environ.get("NTFY_TOPIC_URL", "https://ntfy.sh/replace-with-secret-topic")
NTFY_TOKEN = os.environ.get("NTFY_TOKEN", "")
STATE_FILE = os.environ.get("STATE_FILE", "/var/lib/sky-alerts/brief_state.json")

TZ_NAME = os.environ.get("TZ_NAME", "Asia/Kuwait")
LAT = float(os.environ.get("LAT", "29.3375"))
LON = float(os.environ.get("LON", "47.9758"))

# Marine alert thresholds (meters)
WAVE_SPIKE_M = float(os.environ.get("WAVE_SPIKE_M", "1.5"))
SWELL_SPIKE_M = float(os.environ.get("SWELL_SPIKE_M", "1.2"))
SWELL_DROP_DELTA_M = float(os.environ.get("SWELL_DROP_DELTA_M", "0.7"))

# Comma-separated RSS feeds for the 6 AM news digest
NEWS_FEEDS = [
    u.strip()
    for u in os.environ.get(
        "NEWS_FEEDS",
        "https://feeds.bbci.co.uk/news/world/rss.xml,https://hnrss.org/frontpage",
    ).split(",")
    if u.strip()
]

NOAA_K_INDEX_URL = "https://services.swpc.noaa.gov/json/boulder_k_index_1m.json"


def http_get_text(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "ntfy-brief-sea/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_json(url: str) -> dict | list:
    return json.loads(http_get_text(url))


def send_ntfy(title: str, message: str, priority: str = "default", tags: str = "", click_url: str = "") -> None:
    headers = {"Title": title, "Priority": priority}
    if tags:
        headers["Tags"] = tags
    if click_url:
        headers["Click"] = click_url
    if NTFY_TOKEN:
        headers["Authorization"] = f"Bearer {NTFY_TOKEN}"

    req = urllib.request.Request(
        NTFY_TOPIC_URL,
        data=message.encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()


def load_state(path: str) -> dict:
    if not os.path.exists(path):
        return {"last_brief_date": "", "last_sea_sig": "", "prev_max_swell": None}
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("last_brief_date", "")
    data.setdefault("last_sea_sig", "")
    data.setdefault("prev_max_swell", None)
    return data


def save_state(path: str, state: dict) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, path)


def check_sea_state(state: dict) -> None:
    url = "https://marine-api.open-meteo.com/v1/marine?" + urllib.parse.urlencode({
        "latitude": LAT,
        "longitude": LON,
        "hourly": "wave_height,swell_wave_height,swell_wave_period,sea_level_height_msl",
        "forecast_hours": 12,
        "timezone": TZ_NAME,
    })
    data = fetch_json(url)
    hourly = data.get("hourly", {}) if isinstance(data, dict) else {}

    waves = [v for v in (hourly.get("wave_height") or []) if v is not None]
    swells = [v for v in (hourly.get("swell_wave_height") or []) if v is not None]
    periods = [v for v in (hourly.get("swell_wave_period") or []) if v is not None]
    tides = [v for v in (hourly.get("sea_level_height_msl") or []) if v is not None]

    if not waves and not swells:
        return

    max_wave = max(waves) if waves else 0.0
    max_swell = max(swells) if swells else 0.0
    max_period = max(periods) if periods else 0.0
    tide_range = (max(tides) - min(tides)) if len(tides) >= 2 else 0.0

    prev_swell = state.get("prev_max_swell")
    reasons = []

    if max_wave >= WAVE_SPIKE_M:
        reasons.append(f"Wave spike: {max_wave:.2f} m (next 12h)")
    if max_swell >= SWELL_SPIKE_M:
        reasons.append(f"Swell spike: {max_swell:.2f} m (period {max_period:.0f}s)")
    if prev_swell is not None and (prev_swell - max_swell) >= SWELL_DROP_DELTA_M:
        reasons.append(f"Swell drop: {prev_swell:.2f} m -> {max_swell:.2f} m")

    state["prev_max_swell"] = max_swell

    sig = "|".join(reasons)
    if reasons and sig != state.get("last_sea_sig", ""):
        priority = "high" if max_wave >= WAVE_SPIKE_M * 1.3 else "default"
        msg = "\n".join(reasons)
        if tide_range > 0:
            msg += f"\nSea-level swing (12h): {tide_range:.2f} m"
        send_ntfy(
            title="Sea-State Alert",
            message=msg,
            priority=priority,
            tags="ocean,warning",
        )
        state["last_sea_sig"] = sig
    elif not reasons:
        state["last_sea_sig"] = ""


def fetch_headlines(limit_per_feed: int = 3) -> list[str]:
    lines = []
    for feed_url in NEWS_FEEDS:
        try:
            xml_text = http_get_text(feed_url, timeout=15)
            root = ET.fromstring(xml_text)
            items = root.findall(".//item")
            source = (root.findtext(".//channel/title") or urllib.parse.urlparse(feed_url).netloc).strip()
            count = 0
            for item in items:
                title = (item.findtext("title") or "").strip()
                if title:
                    lines.append(f"[{source}] {title}")
                    count += 1
                    if count >= limit_per_feed:
                        break
        except Exception as exc:
            lines.append(f"[feed-err] {urllib.parse.urlparse(feed_url).netloc}: {exc}")
    return lines


def build_morning_brief() -> str:
    weather_url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode({
        "latitude": LAT,
        "longitude": LON,
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,uv_index_max,wind_speed_10m_max",
        "hourly": "cloud_cover",
        "forecast_days": 1,
        "timezone": TZ_NAME,
    })
    air_url = "https://air-quality-api.open-meteo.com/v1/air-quality?" + urllib.parse.urlencode({
        "latitude": LAT,
        "longitude": LON,
        "hourly": "dust,us_aqi",
        "forecast_days": 1,
        "timezone": TZ_NAME,
    })

    w = fetch_json(weather_url)
    a = fetch_json(air_url)
    daily = w.get("daily", {}) if isinstance(w, dict) else {}
    clouds = [v for v in ((w.get("hourly") or {}).get("cloud_cover") or []) if v is not None]
    dusts = [v for v in ((a.get("hourly") or {}).get("dust") or []) if v is not None]
    aqis = [v for v in ((a.get("hourly") or {}).get("us_aqi") or []) if v is not None]

    tmax = (daily.get("temperature_2m_max") or ["?"])[0]
    tmin = (daily.get("temperature_2m_min") or ["?"])[0]
    pop = (daily.get("precipitation_probability_max") or ["?"])[0]
    uv = (daily.get("uv_index_max") or ["?"])[0]
    wind = (daily.get("wind_speed_10m_max") or ["?"])[0]
    avg_cloud = (sum(clouds) / len(clouds)) if clouds else 0.0
    max_dust = max(dusts) if dusts else 0.0
    max_aqi = max(aqis) if aqis else 0.0

    # Sky / Space weather
    k_text = "K=?"
    try:
        rows = fetch_json(NOAA_K_INDEX_URL)
        if isinstance(rows, list) and rows:
            latest = rows[-1]
            for key in ("k_index", "kp_index", "estimated_kp"):
                if latest.get(key) is not None:
                    k_text = f"Kp={float(latest[key]):.1f}"
                    break
    except Exception:
        pass

    sky_note = "Clear-ish sky tonight" if avg_cloud < 25 else f"Cloud avg {avg_cloud:.0f}%"

    parts = [
        f"Weather: {tmin}..{tmax}°C | Rain {pop}% | Wind {wind} km/h | UV {uv}",
        f"Air/Dust: max AQI {max_aqi:.0f}, dust {max_dust:.0f} µg/m³",
        f"Sky/Space: {sky_note} | {k_text}",
        "",
        "Top headlines:",
    ]
    parts.extend(f"• {h}" for h in fetch_headlines(limit_per_feed=3))
    return "\n".join(parts)


def maybe_send_6am_brief(state: dict) -> None:
    tz = ZoneInfo(TZ_NAME)
    now = dt.datetime.now(tz)
    today_str = now.strftime("%Y-%m-%d")

    # Fire once per day at or after 06:00 local time
    if (now.hour, now.minute) < (6, 0):
        return
    if state.get("last_brief_date") == today_str:
        return

    body = build_morning_brief()
    send_ntfy(
        title=f"6 AM Brief — {today_str}",
        message=body,
        priority="default",
        tags="sunrise,newspaper",
    )
    state["last_brief_date"] = today_str


def main() -> None:
    state = load_state(STATE_FILE)
    for name, fn in [
        ("sea_state", lambda: check_sea_state(state)),
        ("morning_brief", lambda: maybe_send_6am_brief(state)),
    ]:
        try:
            fn()
        except Exception as exc:
            print(f"[{name}] error: {exc}")
    save_state(STATE_FILE, state)


if __name__ == "__main__":
    main()
