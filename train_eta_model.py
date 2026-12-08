"""
Fleet ETA Model Training
=========================

Loads the historical telemetry + ground-truth labels produced by
fleet_eta_simulator.py (--mode file --days N), engineers features, trains a
baseline regression model to predict `actual_remaining_travel_time_min`,
and evaluates it on a held-out set of simulated days.

From this single prediction target, both the ETA and the delay can be
derived downstream:
    predicted_eta   = event_timestamp + predicted_remaining_time
    predicted_delay = predicted_eta - planned_eta

Run:
  python train_eta_model.py --data-dir training_dataset --model-out eta_model.joblib
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import random

import joblib
import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import RandomForestRegressor
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder

LOCAL_UTC_OFFSET_HOURS = 1  # keep consistent with the simulator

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
TARGET = "actual_remaining_travel_time_min"


def load_dataset(data_dir: Path) -> pd.DataFrame:
    """Load telemetry events and join them with ground-truth labels."""
    telemetry_path = data_dir / "telemetry.jsonl"
    labels_path = data_dir / "training_labels.csv"

    events = pd.read_json(telemetry_path, lines=True)
    labels = pd.read_csv(labels_path)

    # Join on event_id; this is the only link between "what we observe" and
    # "what we only know in hindsight" (the ground truth).
    df = events.merge(
        labels[["event_id", TARGET, "actual_journey_delay_min", "actual_arrival_time"]],
        on="event_id",
        how="inner",
    )

    missing = len(events) - len(df)
    if missing:
        print(f"WARNING: {missing} telemetry events had no matching label and were dropped.")

    return df


def engineer_features(df: pd.DataFrame) -> pd.DataFrame:
    """Derive model-ready features from the raw joined dataframe."""
    df = df.copy()

    timestamp = pd.to_datetime(df["timestamp"], utc=True)
    planned_eta = pd.to_datetime(df["planned_eta"], utc=True)

    # Local hour-of-day, consistent with the simulator's rush-hour logic.
    df["hour_of_day_local"] = (timestamp.dt.hour + LOCAL_UTC_OFFSET_HOURS) % 24

    # Minutes remaining according to the ORIGINAL plan (known from departure
    # onward) — lets the model learn "are we already behind schedule?".
    df["planned_remaining_min"] = (planned_eta - timestamp).dt.total_seconds() / 60.0

    # Cast booleans to int for the model; day_of_week stays categorical
    # (it's cyclical, not ordinal, so one-hot encoding is more appropriate
    # than treating 0..6 as a plain number).
    df["incident_active"] = df["incident_active"].astype(int)
    df["is_weekend"] = df["is_weekend"].astype(int)
    df["day_of_week"] = df["day_of_week"].astype(str)

    return df


def build_pipeline() -> Pipeline:
    """Preprocessing + model, bundled into a single sklearn Pipeline."""
    preprocessor = ColumnTransformer(
        transformers=[
            ("categorical", OneHotEncoder(handle_unknown="ignore"), CATEGORICAL_FEATURES),
            ("numeric", "passthrough", NUMERIC_FEATURES),
        ]
    )

    model = RandomForestRegressor(
        n_estimators=200,
        max_depth=None,
        min_samples_leaf=2,
        random_state=42,
        n_jobs=-1,
    )

    return Pipeline(steps=[("preprocess", preprocessor), ("model", model)])


def split_by_day(df: pd.DataFrame, test_fraction: float, seed: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Split into train/test by simulated DAY, not by row.

    Splitting by row would leak information: events from the same trip (or
    even the same day's traffic conditions) would end up in both train and
    test, making the evaluation overly optimistic. Splitting by whole days
    ensures the test set represents genuinely unseen traffic scenarios.
    """
    unique_days = list(df["sim_date"].unique())
    rng = random.Random(seed)
    rng.shuffle(unique_days)

    n_test_days = max(1, round(len(unique_days) * test_fraction))
    test_days = set(unique_days[:n_test_days])
    train_days = set(unique_days[n_test_days:])

    train_df = df[df["sim_date"].isin(train_days)]
    test_df = df[df["sim_date"].isin(test_days)]

    print(
        f"Split: {len(train_days)} training days ({len(train_df)} rows), "
        f"{len(test_days)} test days ({len(test_df)} rows)."
    )
    return train_df, test_df


