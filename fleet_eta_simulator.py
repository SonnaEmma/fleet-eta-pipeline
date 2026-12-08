"""
Fleet ETA Simulator — File & IoT Hub Streaming
================================================

Phase 1+2 for the Real-Time Fleet ETA Prediction project.

Two modes:
  --mode file     (default) Generate a full day of synthetic telemetry and
                   write it to disk (telemetry.jsonl, training_labels.csv,
                   journey_summary.csv). Used to build the historical
                   training dataset for the Model Training Workflow.

  --mode iothub    Generate the same simulated day, then STREAM the
                   telemetry events to Azure IoT Hub in near-real time,
                   compressed so the whole simulated day fits into a
                   configurable real-world duration (default: 15 minutes).
                   Ground-truth labels are NOT streamed (a real fleet
                   wouldn't know the future arrival time either) — they are
                   only written to disk for later offline model evaluation.

Device setup (manual, via Azure Portal):
  1. Create an IoT Hub.
  2. Under "Devices", manually register one device per simulated vehicle,
     named exactly like the vehicle IDs this script produces: VAN_001 ... VAN_040.
  3. Copy each device's "Primary Connection String".
  4. Run this script once in --mode iothub with no connections file present —
     it will auto-generate a template "device_connections.json" listing all
     required vehicle IDs with empty values. Paste the connection strings in,
     save, and run again.
  5. Keep "device_connections.json" OUT of version control (add to .gitignore) —
     it contains secrets.

Run:
  python fleet_eta_simulator.py --mode file --vehicles 40 --seed 42
  python fleet_eta_simulator.py --mode iothub --vehicles 40 --seed 42 --target-minutes 15
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import math
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ===========================================================================
# SIMULATION PARAMETERS
# ===========================================================================

# Mannheim-area depot; coordinates are illustrative.
DEPOT_LAT = 49.4730
DEPOT_LON = 8.4237
SIM_START = datetime(2026, 11, 2, 5, 0, 0, tzinfo=timezone.utc)  # 05:00 UTC ~ 06:00 CET

DEFAULT_VEHICLES = 40
MIN_TRIP_KM = 4.0
MAX_TRIP_KM = 25.0
STATUS_INTERVAL_MIN = 1
BASE_SPEED_KMH = 38.0

# Departures are spread across this window (minutes) to create varied
# traffic conditions (rush hour vs. off-peak) across the fleet.
DEPARTURE_WINDOW_HOURS = 12

# Road-network distance is typically longer than straight-line distance.
ROUTE_FACTOR_MIN = 1.15
ROUTE_FACTOR_MAX = 1.45

# Local UTC offset used for rush-hour detection (CET = UTC+1 in winter).
# Avoids a hard dependency on the external 'tzdata' package on Windows.
LOCAL_UTC_OFFSET_HOURS = 1
RUSH_HOUR_SPEED_FACTOR = 0.72

# Random traffic jam (independent of rush hour, e.g. accident elsewhere).
TRAFFIC_JAM_PROBABILITY_PER_MINUTE = 0.010
MIN_JAM_MINUTES = 3
MAX_JAM_MINUTES = 10
JAM_SPEED_FACTOR = 0.50

# On weekends, commuter rush-hour congestion is much lighter; dampen its effect.
WEEKEND_RUSH_HOUR_DAMPENING = 0.6  # 0 = no slowdown at all on weekends, 1 = same as weekdays

# Random unexpected stop (e.g. delivery, break, parked waiting).
STOP_PROBABILITY_PER_MINUTE = 0.008
MIN_STOP_MINUTES = 1
MAX_STOP_MINUTES = 3

# Random incident (more severe, e.g. breakdown, accident involving the van).
INCIDENT_PROBABILITY_PER_MINUTE = 0.012
MIN_INCIDENT_MINUTES = 2
MAX_INCIDENT_MINUTES = 6
INCIDENT_SPEED_FACTOR = 0.35

OUTPUT_DIR = Path("fleet_eta_output")

# ===========================================================================
# IOT HUB STREAMING PARAMETERS  (only used with --mode iothub)
# ===========================================================================

DEVICE_CONNECTIONS_FILE = "device_connections.json"

# Target real-world duration (minutes) for streaming one full simulated day.
DEFAULT_TARGET_REAL_MINUTES = 15.0

# Fraction of each compressed sim-minute "slot" used for random jitter, to
# keep messages spread out but never overlap into the next slot.
JITTER_FRACTION = 0.8


# ===========================================================================
# Utility functions
# ===========================================================================

def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two WGS-84 coordinates."""
    radius_km = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * radius_km * math.asin(math.sqrt(min(1.0, a)))


