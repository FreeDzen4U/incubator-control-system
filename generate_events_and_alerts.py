#!/usr/bin/env python3
import sqlite3
import json

DB_PATH = "incubator.db"

# Діапазони, які вважатимемо допустимими (для симуляції/аналізу)
TEMP_OK_MIN = 36.3
TEMP_OK_MAX = 38.5

HUM_OK_MIN = 45.0
HUM_OK_MAX = 77.0

MIN_VOLT_WARN = 11.5     # попередження
MIN_VOLT_CRIT = 10.5     # критично


def main():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    # Спочатку очистимо таблиці
    cur.execute("DELETE FROM events;")
    cur.execute("DELETE FROM alerts;")
    conn.commit()

    # ---------- 1. Формуємо events на основі commands ----------
    cur.execute(
        """
        SELECT id, ts, command_type, payload_json, status
        FROM commands
        ORDER BY ts ASC;
        """
    )
    cmds = cur.fetchall()

    for cid, ts, ctype, payload_json, status in cmds:
        try:
            payload = json.loads(payload_json)
        except Exception:
            payload = {}

        source = "user"   # всі команди від користувача через інтерфейс
        desc = ""
        details = {"command_id": cid, "status": status, "payload": payload}

        if ctype == "start_program":
            prog = payload.get("program", "unknown")
            desc = f"Запуск програми інкубації ({prog})"
            event_type = "program_start"
        elif ctype == "restart_program":
            desc = "Рестарт програми інкубації"
            event_type = "program_restart"
        elif ctype == "stop_program":
            desc = "Завершення програми інкубації"
            event_type = "program_stop"
        elif ctype == "set_temp":
            sp = payload.get("setpoint_temp")
            desc = f"Зміна цільової температури на {sp} °C"
            event_type = "set_temp"
        elif ctype == "set_mode":
            mode = payload.get("mode")
            desc = f"Зміна режиму інкубатора на '{mode}'"
            event_type = "set_mode"
        else:
            desc = f"Команда '{ctype}'"
            event_type = "other"

        cur.execute(
            """
            INSERT INTO events (ts, event_type, source, description, details_json)
            VALUES (?, ?, ?, ?, ?);
            """,
            (ts, event_type, source, desc, json.dumps(details, ensure_ascii=False))
        )

    conn.commit()
    print(f"[OK] Додано {len(cmds)} подій із таблиці commands.")

    # ---------- 2. Генеруємо alerts на основі measurements ----------
    cur.execute(
        """
        SELECT id, ts,
               temp1, temp2, temp3, temp4,
               hum1, hum2,
               on_backup, backup_voltage
        FROM measurements
        ORDER BY ts ASC;
        """
    )
    rows = cur.fetchall()
    alerts_count = 0

    for (
        mid, ts,
        t1, t2, t3, t4,
        h1, h2,
        on_backup, backup_u
    ) in rows:
        # Температура
        temps = [t for t in (t1, t2, t3, t4) if t is not None]
        if temps:
            t_min = min(temps)
            t_max = max(temps)
            if t_min < TEMP_OK_MIN or t_max > TEMP_OK_MAX:
                severity = "warning"
                if t_min < TEMP_OK_MIN - 0.5 or t_max > TEMP_OK_MAX + 0.5:
                    severity = "critical"
                msg = f"Температура поза допустимим діапазоном [{TEMP_OK_MIN}; {TEMP_OK_MAX}] °C (мін={t_min:.2f}, макс={t_max:.2f})"
                det = {
                    "measurement_id": mid,
                    "t_min": t_min,
                    "t_max": t_max,
                    "ok_range": [TEMP_OK_MIN, TEMP_OK_MAX],
                }
                cur.execute(
                    """
                    INSERT INTO alerts (ts, measurement_id, severity, parameter, message, details_json)
                    VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (ts, mid, severity, "temperature", msg, json.dumps(det, ensure_ascii=False))
                )
                alerts_count += 1

        # Вологість
        hums = [h for h in (h1, h2) if h is not None]
        if hums:
            h_min = min(hums)
            h_max = max(hums)
            if h_min < HUM_OK_MIN or h_max > HUM_OK_MAX:
                severity = "warning"
                msg = f"Вологість поза допустимим діапазоном [{HUM_OK_MIN}; {HUM_OK_MAX}] % (мін={h_min:.2f}, макс={h_max:.2f})"
                det = {
                    "measurement_id": mid,
                    "h_min": h_min,
                    "h_max": h_max,
                    "ok_range": [HUM_OK_MIN, HUM_OK_MAX],
                }
                cur.execute(
                    """
                    INSERT INTO alerts (ts, measurement_id, severity, parameter, message, details_json)
                    VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (ts, mid, severity, "humidity", msg, json.dumps(det, ensure_ascii=False))
                )
                alerts_count += 1

        # Живлення
        if backup_u is not None:
            if backup_u < MIN_VOLT_CRIT:
                severity = "critical"
                msg = f"Критично низька напруга акумулятора: {backup_u:.2f} В"
            elif backup_u < MIN_VOLT_WARN:
                severity = "warning"
                msg = f"Низька напруга акумулятора: {backup_u:.2f} В"
            else:
                severity = None

            if severity is not None:
                det = {
                    "measurement_id": mid,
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
                    (ts, mid, severity, "power", msg, json.dumps(det, ensure_ascii=False))
                )
                alerts_count += 1

    conn.commit()
    conn.close()
    print(f"[OK] Згенеровано {alerts_count} записів alerts.")


if __name__ == "__main__":
    main()
