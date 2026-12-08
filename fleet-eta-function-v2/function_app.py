import json
import logging
import os
from typing import List

import azure.functions as func
import joblib
import pandas as pd
import pyodbc

app = func.FunctionApp()

# Das Modell wird einmal beim Start geladen, nicht bei jeder Nachricht.
MODEL = joblib.load(os.path.join(os.path.dirname(__file__), "eta_model.joblib"))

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


def get_sql_connection():
    password = os.environ["SQL_PASSWORD"].replace("}", "}}")
    driver = os.environ.get("SQL_DRIVER", "{ODBC Driver 18 for SQL Server}")
    conn_str = (
        f"DRIVER={driver};"
        f"SERVER={os.environ['SQL_SERVER']};"
        f"DATABASE={os.environ['SQL_DATABASE']};"
        f"UID={os.environ['SQL_USERNAME']};"
        f"PWD={{{password}}};"
        "Encrypt=yes;TrustServerCertificate=no;Connection Timeout=30;"
    )
    return pyodbc.connect(conn_str)


def score_records(records: list) -> list:
    """Gleiche Features wie im Training, aber für mehrere Events auf einmal."""
    df = pd.DataFrame(records)
    ts = pd.to_datetime(df["timestamp"], utc=True)
    planned = pd.to_datetime(df["planned_eta"], utc=True)

    df["hour_of_day_local"] = (ts.dt.hour + LOCAL_UTC_OFFSET_HOURS) % 24
    df["planned_remaining_min"] = (planned - ts).dt.total_seconds() / 60.0
    df["incident_active"] = df["incident_active"].astype(int)
    df["is_weekend"] = df["is_weekend"].astype(int)
    df["day_of_week"] = df["day_of_week"].astype(str)

    preds = MODEL.predict(df[CATEGORICAL_FEATURES + NUMERIC_FEATURES])

    results = []
    for i, rec in enumerate(records):
        remaining = float(preds[i])
        event_ts = ts.iloc[i].to_pydatetime()
        planned_ts = planned.iloc[i].to_pydatetime()
        eta = event_ts + pd.Timedelta(minutes=remaining).to_pytimedelta()
        delay = (eta - planned_ts).total_seconds() / 60.0
        results.append({
            "event_id": rec["event_id"],
            "vehicle_id": rec["vehicle_id"],
            "trip_id": rec.get("trip_id"),
            "event_timestamp": event_ts,
            "remaining": round(remaining, 2),
            "eta": eta,
            "delay": round(delay, 2),
            "latitude": rec["latitude"],
            "longitude": rec["longitude"],
            "speed_kmh": rec["speed_kmh"],
            "status": rec["status"],
            "remaining_km": rec["remaining_route_distance_km"],
            "planned_eta": planned_ts,
            "dest_lat": rec.get("destination_latitude"),
            "dest_lon": rec.get("destination_longitude"),
        })
    return results


MERGE_SQL = """
MERGE vehicle_latest_state AS target
USING (SELECT ? AS vehicle_id) AS source
ON target.vehicle_id = source.vehicle_id
WHEN MATCHED THEN
    UPDATE SET trip_id = ?, event_timestamp = ?,
               predicted_remaining_travel_time_min = ?,
               predicted_eta = ?, predicted_delay_min = ?,
               latitude = ?, longitude = ?, speed_kmh = ?, status = ?,
               remaining_route_distance_km = ?, planned_eta = ?,
               destination_latitude = ?, destination_longitude = ?,
               last_updated = SYSUTCDATETIME()
WHEN NOT MATCHED THEN
    INSERT (vehicle_id, trip_id, event_timestamp,
            predicted_remaining_travel_time_min, predicted_eta, predicted_delay_min,
            latitude, longitude, speed_kmh, status,
            remaining_route_distance_km, planned_eta,
            destination_latitude, destination_longitude, last_updated)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, SYSUTCDATETIME());
"""


def _state_values(r: dict) -> tuple:
    return (r["trip_id"], r["event_timestamp"], r["remaining"], r["eta"], r["delay"],
            r["latitude"], r["longitude"], r["speed_kmh"], r["status"],
            r["remaining_km"], r["planned_eta"], r["dest_lat"], r["dest_lon"])


def upsert(cursor, r: dict) -> None:
    values = _state_values(r)
    cursor.execute(MERGE_SQL, r["vehicle_id"], *values, r["vehicle_id"], *values)


def insert_event(cursor, r: dict) -> None:
    cursor.execute(
        """
        INSERT INTO vehicle_events
            (event_id, vehicle_id, trip_id, event_timestamp, latitude, longitude,
             speed_kmh, status, remaining_route_distance_km, planned_eta,
             predicted_remaining_travel_time_min, predicted_eta, predicted_delay_min)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        r["event_id"], r["vehicle_id"], r["trip_id"], r["event_timestamp"],
        r["latitude"], r["longitude"], r["speed_kmh"], r["status"],
        r["remaining_km"], r["planned_eta"], r["remaining"], r["eta"], r["delay"],
    )


@app.event_hub_message_trigger(
    arg_name="events",
    event_hub_name="%IOTHUB_EH_NAME%",
    connection="IOTHUB_EH_CONN",
    consumer_group="functions",
    cardinality="many",)
def process_telemetry(events: List[func.EventHubEvent]):
    records = [json.loads(e.get_body().decode("utf-8")) for e in events]
    records.sort(key=lambda r: r["timestamp"])

    # Alle Events bewerten: Verlauf in vehicle_events, letzter Stand pro Fahrzeug in vehicle_latest_state
    results = score_records(records)
    latest = {r["vehicle_id"]: r for r in results}

    conn = get_sql_connection()
    try:
        cursor = conn.cursor()
        for r in results:
            insert_event(cursor, r)
        for r in latest.values():
            upsert(cursor, r)
        conn.commit()
    finally:
        conn.close()

    logging.info("Batch: %d Nachrichten -> %d Events, %d Fahrzeuge aktualisiert",
                 len(events), len(results), len(latest))