def random_destination(rng: random.Random) -> tuple[float, float]:
    """Generate a destination within a ring around the depot."""
    radius_km = rng.uniform(MIN_TRIP_KM, MAX_TRIP_KM)
    angle = rng.uniform(0, 2 * math.pi)
    lat = DEPOT_LAT + (radius_km * math.cos(angle) / 111.0)
    lon = DEPOT_LON + (radius_km * math.sin(angle) / (111.0 * math.cos(math.radians(DEPOT_LAT))))
    return round(lat, 6), round(lon, 6)


def iso_utc(value: datetime) -> str:
    """Return an ISO-8601 UTC timestamp with a Z suffix."""
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso_utc(value: str) -> datetime:
    """Parse the Z-suffixed ISO timestamps produced by iso_utc()."""
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def is_rush_hour(moment_utc: datetime) -> bool:
    """Check rush-hour status using a fixed local UTC offset (no tzdata dependency)."""
    local_hour = (moment_utc.hour + LOCAL_UTC_OFFSET_HOURS) % 24
    return 7 <= local_hour <= 9 or 16 <= local_hour <= 18


def rush_hour_speed_factor(in_rush_hour: bool, is_weekend: bool) -> float:
    """Return the speed multiplier for the current rush-hour/weekend context."""
    if not in_rush_hour:
        return 1.0
    if is_weekend:
        return 1.0 - (1.0 - RUSH_HOUR_SPEED_FACTOR) * WEEKEND_RUSH_HOUR_DAMPENING
    return RUSH_HOUR_SPEED_FACTOR


# ===========================================================================
# Vehicle trip simulation
# ===========================================================================

