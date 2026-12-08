import os
conn = os.environ.get("EVENTHUB_CONN", "")
print("Gesamtlänge:", len(conn))
print("Enthält Zeilenumbruch:", "\n" in conn or "\r" in conn)
print("Enthält Anführungszeichen:", '"' in conn or "'" in conn)
print()
for i, seg in enumerate(conn.strip().rstrip(";").split(";")):
    if "=" not in seg:
        print(f"Teil {i}: KEIN '=' -> FEHLER (Länge {len(seg)}, Anfang: {seg[:15]!r})")
        continue
    name, value = seg.split("=", 1)
    status = "OK" if name and value else "LEER -> FEHLER"
    print(f"Teil {i}: {name!r:28} Wertlänge {len(value):>3}  {status}")
names = [s.split("=", 1)[0] for s in conn.strip().rstrip(";").split(";") if "=" in s]
print("\nDoppelte Einträge:", {n for n in names if names.count(n) > 1} or "keine")