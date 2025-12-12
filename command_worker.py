#!/usr/bin/env python3
import sqlite3
import json
import time

DB_PATH = "incubator.db"
POLL_INTERVAL_SECONDS = 3

# Якщо з’явиться Arduino — ставимо True
USE_SERIAL = False
SERIAL_PORT = "COM3"
SERIAL_BAUDRATE = 115200

try:
    import serial  # type: ignore
except ImportError:
    serial = None


def get_connection():
    return sqlite3.connect(DB_PATH)


def init_events_table():
    """
    Створює таблицю events, якщо її ще немає.
    (На всякий випадок, навіть якщо ти вже запускав init_events_alerts.py)
    """
    conn = get_connection()
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            event_type TEXT NOT NULL,
            source TEXT NOT NULL,
            description TEXT NOT NULL,
            details_json TEXT
        );
        """
    )
    conn.commit()
    conn.close()


def log_event(ts: str, event_type: str, source: str, description: str, details: dict | None = None):
    """
    Додає запис у таблицю events.
    """
    if details is None:
        details = {}

    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO events (ts, event_type, source, description, details_json)
        VALUES (?, ?, ?, ?, ?);
        """,
        (ts, event_type, source, description, json.dumps(details, ensure_ascii=False)),
    )
    conn.commit()
    conn.close()


def fetch_new_commands(limit: int = 10):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, ts, command_type, payload_json
        FROM commands
        WHERE status = 'new'
        ORDER BY ts ASC
        LIMIT ?;
        """,
        (limit,),
    )
    rows = cur.fetchall()
    conn.close()
    return rows


def update_command_status(command_id: int, status: str, response: str | None = None):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        UPDATE commands
        SET status = ?, response = ?
        WHERE id = ?;
        """,
        (status, response, command_id),
    )
    conn.commit()
    conn.close()


def send_to_arduino(ser, message: dict):
    """
    Відправка команди на Arduino в форматі JSON + '\n'.
    Якщо Arduino поки нема — просто друкуємо.
    """
    line = json.dumps(message, ensure_ascii=False)
    if USE_SERIAL and ser is not None:
        ser.write((line + "\n").encode("utf-8"))
        ser.flush()
        print("[SERIAL] ->", line)
    else:
        print("[EMULATED SEND] ->", line)


def process_command(command_id: int, ts: str, command_type: str, payload_json: str, ser):
    print(f"\n[CMD] Обробка команди #{command_id} ({command_type}) @ {ts}")

    try:
        payload = json.loads(payload_json)
    except json.JSONDecodeError:
        msg = f"Помилка розбору payload_json: {payload_json}"
        print("[ERROR]", msg)
        update_command_status(command_id, "error", msg)

        # Лог події про помилку
        log_event(
            ts=ts,
            event_type="command_error",
            source="user",
            description=msg,
            details={"command_id": command_id, "payload_json": payload_json},
        )
        return

    # Базове повідомлення, яке підемо на Arduino
    msg_to_arduino = {
        "cmd": command_type,
        "payload": payload,
        "created_at": ts,
    }

    human_msg = ""
    event_type = "other"

    if command_type == "set_temp":
        setpoint = payload.get("setpoint_temp")
        human_msg = f"Встановити цільову температуру: {setpoint} °C"
        event_type = "set_temp"

    elif command_type == "set_mode":
        mode = payload.get("mode")
        human = {
            "normal": "Нормальна робота",
            "pause": "Пауза",
            "cooling": "Охолодження",
        }.get(mode, f"невідомий режим: {mode}")
        human_msg = f"Задати режим інкубатора: {human}"
        event_type = "set_mode"

    elif command_type == "start_program":
        program = payload.get("program")
        start_ts = payload.get("start_ts", ts)
        program_names = {
            "chicken": "Курячі яйця",
            "goose": "Гусині яйця",
            "quail": "Перепелячі яйця",
        }
        prog_label = program_names.get(program, program or "невідома програма")
        human_msg = f"Запуск програми інкубації: {prog_label}, start_ts = {start_ts}"
        event_type = "program_start"

    elif command_type == "restart_program":
        reason = payload.get("reason", "manual_restart")
        human_msg = f"Рестарт програми інкубації. Причина: {reason}"
        event_type = "program_restart"

    elif command_type == "stop_program":
        reason = payload.get("reason", "manual_stop")
        human_msg = f"Завершення програми інкубації. Причина: {reason}"
        event_type = "program_stop"

    else:
        human_msg = f"Невідомий тип команди: {command_type}, payload={payload}"
        print("[WARN]", human_msg)
        update_command_status(command_id, "error", human_msg)

        # Лог події про невідому команду
        log_event(
            ts=ts,
            event_type="unknown_command",
            source="user",
            description=human_msg,
            details={"command_id": command_id, "payload": payload},
        )
        return

    print("[ACTION]", human_msg)
    send_to_arduino(ser, msg_to_arduino)

    # Оновлюємо статус команди
    update_command_status(command_id, "done", human_msg)

    # Логуємо подію
    log_event(
        ts=ts,
        event_type=event_type,
        source="user",
        description=human_msg,
        details={"command_id": command_id, "payload": payload},
    )


def main():
    print("[WORKER] Запуск command_worker. Ctrl+C — зупинка.")
    print(f"[WORKER] Перевірка нових команд кожні {POLL_INTERVAL_SECONDS} c.")

    # Переконаємось, що таблиця events існує
    init_events_table()

    ser = None
    if USE_SERIAL:
        if serial is None:
            print("[ERROR] Немає модуля pyserial. Встанови 'pip install pyserial'.")
            return
        print(f"[WORKER] Відкриваю порт {SERIAL_PORT} @ {SERIAL_BAUDRATE}...")
        ser = serial.Serial(SERIAL_PORT, SERIAL_BAUDRATE, timeout=1)

    try:
        while True:
            try:
                rows = fetch_new_commands(limit=20)
                if rows:
                    print(f"\n[WORKER] Знайдено {len(rows)} нових команд.")
                    for row in rows:
                        cmd_id, ts, cmd_type, payload_json = row
                        process_command(cmd_id, ts, cmd_type, payload_json, ser)
                time.sleep(POLL_INTERVAL_SECONDS)
            except Exception as e:
                print("[WORKER ERROR]", e)
                time.sleep(POLL_INTERVAL_SECONDS)
    except KeyboardInterrupt:
        print("\n[WORKER] Зупинка по Ctrl+C.")
    finally:
        if ser is not None:
            ser.close()
            print("[WORKER] Закрито serial-порт.")


if __name__ == "__main__":
    main()
