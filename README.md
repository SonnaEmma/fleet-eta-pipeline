# Fleet ETA Pipeline

Echtzeit-Vorhersage der Ankunftszeit (ETA) und Verspätung für 40 simulierte Lieferwagen auf Azure.

![Architektur](docs/Azure Architecture.png)

## Ablauf

1. Ein Python-Simulator sendet Telemetrie von 40 Fahrzeugen an den **Azure IoT Hub**.
2. Eine **Function App** liest die Nachrichten, bewertet sie mit einem trainierten Modell (Random Forest) und schreibt die Ergebnisse in **Azure SQL**.
3. Der IoT Hub legt die Rohdaten per Message-Route im **Data Lake** ab (Cold Path).
4. **Power BI** liest per DirectQuery aus SQL.
5. Das Training läuft separat auf dem eigenen Rechner.

Das Modell sagt die **verbleibende Fahrzeit** voraus.
- `predicted_eta = Zeitstempel + Restzeit`
- `predicted_delay = predicted_eta − planned_eta`

## Wichtig vorab

- Die Daten sind **simuliert**: Fahrzeuge fahren auf einer Geraden vom Depot zum Ziel, Verkehr und Störungen kommen aus dem Simulator. Die Ergebnisse zeigen, dass die Pipeline funktioniert, nicht dass sie im echten Verkehr funktioniert.
- Zeitstempel in den Daten sind **simulierte Zeit** (November 2026). Nur `last_updated` in SQL ist echte UTC-Zeit.
- **Keine Geheimnisse ins Repository.** Schlüssel, Passwörter und Connection Strings stehen nur in lokalen Dateien, die in der `.gitignore` stehen.

## Inhalt des Repositorys

| Datei / Ordner | Zweck |
|---|---|
| `fleet_eta_simulator.py` | Simulator. Modus `file` erzeugt Trainingsdaten, Modus `iothub` sendet live |
| `train_eta_model.py` | Training des Modells, Ergebnis `eta_model.joblib` |
| `compare_baselines.py` | Vergleich des Modells mit einfachen Regeln |
| `fleet-eta-function-v2/` | Function App (`function_app.py`, `host.json`, `requirements.txt`) |
| `sql/setup.sql` | Tabellen und Views |
| `score_and_store.py` | Lokale Alternative zur Function App, nur zum Testen. Schreibt nur in `vehicle_latest_state` |
| `check_conn.py`, `test_eventhub.py`, `test_sql_connection.py` | Hilfsskripte zum Prüfen der Verbindungen |
| `model_comparison/` | Ergebnisse des Modellvergleichs (CSV) |
| `*.example.*` | Muster der lokalen Konfigurationsdateien ohne Geheimnisse |
| `requirements-local.txt` | Pakete für Simulator, Training und lokale Skripte |

**Nicht im Repository:**
- `eta_model.joblib` (219 MB, zu groß für GitHub): selbst trainieren (Abschnitt 5).
- `training_dataset/`: mit dem Befehl in Abschnitt 5 reproduzierbar.
- `local.settings.json`, `device_connections.json`, `env.sh`: enthalten Geheimnisse.

## 1. Voraussetzungen

- Azure-Abonnement mit Rechten zum Anlegen von Ressourcen
- Python **3.12** (Azure Functions unterstützt 3.14 nicht)
- VS Code, Azure Functions Core Tools 4.x, Azure CLI
- ODBC Driver ____ für SQL Server
- Power BI Desktop (Windows)
- Alle Ressourcen in **einer Region** (bei uns Germany West Central) und **einer Resource Group**

Python-Umgebung für Simulator und Training:
```bash
uv venv --python 3.12 .venv
source .venv/Scripts/activate      # Git Bash unter Windows
uv pip install -r requirements-local.txt
```
Wer kein `uv` hat, nimmt `python -m venv .venv` und `pip install -r requirements-local.txt`.

## 2. Azure-Ressourcen anlegen

