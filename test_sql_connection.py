import pyodbc

SERVER = "" # Replace with your actual server name, e.g., "your-server.database.windows.net"
DATABASE = "" # Replace with your actual database name, e.g., "your-database"
USERNAME = ""  # Replace with your actual username
PASSWORD = ""  # Replace with your actual password
DRIVER = "{ODBC Driver 18 for SQL Server}"  # ggf. auf 17 anpassen, falls das installiert wurde

connection_string = (
    f"DRIVER={DRIVER};"
    f"SERVER={SERVER};"
    f"DATABASE={DATABASE};"
    f"UID={USERNAME};"
    f"PWD={PASSWORD};"
    f"Encrypt=yes;"
    f"TrustServerCertificate=no;"
    f"Connection Timeout=30;"
)

try:
    conn = pyodbc.connect(connection_string)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM vehicle_latest_state")
    count = cursor.fetchone()[0]
    print(f"✅ Connection successful! Current row count: {count}")
    conn.close()
except Exception as e:
    print(f"❌ Connection failed: {e}")