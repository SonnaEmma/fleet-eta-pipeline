"""
Vergleich: Random-Forest-Modell vs. einfache Regeln auf den Test-Tagen.

Run (im Projektordner, altes venv mit sklearn/pandas):
  python compare_baselines.py
"""

from __future__ import annotations

import argparse
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score

# Gleiche Logik und Konstanten wie im Training.
from train_eta_model import (
    CATEGORICAL_FEATURES,
    NUMERIC_FEATURES,
    TARGET,
    engineer_features,
    load_dataset,
    split_by_day,
)

BASE_SPEED_KMH = 38.0   # wie im Simulator
MIN_SPEED_KMH = 5.0     # Untergrenze fuer Baseline C


def score(y: pd.Series, pred: pd.Series) -> dict:
    return {
        "MAE_min": mean_absolute_error(y, pred),
        "RMSE_min": float(np.sqrt(mean_squared_error(y, pred))),
        "R2": r2_score(y, pred),
        "Bias_min": float((pred - y).mean()),  # negativ = Vorhersage zu frueh
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default="training_dataset")
    parser.add_argument("--model", default="eta_model.joblib")
    parser.add_argument("--test-fraction", type=float, default=0.2)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out-dir", default="model_comparison")
    args = parser.parse_args()

    df = engineer_features(load_dataset(Path(args.data_dir)))
    _, test_df = split_by_day(df, args.test_fraction, args.seed)
    print("Test-Tage:", ", ".join(sorted(test_df["sim_date"].unique())))

    model = joblib.load(args.model)
    X = test_df[CATEGORICAL_FEATURES + NUMERIC_FEATURES]
    y = test_df[TARGET]

    remaining_km = test_df["remaining_route_distance_km"]
    speed = test_df["speed_kmh"]

    preds = {
        "Random Forest (Modell)": pd.Series(model.predict(X), index=test_df.index),
        "A: geplante Restzeit": test_df["planned_remaining_min"].clip(lower=0),
        "B: Reststrecke / 38 km/h": remaining_km / BASE_SPEED_KMH * 60.0,
        "C: Reststrecke / aktuelle Geschw.": remaining_km / np.maximum(speed, MIN_SPEED_KMH) * 60.0,
    }

    not_arrived = test_df["status"] != "arrived"
    subsets = {
        "alle Zeilen": pd.Series(True, index=test_df.index),
        "ohne 'arrived'": not_arrived,
    }

    # 1) Gesamtvergleich
    rows = []
    for subset_name, mask in subsets.items():
        for name, p in preds.items():
            rows.append({"Auswertung": subset_name, "Methode": name, "n": int(mask.sum()),
                         **score(y[mask], p[mask])})
    overall = pd.DataFrame(rows).round(3)

    # 2) MAE nach Status (ohne arrived)
    rows = []
    for status_value in sorted(test_df.loc[not_arrived, "status"].unique()):
        mask = test_df["status"] == status_value
        if mask.sum() < 5:
            continue
        row = {"status": status_value, "n": int(mask.sum())}
        for name, p in preds.items():
            row[name] = mean_absolute_error(y[mask], p[mask])
        rows.append(row)
    by_status = pd.DataFrame(rows).round(3)

    # 3) MAE nach Fortschritt der Fahrt (ohne arrived)
    total_km = test_df["distance_travelled_km"] + remaining_km
    progress = (test_df["distance_travelled_km"] / total_km).where(total_km > 0)
    bucket = pd.cut(progress, [0, 0.25, 0.5, 0.75, 1.0], include_lowest=True)
    rows = []
    for b in bucket.cat.categories:
        mask = (bucket == b) & not_arrived
        if mask.sum() < 5:
            continue
        row = {"Fortschritt": str(b), "n": int(mask.sum())}
        for name, p in preds.items():
            row[name] = mean_absolute_error(y[mask], p[mask])
        rows.append(row)
    by_progress = pd.DataFrame(rows).round(3)

    pd.set_option("display.width", 200)
    pd.set_option("display.max_columns", 20)
    print("\n=== Gesamtvergleich (Fehler in Minuten) ===")
    print(overall.to_string(index=False))
    print("\n=== MAE nach Status (ohne 'arrived') ===")
    print(by_status.to_string(index=False))
    print("\n=== MAE nach Fortschritt der Fahrt (ohne 'arrived') ===")
    print(by_progress.to_string(index=False))

    # Verbesserung gegenueber der besten Baseline (ohne arrived)
    sub = overall[overall["Auswertung"] == "ohne 'arrived'"].set_index("Methode")
    rf_mae = sub.loc["Random Forest (Modell)", "MAE_min"]
    best_name = sub.drop("Random Forest (Modell)")["MAE_min"].idxmin()
    best_mae = sub.loc[best_name, "MAE_min"]
    print(f"\nBeste Baseline: {best_name} (MAE {best_mae:.3f} min)")
    print(f"Random Forest:  MAE {rf_mae:.3f} min  ->  {(1 - rf_mae / best_mae) * 100:+.1f} % Fehler gegenueber der besten Baseline")

    out = Path(args.out_dir)
    out.mkdir(exist_ok=True)
    overall.to_csv(out / "overall.csv", index=False, encoding="utf-8")
    by_status.to_csv(out / "by_status.csv", index=False, encoding="utf-8")
    by_progress.to_csv(out / "by_progress.csv", index=False, encoding="utf-8")
    print(f"\nCSV-Dateien gespeichert in: {out.resolve()}")


if __name__ == "__main__":
    main()