| Ressource | Einstellung bei uns |
|---|---|
| Resource Group | `____` |
| IoT Hub | **Basic**, ____ Einheit(en) |
| Storage Account (Data Lake) | Hierarchical namespace **an**, LRS, Container `____` |
| SQL Server + Datenbank | SQL-Authentifizierung, Tarif **Basic** |
| Function App | **Flex Consumption**, Python **3.12**, Zone redundancy **aus**, eigenes neues Storage-Konto |

Die Function App bekommt ein **eigenes** Storage-Konto, getrennt vom Data Lake.

**Nachrichtenmenge:** Ein Simulatorlauf sendet etwa 1.460 Nachrichten (40 Fahrzeuge, ein simulierter Tag). Der Free-Tier des IoT Hubs erlaubt 8.000 Nachrichten pro Tag und reicht nur für wenige Testläufe.

## 3. IoT Hub einrichten

1. **40 Geräte** `VAN_001` bis `VAN_040` registrieren (Symmetric key, Auto-generate keys).
2. **Consumer Group** `functions` anlegen (*Built-in endpoints → Consumer groups*).
3. **Verbindungszeichenfolge zum Lesen** für die Policy `service` bauen. Den Event-Hub-kompatiblen Namen findet man unter *Built-in endpoints*.
   ```
   Endpoint=sb://<host>.servicebus.windows.net/;SharedAccessKeyName=service;SharedAccessKey=<key>;EntityPath=<name>
   ```
   Jeder Eintrag darf **nur einmal** vorkommen.
4. **Cold Path:** Unter *Message routing → Custom endpoints* einen Storage-Endpunkt auf den Data-Lake-Container anlegen (Format ____ [JSON oder Avro]). Dazu eine Route: Quelle *Device Telemetry Messages*, Abfrage `true`.
5. **Hot Path:** Eine **zweite** Route `to-builtin` anlegen: Endpoint `events`, Quelle *Device Telemetry Messages*, Abfrage `true`.

> Sobald eine eigene Route existiert, bekommt der Built-in Endpoint nur noch Nachrichten, wenn er selbst Ziel einer Route ist. Ohne `to-builtin` kommt in der Function nichts an, obwohl der Simulator erfolgreich sendet.

## 4. SQL einrichten

1. SQL Server → *Networking*: **Allow Azure services and resources to access this server** aktivieren. Außerdem die eigene IP freigeben (*Add your client IPv4 address*).
2. `sql/setup.sql` in **drei Blöcken nacheinander** ausführen (Tabellen, `v_map_points`, `v_delay_trend`). Jede `CREATE VIEW`-Anweisung muss einzeln laufen.

## 5. Modell trainieren

```bash
# 30 Tage Trainingsdaten, 40 Fahrzeuge
python fleet_eta_simulator.py --mode file --days 30 --vehicles 40 --seed 100 \
       --start-date 2026-09-01 --output-dir training_dataset

# Training (Split nach simulierten Tagen: 24 Training, 6 Test)
python train_eta_model.py --data-dir training_dataset --model-out eta_model.joblib

# Optional: Vergleich mit einfachen Regeln
python compare_baselines.py
```

Danach `eta_model.joblib` nach `fleet-eta-function-v2/` kopieren.

**Referenz:** Unser Modell erreichte auf den Testtagen MAE 1,848 min, RMSE 2,756 min, R² 0,973 (siehe `eta_model.metrics.json`). Wer die Schritte nachbaut, sollte dieselben Werte sehen. Wir haben das nicht mit einer zweiten Umgebung geprüft.

Das Modell läuft nur mit den **gleichen Bibliotheksversionen** wie im Training: scikit-learn 1.9.1, pandas 3.1.1, numpy 2.5.4, joblib 1.6.0.

## 6. Function App

