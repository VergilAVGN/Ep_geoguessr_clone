# EarthGuessr

> A satellite-image geolocation game inspired by GeoGuessr, built with FastAPI, Jinja2, Leaflet, and NASA imagery.

[![Python](https://img.shields.io/badge/Python-3.12+-3776AB?style=flat&logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-009688?style=flat&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Leaflet](https://img.shields.io/badge/Leaflet.js-199900?style=flat&logo=leaflet&logoColor=white)](https://leafletjs.com/)
[![Docker](https://img.shields.io/badge/Docker-ready-2496ED?style=flat&logo=docker&logoColor=white)](https://www.docker.com/)

🇵🇱 [Polska wersja](README_pl.md)

EarthGuessr asks the player to identify a location from a real satellite image. The current playable mode, **Orbit Game**, uses NASA GIBS imagery and runs as a five-round session with an interactive world map, score calculation, and a final results view.

## Features

- Random land imagery from NASA GIBS WMS: MODIS Terra, MODIS Aqua, and VIIRS SNPP layers.
- Five-round Orbit Game with distance-based scoring.
- Leaflet and OpenStreetMap guessing map with one marker per round.
- Two optional, independently configurable hints:
  - **Circle Hint** — a 3,000 km area on the map.
  - **Scan** — terminal-style satellite and geographic metadata.
- Scan metadata: satellite, acquisition date, continent, ESA WorldCover surface class, elevation, approximate distance to coast, and hemisphere.
- NASA acquisition dates are resolved through the Earthdata CMR Atom XML API before requesting the image from GIBS WMS.
- Final results overlay with every guess, correct position, distance, score, and star rating.
- Redis caching for elevation and land-cover provider responses, with a six-hour TTL.
- Background preparation of the remaining Orbit rounds; round metadata is stored in Redis and JPEG files in a named Docker volume.
- Docker Compose services for the Nginx frontend, FastAPI backend, and Redis, with health checks.

## Technology

| Area | Tools |
| --- | --- |
| Backend | Python 3.12, FastAPI, Pydantic, Uvicorn |
| Frontend | Jinja2, vanilla JavaScript, custom CSS |
| Maps | Leaflet, OpenStreetMap |
| Satellite imagery | NASA GIBS WMS |
| Geographic data | Open-Meteo, Nominatim, ESA WorldCover, global-land-mask |
| Image handling | Pillow, Rasterio |
| Deployment | Nginx, Docker Compose, Redis, Redis Commander |

## Quick start

### Docker

```bash
docker compose up --build
```

Open [http://localhost:8000](http://localhost:8000).

Open Redis Commander at [http://localhost:8081](http://localhost:8081). It is preconfigured to connect to the Compose Redis service.

Stop the application with:

```bash
docker compose down
```

The named image-cache volume is kept when containers are stopped. Remove it with `docker compose down -v`.

### Local Python setup

Requires Python 3.12 or newer.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Open [http://localhost:8000](http://localhost:8000).

For provider caching and background round preparation in a local Python run, set `REDIS_URL` to a running Redis instance. Without Redis, provider calls run uncached and missing rounds are fetched on demand.

## How Orbit Game works

1. The server selects a random point on land and chooses one satellite layer.
2. It queries the NASA Earthdata CMR API for the latest acquisition date using an Atom XML response, then requests the image from NASA GIBS WMS for that date.
   After the first round starts, the backend prepares the remaining four rounds sequentially in the background. Redis holds per-game round metadata and image references; JPEG files are stored in the shared named volume. If a round is not ready when requested, the backend waits briefly and then fetches it on demand.
3. The player places a marker on the world map and submits a guess.
4. The backend calculates the distance to the correct position and awards points.
5. After five rounds, the game displays a detailed results overlay.

The maximum session score is **25,000 points**.

| Distance from correct location | Score |
| --- | ---: |
| Under 100 km | 5,000 |
| Under 500 km | 3,000 |
| Under 2,000 km | 1,000 |
| 2,000 km or more | 0 |

## Hints

The Settings page controls the hint types independently. A player can enable the circle, Scan, both, or neither.

Each hint can be used once per round and becomes available again in the next round.

The Scan panel intentionally does not expose the answer coordinates. It shows contextual metadata instead.

## API

| Endpoint | Description |
| --- | --- |
| `GET /api/orbit/random` | Fetch a random satellite image and its metadata. Pass `game_id` to consume a prepared round. |
| `POST /api/orbit/start` | Start or continue an Orbit Game round. |
| `POST /api/orbit/guess` | Submit a coordinate guess. |
| `GET /api/orbit/hint/{id}` | Get the Circle Hint. |
| `GET /api/orbit/hint/{id}/data` | Run the geographic Scan. |
| `GET /api/orbit/{id}/results` | Get final results after round five. |
| `GET /api/settings` | Read game settings. |
| `PUT /api/settings` | Update game settings. |

Interactive API documentation is available at [http://localhost:8000/docs](http://localhost:8000/docs) after starting the app.

## Project structure

```text
app/
├── routers/                 # FastAPI endpoints
├── schemas/                 # Pydantic request and response models
├── services/
│   ├── nasa_service.py      # NASA GIBS imagery requests
│   ├── hints_orbit_service.py
│   ├── geo_metadata_service.py
│   └── geo/                 # elevation, coast, continent, and land-cover providers
├── static/                  # CSS and JavaScript
└── templates/               # Jinja2 pages and partials
frontend/                     # Nginx image and reverse-proxy configuration
tests/                       # API and hint unit tests
```

The Compose network publishes the Nginx frontend on port 8000 and Redis Commander on port 8081. The Redis server itself is internal-only and uses a 256 MiB memory limit with `volatile-lru`; provider cache entries and prepared-round keys expire after six hours. The versioned geo-cache namespace should be bumped when provider or hint logic changes. JPEG files older than six hours are removed hourly.

## Screenshots

| Home screen | Orbit Game |
| --- | --- |
| ![EarthGuessr home screen](app/docs/screenshot/Main.png) | ![Orbit Game round](app/docs/screenshot/orbit-rounds.png) |

| Circle Hint | Geographic Scan |
| --- | --- |
| ![Circle Hint on the map](app/docs/screenshot/orbit-circle-hint.png) | ![Terminal-style geographic Scan](app/docs/screenshot/orbit-scan.png) |

![Final results with all rounds on a map](app/docs/screenshot/orbit-results.png)

## Testing

```bash
python -m pytest tests/ -q
```

## Notes

- NASA Earthdata CMR, NASA GIBS, OpenStreetMap, Open-Meteo, Nominatim, and ESA WorldCover require network access.
- ESA WorldCover is a land-cover product. Its `Bare / sparse vegetation / Desert` class is not a real-time observation for the date of a satellite image.

## Author

Rostyslav Chabanets · Portfolio project · 2026

For more detailed launch instructions, see [Launch_README_eng.md](Launch_README_eng.md).
