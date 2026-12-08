-- Tabellen erstellen in  Azure SQL Server 

CREATE TABLE vehicle_latest_state (
    vehicle_id NVARCHAR(20) PRIMARY KEY,
    trip_id NVARCHAR(60),
    event_timestamp DATETIME2,
    predicted_remaining_travel_time_min FLOAT,
    predicted_eta DATETIME2,
    predicted_delay_min FLOAT,
    latitude FLOAT,
    longitude FLOAT,
    speed_kmh FLOAT,
    status NVARCHAR(30),
    remaining_route_distance_km FLOAT,
    planned_eta DATETIME2,
    destination_latitude FLOAT,
    destination_longitude FLOAT,
    last_updated DATETIME2 DEFAULT SYSUTCDATETIME()
);

CREATE TABLE vehicle_events (
    id BIGINT IDENTITY(1,1) PRIMARY KEY,
    event_id NVARCHAR(100) NOT NULL,
    vehicle_id NVARCHAR(20) NOT NULL,
    trip_id NVARCHAR(60) NULL,
    event_timestamp DATETIME2 NOT NULL,
    latitude FLOAT NULL,
    longitude FLOAT NULL,
    speed_kmh FLOAT NULL,
    status NVARCHAR(30) NULL,
    remaining_route_distance_km FLOAT NULL,
    planned_eta DATETIME2 NULL,
    predicted_remaining_travel_time_min FLOAT NULL,
    predicted_eta DATETIME2 NULL,
    predicted_delay_min FLOAT NULL,
    ingested_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()
);
CREATE INDEX ix_events_vehicle_time ON vehicle_events (vehicle_id, event_timestamp);


-- Views erstellen, um die neuesten Fahrzeugzustände und Ereignisse anzuzeigen

CREATE OR ALTER VIEW dbo.v_map_points AS
SELECT vehicle_id,
       vehicle_id AS punkt_id,
       latitude AS lat, longitude AS lon,
       CASE WHEN status = 'arrived' THEN 'Fahrzeug angekommen'
            WHEN predicted_delay_min IS NULL THEN 'Fahrzeug unbekannt'
            WHEN predicted_delay_min < 5  THEN 'Fahrzeug pünktlich'
            WHEN predicted_delay_min < 15 THEN 'Fahrzeug leicht verspätet'
            ELSE 'Fahrzeug stark verspätet' END AS legende,
       status, speed_kmh, remaining_route_distance_km,
       predicted_delay_min, predicted_eta, planned_eta
FROM dbo.vehicle_latest_state
WHERE latitude IS NOT NULL

UNION ALL
SELECT vehicle_id, 'Z' + RIGHT(vehicle_id, 3),
       destination_latitude, destination_longitude, 'Ziel',
       status, speed_kmh, remaining_route_distance_km,
       predicted_delay_min, predicted_eta, planned_eta
FROM dbo.vehicle_latest_state
WHERE destination_latitude IS NOT NULL

UNION ALL
SELECT vehicle_id, 'Depot',
       49.4730, 8.4237, 'Depot',
       status, speed_kmh, remaining_route_distance_km,
       predicted_delay_min, predicted_eta, planned_eta
FROM dbo.vehicle_latest_state
WHERE latitude IS NOT NULL

UNION ALL
SELECT t.vehicle_id,
       'S' + RIGHT(t.vehicle_id, 3) + ' ' + CONVERT(char(5), t.event_timestamp, 108),
       t.latitude, t.longitude, 'Spur',
       t.status, t.speed_kmh, t.remaining_route_distance_km,
       t.predicted_delay_min, t.predicted_eta, t.planned_eta
FROM (SELECT e.*,
             ROW_NUMBER() OVER (PARTITION BY e.event_id ORDER BY e.id DESC) AS rn
      FROM dbo.vehicle_events e) t
JOIN dbo.vehicle_latest_state s
  ON s.vehicle_id = t.vehicle_id AND s.trip_id = t.trip_id
WHERE t.rn = 1 AND t.latitude IS NOT NULL;


-- Zweite View 

CREATE OR ALTER VIEW dbo.v_delay_trend AS
SELECT t.vehicle_id, t.trip_id, t.event_timestamp,
       DATEDIFF(MINUTE,
                MIN(t.event_timestamp) OVER (PARTITION BY t.trip_id),
                t.event_timestamp) AS minuten_seit_start,
       t.predicted_delay_min, t.predicted_eta, t.planned_eta,
       t.speed_kmh, t.status, t.remaining_route_distance_km
FROM (SELECT e.*,
             ROW_NUMBER() OVER (PARTITION BY e.event_id ORDER BY e.id DESC) AS rn
      FROM dbo.vehicle_events e) t
JOIN dbo.vehicle_latest_state s
  ON s.vehicle_id = t.vehicle_id AND s.trip_id = t.trip_id
WHERE t.rn = 1;