1. **App-Einstellungen** in Azure setzen (*Function App → Settings → Environment variables → App settings*). Danach **Apply** und **Confirm** klicken:

   | Name | Inhalt |
   |---|---|
   | `IOTHUB_EH_NAME` | Event-Hub-kompatibler Name |
   | `IOTHUB_EH_CONN` | Zeichenfolge der Policy `service`, in einer Zeile |
   | `SQL_SERVER` | `<server>.database.windows.net` |
   | `SQL_DATABASE` | Datenbankname |
   | `SQL_USERNAME`, `SQL_PASSWORD` | SQL-Anmeldedaten |
   | `SQL_DRIVER` | `{ODBC Driver ____ for SQL Server}` |

   Die von Azure angelegten Einstellungen (`AzureWebJobsStorage` u. a.) nicht ändern. Bei Flex Consumption `FUNCTIONS_WORKER_RUNTIME` **nicht** setzen.

2. **Lokal testen** (optional):
   ```bash
   cd fleet-eta-function-v2
   cp local.settings.example.json local.settings.json    # ausfüllen
   uv venv --python 3.12 .venv && source .venv/Scripts/activate
   uv pip install -r requirements.txt
   func start
   ```
   Lokale Function **vor** dem Test in der Cloud stoppen, sonst teilen sich beide die Consumer Group.

3. **Veröffentlichen:**
   ```bash
   func azure functionapp publish <APPNAME>
   ```
   Am Ende muss der Host-Status ohne Fehler sein, und `process_telemetry` muss aufgelistet werden.

## 7. Simulator starten und prüfen

Gerätezeichenfolgen eintragen: Beim ersten Start im Modus `iothub` legt der Simulator eine Vorlage `device_connections.json` an. Dort für jedes Fahrzeug den Primary Connection String eintragen (Muster: `device_connections.example.json`).

```bash
python fleet_eta_simulator.py --mode iothub --vehicles 40 --seed 42 --target-minutes 15
```

Die Function liest nur Nachrichten, die **nach ihrem ersten Start** ankommen. Den Simulator also erst starten, wenn die Function läuft.

| Wo prüfen | Was man sieht |
|---|---|
| Terminal des Simulators | eine Zeile pro gesendeter Nachricht |
| IoT Hub → Metrics | *Telemetry messages sent* steigt |
| Function App → Log stream / Invocations | `Batch: ... Nachrichten -> ... Fahrzeuge aktualisiert` |
| SQL | `SELECT TOP 10 * FROM vehicle_latest_state ORDER BY last_updated DESC;` |
| Data Lake | viele kleine Dateien im Container |

Vor einer Demo die Tabellen leeren:
```sql
DELETE FROM vehicle_latest_state;
TRUNCATE TABLE vehicle_events;
```

## 8. Power BI

1. *Daten abrufen → Azure SQL-Datenbank*, Modus **DirectQuery**. Laden: `vehicle_latest_state`, `v_map_points`, `v_delay_trend`.
2. **Beziehungen** (jeweils *viele zu eins*, Filterrichtung *Einzeln*):
   - `v_map_points[vehicle_id]` → `vehicle_latest_state[vehicle_id]`
   - `v_delay_trend[vehicle_id]` → `vehicle_latest_state[vehicle_id]`
3. **Seiten:**
   - *Übersicht:* Kennzahlen, Streudiagramm (Fahrzeuge, Ziele, Depot), Tabelle. Visualfilter `legende` enthält nicht `Spur`.
   - *Fahrzeug verfolgen:* Slicer mit Einzelauswahl, Streudiagramm mit Spur, Liniendiagramm der Verspätung.
   - *Tooltip Fahrzeug:* Tooltip-Seite mit Kennzahlen aus `v_map_points`.
