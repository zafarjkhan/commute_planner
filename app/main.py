from __future__ import annotations

import csv
import io
import threading
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.templating import Jinja2Templates
from google.transit import gtfs_realtime_pb2


BRISBANE_TZ = ZoneInfo("Australia/Brisbane")

GTFS_STATIC_URL = "https://gtfsrt.api.translink.com.au/GTFS/SEQ_GTFS.zip"
GTFS_RT_RAIL_URL = "https://gtfsrt.api.translink.com.au/api/realtime/SEQ/TripUpdates/Rail"
GTFS_RT_RAIL_VP_URL = (
    "https://gtfsrt.api.translink.com.au/api/realtime/SEQ/VehiclePositions/Rail"
)

DATA_DIR = Path("data")
STATIC_ZIP = DATA_DIR / "SEQ_GTFS.zip"


@dataclass
class TripMeta:
    trip_id: str
    route_id: str
    headsign: str
    central_stop_id: str
    central_stop_name: str
    scheduled_arrival: str
    altandi_stop_id: str
    altandi_stop_name: str
    scheduled_altandi_arrival: str
    central_to_altandi_offset_seconds: int | None


class ArrivalsStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ready = False
        self._error: str | None = None
        self._trips: dict[str, TripMeta] = {}
        self._central_stop_ids: set[str] = set()
        self._last_refresh: datetime | None = None
        self._session = requests.Session()

    def bootstrap(self) -> None:
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            self._download_static_if_needed()
            trips, central_ids = self._build_trip_index()
            with self._lock:
                self._trips = trips
                self._central_stop_ids = central_ids
                self._ready = True
                self._error = None
        except Exception as exc:  # pragma: no cover
            with self._lock:
                self._error = f"Failed to bootstrap data: {exc}"

    def _download_static_if_needed(self) -> None:
        if STATIC_ZIP.exists() and STATIC_ZIP.stat().st_size > 1024:
            return

        response = self._session.get(GTFS_STATIC_URL, timeout=60)
        response.raise_for_status()
        STATIC_ZIP.write_bytes(response.content)

    @staticmethod
    def _normalize(text: str) -> str:
        return " ".join(text.lower().split())

    def _build_trip_index(self) -> tuple[dict[str, TripMeta], set[str]]:
        with zipfile.ZipFile(STATIC_ZIP, "r") as zf:
            stops = self._read_csv_from_zip(zf, "stops.txt")
            trips_rows = self._read_csv_from_zip(zf, "trips.txt")
            stop_times_rows = self._read_csv_from_zip(zf, "stop_times.txt")

        central_ids: set[str] = set()
        altandi_ids: set[str] = set()
        stop_id_to_name: dict[str, str] = {}

        for row in stops:
            stop_id = row["stop_id"]
            stop_name = row.get("stop_name", "")
            stop_id_to_name[stop_id] = stop_name
            normalized = self._normalize(stop_name)

            if normalized.startswith("central station"):
                central_ids.add(stop_id)
            if normalized.startswith("altandi station"):
                altandi_ids.add(stop_id)

        if not central_ids:
            raise RuntimeError("Could not resolve Central station stop IDs from GTFS")
        if not altandi_ids:
            raise RuntimeError("Could not resolve Altandi stop IDs from GTFS")

        trips_by_id: dict[str, dict[str, str]] = {
            row["trip_id"]: row for row in trips_rows
        }

        central_seq: dict[str, tuple[int, str, str]] = {}
        altandi_seq: dict[str, tuple[int, str, str]] = {}

        for row in stop_times_rows:
            trip_id = row["trip_id"]
            stop_id = row["stop_id"]
            try:
                seq = int(row["stop_sequence"])
            except ValueError:
                continue

            if stop_id in central_ids:
                existing = central_seq.get(trip_id)
                if existing is None or seq < existing[0]:
                    central_seq[trip_id] = (
                        seq,
                        stop_id,
                        row.get("arrival_time", ""),
                    )
            elif stop_id in altandi_ids:
                existing_altandi = altandi_seq.get(trip_id)
                if existing_altandi is None or seq < existing_altandi[0]:
                    altandi_seq[trip_id] = (
                        seq,
                        stop_id,
                        row.get("arrival_time", ""),
                    )

        valid_trips: dict[str, TripMeta] = {}
        for trip_id, (cseq, cstop_id, carrival) in central_seq.items():
            altandi_stop = altandi_seq.get(trip_id)
            if altandi_stop is None:
                continue

            aseq, astop_id, aarrival = altandi_stop
            if aseq <= cseq:
                continue

            trip_row = trips_by_id.get(trip_id)
            if not trip_row:
                continue

            headsign = trip_row.get("trip_headsign", "")
            route_id = trip_row.get("route_id", "")
            offset_seconds = self._seconds_between_gtfs_times(carrival, aarrival)
            valid_trips[trip_id] = TripMeta(
                trip_id=trip_id,
                route_id=route_id,
                headsign=headsign,
                central_stop_id=cstop_id,
                central_stop_name=stop_id_to_name.get(cstop_id, cstop_id),
                scheduled_arrival=carrival,
                altandi_stop_id=astop_id,
                altandi_stop_name=stop_id_to_name.get(astop_id, astop_id),
                scheduled_altandi_arrival=aarrival,
                central_to_altandi_offset_seconds=offset_seconds,
            )

        if not valid_trips:
            raise RuntimeError(
                "No matching trips found where Central appears before Altandi"
            )

        central_ids_from_trips = {t.central_stop_id for t in valid_trips.values()}
        return valid_trips, central_ids_from_trips

    @staticmethod
    def _read_csv_from_zip(zf: zipfile.ZipFile, member: str) -> list[dict[str, str]]:
        with zf.open(member, "r") as f:
            text = io.TextIOWrapper(f, encoding="utf-8-sig", newline="")
            return list(csv.DictReader(text))

    @staticmethod
    def _gtfs_time_to_seconds(value: str) -> int | None:
        parts = value.split(":")
        if len(parts) != 3:
            return None
        try:
            hours = int(parts[0])
            minutes = int(parts[1])
            seconds = int(parts[2])
        except ValueError:
            return None
        if minutes < 0 or minutes > 59 or seconds < 0 or seconds > 59 or hours < 0:
            return None
        return hours * 3600 + minutes * 60 + seconds

    def _seconds_between_gtfs_times(self, start: str, end: str) -> int | None:
        start_s = self._gtfs_time_to_seconds(start)
        end_s = self._gtfs_time_to_seconds(end)
        if start_s is None or end_s is None:
            return None
        if end_s < start_s:
            return None
        return end_s - start_s

    def get_arrivals(self, limit: int = 3) -> dict[str, object]:
        with self._lock:
            if not self._ready:
                return {
                    "ok": False,
                    "error": self._error or "Service still initializing",
                    "arrivals": [],
                }
            trip_index = dict(self._trips)

        now_epoch = int(time.time())
        feed = gtfs_realtime_pb2.FeedMessage()
        resp = self._session.get(GTFS_RT_RAIL_URL, timeout=30)
        resp.raise_for_status()
        feed.ParseFromString(resp.content)

        vp_feed = gtfs_realtime_pb2.FeedMessage()
        vp_resp = self._session.get(GTFS_RT_RAIL_VP_URL, timeout=30)
        vp_resp.raise_for_status()
        vp_feed.ParseFromString(vp_resp.content)

        positions_by_trip: dict[str, dict[str, float | int | None]] = {}
        for entity in vp_feed.entity:
            if not entity.HasField("vehicle"):
                continue

            vehicle = entity.vehicle
            if not vehicle.trip.trip_id:
                continue
            if not vehicle.HasField("position"):
                continue

            lat = float(vehicle.position.latitude)
            lon = float(vehicle.position.longitude)
            bearing = (
                float(vehicle.position.bearing)
                if vehicle.position.HasField("bearing")
                else None
            )
            timestamp = int(vehicle.timestamp) if vehicle.timestamp else None

            positions_by_trip[vehicle.trip.trip_id] = {
                "lat": lat,
                "lon": lon,
                "bearing": bearing,
                "timestamp": timestamp,
            }

        candidates: list[dict[str, object]] = []
        for entity in feed.entity:
            if not entity.HasField("trip_update"):
                continue

            update = entity.trip_update
            trip_id = update.trip.trip_id
            meta = trip_index.get(trip_id)
            if meta is None:
                continue

            for stu in update.stop_time_update:
                if stu.stop_id not in self._central_stop_ids:
                    continue

                epoch = 0
                if stu.HasField("arrival") and stu.arrival.time:
                    epoch = stu.arrival.time
                elif stu.HasField("departure") and stu.departure.time:
                    epoch = stu.departure.time

                if epoch <= now_epoch:
                    continue

                eta_dt = datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone(
                    BRISBANE_TZ
                )
                mins = int((epoch - now_epoch) / 60)
                vehicle_position = positions_by_trip.get(trip_id)
                position_age_seconds: int | None = None
                if vehicle_position is not None and vehicle_position["timestamp"] is not None:
                    position_age_seconds = now_epoch - int(vehicle_position["timestamp"])

                altandi_epoch: int | None = None
                for downstream in update.stop_time_update:
                    if downstream.stop_id != meta.altandi_stop_id:
                        continue
                    if downstream.HasField("arrival") and downstream.arrival.time:
                        altandi_epoch = int(downstream.arrival.time)
                    elif downstream.HasField("departure") and downstream.departure.time:
                        altandi_epoch = int(downstream.departure.time)
                    break

                if (
                    altandi_epoch is None
                    and meta.central_to_altandi_offset_seconds is not None
                ):
                    altandi_epoch = epoch + meta.central_to_altandi_offset_seconds

                altandi_eta = None
                if altandi_epoch is not None:
                    altandi_eta = datetime.fromtimestamp(
                        altandi_epoch, tz=timezone.utc
                    ).astimezone(BRISBANE_TZ)

                candidates.append(
                    {
                        "trip_id": trip_id,
                        "route_id": meta.route_id,
                        "headsign": meta.headsign,
                        "central_stop": meta.central_stop_name,
                        "platform_stop_id": stu.stop_id,
                        "scheduled_arrival": meta.scheduled_arrival,
                        "realtime_arrival": eta_dt.strftime("%H:%M:%S"),
                        "altandi_stop": meta.altandi_stop_name,
                        "altandi_estimated_arrival": (
                            altandi_eta.strftime("%H:%M:%S") if altandi_eta else None
                        ),
                        "minutes": mins,
                        "vehicle_position": vehicle_position,
                        "position_age_seconds": position_age_seconds,
                    }
                )
                break

        def sort_key(item: dict[str, object]) -> int:
            value = item.get("minutes")
            return value if isinstance(value, int) else 999999

        candidates.sort(key=sort_key)
        top = candidates[:limit]

        self._last_refresh = datetime.now(tz=BRISBANE_TZ)
        return {
            "ok": True,
            "generated_at": self._last_refresh.isoformat(),
            "arrivals": top,
        }


app = FastAPI(title="Central to Gold Coast Arrivals")
templates = Jinja2Templates(directory="templates")
store = ArrivalsStore()


@app.on_event("startup")
def startup() -> None:
    store.bootstrap()


@app.get("/")
def index(request: Request):
    return templates.TemplateResponse("index.html", {"request": request})


@app.get("/api/arrivals")
def arrivals():
    try:
        payload = store.get_arrivals(limit=3)
        return JSONResponse(payload)
    except Exception as exc:  # pragma: no cover
        return JSONResponse({"ok": False, "error": str(exc), "arrivals": []}, 500)
