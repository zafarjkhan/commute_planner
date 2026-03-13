# Central Station Train Arrivals (Python)

This web app shows the next 3 upcoming **rail** arrivals at **Central Station, Brisbane** where the trip continues to **Altandi** (i.e., toward the Gold Coast/Beenleigh corridor).

It uses:

- Translink GTFS static feed: `https://gtfsrt.api.translink.com.au/GTFS/SEQ_GTFS.zip`
- Translink GTFS-RT rail Trip Updates: `https://gtfsrt.api.translink.com.au/api/realtime/SEQ/TripUpdates/Rail`
- Translink GTFS-RT rail Vehicle Positions: `https://gtfsrt.api.translink.com.au/api/realtime/SEQ/VehiclePositions/Rail`

No API key is required.

Optional Google traffic provider:

- `TRAFFIC_PROVIDER=osrm` (default) or `TRAFFIC_PROVIDER=google`
- `GOOGLE_MAPS_API_KEY=...` (required when using `google`)

The web UI refreshes train arrivals every 30 seconds and traffic every 10 minutes.

## Run locally

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Then open: `http://127.0.0.1:8000`

## Run with Docker

Build image:

```bash
docker build -t commute-dashboard:latest .
```

Run container:

```bash
docker run --rm -p 8000:8000 commute-dashboard:latest
```

Then open: `http://127.0.0.1:8000`

Or run with Docker Compose:

```bash
docker compose up --build
```

Then open: `http://127.0.0.1:8000`

## API

- `GET /api/arrivals`
- `GET /api/traffic`

### Google traffic setup (optional)

If you want Google live traffic estimates (`duration_in_traffic`):

1. Enable **Directions API** in Google Maps Platform
2. Create an API key and restrict it to your app/server IP where possible
3. Set env vars before starting the app:

```bash
export TRAFFIC_PROVIDER=google
export GOOGLE_MAPS_API_KEY="your_key_here"
```

Without these vars, the app uses OSRM routing by default.

Example response:

```json
{
  "ok": true,
  "generated_at": "2026-03-13T12:00:00+10:00",
  "arrivals": [
    {
      "trip_id": "...",
      "route_id": "...",
      "headsign": "Varsity Lakes station",
      "central_stop": "Central station, platform 4",
      "platform_stop_id": "600003",
      "scheduled_arrival": "12:03:00",
      "realtime_arrival": "12:05:21",
      "altandi_stop": "Altandi station, platform 1",
      "altandi_estimated_arrival": "12:35:00",
      "minutes": 5,
      "vehicle_position": {
        "lat": -27.465,
        "lon": 153.026,
        "bearing": 181.4,
        "timestamp": 1773367501
      },
      "position_age_seconds": 43
    }
  ]
}
```

## Notes

- Static GTFS data is downloaded into `data/SEQ_GTFS.zip` on first startup.
- Filtering is based on trips where stop sequence has `Central` before `Altandi`.
- A train may have no `vehicle_position` if no current position is published for that trip.
- `altandi_estimated_arrival` uses realtime downstream stop updates when available, otherwise a schedule-based offset estimate.
- Traffic card uses routing data for Altandi station to Calamvale Marketplace and infers `traffic_status` from route speed.
- Traffic responses are cached server-side for 10 minutes to reduce API calls and cost.
