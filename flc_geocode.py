#!/usr/bin/env python3
"""Search places with AMap or Photon and return WGS-84 coordinates."""
import argparse
import hashlib
import json
import math
import os
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

PHOTON_ENDPOINT = "https://photon.komoot.io/api/"
AMAP_ENDPOINT = "https://restapi.amap.com/v3/place/text"
USER_AGENT = "FakeLocationCLI/1.7 (+https://github.com/DavidDengHui/fake-location-cli)"
CACHE_TTL = 7 * 24 * 60 * 60
MIN_INTERVAL = 1.1
TIMEOUT = 20

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
CACHE_DIR = DATA_DIR / "geocode-cache"
STAMP_FILE = DATA_DIR / ".geocode-last-request"
KEY_FILE = DATA_DIR / "amap-key.txt"
PROVIDER_FILE = DATA_DIR / "map-provider.txt"


def read_setting(path):
    try:
        return path.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return ""


def get_provider():
    configured = read_setting(PROVIDER_FILE).lower() or "auto"
    if configured not in ("auto", "amap", "photon"):
        raise RuntimeError("Unknown map service in data\\map-provider.txt; run 'flc server map use auto'.")
    if configured != "auto":
        return configured
    return "amap" if read_setting(KEY_FILE) else "photon"


def cache_path(provider, query, limit):
    key = hashlib.sha256((provider + "\0" + str(limit) + "\0" + query.casefold()).encode("utf-8")).hexdigest()
    return CACHE_DIR / (key + ".json")


