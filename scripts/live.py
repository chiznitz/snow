#!/usr/bin/env python3
"""Build live.json: a server-side snapshot of everything the page otherwise fetches live.

The browser renders from this file first (same-origin, fast, never rate-limited) and only then
tries the live APIs. Phones on carrier NAT share one public IP with thousands of users, so
Open-Meteo's per-IP limits and NRCS's firewall can both fail for them; this keeps the page usable.
URLs here must match the ones in index.html so the page can parse the snapshot with the same code.
nws[id] is a slim api.weather.gov gridpoint: snowfallAmount for the headline Next totals, plus hourly
wind and gusts for the snow-pocket estimate.
Canadian spots (CA_POINTS) get ECMWF and GFS only: daily under forecast[id], hourly and ridge wind under
ca.hourly[id] and ca.wind[id]. stations[id] is snow depth from Avalanche Canada weather stations, in inches.
"""
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from snowmap import CA_POINTS, POINTS  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "live.json")
UA = "chiznitz-snow (github.com/chiznitz/snow)"
MODELS = "ncep_nbm_conus,ecmwf_ifs025,gfs_seamless,ncep_hrrr_conus"
TRIPLETS = ["1060:CO:SNTL", "904:CO:SNTL", "780:CO:SNTL", "632:CO:SNTL", "713:CO:SNTL", "586:CO:SNTL", "797:CO:SNTL",
            "874:CO:SNTL", "1324:CO:SNTL", "380:CO:SNTL", "737:CO:SNTL", "680:CO:SNTL", "709:CO:SNTL",
            "668:WY:SNTL", "317:WY:SNTL", "823:UT:SNTL", "439:ID:SNTL", "370:ID:SNTL",
            "842:CO:SNTL", "415:CO:SNTL", "485:CO:SNTL", "531:CO:SNTL", "505:CO:SNTL",
            "602:CO:SNTL", "935:CO:SNTL", "1120:CO:SNTL"]
# gfs_global, not gfs_seamless: near the border "seamless" is HRRR for the first two days.
CA_MODELS = "ecmwf_ifs025,gfs_global"
# Avalanche Canada station id: (name, elevation ft, lat, lon). Each spot's order of preference is stn in index.html.
STATIONS = {
    165: ("Klotz", 6480, 51.06219, -117.97393),
    93: ("Mount Fidelity", 6250, 51.23438, -117.70097),
    34: ("Corbin Pass Low", 5298, 51.19333, -117.77111),
}


def get(url, tries=3, headers=None, timeout=60):
    hdrs = {"User-Agent": UA}
    if headers:
        hdrs.update(headers)
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=hdrs), timeout=timeout) as r:
                return json.load(r)
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            if attempt == tries - 1:
                raise
            time.sleep(5 * (attempt + 1))


def awdb(ms):
    # AWDB wants Pacific Standard Time (UTC-8, no DST), formatted "YYYY-MM-DD HH:00".
    return (datetime.fromtimestamp(ms / 1000, timezone.utc) - timedelta(hours=8)).strftime("%Y-%m-%d %H:00")