def simulate_vehicle(vehicle_number: int, rng: random.Random, sim_start: datetime) -> tuple[list[dict], list[dict], dict]:
    vehicle_id = f"VAN_{vehicle_number:03d}"
    destination_lat, destination_lon = random_destination(rng)
    straight_line_km = haversine_km(DEPOT_LAT, DEPOT_LON, destination_lat, destination_lon)

    route_factor = rng.uniform(ROUTE_FACTOR_MIN, ROUTE_FACTOR_MAX)
    trip_distance = straight_line_km * route_factor

    departure = sim_start + timedelta(minutes=rng.randint(0, DEPARTURE_WINDOW_HOURS * 60))
    is_weekend_trip = departure.weekday() >= 5  # Saturday=5, Sunday=6
    trip_id = f"{vehicle_id}_T{departure.strftime('%Y%m%d%H%M')}"

    planned_duration_min = max(1, round((trip_distance / BASE_SPEED_KMH) * 60))
    planned_eta = departure + timedelta(minutes=planned_duration_min)

    lat, lon = DEPOT_LAT, DEPOT_LON
    distance_travelled = 0.0
    elapsed_min = 0
    incident_remaining = 0
    stop_remaining = 0
    jam_remaining = 0
    events: list[dict] = []
    labels: list[dict] = []

    while distance_travelled < trip_distance:
        event_time = departure + timedelta(minutes=elapsed_min)
        in_rush_hour = is_rush_hour(event_time)

        if incident_remaining == 0 and stop_remaining == 0 and jam_remaining == 0:
            if rng.random() < INCIDENT_PROBABILITY_PER_MINUTE:
                incident_remaining = rng.randint(MIN_INCIDENT_MINUTES, MAX_INCIDENT_MINUTES)
            elif rng.random() < STOP_PROBABILITY_PER_MINUTE:
                stop_remaining = rng.randint(MIN_STOP_MINUTES, MAX_STOP_MINUTES)
            elif rng.random() < TRAFFIC_JAM_PROBABILITY_PER_MINUTE:
                jam_remaining = rng.randint(MIN_JAM_MINUTES, MAX_JAM_MINUTES)

        if stop_remaining > 0:
            speed = 0.0
            status = "unexpected_stop"
            traffic_level = "unknown"
            stop_remaining -= 1
        elif incident_remaining > 0:
            speed_factor = rush_hour_speed_factor(in_rush_hour, is_weekend_trip)
            speed_factor *= INCIDENT_SPEED_FACTOR
            speed = max(5.0, rng.gauss(BASE_SPEED_KMH * speed_factor, 3.0))
            status = "incident"
            traffic_level = "incident"
            incident_remaining -= 1
        elif jam_remaining > 0:
            speed_factor = rush_hour_speed_factor(in_rush_hour, is_weekend_trip)
            speed_factor *= JAM_SPEED_FACTOR
            speed = max(5.0, rng.gauss(BASE_SPEED_KMH * speed_factor, 3.5))
            status = "traffic_jam"
            traffic_level = "jam"
            jam_remaining -= 1
        else:
            speed_factor = rush_hour_speed_factor(in_rush_hour, is_weekend_trip)
            speed = max(8.0, rng.gauss(BASE_SPEED_KMH * speed_factor, 4.0))
            status = "driving"
            traffic_level = "heavy" if in_rush_hour else "normal"

        step_km = min(speed * STATUS_INTERVAL_MIN / 60.0, trip_distance - distance_travelled)
        distance_travelled += step_km
        progress = min(distance_travelled / trip_distance, 1.0)
        lat = DEPOT_LAT + (destination_lat - DEPOT_LAT) * progress
        lon = DEPOT_LON + (destination_lon - DEPOT_LON) * progress
        remaining_km = max(0.0, trip_distance - distance_travelled)

        observed_time = event_time + timedelta(minutes=STATUS_INTERVAL_MIN)
        event_id = f"{trip_id}_{elapsed_min + 1:04d}"

        event = {
            "event_id": event_id,
            "trip_id": trip_id,
            "vehicle_id": vehicle_id,
            "timestamp": iso_utc(observed_time),
            "latitude": round(lat, 6),
            "longitude": round(lon, 6),
            "speed_kmh": round(speed, 1),
            "distance_travelled_km": round(distance_travelled, 3),
            "remaining_route_distance_km": round(remaining_km, 3),
            "traffic_level": traffic_level,
            "incident_active": bool(incident_remaining > 0 or status == "incident"),
            "status": "arrived" if remaining_km <= 0 else status,
            "planned_eta": iso_utc(planned_eta),
            "destination_latitude": round(destination_lat, 6),
            "destination_longitude": round(destination_lon, 6),
            "day_of_week": departure.weekday(),  # 0 = Monday ... 6 = Sunday
            "is_weekend": is_weekend_trip,
        }
        events.append(event)

        elapsed_min += STATUS_INTERVAL_MIN
        if elapsed_min > 24 * 60:
            raise RuntimeError(f"{vehicle_id} exceeded the 24-hour simulation limit.")

    actual_arrival = departure + timedelta(minutes=elapsed_min)
    actual_delay_min = (actual_arrival - planned_eta).total_seconds() / 60.0

    for event in events:
        event_time = parse_iso_utc(event["timestamp"])
        remaining_time = max(0.0, (actual_arrival - event_time).total_seconds() / 60.0)
        labels.append({
            "event_id": event["event_id"],
            "trip_id": trip_id,
            "vehicle_id": vehicle_id,
            "actual_arrival_time": iso_utc(actual_arrival),
            "actual_remaining_travel_time_min": round(remaining_time, 2),
            "actual_journey_delay_min": round(actual_delay_min, 2),
        })

    summary = {
        "trip_id": trip_id,
        "vehicle_id": vehicle_id,
        "departure_time": iso_utc(departure),
        "planned_eta": iso_utc(planned_eta),
        "actual_arrival_time": iso_utc(actual_arrival),
        "trip_distance_straight_line_km": round(straight_line_km, 3),
        "route_factor": round(route_factor, 3),
        "trip_distance_km": round(trip_distance, 3),
        "planned_duration_min": planned_duration_min,
        "actual_duration_min": elapsed_min,
        "actual_journey_delay_min": round(actual_delay_min, 2),
        "event_count": len(events),
        "day_of_week": departure.weekday(),
        "is_weekend": is_weekend_trip,
    }
    return events, labels, summary


