#!/usr/bin/env python3
import sqlite3
import json
import time
from datetime import datetime
from typing import Optional

# Якщо з’явиться Arduino — просто ставиш True
USE_SERIAL = False
SERIAL_PORT = "COM3"         # або "/dev/ttyUSB0"
SERIAL_BAUDRATE = 115200

DB_PATH = "incubator.db"

# Пороги для автоматичних alerts (можеш підкрутити під себе)
TEMP_OK_MIN = 36.8
TEMP_OK_MAX = 38.0

HUM_OK_MIN = 45.0
HUM_OK_MAX = 70.0

MIN_VOLT_WARN = 12.0
MIN_VOLT_CRIT = 11.8

# Якщо будемо працювати з Arduino:
try:
    import serial  # type: ignore
except ImportError:
    serial = None


def get_connection():
    return sqlite3.connect(DB_PATH)


def init_db():
    """
    Ініціалізація measurements + alerts (на всякий випадок).
    """
    conn = get_connection()
    cur = conn.cursor()

    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS measurements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,

            temp1 REAL,
            temp2 REAL,
            temp3 REAL,
            temp4 REAL,

            hum1 REAL,
            hum2 REAL,

            heater1_on INTEGER,
            heater2_on INTEGER,
            heater_mode INTEGER,

            humidifier_on INTEGER,
            fan_on INTEGER,
            ventilation_on INTEGER,

            setpoint_temp REAL,
            alarm INTEGER,
            fw_version TEXT,

            on_backup INTEGER,
            backup_voltage REAL,

            raw_json TEXT
        );

        CREATE TABLE IF NOT EXISTS alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            measurement_id INTEGER,
            severity TEXT NOT NULL,     -- 'info', 'warning', 'critical'
            parameter TEXT NOT NULL,    -- 'temperature', 'humidity', 'power'
            message TEXT NOT NULL,
            details_json TEXT,
            FOREIGN KEY (measurement_id) REFERENCES measurements(id)
        );
        """
    )

    conn.commit()
    conn.close()


def insert_alerts_for_measurement(cur, ts_str: str, measurement_id: int, payload: dict):
    """
    На основі payload/вимірювання створює alerts (temp/humidity/power), якщо є відхилення.
    Використовує вже відкритий cursor cur (ті ж conn, що й для measurements).
    """
    # Температура
    temps = [
        payload.get("temp1"),
        payload.get("temp2"),
        payload.get("temp3"),
        payload.get("temp4"),
    ]
    temps = [t for t in temps if t is not None]

    if temps:
        t_min = min(temps)
        t_max = max(temps)
        if t_min < TEMP_OK_MIN or t_max > TEMP_OK_MAX:
            severity = "warning"
            if t_min < TEMP_OK_MIN - 0.5 or t_max > TEMP_OK_MAX + 0.5:
                severity = "critical"

            msg = (
                f"Температура поза допустимим діапазоном "
                f"[{TEMP_OK_MIN}; {TEMP_OK_MAX}] °C (мін={t_min:.2f}, макс={t_max:.2f})."
            )
            det = {
                "measurement_id": measurement_id,
                "t_min": t_min,
                "t_max": t_max,
                "ok_range": [TEMP_OK_MIN, TEMP_OK_MAX],
            }
            cur.execute(
                """
                INSERT INTO alerts (ts, measurement_id, severity, parameter, message, details_json)
                VALUES (?, ?, ?, ?, ?, ?);
                """,
                (ts_str, measurement_id, severity, "temperature", msg, json.dumps(det, ensure_ascii=False)),
            )

    # Вологість
    hums = [
        payload.get("hum1"),
        payload.get("hum2"),
    ]
    hums = [h for h in hums if h is not None]

    if hums:
        h_min = min(hums)
        h_max = max(hums)
        if h_min < HUM_OK_MIN or h_max > HUM_OK_MAX:
            severity = "warning"
            msg = (
                f"Вологість поза допустимим діапазоном "
                f"[{HUM_OK_MIN}; {HUM_OK_MAX}] % (мін={h_min:.2f}, макс={h_max:.2f})."
            )
            det = {
                "measurement_id": measurement_id,
                "h_min": h_min,
                "h_max": h_max,
                "ok_range": [HUM_OK_MIN, HUM_OK_MAX],
            }
            cur.execute(
                """
                INSERT INTO alerts (ts, measurement_id, severity, parameter, message, details_json)
                VALUES (?, ?, ?, ?, ?, ?);
                """,
                (ts_str, measurement_id, severity, "humidity", msg, json.dumps(det, ensure_ascii=False)),
            )

    # Живлення
    backup_u = payload.get("backup_voltage", None)
    on_backup = payload.get("on_backup", False)

    if backup_u is not None:
        if backup_u < MIN_VOLT_CRIT:
            severity = "critical"
            msg = f"Критично низька напруга акумулятора: {backup_u:.2f} В."
        elif backup_u < MIN_VOLT_WARN:
            severity = "warning"
            msg = f"Низька напруга акумулятора: {backup_u:.2f} В."
        else:
            severity = None

        if severity is not None:
            det = {
                "measurement_id": measurement_id,
                "backup_voltage": backup_u,
                "on_backup": bool(on_backup),
                "warn_level": MIN_VOLT_WARN,
                "crit_level": MIN_VOLT_CRIT,
            }
            cur.execute(
                """
                INSERT INTO alerts (ts, measurement_id, severity, parameter, message, details_json)
                VALUES (?, ?, ?, ?, ?, ?);
                """,
                (ts_str, measurement_id, severity, "power", msg, json.dumps(det, ensure_ascii=False)),
            )


def insert_measurement_from_payload(payload: dict):
    """
    Приймає payload (як з Arduino в JSON) і вставляє в measurements.
    Одразу ж генерує alerts (якщо є відхилення).
    """
    conn = get_connection()
    cur = conn.cursor()

    # якщо Arduino не надсилає ts — ставимо поточний час
    ts_str = payload.get("ts")
    if not ts_str:
        ts_str = datetime.utcnow().isoformat() + "Z"

    def g(key, default=None):
        return payload.get(key, default)

    raw_json = json.dumps(payload, ensure_ascii=False)

    cur.execute(
        """
        INSERT INTO measurements (
            ts,
            temp1, temp2, temp3, temp4,
            hum1, hum2,
            heater1_on, heater2_on, heater_mode,
            humidifier_on,
            fan_on, ventilation_on,
            setpoint_temp, alarm, fw_version,
            on_backup, backup_voltage,
            raw_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (
            ts_str,
            g("temp1"), g("temp2"), g("temp3"), g("temp4"),
            g("hum1"), g("hum2"),
            1 if g("heater1_on") else 0,
            1 if g("heater2_on") else 0,
            g("heater_mode"),
            1 if g("humidifier_on") else 0,
            1 if g("fan_on") else 0,
            1 if g("ventilation_on") else 0,
            g("setpoint_temp"),
            g("alarm", 0),
            g("fw_version", "1.0.0"),
            1 if g("on_backup") else 0,
            g("backup_voltage"),
            raw_json,
        ),
    )

    measurement_id = cur.lastrowid

    # Одразу генеруємо alerts для цього вимірювання
    insert_alerts_for_measurement(cur, ts_str, measurement_id, payload)

    conn.commit()
    conn.close()