def nws_wind(gp):
    """Sustained wind and gusts as whole mph per hour from t0 (ms). Same shape as nwsWind() in index.html."""
    hour, rows = 3600, []
    for key, field in (("spd", gp.get("windSpeed")), ("gust", gp.get("windGust"))):
        if not field or "km_h" not in (field.get("uom") or ""):
            continue
        for r in field.get("values") or []:
            iso, _, dur = r["validTime"].partition("/")
            m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?", dur)
            if r.get("value") is None or not m:
                continue
            d, h, mi = (int(x or 0) for x in m.groups())
            a = int(datetime.fromisoformat(iso).timestamp())
            rows.append((key, a, a + d * 86400 + h * hour + mi * 60, round(r["value"] * 0.62137)))
    if not rows:
        return None
    t0 = min(r[1] for r in rows) // hour * hour
    n = -(-(max(r[2] for r in rows) - t0) // hour)
    out = {"t0": t0 * 1000, "spd": [None] * n, "gust": [None] * n}
    for key, a, b, v in rows:
        for i in range((a - t0) // hour, -(-(b - t0) // hour)):
            out[key][i] = v
    return out


def clean_depth(rows):
    """Station rows to sorted [ms, inches]. Drops readings far from their neighbors' median (sensor spikes)."""
    pts = sorted((int(datetime.fromisoformat(r["measurementDateTime"].replace("Z", "+00:00")).timestamp()), float(r["snowHeight"]))
                 for r in rows if r.get("measurementDateTime") and r.get("snowHeight") is not None)
    out = []
    for i, (t, cm) in enumerate(pts):
        near = statistics.median(v for _, v in pts[max(0, i - 3):i + 4])
        if cm >= 0 and abs(cm - near) <= 25:
            out.append([t * 1000, round(cm / 2.54, 1)])
    return out


def stations(now_ms, errors):
    """Last 170 h of snow depth per station. A station that fails or reports nothing is skipped."""
    iso = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")  # noqa: E731
    out = {}
    for sid, (name, ft, lat, lon) in STATIONS.items():
        try:
            rows = get(f"https://weather.prod.avalanche.ca/stations/{sid}/measurements"
                       f"?fromDate={iso(now_ms - 170 * 3600 * 1000)}&toDate={iso(now_ms)}", tries=2, timeout=20)
            series = clean_depth(rows)
            if not series:
                raise RuntimeError("no snow depth readings")
            out[str(sid)] = {"name": name, "ft": ft, "lat": lat, "lon": lon, "series": series}
        except Exception as e:
            errors.append(f"station {sid} {name}: {type(e).__name__}: {e}")
    return out


def slim_wind(rec, m, keep_ecmwf_snow=False):
    """Drop the pressure level the page won't use for this elevation (ridgeLevels() in index.html) and round."""
    drop = "_600hPa" if m * 3.2808 + 1000 < 9900 else "_850hPa"
    hourly = {}
    for k, v in rec["hourly"].items():
        if drop in k or k == "temperature_2m_ecmwf_ifs025" or (k == "snowfall_ecmwf_ifs025" and not keep_ecmwf_snow):
            continue
        if k != "time" and not k.startswith("snowfall"):
            step = 5 if "direction" in k else 1
            v = [None if x is None else round(x / step) * step for x in v]
        hourly[k] = v
    return {"utc_offset_seconds": rec.get("utc_offset_seconds", 0), "hourly": hourly}


def main():
    now_ms = int(time.time() * 1000)
    out = {"generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "forecast": {}, "errors": []}

    daily_q = ("&daily=snowfall_sum,rain_sum,temperature_2m_max,temperature_2m_min"
               f"&models={MODELS}"
               "&forecast_days=16&timezone=America%2FDenver&precipitation_unit=inch&temperature_unit=fahrenheit")

    def keep_forecast(pid, j):
        if j.get("error") or not j.get("daily", {}).get("time"):
            raise RuntimeError(j.get("reason") or "no daily data")
        out["forecast"][pid] = j

    # One request for every spot: Open-Meteo returns a record per coordinate, in order and in the
    # same shape as a single call, which is what the page expects under forecast[id].
    try:
        recs = get("https://api.open-meteo.com/v1/forecast"
                   f"?latitude={','.join(str(p[1]) for p in POINTS)}&longitude={','.join(str(p[2]) for p in POINTS)}"
                   f"&elevation={','.join(str(p[3]) for p in POINTS)}" + daily_q)
        if isinstance(recs, dict):
            if recs.get("error"):
                raise RuntimeError(recs.get("reason") or "Open-Meteo error")
            recs = [recs]
        if len(recs) != len(POINTS):
            raise RuntimeError(f"expected {len(POINTS)} forecasts, got {len(recs)}")
        for (pid, *_), j in zip(POINTS, recs):
            try:
                keep_forecast(pid, j)
            except Exception as e:
                out["errors"].append(f"forecast {pid}: {type(e).__name__}: {e}")
    except Exception as e:
        # Fall back to one call per spot so a bad batch can't empty the snapshot.
        out["errors"].append(f"forecast batch: {type(e).__name__}: {e}")
        for pid, lat, lon, m in POINTS:
            try:
                keep_forecast(pid, get(f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&elevation={m}" + daily_q))
            except Exception as e2:
                out["errors"].append(f"forecast {pid}: {type(e2).__name__}: {e2}")
                time.sleep(1.2)

    out["nws"] = {}
    for pid, lat, lon, m in POINTS:
        try:
            nws_h = {"Accept": "application/geo+json"}
            pts = get(f"https://api.weather.gov/points/{lat:.4f},{lon:.4f}", headers=nws_h)
            pr = pts.get("properties") or {}
            grid_url = pr.get("forecastGridData")
            if not grid_url:
                raise RuntimeError("no forecastGridData")
            grid = get(grid_url, headers=nws_h)
            gp = grid.get("properties") or {}
            sa = gp.get("snowfallAmount")
            if not sa or not sa.get("values"):
                raise RuntimeError("no snowfallAmount")
            out["nws"][pid] = {
                "updateTime": gp.get("updateTime"),
                "validTimes": gp.get("validTimes"),
                "elevation": gp.get("elevation"),
                "gridId": pr.get("gridId"),
                "gridX": pr.get("gridX"),
                "gridY": pr.get("gridY"),
                "snowfallAmount": sa,
                "wind": nws_wind(gp),
            }
        except Exception as e:
            out["errors"].append(f"nws {pid}: {type(e).__name__}: {e}")
        time.sleep(0.4)

    try:
        url = ("https://api.open-meteo.com/v1/forecast"
               f"?latitude={','.join(str(p[1]) for p in POINTS)}&longitude={','.join(str(p[2]) for p in POINTS)}"
               f"&elevation={','.join(str(p[3]) for p in POINTS)}"
               "&hourly=snowfall,temperature_2m,wind_speed_850hPa,wind_direction_850hPa,wind_speed_700hPa,wind_direction_700hPa,"
               "wind_speed_600hPa,wind_direction_600hPa&models=gfs_seamless,ecmwf_ifs025&past_days=3&forecast_days=7"
               "&timezone=America%2FDenver&wind_speed_unit=mph&precipitation_unit=inch&temperature_unit=fahrenheit")
        w = get(url)
        if not isinstance(w, list) or len(w) != len(POINTS):
            raise RuntimeError("incomplete wind response")
        out["wind"] = [slim_wind(r, p[3]) for r, p in zip(w, POINTS)]
    except Exception as e:
        out["errors"].append(f"wind: {type(e).__name__}: {e}")

    # Hourly snowfall/temperature for the table's 24/48/72h-from-now windows (HOURLY_URL in index.html).
    try:
        url = ("https://api.open-meteo.com/v1/forecast"
               f"?latitude={','.join(str(p[1]) for p in POINTS)}&longitude={','.join(str(p[2]) for p in POINTS)}"
               f"&elevation={','.join(str(p[3]) for p in POINTS)}"
               "&hourly=snowfall,temperature_2m"
               "&models=ncep_nbm_conus,ecmwf_ifs025,gfs_seamless,ncep_hrrr_conus"
               "&past_days=1&forecast_days=4&timezone=America%2FDenver&precipitation_unit=inch&temperature_unit=fahrenheit")
        h = get(url)
        if not isinstance(h, list) or len(h) != len(POINTS):
            raise RuntimeError("incomplete hourly response")
        out["hourly"] = h
    except Exception as e:
        out["errors"].append(f"hourly: {type(e).__name__}: {e}")

    # Canadian spots: the same three requests with ECMWF and GFS only.
    base = ("https://api.open-meteo.com/v1/forecast"
            f"?latitude={','.join(str(p[1]) for p in CA_POINTS)}&longitude={','.join(str(p[2]) for p in CA_POINTS)}"
            f"&elevation={','.join(str(p[3]) for p in CA_POINTS)}&models={CA_MODELS}"
            "&timezone=America%2FDenver&precipitation_unit=inch&temperature_unit=fahrenheit")
    ca_queries = {
        "forecast": "&daily=snowfall_sum,rain_sum,temperature_2m_max,temperature_2m_min&forecast_days=16",
        # 700 mb only: 850 mb is at or below the models' ground here (ridgeLevels() in index.html).
        "wind": "&hourly=snowfall,temperature_2m,wind_speed_700hPa,wind_direction_700hPa&past_days=3&forecast_days=7&wind_speed_unit=mph",
        "hourly": "&hourly=snowfall,temperature_2m&past_days=1&forecast_days=4",
    }
    out["ca"] = {}
    for kind, q in ca_queries.items():
        try:
            recs = get(base + q)
            if not isinstance(recs, list) or len(recs) != len(CA_POINTS):
                raise RuntimeError("incomplete response")
            if kind == "forecast":
                for (pid, *_), j in zip(CA_POINTS, recs):
                    keep_forecast(pid, j)
            else:
                out["ca"][kind] = {p[0]: slim_wind(r, p[3], True) if kind == "wind" else r for p, r in zip(CA_POINTS, recs)}
        except Exception as e:
            out["errors"].append(f"ca {kind}: {type(e).__name__}: {e}")

    out["stations"] = stations(now_ms, out["errors"])

    try:
        url = ("https://wcc.sc.egov.usda.gov/awdbRestApi/services/v1/data"
               f"?stationTriplets={','.join(TRIPLETS)}&elements=SNWD,WTEQ&duration=HOURLY"
               f"&beginDate={urllib.request.quote(awdb(now_ms - 170 * 3600 * 1000))}&endDate={urllib.request.quote(awdb(now_ms + 3600 * 1000))}")
        s = get(url)
        if not isinstance(s, list) or not s:
            raise RuntimeError("no stations")
        out["snotel"] = s
    except Exception as e:
        out["errors"].append(f"snotel: {type(e).__name__}: {e}")

    # Keep the previous snapshot's section if a source failed this run; the page shows its age.
    if os.path.exists(OUT):
        try:
            with open(OUT) as f:
                old = json.load(f)
            for key in ("wind", "hourly", "snotel"):
                if key not in out and key in old:
                    out[key] = old[key]
                    out.setdefault("stale", {})[key] = old.get("generated_at")
            for group in ("ca", "stations"):
                for key, val in old.get(group, {}).items():
                    if key not in out[group]:
                        out[group][key] = val
                        out.setdefault("stale", {})[f"{group}:{key}"] = old.get("generated_at")
            for pid in old.get("forecast", {}):
                if pid not in out["forecast"]:
                    out["forecast"][pid] = old["forecast"][pid]
                    out.setdefault("stale", {})["forecast:" + pid] = old.get("generated_at")
            for pid in old.get("nws", {}):
                if pid not in out.get("nws", {}):
                    out.setdefault("nws", {})[pid] = old["nws"][pid]
                    out.setdefault("stale", {})["nws:" + pid] = old.get("generated_at")
        except (OSError, ValueError):
            pass

    for err in out["errors"]:
        print(err, file=sys.stderr)
    with open(OUT, "w") as f:
        json.dump(out, f, separators=(",", ":"))
    print(f"wrote {OUT} ({os.path.getsize(OUT):,} bytes): {len(out['forecast'])} forecasts, nws={len(out.get('nws', {}))}, wind={'wind' in out}, hourly={'hourly' in out}, snotel={'snotel' in out}, ca={sorted(out['ca'])}, stations={len(out['stations'])}", file=sys.stderr)


if __name__ == "__main__":
    main()