def generate_training_dataset(
    num_days: int,
    vehicles_per_day: int,
    base_seed: int,
    start_date: datetime,) -> tuple[list[dict], list[dict], list[dict]]:
    """
    Simulate `num_days` consecutive days of fleet operation.

    Each day uses a different seed (base_seed + day_index) so that
    destinations, departure times, and disruption events vary from day to
    day, giving the training dataset realistic variety instead of repeating
    the same single-day pattern.
    """
    all_events: list[dict] = []
    all_labels: list[dict] = []
    all_summaries: list[dict] = []

    for day_index in range(num_days):
        sim_start = start_date + timedelta(days=day_index)
        seed = base_seed + day_index
        events, labels, summaries = simulate_fleet(vehicles_per_day, seed, sim_start)

        sim_date_str = sim_start.date().isoformat()
        for row in events:
            row["sim_date"] = sim_date_str
        for row in labels:
            row["sim_date"] = sim_date_str
        for row in summaries:
            row["sim_date"] = sim_date_str

        all_events.extend(events)
        all_labels.extend(labels)
        all_summaries.extend(summaries)

        print(
            f"  Day {day_index + 1:>3}/{num_days}  "
            f"(date={sim_date_str}, seed={seed}): "
            f"{len(summaries)} trips, {len(events)} events"
        )

    all_events.sort(key=lambda row: row["timestamp"])
    return all_events, all_labels, all_summaries


def simulate_fleet(
    num_vehicles: int, seed: int, sim_start: datetime) -> tuple[list[dict], list[dict], list[dict]]:
    """Simulate the whole fleet for one day; returns (events, labels, summaries)."""
    rng = random.Random(seed)
    all_events: list[dict] = []
    all_labels: list[dict] = []
    summaries: list[dict] = []

    for i in range(1, num_vehicles + 1):
        events, labels, summary = simulate_vehicle(i, rng, sim_start)
        all_events.extend(events)
        all_labels.extend(labels)
        summaries.append(summary)

    all_events.sort(key=lambda row: row["timestamp"])
    return all_events, all_labels, summaries


# ===========================================================================
# File output  (--mode file)
# ===========================================================================

def write_output_files(
    events: list[dict], labels: list[dict], summaries: list[dict], output_dir: Path
) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)

    telemetry_path = output_dir / "telemetry.jsonl"
    with telemetry_path.open("w", encoding="utf-8") as f:
        for event in events:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")

    labels_path = output_dir / "training_labels.csv"
    with labels_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(labels[0].keys()))
        writer.writeheader()
        writer.writerows(labels)

    summary_path = output_dir / "journey_summary.csv"
    with summary_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(summaries[0].keys()))
        writer.writeheader()
        writer.writerows(summaries)

    total_distance = sum(row["trip_distance_km"] for row in summaries)
    print(f"Generated {len(summaries)} journeys and {len(events)} telemetry events.")
    print(f"Total simulated road distance: {total_distance:.1f} km")
    print(f"Telemetry: {telemetry_path.resolve()}")
    print(f"Training labels: {labels_path.resolve()}")
    print(f"Journey summary: {summary_path.resolve()}")
    print("\nSample journey summaries:")
    for row in summaries[:5]:
        print(
            f"  {row['vehicle_id']}: {row['trip_distance_km']:.1f} km "
            f"(straight-line {row['trip_distance_straight_line_km']:.1f} km, factor {row['route_factor']:.2f}), "
            f"planned={row['planned_duration_min']} min, "
            f"actual={row['actual_duration_min']} min, "
            f"delay={row['actual_journey_delay_min']:+.1f} min"
        )