# ---------- РЕЖИМ ARDUINO ----------

def read_line_from_serial(ser) -> Optional[str]:
    """
    Читаємо один рядок з serial, повертаємо str або None, якщо нічого.
    Очікуємо, що Arduino шле JSON по рядку.
    """
    if ser.in_waiting <= 0:
        return None
    line = ser.readline().decode("utf-8", errors="ignore").strip()
    if not line:
        return None
    return line


def run_with_serial():
    if serial is None:
        print("[ERROR] Модуль pyserial не встановлений. Встанови 'pip install pyserial'.")
        return

    print(f"[COLLECTOR] Відкриваю порт {SERIAL_PORT} @ {SERIAL_BAUDRATE}...")
    ser = serial.Serial(SERIAL_PORT, SERIAL_BAUDRATE, timeout=1)

    try:
        while True:
            line = read_line_from_serial(ser)
            if line is None:
                time.sleep(0.05)
                continue

            print("[SERIAL] <-", line)

            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                print("[WARN] Не вдалося розпарсити JSON:", line)
                continue

            insert_measurement_from_payload(payload)

    except KeyboardInterrupt:
        print("\n[COLLECTOR] Зупинка по Ctrl+C.")
    finally:
        ser.close()


# ---------- РЕЖИМ ЕМУЛЯЦІЇ (якщо Arduino нема) ----------

def run_emulated():
    """
    Простий режим: читаємо JSON-рядки з консолі і пишемо в БД.
    """
    print("[COLLECTOR] Режим емульованих даних.")
    print("Вводь рядки з JSON або натисни Ctrl+C для виходу.")
    try:
        while True:
            line = input("> ").strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                print("[WARN] Не вдалося розпарсити JSON.")
                continue

            insert_measurement_from_payload(payload)
            print("[OK] Запис вставлено.")
    except KeyboardInterrupt:
        print("\n[COLLECTOR] Зупинка.")


def main():
    init_db()
    if USE_SERIAL:
        run_with_serial()
    else:
        run_emulated()


if __name__ == "__main__":
    main()
