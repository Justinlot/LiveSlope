import os
import re
import requests
import threading
import time
from contextlib import asynccontextmanager
import urllib3.util.connection as urllib3_connection
from model import Slope
import datetime
from sqlalchemy.dialects.postgresql import insert
from database import get_db
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Run the importer in the background while the API is up"""
    threading.Thread(target=run_importer, daemon=True).start()
    yield

app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["GET"],
    allow_headers=["*"],
)

@app.get("/")
async def root():
    """Return a simple health message to signal that the importer is still running"""
    return {"message": "Importer running"}

# Many container hosts have no IPv6 route ("Errno 101 Network is unreachable").
# Force IPv4 unless explicitly disabled.
if os.getenv("OVERPASS_FORCE_IPV4", "1") == "1":
    urllib3_connection.HAS_IPV6 = False

OVERPASS_URLS = [
    url.strip()
    for url in os.getenv(
        "OVERPASS_URLS",
        "https://overpass-api.de/api/interpreter,"
        "https://overpass.kumi.systems/api/interpreter,"
        "https://overpass.private.coffee/api/interpreter",
    ).split(",")
    if url.strip()
]
OVERPASS_HEADERS = {
    "User-Agent": "LiveSlope ski-area-importer/1.0 (+local development)",
    "Accept": "application/json",
}

def sleep_until(hour=3):
    now = datetime.datetime.now()
    target = now.replace(hour=hour, minute=0, second=0)

    if target < now:
        target += datetime.timedelta(days=1)

    time.sleep((target - now).total_seconds())

def generate_tiles(south, west, north, east, step=2.0):
    print(f"Generating tiles for area: S={south}, W={west}, N={north}, E={east} with step {step}")
    tiles = []
    lat = south
    while lat < north:
        lon = west
        while lon < east:
            tiles.append((
                lat,
                lon,
                lat + step,
                lon + step
            ))
            lon += step
        lat += step
    return tiles



def fetch_tile(s, w, n, e):
    print(f"Fetching tile: S={s}, W={w}, N={n}, E={e}")
    query = f"""
    [out:json][timeout:120];
    (
    way["piste:type"="downhill"]({s},{w},{n},{e});
    way["aerialway"]({s},{w},{n},{e});
    );
    out geom;
    """

    for attempt in range(3):
        for url in OVERPASS_URLS:
            data = _query_overpass(url, query)
            if data is not None:
                return data
        if attempt < 2:
            time.sleep(10 * (attempt + 1))

    print("All Overpass endpoints failed for this tile")
    return None


def _query_overpass(url, query):
    """Return parsed JSON from one endpoint, or None if it failed in any way."""
    try:
        res = requests.post(
            url,
            data={"data": query},
            headers=OVERPASS_HEADERS,
            timeout=(10, 180),
        )
    except requests.RequestException as e:
        print(f"{url}: request failed: {e}")
        return None

    if res.status_code != 200:
        print(f"{url}: HTTP {res.status_code}")
        return None

    try:
        data = res.json()
    except ValueError:
        # Overpass reports server errors as an HTML page with HTTP 200
        match = re.search(r"runtime error[^<]*", res.text)
        reason = match.group(0).strip() if match else res.text[:200]
        print(f"{url}: no JSON returned ({reason})")
        return None

    remark = data.get("remark")
    if remark and "error" in remark.lower():
        print(f"{url}: {remark}")
        return None

    return data


def get_ski_areas():
    all_data = []

    tiles = generate_tiles(45.5, 5.5, 55.2, 17.5, step=4.0)

    for tile in tiles:
        print("Fetching:", tile)
        
        try:
            data = fetch_tile(*tile)
            if data:
                all_data.extend(data.get("elements", []))
        except Exception as e:
            print("Error:", e)

        time.sleep(1)

    unique = {}

    for el in all_data:
        unique[f"{el['type']}/{el['id']}"] = el

    return list(unique.values())

def update_slopes():
    slopes = get_ski_areas()
    print(f"Fetched {len(slopes)} unique slopes")
    db = next(get_db())
    for slope in slopes:
        if slope["type"] != "way":
            continue

        geom = slope.get("geometry", [])
        center = slope.get("center", {})

        if geom:
            latitudes = [point["lat"] for point in geom]
            longitudes = [point["lon"] for point in geom]
            latitude = sum(latitudes) / len(latitudes)
            longitude = sum(longitudes) / len(longitudes)
        elif center:
            latitude = center.get("lat")
            longitude = center.get("lon")
        else:
            continue

        slope_name = slope.get("tags", {}).get("name", "Unbekanntes Skigebiet")
        stmt = insert(Slope).values(
            osm_id=slope["id"],
            name=slope_name,
            difficulty=slope.get("tags", {}).get("piste:difficulty", "unknown"),
            latitude=latitude,
            longitude=longitude,
        )
        stmt = stmt.on_conflict_do_nothing(index_elements=["osm_id"])
        result = db.execute(stmt)
        if result.rowcount:
            print(f"Added slope: {slope_name}")
    db.commit()

def run_importer():
    while True:
        print("Job started")
        try:
            update_slopes()
        except Exception as e:
            print("Import failed:", e)
        sleep_until(hour=3)