def evaluate(model: Pipeline, X_test: pd.DataFrame, y_test: pd.Series) -> dict:
    predictions = model.predict(X_test)
    mae = mean_absolute_error(y_test, predictions)
    rmse = np.sqrt(mean_squared_error(y_test, predictions))
    r2 = r2_score(y_test, predictions)
    return {"mae_min": mae, "rmse_min": rmse, "r2": r2}


def print_feature_importances(model: Pipeline, top_n: int = 15) -> None:
    """Show which features the model relies on most, for the report/defense."""
    preprocessor = model.named_steps["preprocess"]
    regressor = model.named_steps["model"]

    cat_encoder = preprocessor.named_transformers_["categorical"]
    cat_names = list(cat_encoder.get_feature_names_out(CATEGORICAL_FEATURES))
    all_names = cat_names + NUMERIC_FEATURES

    importances = regressor.feature_importances_
    order = np.argsort(importances)[::-1][:top_n]

    print("\nTop feature importances:")
    for idx in order:
        print(f"  {all_names[idx]:<35} {importances[idx]:.4f}")


def evaluate_by_status(model: Pipeline, test_df: pd.DataFrame, feature_cols: list[str]) -> None:
    """Break down prediction error by current status — reveals whether the
    model struggles specifically during disruptions, which the aggregate
    metric can hide."""
    print("\nError breakdown by status at prediction time:")
    for status_value in sorted(test_df["status"].unique()):
        subset = test_df[test_df["status"] == status_value]
        if len(subset) < 5:
            continue
        X_subset = subset[feature_cols]
        y_subset = subset[TARGET]
        preds = model.predict(X_subset)
        mae = mean_absolute_error(y_subset, preds)
        print(f"  {status_value:<20} n={len(subset):>6}   MAE={mae:.2f} min")


def main() -> None:
    parser = argparse.ArgumentParser(description="Train a fleet ETA prediction model.")
    parser.add_argument("--data-dir", default="training_dataset", help="Directory with telemetry.jsonl + training_labels.csv")
    parser.add_argument("--model-out", default="eta_model.joblib", help="Output path for the trained model.")
    parser.add_argument("--test-fraction", type=float, default=0.2, help="Fraction of simulated days held out for testing.")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    data_dir = Path(args.data_dir)
    print(f"Loading dataset from '{data_dir}' ...")
    df = load_dataset(data_dir)
    df = engineer_features(df)

    print(f"Total rows after join + feature engineering: {len(df)}")

    train_df, test_df = split_by_day(df, args.test_fraction, args.seed)

    feature_cols = CATEGORICAL_FEATURES + NUMERIC_FEATURES
    X_train, y_train = train_df[feature_cols], train_df[TARGET]
    X_test, y_test = test_df[feature_cols], test_df[TARGET]

    print("\nTraining RandomForestRegressor ...")
    pipeline = build_pipeline()
    pipeline.fit(X_train, y_train)

    print("\nEvaluating on held-out days ...")
    metrics = evaluate(pipeline, X_test, y_test)
    print(f"  MAE  : {metrics['mae_min']:.2f} minutes")
    print(f"  RMSE : {metrics['rmse_min']:.2f} minutes")
    print(f"  R^2  : {metrics['r2']:.3f}")

    print_feature_importances(pipeline)
    evaluate_by_status(pipeline, test_df, feature_cols)

    model_path = Path(args.model_out)
    joblib.dump(pipeline, model_path)
    print(f"\nModel saved to '{model_path.resolve()}'")

    metrics_path = model_path.with_suffix(".metrics.json")
    metrics_path.write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    print(f"Metrics saved to '{metrics_path.resolve()}'")


if __name__ == "__main__":
    main()