4. **Ampel:** pünktlich unter 5 Minuten, leicht verspätet unter 15, danach stark verspätet. Die Schwellen stehen in der Spalte `Ampel` (DAX) **und** in der View `v_map_points`. Wer sie ändert, ändert beide.
5. **Streudiagramm:** Wenn *Werte* gefüllt ist, müssen X und Y zusammengefasst sein (Durchschnitt).
6. **Hinweise:**
   - Das Kartenvisual war in unserer Umgebung gesperrt, daher das Streudiagramm. Ein Kartenvisual haben wir nicht getestet.
   - Die Seitenaktualisierung (15 bis 30 s) haben wir nur in Power BI Desktop getestet. Veröffentlichen im Power BI Service haben wir nicht getestet.
   - Bei SQL Basic (5 DTU) nicht schneller aktualisieren.

DAX-Formeln: siehe `docs/dax.md` [Datei anlegen, Inhalt aus Anhang D].

## 9. Abnahme-Checkliste

- [ ] Alle Ressourcen vorhanden, in einer Region
- [ ] 40 Geräte registriert, Consumer Group `functions` angelegt
- [ ] Beide Routen aktiv (Storage und `to-builtin`)
- [ ] SQL: Firewall-Ausnahme gesetzt, Tabellen und Views angelegt
- [ ] Function App: Host ohne Fehler, alle App-Einstellungen gesetzt
- [ ] Simulator sendet, IoT Hub zählt die Nachrichten
- [ ] `vehicle_latest_state` wird aktualisiert (`last_updated` ist aktuell)
- [ ] `vehicle_events` füllt sich, Dateien liegen im Data Lake
- [ ] Power BI zeigt Übersicht, Verfolgung und Tooltip
- [ ] Keine Schlüssel oder Passwörter in Code, Screenshots oder Git

## 10. Typische Fehler

| Symptom | Ursache und Lösung |
|---|---|
| Simulator sendet, am Built-in Endpoint kommt nichts an | Route `to-builtin` fehlt. Der Fallback greift nicht, sobald es andere Routen gibt |
| `CBS Token authentication failed` | Schlüssel passt nicht zur Policy. Neue Zeichenfolge bauen |
| `Connection string is either blank or malformed` | Einträge doppelt oder Zeilenumbruch in der Zeichenfolge |
| `'%IOTHUB_EH_NAME%' does not resolve to a value` | App-Einstellung fehlt in Azure. `local.settings.json` wird nicht hochgeladen |
| `invalid non-type annotation list[...]` | `typing.List[...]` statt `list[...]` verwenden |
| `pip` findet `numpy 2.5.x` nicht | Falsches `pip` aus einer anderen Python-Version. Bei `uv`-Umgebungen `uv pip install` benutzen |
| Function schreibt nichts in SQL | Firewall-Ausnahme *Allow Azure services* fehlt, oder der SQL-Treiber stimmt nicht |
| `export` wirkt nicht | Variablen gelten nur im jeweiligen Terminal. In bash `export`, in PowerShell `$env:` |
| Streudiagramm: "Entfernen Sie Werte ..." | X und Y zusammenfassen (Durchschnitt) |

## 11. Bekannte Grenzen

- Simulierte Daten: Das Modell hat die Regeln des Simulators gelernt.
- Die Testmenge umfasst rund 240 Fahrten. Ereignisse einer Fahrt sind nicht unabhängig.
- Nachrichten können leicht vertauscht ankommen. Dann kann ein älterer Stand einen neueren in `vehicle_latest_state` überschreiben.
- Event Hubs liefert mindestens einmal aus. Bei Wiederholung können Duplikate in `vehicle_events` entstehen. Die Views entfernen sie.
- Das Modell ist 219 MB groß, das verlangsamt Deployment und Kaltstart.
- Der Data Lake enthält viele kleine Dateien.
- Zugangsdaten liegen als App-Einstellungen. Besser wären Managed Identity und Key Vault.

## 12. Kosten und Aufräumen

- Nach dem Test IoT Hub, SQL Database und Function App löschen oder die ganze Resource Group, nachdem Screenshots und CSV-Dateien gesichert sind.
- Vorher prüfen, dass keine Geheimnisse im Repository stehen.
- Im Azure Cost Management eine Budgetwarnung setzen.