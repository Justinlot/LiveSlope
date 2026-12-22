import os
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
    [out:json][timeout:25];
    (
    way["piste:type"="downhill"]({s},{w},{n},{e});
    way["aerialway"]({s},{w},{n},{e});
    );
    out geom;
    """

    res = None
    for attempt in range(3):
        for url in OVERPASS_URLS:
            try:
                res = requests.post(
                    url,
                    data={"data": query},
                    headers=OVERPASS_HEADERS,
                    timeout=(10, 60),
                )
            except requests.RequestException as e:
                print(f"Request to {url} failed: {e}")
                res = None
                continue
            if res.status_code == 200:
                break
            print(f"{url} returned HTTP {res.status_code}")
        if res is not None and res.status_code == 200:
            break
        time.sleep(5 * (attempt + 1))

    if res is None:
        print("All Overpass endpoints unreachable")
        return None

    if res.status_code != 200:
        print("HTTP Error:", res.status_code)
        print(res.text[:300])
        return None

    if not res.text.strip():
        print("Empty response")
        return None

    try:
        return res.json()
    except Exception:
        print("Invalid JSON:")
        print(res.text[:300])
        return None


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