# ===========================================================================
# IoT Hub streaming  (--mode iothub)
# ===========================================================================

def load_or_init_device_connections(path: Path, vehicle_ids: list[str]) -> dict[str, str]:
    """
    Load device connection strings from a local JSON file.

    If the file does not exist, create a template with one empty entry per
    vehicle ID and exit, prompting the user to fill it in after manually
    registering the devices in the Azure Portal.
    """
    if not path.exists():
        template = {vid: "" for vid in vehicle_ids}
        path.write_text(json.dumps(template, indent=2), encoding="utf-8")
        print(
            f"No '{path.name}' found — created a template with {len(vehicle_ids)} entries.\n"
            f"Open '{path.resolve()}', register each device in the Azure Portal "
            f"(IoT Hub > Devices), paste in the matching 'Primary Connection String' "
            f"for each vehicle ID, save, then re-run this command.\n"
            f"Remember to add '{path.name}' to .gitignore — it contains secrets."
        )
        sys.exit(1)

    connections: dict[str, str] = json.loads(path.read_text(encoding="utf-8"))
    missing = [vid for vid in vehicle_ids if not connections.get(vid)]
    if missing:
        print(
            f"WARNING: {len(missing)} vehicle(s) have no connection string set in "
            f"'{path.name}': {', '.join(missing[:5])}"
            + (", ..." if len(missing) > 5 else "")
            + "\nThose vehicles will be skipped during streaming."
        )
    return connections


async def _send_with_jitter(client, msg: dict, jitter_max_sec: float) -> None:
    """Sleep a random jitter (bounded to stay within this message's time slot), then send."""
    from azure.iot.device import Message  # optional dependency, imported lazily

    if jitter_max_sec > 0:
        await asyncio.sleep(random.uniform(0, jitter_max_sec))

    message = Message(json.dumps(msg))
    message.content_encoding = "utf-8"
    message.content_type = "application/json"
    await client.send_message(message)
    print(
        f"  [{datetime.now(timezone.utc).strftime('%H:%M:%S')}] "
        f"{msg['vehicle_id']}  sim={msg['timestamp']}  status={msg['status']}"
    )


async def run_iothub_stream(
    events: list[dict],
    connections: dict[str, str],
    target_real_minutes: float,
) -> None:
    """
    Stream telemetry events to Azure IoT Hub, compressed so that the full
    simulated day fits into roughly `target_real_minutes` of real time.

    The compression factor is derived automatically from the actual span of
    simulated minutes present in `events`, so changing simulation parameters
    (e.g. departure window, trip lengths) does not require manually
    recalculating anything.
    """
    try:
        from azure.iot.device.aio import IoTHubDeviceClient
    except ImportError:
        print(
            "ERROR: Package 'azure-iot-device' is not installed.\n"
            "       Install it with:  pip install azure-iot-device"
        )
        sys.exit(1)

    # Group events by integer simulated-minute offset from SIM_START.
    timeline: dict[int, list[dict]] = {}
    for event in events:
        ts = parse_iso_utc(event["timestamp"])
        offset = int((ts - SIM_START).total_seconds() // 60)
        timeline.setdefault(offset, []).append(event)

    if not timeline:
        print("No events to stream.")
        return

    total_sim_minutes = max(timeline) + 1
    seconds_per_sim_minute = (target_real_minutes * 60.0) / total_sim_minutes
    jitter_max_sec = seconds_per_sim_minute * JITTER_FRACTION

    print(
        f"Simulated span: {total_sim_minutes} minutes "
        f"({total_sim_minutes / 60:.1f} h) compressed into "
        f"{target_real_minutes:.1f} real minutes "
        f"(~{seconds_per_sim_minute:.3f} real sec per simulated minute)."
    )

    # Connect one client per vehicle that has a usable connection string.
    clients: dict[str, object] = {}
    for vehicle_id, conn_str in connections.items():
        if not conn_str:
            continue
        client = IoTHubDeviceClient.create_from_connection_string(conn_str)
        await client.connect()
        clients[vehicle_id] = client

    if not clients:
        print("ERROR: No valid IoT Hub connection strings configured. Exiting.")
        sys.exit(1)

    total_msgs = sum(1 for e in events if e["vehicle_id"] in clients)
    print(f"\nStreaming {total_msgs} messages for {len(clients)} connected vehicle(s). Press Ctrl+C to stop.\n")

    wall_start = datetime.now(timezone.utc)
    pending_tasks: list[asyncio.Task] = []

    try:
        for offset_min in sorted(timeline):
            target = wall_start + timedelta(seconds=offset_min * seconds_per_sim_minute)
            wait = (target - datetime.now(timezone.utc)).total_seconds()
            if wait > 0:
                await asyncio.sleep(wait)

            for msg in timeline[offset_min]:
                client = clients.get(msg["vehicle_id"])
                if client is None:
                    continue
                task = asyncio.create_task(_send_with_jitter(client, msg, jitter_max_sec))
                pending_tasks.append(task)

        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)

    except KeyboardInterrupt:
        print("\nInterrupted — cancelling pending sends ...")
        for t in pending_tasks:
            t.cancel()
    finally:
        for client in clients.values():
            await client.disconnect()
        print("All IoT Hub clients disconnected.")