def read_cache(path):
    try:
        item = json.loads(path.read_text(encoding="utf-8"))
        if time.time() - item["ts"] <= CACHE_TTL and isinstance(item["results"], list):
            return item["results"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def write_cache(path, results):
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + "." + str(os.getpid()) + ".tmp")
        tmp.write_text(json.dumps({"ts": time.time(), "results": results}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def throttle():
    try:
        last = float(STAMP_FILE.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        last = 0.0
    delay = MIN_INTERVAL - (time.time() - last)
    if delay > 0:
        time.sleep(delay)
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        STAMP_FILE.write_text(str(time.time()), encoding="ascii")
    except OSError:
        pass


def request_json(endpoint, params, service):
    req = Request(
        endpoint + "?" + urlencode(params),
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    for attempt in range(2):
        try:
            with urlopen(req, timeout=TIMEOUT) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            if exc.code in (429, 502, 503, 504) and attempt == 0:
                retry_after = exc.headers.get("Retry-After", "")
                try:
                    delay = max(MIN_INTERVAL, float(retry_after))
                except ValueError:
                    delay = 2.0
                time.sleep(min(delay, 10.0))
                continue
            if exc.code in (403, 429):
                raise RuntimeError(f"{service} rejected or rate-limited the request; try again later.") from exc
            raise RuntimeError(f"{service} returned HTTP {exc.code}.") from exc
        except (URLError, TimeoutError) as exc:
            if attempt == 0:
                time.sleep(MIN_INTERVAL)
                continue
            reason = exc.reason if isinstance(exc, URLError) else exc
            raise RuntimeError(f"Could not reach {service}: {reason}") from exc
        except (ValueError, UnicodeError) as exc:
            raise RuntimeError(f"{service} returned an unreadable response.") from exc
    raise RuntimeError(f"{service} request failed.")


def display_name(props):
    name = props.get("name") or ""
    locality = []
    for key in ("street", "housenumber", "postalcode", "district", "city", "county", "state", "country"):
        value = str(props.get(key) or "").strip()
        if value and value != name and value not in locality:
            locality.append(value)
    parts = ([name] if name else []) + locality
    return ", ".join(parts)


def normalize_photon(feature, rank):
    props = feature.get("properties") or {}
    coords = (feature.get("geometry") or {}).get("coordinates") or []
    if len(coords) < 2:
        return None
    try:
        lon, lat = float(coords[0]), float(coords[1])
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return {
        "display_name": display_name(props),
        "lat": lat,
        "lon": lon,
        "type": props.get("osm_value") or "",
        "class": props.get("osm_key") or "",
        "importance": 1.0 / (rank + 1),
        "osm_type": props.get("osm_type") or "",
        "osm_id": props.get("osm_id") or "",
        "address": props,
        "provider": "photon",
    }


def out_of_china(lon, lat):
    return not (73.66 <= lon <= 135.05 and 3.86 <= lat <= 53.55)


def transform_lat(lon, lat):
    ret = -100.0 + 2.0 * lon + 3.0 * lat + 0.2 * lat * lat + 0.1 * lon * lat + 0.2 * math.sqrt(abs(lon))
    ret += (20.0 * math.sin(6.0 * lon * math.pi) + 20.0 * math.sin(2.0 * lon * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(lat * math.pi) + 40.0 * math.sin(lat / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(lat / 12.0 * math.pi) + 320.0 * math.sin(lat * math.pi / 30.0)) * 2.0 / 3.0
    return ret


def transform_lon(lon, lat):
    ret = 300.0 + lon + 2.0 * lat + 0.1 * lon * lon + 0.1 * lon * lat + 0.1 * math.sqrt(abs(lon))
    ret += (20.0 * math.sin(6.0 * lon * math.pi) + 20.0 * math.sin(2.0 * lon * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(lon * math.pi) + 40.0 * math.sin(lon / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(lon / 12.0 * math.pi) + 300.0 * math.sin(lon / 30.0 * math.pi)) * 2.0 / 3.0
    return ret


def gcj02_to_wgs84(lon, lat):
    if out_of_china(lon, lat):
        return lon, lat
    a = 6378245.0
    ee = 0.00669342162296594323
    dlat = transform_lat(lon - 105.0, lat - 35.0)
    dlon = transform_lon(lon - 105.0, lat - 35.0)
    radlat = lat / 180.0 * math.pi
    magic = 1.0 - ee * math.sin(radlat) ** 2
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((a * (1.0 - ee)) / (magic * sqrtmagic) * math.pi)
    dlon = (dlon * 180.0) / (a / sqrtmagic * math.cos(radlat) * math.pi)
    return lon - dlon, lat - dlat


def normalize_amap(poi, rank):
    try:
        lon_text, lat_text = str(poi.get("location") or "").split(",", 1)
        lon, lat = float(lon_text), float(lat_text)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return None
    lon, lat = gcj02_to_wgs84(lon, lat)
    name = str(poi.get("name") or "").strip()
    display = name
    for key in ("address", "adname", "cityname", "pname"):
        value = str(poi.get(key) or "").strip()
        if value and value not in display:
            display = (display + ", " + value).strip(", ")
    return {
        "display_name": display or name or "Unnamed place",
        "lat": lat,
        "lon": lon,
        "type": str(poi.get("type") or "").split(";", 1)[0],
        "class": str(poi.get("typecode") or ""),
        "importance": 1.0 / (rank + 1),
        "address": {
            "name": name,
            "address": poi.get("address") or "",
            "district": poi.get("adname") or "",
            "city": poi.get("cityname") or "",
            "province": poi.get("pname") or "",
        },
        "provider": "amap",
    }


def search_photon(query, limit):
    raw = request_json(PHOTON_ENDPOINT, {"q": query, "limit": str(limit)}, "Photon")
    features = raw.get("features") if isinstance(raw, dict) else None
    if not isinstance(features, list):
        raise RuntimeError("Photon returned an unexpected response.")
    return [item for item in (normalize_photon(feature, rank) for rank, feature in enumerate(features)) if item]


def search_amap(query, limit):
    key = read_setting(KEY_FILE)
    if not key:
        raise RuntimeError("AMap API key is missing; save one with 'flc server map key' or run 'flc server map use photon'.")
    raw = request_json(
        AMAP_ENDPOINT,
        {"key": key, "keywords": query, "offset": str(limit), "page": "1", "extensions": "base"},
        "AMap",
    )
    if not isinstance(raw, dict):
        raise RuntimeError("AMap returned an unexpected response.")
    if str(raw.get("status")) != "1":
        code = str(raw.get("infocode") or "unknown")
        info = str(raw.get("info") or "unknown error")
        raise RuntimeError(f"AMap rejected the request ({code}): {info}")
    pois = raw.get("pois")
    if not isinstance(pois, list):
        raise RuntimeError("AMap returned an unexpected response.")
    return [item for item in (normalize_amap(poi, rank) for rank, poi in enumerate(pois)) if item]


def search(query, limit=5):
    query = " ".join(query).strip()
    if not query:
        raise ValueError("Enter a place name to search.")
    provider = get_provider()
    path = cache_path(provider, query, limit)
    cached = read_cache(path)
    if cached is not None:
        return cached
    throttle()
    if provider == "amap":
        results = search_amap(query, limit)
    else:
        results = search_photon(query, limit)
    write_cache(path, results)
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description="Search places with AMap or Photon and return WGS-84 coordinates.")
    parser.add_argument("query", nargs="+", help="place name or address")
    parser.add_argument("--limit", type=int, default=5, choices=range(1, 11), metavar="1-10")
    args = parser.parse_args(argv)
    try:
        results = search(args.query, args.limit)
    except ValueError as exc:
        print(f"[flc] {exc}", file=sys.stderr)
        return 1
    except RuntimeError as exc:
        print(f"[flc] {exc}", file=sys.stderr)
        return 1
    json.dump(results, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
