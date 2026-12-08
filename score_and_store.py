"""
Fleet ETA Scoring & Storage Service
=====================================

Reads telemetry events (either from a local file for testing, or live from
IoT Hub's built-in Event Hub-compatible endpoint), scores them with the
locally trained model, and writes the latest known state per vehicle into
Azure SQL.

Required environment variables:
  SQL_USERNAME, SQL_PASSWORD   (always)
  EVENTHUB_CONN                (only for --mode iothub)

Run modes:
  python score_and_store.py --mode file --input training_dataset/telemetry.jsonl
  python score_and_store.py --mode iothub
  python score_and_store.py --mode iothub --from-start
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from datetime import datetime, timedelta

import joblib
import pandas as pd
import pyodbc

# ===========================================================================
# CONFIGURATION
# ===========================================================================

MODEL_PATH = "eta_model.joblib"

SQL_SERVER = "" #dein Servername, z.B. "your-server.database.windows.net"
SQL_DATABASE = "" #deine Datenbankname
SQL_DRIVER = "{ODBC Driver 18 for SQL Server}"
# Secrets come from environment variables, never from the code.
SQL_USERNAME = os.environ.get("SQL_USERNAME", "")  # In bash: export SQL_USERNAME='your-username'
SQL_PASSWORD = os.environ.get("SQL_PASSWORD", "")  # In bash: export SQL_PASSWORD='your-password'

LOCAL_UTC_OFFSET_HOURS = 1
CATEGORICAL_FEATURES = ["traffic_level", "status", "day_of_week"]
NUMERIC_FEATURES = [
    "distance_travelled_km",
    "remaining_route_distance_km",
    "speed_kmh",
    "incident_active",
    "is_weekend",
    "hour_of_day_local",
    "planned_remaining_min",
]

model = joblib.load(MODEL_PATH)

# ===========================================================================
# Scoring logic
# ===========================================================================

def score_event(record: dict) -> dict:
    """Apply the same feature engineering as training, then predict."""
    timestamp = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00"))
    planned_eta = datetime.fromisoformat(record["planned_eta"].replace("Z", "+00:00"))

    df = pd.DataFrame([record])
    df["hour_of_day_local"] = (timestamp.hour + LOCAL_UTC_OFFSET_HOURS) % 24
    df["planned_remaining_min"] = (planned_eta - timestamp).total_seconds() / 60.0
    df["incident_active"] = int(record["incident_active"])
    df["is_weekend"] = int(record["is_weekend"])
    df["day_of_week"] = str(record["day_of_week"])

    predicted_remaining = float(model.predict(df[CATEGORICAL_FEATURES + NUMERIC_FEATURES])[0])
    predicted_eta = timestamp + timedelta(minutes=predicted_remaining)
    predicted_delay = (predicted_eta - planned_eta).total_seconds() / 60.0

    return {
        "vehicle_id": record["vehicle_id"],
        "trip_id": record.get("trip_id"),
        "event_timestamp": timestamp,
        "predicted_remaining_travel_time_min": round(predicted_remaining, 2),
        "predicted_eta": predicted_eta,
        "predicted_delay_min": round(predicted_delay, 2),
    }

# ===========================================================================
# SQL writing
# ===========================================================================

def get_sql_connection():
    if not SQL_PASSWORD:
        raise RuntimeError(
            "SQL_PASSWORD is not set. In bash:  export SQL_PASSWORD='your-password'"
        )
    # Braces around the password protect special characters like ( ) ; =
    escaped_password = SQL_PASSWORD.replace("}", "}}")
    connection_string = (
        f"DRIVER={SQL_DRIVER};"
        f"SERVER={SQL_SERVER};"
        f"DATABASE={SQL_DATABASE};"
        f"UID={SQL_USERNAME};"
        f"PWD={{{escaped_password}}};"
        f"Encrypt=yes;"
        f"TrustServerCertificate=no;"
        f"Connection Timeout=30;"
    )
    return pyodbc.connect(connection_string)

def upsert_result(cursor, result: dict) -> None:
    """Insert a new row for this vehicle, or update it if it already exists."""
    cursor.execute(
        """
        MERGE vehicle_latest_state AS target
        USING (SELECT ? AS vehicle_id) AS source
        ON target.vehicle_id = source.vehicle_id
        WHEN MATCHED THEN
            UPDATE SET
                trip_id = ?,
                event_timestamp = ?,
                predicted_remaining_travel_time_min = ?,
                predicted_eta = ?,
                predicted_delay_min = ?,
                last_updated = SYSUTCDATETIME()
        WHEN NOT MATCHED THEN
            INSERT (vehicle_id, trip_id, event_timestamp,
                    predicted_remaining_travel_time_min, predicted_eta,
                    predicted_delay_min, last_updated)
            VALUES (?, ?, ?, ?, ?, ?, SYSUTCDATETIME());
        """,
        result["vehicle_id"],
        result["trip_id"], result["event_timestamp"],
        result["predicted_remaining_travel_time_min"], result["predicted_eta"],
        result["predicted_delay_min"],
        result["vehicle_id"], result["trip_id"], result["event_timestamp"],
        result["predicted_remaining_travel_time_min"], result["predicted_eta"],
        result["predicted_delay_min"],
    )

# ===========================================================================
# Mode: file (batch, for testing)
# ===========================================================================

def run_file_mode(input_path: str) -> None:
    print("Connecting to SQL ...", flush=True)
    conn = get_sql_connection()
    cursor = conn.cursor()
    print("Connected. Starting to process events ...", flush=True)

    count = 0
    with open(input_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            result = score_event(record)
            upsert_result(cursor, result)
            count += 1
            if count % 500 == 0:
                conn.commit()
                print(f"  ... {count} events processed", flush=True)

    conn.commit()
    cursor.close()
    conn.close()
    print(f"Done. {count} events scored and written to SQL.", flush=True)

# ===========================================================================
# Mode: iothub (live)
# ===========================================================================

async def run_iothub_mode(from_start: bool) -> None:
    from azure.eventhub import TransportType
    from azure.eventhub.aio import EventHubConsumerClient

    # EVENTHUB_CONN contains the EntityPath, so no separate hub name is needed.
    eventhub_conn = os.environ["EVENTHUB_CONN"]

    print("Connecting to SQL ...", flush=True)
    conn = get_sql_connection()
    cursor = conn.cursor()
    print("SQL connection established.", flush=True)

    async def on_event(partition_context, event):
        try:
            record = json.loads(event.body_as_str())
            result = score_event(record)
            upsert_result(cursor, result)
            conn.commit()
            print(
                f"  [P{partition_context.partition_id}] {result['vehicle_id']}  "
                f"ETA={result['predicted_eta']:%H:%M}  "
                f"delay={result['predicted_delay_min']:+.1f} min",
                flush=True,
            )
        except Exception as exc:
            print(f"  ERROR scoring event: {exc}", flush=True)

    async def on_error(partition_context, error):
        pid = partition_context.partition_id if partition_context else "unknown"
        print(f"  ERROR on partition {pid}: {error}", flush=True)

    async def on_partition_initialize(partition_context):
        print(f"  Partition {partition_context.partition_id} initialized, listening...", flush=True)

    client = EventHubConsumerClient.from_connection_string(
        conn_str=eventhub_conn,
        consumer_group="$Default",
        transport_type=TransportType.AmqpOverWebsocket,
    )
    start = "-1" if from_start else "@latest"
    print(f"Listening (starting_position={start}) ... press Ctrl+C to stop.\n", flush=True)
    try:
        async with client:
            await client.receive(
                on_event=on_event,
                on_error=on_error,
                on_partition_initialize=on_partition_initialize,
                starting_position=start,
            )
    finally:
        cursor.close()
        conn.close()

# ===========================================================================
# Entry point
# ===========================================================================

def main() -> None:
    parser = argparse.ArgumentParser(description="Score fleet telemetry and store results in Azure SQL.")
    parser.add_argument("--mode", choices=["file", "iothub"], default="file")
    parser.add_argument("--input", default="training_dataset/telemetry.jsonl", help="Path to telemetry.jsonl (file mode only).")
    parser.add_argument("--from-start", action="store_true",
                        help="iothub mode: also process messages already stored in the hub (default: only new ones).")
    args = parser.parse_args()

    if args.mode == "file":
        run_file_mode(args.input)
    else:
        try:
            asyncio.run(run_iothub_mode(args.from_start))
        except KeyboardInterrupt:
            print("\nStopped.")

if __name__ == "__main__":
    main()