# ===========================================================================
# Entry point
# ===========================================================================

def main() -> None:
    parser = argparse.ArgumentParser(description="Fleet ETA telemetry simulator & IoT Hub streamer.")
    parser.add_argument("--mode", choices=["file", "iothub"], default="file")
    parser.add_argument("--vehicles", type=int, default=DEFAULT_VEHICLES)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output-dir", default=str(OUTPUT_DIR))
    parser.add_argument(
        "--days", type=int, default=1,
        help="Number of consecutive days to simulate for training data (file mode only).",
    )
    parser.add_argument(
        "--start-date", default=SIM_START.date().isoformat(),
        help="First simulated day, format YYYY-MM-DD (file mode only). Subsequent days increment by 1.",
    )
    parser.add_argument(
        "--target-minutes", type=float, default=DEFAULT_TARGET_REAL_MINUTES,
        help="Real-world minutes to compress the whole simulated day into (iothub mode only).",
    )
    parser.add_argument(
        "--device-connections", default=DEVICE_CONNECTIONS_FILE,
        help="Path to the JSON file mapping vehicle_id -> IoT Hub device connection string.",
    )
    parser.add_argument(
        "--save-files", action="store_true",
        help="In iothub mode, also write telemetry/labels/summary to disk (useful for later training).",
    )
    args = parser.parse_args()

    if args.vehicles < 1:
        parser.error("--vehicles must be at least 1")
    if args.days < 1:
        parser.error("--days must be at least 1")

    if args.mode == "file":
        start_date = datetime.strptime(args.start_date, "%Y-%m-%d").replace(
            hour=SIM_START.hour, minute=SIM_START.minute, second=SIM_START.second,
            tzinfo=timezone.utc,
        )
        events, labels, summaries = generate_training_dataset(
            num_days=args.days,
            vehicles_per_day=args.vehicles,
            base_seed=args.seed,
            start_date=start_date,
        )
        write_output_files(events, labels, summaries, Path(args.output_dir))
        return

    # --mode iothub: always a single simulated day for the live demo
    events, labels, summaries = simulate_fleet(args.vehicles, args.seed, SIM_START)
    if args.save_files:
        write_output_files(events, labels, summaries, Path(args.output_dir))

    vehicle_ids = [f"VAN_{i:03d}" for i in range(1, args.vehicles + 1)]
    connections = load_or_init_device_connections(Path(args.device_connections), vehicle_ids)
    asyncio.run(run_iothub_stream(events, connections, args.target_minutes))


if __name__ == "__main__":
    main()