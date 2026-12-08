Berechnete Spalte in vehicle_latest_state (Rechtsklick → Neue Spalte):

Ampel =
SWITCH(
    TRUE(),
    vehicle_latest_state[status] = "arrived", "Angekommen",
    vehicle_latest_state[predicted_delay_min] < 5, "Pünktlich",
    vehicle_latest_state[predicted_delay_min] < 15, "Leicht verspätet",
    "Stark verspätet"
)

Kennzahlen in vehicle_latest_state (Rechtsklick → Neue Kennzahl, jede einzeln):

Fahrzeuge unterwegs =
CALCULATE(COUNTROWS(vehicle_latest_state), vehicle_latest_state[status] <> "arrived")

Fahrzeuge verspätet =
CALCULATE(COUNTROWS(vehicle_latest_state),
          vehicle_latest_state[status] <> "arrived",
          vehicle_latest_state[predicted_delay_min] >= 5)

Mittlere Verspätung (min) =
CALCULATE(AVERAGE(vehicle_latest_state[predicted_delay_min]),
          vehicle_latest_state[status] <> "arrived")

Letzte Aktualisierung = MAX(vehicle_latest_state[last_updated])

Kennzahlen für die Tooltip-Seite in v_map_points:

TT Titel =
VAR v = SELECTEDVALUE(v_map_points[vehicle_id])
RETURN IF(ISBLANK(v), "Depot (alle Fahrzeuge)", v)

TT Status = SELECTEDVALUE(v_map_points[status])
TT Geplante ETA = SELECTEDVALUE(v_map_points[planned_eta])
TT Vorhergesagte ETA = SELECTEDVALUE(v_map_points[predicted_eta])
TT Verspätung (min) = SELECTEDVALUE(v_map_points[predicted_delay_min])
TT Reststrecke (km) = SELECTEDVALUE(v_map_points[remaining_route_distance_km])
TT Geschwindigkeit (km/h) = SELECTEDVALUE(v_map_points[speed_kmh])