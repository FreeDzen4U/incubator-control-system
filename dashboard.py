import sqlite3
from datetime import datetime, date

import json
import pandas as pd
import streamlit as st
import numpy as np

DB_PATH = "incubator.db"


# ---------- УТИЛІТИ ДЛЯ ДАТ ----------

def safe_parse_ts(ts_str: str) -> pd.Timestamp | None:
    """
    Безпечний парсер часу:
    - виправляє формати типу '...+00:00Z' -> '...+00:00'
    - повертає pd.Timestamp або None
    """
    if ts_str is None:
        return None
    if not isinstance(ts_str, str):
        return pd.to_datetime(ts_str, errors="coerce")

    s = ts_str.strip()

    # Якщо є таймзона і 'Z' — прибираємо Z
    if s.endswith("Z") and any(x in s for x in ["+0", "+1", "+2", "+3", "+4", "+5", "+6", "+7", "+8", "+9", "-0", "-1", "-2", "-3", "-4", "-5", "-6", "-7", "-8", "-9"]):
        s = s[:-1]

    ts = pd.to_datetime(s, errors="coerce")
    if pd.isna(ts):
        return None
    return ts


# ---------- РОБОТА З БД ----------

@st.cache_data(ttl=10)
def load_data(limit: int = 5000):
    """Завантажує останні `limit` вимірювань з БД і кешує результат."""
    conn = sqlite3.connect(DB_PATH)
    query = """
        SELECT
            ts,
            temp1, temp2, temp3, temp4,
            hum1, hum2,
            heater1_on, heater2_on, heater_mode,
            humidifier_on,
            fan_on, ventilation_on,
            setpoint_temp,
            on_backup, backup_voltage,
            alarm
        FROM measurements
        ORDER BY ts DESC
        LIMIT ?;
    """
    df = pd.read_sql_query(query, conn, params=(limit,))
    conn.close()

    if df.empty:
        return df

    df["ts"] = pd.to_datetime(df["ts"])
    df = df.sort_values("ts")
    return df


def thin_df_for_chart(df: pd.DataFrame, max_points: int = 2000) -> pd.DataFrame:
    """
    Зменшує кількість точок у DataFrame для графіків.
    Якщо рядків більше, ніж max_points — беремо кожен k-й.
    """
    if df.shape[0] <= max_points:
        return df
    step = int(df.shape[0] / max_points) + 1
    return df.iloc[::step]


def insert_command(command_type: str, payload: dict):
    """Додає нову команду в таблицю commands."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    ts = datetime.utcnow().isoformat()  # без 'Z'
    payload_json = json.dumps(payload, ensure_ascii=False)

    cur.execute(
        """
        INSERT INTO commands (ts, command_type, payload_json, status)
        VALUES (?, ?, ?, 'new');
        """,
        (ts, command_type, payload_json)
    )

    conn.commit()
    conn.close()


def load_recent_commands(limit: int = 20) -> pd.DataFrame:
    """Завантажує останні команди для відображення в інтерфейсі."""
    conn = sqlite3.connect(DB_PATH)
    query = """
        SELECT id, ts, command_type, payload_json, status, response
        FROM commands
        ORDER BY ts DESC
        LIMIT ?;
    """
    df = pd.read_sql_query(query, conn, params=(limit,))
    conn.close()
    return df


def load_alerts(limit: int = 300):
    conn = sqlite3.connect(DB_PATH)
    query = """
        SELECT id, ts, severity, parameter, message, measurement_id
        FROM alerts
        ORDER BY ts DESC
        LIMIT ?;
    """
    df = pd.read_sql_query(query, conn, params=(limit,))
    conn.close()
    if not df.empty:
        df["ts"] = pd.to_datetime(df["ts"])
    return df


def load_events(limit: int = 300):
    conn = sqlite3.connect(DB_PATH)
    query = """
        SELECT id, ts, event_type, source, description
        FROM events
        ORDER BY ts DESC
        LIMIT ?;
    """
    df = pd.read_sql_query(query, conn, params=(limit,))
    conn.close()
    if not df.empty:
        df["ts"] = pd.to_datetime(df["ts"])
    return df


def compute_ai_recommendations(df: pd.DataFrame,
                               temp_min: float, temp_max: float,
                               hum_min: float, hum_max: float,
                               alerts_df: pd.DataFrame | None = None):
    """
    Повертає:
      summary: загальний статус системи + по кожному параметру
      recs: список детальних рекомендацій

    summary = {
      "status": "ok" | "warning" | "critical",
      "temp": {"status": ..., "note": ...},
      "humidity": {"status": ..., "note": ...},
      "power": {"status": ..., "note": ...},
    }
    """

    summary = {
        "status": "ok",
        "temp": {"status": "ok", "note": "Суттєвих відхилень температури не виявлено."},
        "humidity": {"status": "ok", "note": "Суттєвих відхилень вологості не виявлено."},
        "power": {"status": "ok", "note": "Проблем з живленням не виявлено."},
    }

    recs: list[dict] = []

    if df.empty:
        summary["status"] = "info"
        return summary, recs

    # Аналізуємо весь обраний період (df вже відфільтрований за датами в main)
    df_win = df

    temp_cols = [c for c in ["temp1", "temp2", "temp3", "temp4"] if c in df_win.columns]
    hum_cols = [c for c in ["hum1", "hum2"] if c in df_win.columns]

    severity_order = {"ok": 0, "info": 1, "warning": 2, "critical": 3}

    def update_status(current: str, new: str) -> str:
        return new if severity_order.get(new, 0) > severity_order.get(current, 0) else current

    # ----- 1. Температура: час поза діапазоном + відхилення від уставки -----
    if temp_cols:
        temps = df_win[temp_cols]
        any_out = (temps.lt(temp_min).any(axis=1)) | (temps.gt(temp_max).any(axis=1))
        out_frac = float(any_out.mean()) if len(any_out) > 0 else 0.0

        if out_frac > 0.1:
            severity = "warning" if out_frac < 0.3 else "critical"
            summary["temp"]["status"] = update_status(summary["temp"]["status"], severity)

            recs.append({
                "severity": severity,
                "title": "Температура часто виходить за допустимий діапазон",
                "details": (
                    f"За обраний період приблизно {out_frac*100:.1f}% вимірювань "
                    f"перевищували допустимий інтервал [{temp_min:.1f}; {temp_max:.1f}] °C. "
                    f"Рекомендується перевірити роботу нагрівачів та теплоізоляцію камери."
                )
            })

            summary["temp"]["note"] = (
                f"Температура виходила за межі [{temp_min:.1f}; {temp_max:.1f}] °C "
                f"приблизно у {out_frac*100:.1f}% вимірювань."
            )
        else:
            summary["temp"]["note"] = (
                f"Температура в більшості вимірювань знаходилася в межах "
                f"[{temp_min:.1f}; {temp_max:.1f}] °C."
            )

        # Відхилення від уставки, якщо є setpoint_temp
        if "setpoint_temp" in df_win.columns and df_win["setpoint_temp"].notna().any():
            valid = df_win["setpoint_temp"].notna()
            for col in temp_cols:
                v = valid & df_win[col].notna()
                if not v.any():
                    continue
                diff = df_win.loc[v, col] - df_win.loc[v, "setpoint_temp"]
                mae = float(diff.abs().mean())
                if mae > 0.4:
                    summary["temp"]["status"] = update_status(summary["temp"]["status"], "warning")
                    recs.append({
                        "severity": "warning",
                        "title": f"Відхилення датчика {col} від заданої температури",
                        "details": (
                            f"Середнє відхилення датчика {col} від уставки становить ≈ {mae:.2f} °C. "
                            "Можливо, потрібна калібровка датчика або перевірка повітряних потоків у камері."
                        )
                    })

        # Рівномірність прогріву
        if len(temp_cols) >= 2:
            tvals = df_win[temp_cols]
            delta_T = tvals.max(axis=1) - tvals.min(axis=1)
            mean_delta = float(delta_T.mean())
            if mean_delta > 0.7:
                summary["temp"]["status"] = update_status(summary["temp"]["status"], "warning")
                recs.append({
                    "severity": "warning",
                    "title": "Нерівномірний прогрів по датчиках",
                    "details": (
                        f"Середня різниця між температурними датчиками становить ≈ {mean_delta:.2f} °C. "
                        "Рекомендується перевірити розташування датчиків, вентиляцію та циркуляцію повітря."
                    )
                })

    # ----- 2. Вологість: час поза діапазоном -----
    if hum_cols:
        hums = df_win[hum_cols]
        any_out_h = (hums.lt(hum_min).any(axis=1)) | (hums.gt(hum_max).any(axis=1))
        out_frac_h = float(any_out_h.mean()) if len(any_out_h) > 0 else 0.0

        if out_frac_h > 0.1:
            severity = "warning" if out_frac_h < 0.3 else "critical"
            summary["humidity"]["status"] = update_status(summary["humidity"]["status"], severity)

            recs.append({
                "severity": severity,
                "title": "Вологість часто поза допустимим діапазоном",
                "details": (
                    f"За обраний період приблизно {out_frac_h*100:.1f}% вимірювань "
                    f"виходили за інтервал [{hum_min:.0f}; {hum_max:.0f}] %. "
                    "Рекомендується перевірити зволожувач, вентиляцію та герметичність камери."
                )
            })

            summary["humidity"]["note"] = (
                f"Вологість виходила за межі [{hum_min:.0f}; {hum_max:.0f}] % "
                f"приблизно у {out_frac_h*100:.1f}% вимірювань."
            )
        else:
            summary["humidity"]["note"] = (
                f"Вологість здебільшого знаходилася в межах [{hum_min:.0f}; {hum_max:.0f}] %."
            )

    # ----- 3. Аналіз журналу аварій (alerts) -----
    if alerts_df is not None and not alerts_df.empty:
        alerts_df = alerts_df.copy()
        alerts_df["ts"] = pd.to_datetime(alerts_df["ts"])
        latest_ts = df["ts"].max()
        alert_window_start = latest_ts - pd.Timedelta(days=3)
        alerts_win = alerts_df[alerts_df["ts"] >= alert_window_start]

        if not alerts_win.empty:
            for param_key, param_name in [("temperature", "temp"), ("humidity", "humidity"), ("power", "power")]:
                sub = alerts_win[alerts_win["parameter"] == param_key]
                if sub.empty:
                    continue

                total = len(sub)
                crit_frac = float((sub["severity"] == "critical").mean())

                if param_key == "power" and total >= 1:
                    sev = "critical" if crit_frac > 0.2 else "warning"
                    summary["power"]["status"] = update_status(summary["power"]["status"], sev)
                    recs.append({
                        "severity": sev,
                        "title": "Проблеми з живленням",
                        "details": (
                            f"За останні 3 дні зареєстровано {total} попереджень щодо живлення "
                            f"(критичних ≈ {crit_frac*100:.1f}%). "
                            "Рекомендується перевірити акумулятор, зарядний пристрій та стабільність "
                            "основної мережі."
                        )
                    })
                    summary["power"]["note"] = (
                        f"Зафіксовано {total} подій, пов'язаних з живленням за останні 3 дні."
                    )
                elif param_key == "temperature" and total >= 3:
                    sev = "warning"
                    summary["temp"]["status"] = update_status(summary["temp"]["status"], sev)
                    recs.append({
                        "severity": sev,
                        "title": "Часті температурні аварії",
                        "details": (
                            f"За останні 3 дні зареєстровано {total} аварій/попереджень по температурі. "
                            "Рекомендується перевірити стабільність роботи нагрівачів і розташування датчиків."
                        )
                    })
                elif param_key == "humidity" and total >= 3:
                    sev = "warning"
                    summary["humidity"]["status"] = update_status(summary["humidity"]["status"], sev)
                    recs.append({
                        "severity": sev,
                        "title": "Часті аварії по вологості",
                        "details": (
                            f"За останні 3 дні зареєстровано {total} аварій/попереджень по вологості. "
                            "Рекомендується перевірити рівень води в зволожувачі та його працездатність."
                        )
                    })

    # ----- 4. Прогноз тренду температури (лінійна регресія) -----
    # Локальний аналіз для останнього періоду (беремо максимум 48 год)
    latest_ts = df_win["ts"].max()
    win2_start = latest_ts - pd.Timedelta(hours=48)
    df_trend = df_win[df_win["ts"] >= win2_start]

    for col in temp_cols:
        s = df_trend[["ts", col]].dropna()
        if len(s) < 20:
            continue

        t0 = s["ts"].iloc[0]
        x = (s["ts"] - t0).dt.total_seconds() / 3600.0
        y = s[col].values

        try:
            a, b = np.polyfit(x, y, 1)
        except Exception:
            continue

        horizon_hours = 2
        x_h = (latest_ts + pd.Timedelta(hours=horizon_hours) - t0).total_seconds() / 3600.0
        y_h = a * x_h + b

        if y_h < temp_min - 0.3 or y_h > temp_max + 0.3:
            summary["temp"]["status"] = update_status(summary["temp"]["status"], "warning")
            direction = "знижується" if a < 0 else "зростає"
            recs.append({
                "severity": "warning",
                "title": f"Небажаний тренд температури за даними {col}",
                "details": (
                    f"За останній період тренд датчика {col} показує, що температура {direction}. "
                    f"Прогноз на +{horizon_hours} год: ≈ {y_h:.2f} °C "
                    f"(діапазон норми: [{temp_min:.1f}; {temp_max:.1f}] °C). "
                    "Рекомендується перевірити налаштування нагрівачів та режим роботи."
                )
            })

    # ----- 5. Якщо серйозних проблем не знайшли -----
    # Визначаємо загальний статус
    overall = "ok"
    for k in ["temp", "humidity", "power"]:
        overall = update_status(overall, summary[k]["status"])
    summary["status"] = overall

    if not recs:
        summary["status"] = "ok"
        recs.append({
            "severity": "info",
            "title": "Система працює в допустимих межах",
            "details": (
                "За обраний період не виявлено суттєвих відхилень від заданих діапазонів "
                "температури та вологості. Режим роботи можна вважати стабільним."
            )
        })

    # Сортуємо: critical > warning > info
    order = {"critical": 0, "warning": 1, "info": 2}
    recs.sort(key=lambda r: order.get(r["severity"], 3))

    return summary, recs


def get_last_program_start():
    """
    Повертає інформацію про останній запуск програми інкубації
    з таблиці commands (тип 'start_program').
    """
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT ts, payload_json
        FROM commands
        WHERE command_type = 'start_program'
        ORDER BY ts DESC
        LIMIT 1;
        """
    )
    row = cur.fetchone()
    conn.close()

    if not row:
        return None

    ts_str, payload_json = row
    try:
        payload = json.loads(payload_json)
    except json.JSONDecodeError:
        payload = {}

    program = payload.get("program")
    start_ts_str = payload.get("start_ts", ts_str)

    start_ts = safe_parse_ts(start_ts_str)
    if start_ts is None:
        start_ts = safe_parse_ts(ts_str)
    if start_ts is None:
        return None

    return {"ts": start_ts, "program": program}


def get_global_meas_start_ts():
    """
    Повертає найперший час вимірювань з таблиці measurements.
    """
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT MIN(ts) FROM measurements;")
    row = cur.fetchone()
    conn.close()

    if not row or row[0] is None:
        return None

    return safe_parse_ts(row[0])


def get_global_meas_end_ts():
    """
    Повертає останній час вимірювань з таблиці measurements.
    """
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT MAX(ts) FROM measurements;")
    row = cur.fetchone()
    conn.close()

    if not row or row[0] is None:
        return None

    return safe_parse_ts(row[0])


def load_program_profiles():
    """
    Завантажує профілі програм (programs + program_steps) з БД.
    Повертає словник:
    {
      'chicken': {
          'name': 'Курячі яйця',
          'total_days': 21,
          'steps': DataFrame(...)
      },
      ...
    }
    """
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    # Завантажимо програми
    cur.execute("SELECT id, code, name, total_days, description FROM programs;")
    rows = cur.fetchall()

    if not rows:
        conn.close()
        return {}

    programs = {}
    for pid, code, name, total_days, desc in rows:
        programs[code] = {
            "id": pid,
            "code": code,
            "name": name,
            "total_days": total_days,
            "description": desc or "",
            "steps": None,
        }

    # Завантажимо кроки
    cur.execute(
        """
        SELECT program_id, day_from, day_to, temp_set, hum_set, note
        FROM program_steps
        ORDER BY program_id, day_from;
        """
    )
    step_rows = cur.fetchall()
    conn.close()

    # Розкладемо кроки по програмах
    for program_id, day_from, day_to, temp_set, hum_set, note in step_rows:
        for p in programs.values():
            if p["id"] == program_id:
                if p["steps"] is None:
                    p["steps"] = []
                p["steps"].append({
                    "day_from": day_from,
                    "day_to": day_to,
                    "temp_set": temp_set,
                    "hum_set": hum_set,
                    "note": note or "",
                })
                break

    # Перетворимо списки кроків у DataFrame
    for p in programs.values():
        if p["steps"] is not None:
            df_steps = pd.DataFrame(p["steps"])
            # Зробимо більш читабельні колонки
            if not df_steps.empty:
                df_steps = df_steps.assign(
                    days=lambda d: d["day_from"].astype(str) + "–" + d["day_to"].astype(str)
                )[
                    ["days", "temp_set", "hum_set", "note"]
                ]
                df_steps.columns = ["Дні", "Температура, °C", "Вологість, %", "Примітка"]
            p["steps"] = df_steps

    return programs

# ---------- ГОЛОВНИЙ ІНТЕРФЕЙС ----------


def main():
    st.set_page_config(
        page_title="Інкубатор — моніторинг",
        layout="wide"
    )

    st.title("Інформаційна система моніторингу інкубатора")

    # --- Панель зліва ---
    st.sidebar.header("Налаштування завантаження")

    limit = st.sidebar.slider(
        "Кількість останніх вимірювань, які завантажувати",
        min_value=100,
        max_value=8000,
        value=3000,
        step=100,
    )

    df = load_data(limit)

    if df.empty:
        st.warning("У базі поки немає даних. Запусти collector.py або reset_and_generate_25days.py.")
        return

    # --------- ФІЛЬТР ЗА ПЕРІОДОМ ---------
    st.sidebar.header("Фільтр за періодом")

    min_ts = df["ts"].min().date()
    max_ts = df["ts"].max().date()

    date_range = st.sidebar.date_input(
        "Показувати дані за період:",
        (min_ts, max_ts),
    )

    if isinstance(date_range, date):
        start_date = end_date = date_range
    else:
        start_date, end_date = date_range

    if start_date < min_ts:
        start_date = min_ts
    if end_date > max_ts:
        end_date = max_ts

    mask = (df["ts"].dt.date >= start_date) & (df["ts"].dt.date <= end_date)
    df = df.loc[mask]

    if df.empty:
        st.warning("За обраний період даних немає.")
        return

    # --------- НОРМАТИВИ ДЛЯ АНАЛІТИКИ ---------
    st.sidebar.header("Нормативи для аналізу")

    temp_min = st.sidebar.number_input(
        "Мін. допустима температура, °C",
        30.0, 45.0, 36.2, 0.1
    )
    temp_max = st.sidebar.number_input(
        "Макс. допустима температура, °C",
        30.0, 45.0, 38.5, 0.1
    )

    hum_min = st.sidebar.number_input(
        "Мін. допустима вологість, %",
        20.0, 100.0, 45.0, 1.0
    )
    hum_max = st.sidebar.number_input(
        "Макс. допустима вологість, %",
        20.0, 100.0, 80.0, 1.0
    )

    temp_sensors = ["temp1", "temp2", "temp3", "temp4"]
    hum_sensors = ["hum1", "hum2"]

    # --------- ВИБІР СЕНСОРІВ ДЛЯ ГРАФІКІВ ---------
    st.sidebar.header("Які сенсори показувати")

    st.sidebar.markdown("**Температура**")
    show_t1 = st.sidebar.checkbox("Темп. 1", value=True)
    show_t2 = st.sidebar.checkbox("Темп. 2", value=True)
    show_t3 = st.sidebar.checkbox("Темп. 3", value=True)
    show_t4 = st.sidebar.checkbox("Темп. 4", value=True)

    temp_cols = []
    if show_t1:
        temp_cols.append("temp1")
    if show_t2:
        temp_cols.append("temp2")
    if show_t3:
        temp_cols.append("temp3")
    if show_t4:
        temp_cols.append("temp4")

    st.sidebar.markdown("**Вологість**")
    show_h1 = st.sidebar.checkbox("Вологість 1", value=True)
    show_h2 = st.sidebar.checkbox("Вологість 2", value=True)

    hum_cols = []
    if show_h1:
        hum_cols.append("hum1")
    if show_h2:
        hum_cols.append("hum2")

    # --- Поточний стан (останній запис) ---
    latest = df.iloc[-1]

    tabs = st.tabs(["Моніторинг", "Аналітика", "Живлення та керування", "Журнал подій"])

    # ======================= ТАБ 1: МОНІТОРИНГ =======================
    with tabs[0]:
        st.subheader("Поточний стан інкубатора")

        col1, col2, col3, col4 = st.columns(4)

        with col1:
            st.metric(
                "Температура 1",
                f"{latest['temp1']:.2f} °C" if pd.notna(latest["temp1"]) else "—",
            )
            st.metric(
                "Температура 2",
                f"{latest['temp2']:.2f} °C" if pd.notna(latest["temp2"]) else "—",
            )
            st.metric(
                "Температура 3",
                f"{latest['temp3']:.2f} °C" if pd.notna(latest["temp3"]) else "—",
            )
            st.metric(
                "Температура 4",
                f"{latest['temp4']:.2f} °C" if pd.notna(latest["temp4"]) else "—",
            )

        with col2:
            st.metric(
                "Вологість 1",
                f"{latest['hum1']:.2f} %" if pd.notna(latest["hum1"]) else "—",
            )
            st.metric(
                "Вологість 2",
                f"{latest['hum2']:.2f} %" if pd.notna(latest["hum2"]) else "—",
            )
            if pd.notna(latest.get("setpoint_temp", None)):
                st.metric(
                    "Цільова температура",
                    f"{latest['setpoint_temp']:.2f} °C",
                )

        with col3:
            st.metric("Нагрівач 1", "ON" if latest.get("heater1_on", 0) == 1 else "OFF")
            st.metric("Нагрівач 2", "ON" if latest.get("heater2_on", 0) == 1 else "OFF")
            st.metric(
                "Режим нагріву",
                int(latest["heater_mode"]) if pd.notna(latest["heater_mode"]) else "—",
            )

        with col4:
            st.metric(
                "Зволожувач",
                "ON" if latest.get("humidifier_on", 0) == 1 else "OFF"
            )
            st.metric(
                "Вентилятор",
                "ON" if latest.get("fan_on", 0) == 1 else "OFF"
            )
            st.metric(
                "Вентиляція (решітка)",
                "ON" if latest.get("ventilation_on", 0) == 1 else "OFF"
            )

        power = "резервне" if latest.get("on_backup", 0) == 1 else "основне"
        backup_u = latest.get("backup_voltage", None)
        backup_str = f"{backup_u} В" if pd.notna(backup_u) else "—"

        st.caption(
            f"Час останнього вимірювання: {latest['ts']} | "
            f"Живлення: {power} (U≈{backup_str})"
        )

        st.markdown("---")

        # --- Графіки температури ---
        st.subheader("Температура в інкубаторі")

        if temp_cols:
            temp_df = df[["ts"] + temp_cols].copy()
            for c in temp_cols:
                temp_df[c] = temp_df[c].clip(lower=30.0, upper=40.0)
            temp_df = thin_df_for_chart(temp_df)
            temp_df = temp_df.set_index("ts")
            st.line_chart(temp_df, height=300)
        else:
            st.info("Оберіть хоча б один температурний сенсор у лівій панелі.")

        # --- Графіки вологості ---
        st.subheader("Вологість в інкубаторі")

        if hum_cols:
            hum_df = df[["ts"] + hum_cols].copy()
            for c in hum_cols:
                hum_df[c] = hum_df[c].clip(lower=30.0, upper=100.0)
            hum_df = thin_df_for_chart(hum_df)
            hum_df = hum_df.set_index("ts")
            st.line_chart(hum_df, height=300)
        else:
            st.info("Оберіть хоча б один датчик вологості у лівій панелі.")

    # ======================= ТАБ 2: АНАЛІТИКА =======================
    with tabs[1]:
        st.subheader("Аналітичні графіки та показники")

        # --- Графік стабільності температури (відхилення від уставки) ---
        with st.expander("Стабільність температури (відхилення від уставки)", expanded=False):
            if "setpoint_temp" in df.columns and df["setpoint_temp"].notna().any():
                if temp_cols:
                    dev_df = df[["ts", "setpoint_temp"] + temp_cols].copy()
                    for col in temp_cols:
                        dev_df[col] = dev_df[col] - dev_df["setpoint_temp"]
                    dev_df = dev_df[["ts"] + temp_cols]
                    dev_df = thin_df_for_chart(dev_df)
                    dev_df = dev_df.set_index("ts")
                    st.line_chart(dev_df, height=250)
                    st.caption("Показано різницю: tempX - setpoint_temp (°C). Чим ближче до 0, тим стабільніший режим.")
                else:
                    st.info("Оберіть хоча б один температурний сенсор, щоб побачити відхилення.")
            else:
                st.info("У даних відсутня або порожня уставка (setpoint_temp).")

        # --- Рівномірність прогріву (max-min між датчиками) ---
        with st.expander("Рівномірність прогріву (макс-мін між датчиками)", expanded=False):
            existing_t_cols = [c for c in temp_sensors if c in df.columns and df[c].notna().any()]
            if len(existing_t_cols) >= 2:
                tvals = df[["ts"] + existing_t_cols].copy()
                tvals["delta_T"] = tvals[existing_t_cols].max(axis=1) - tvals[existing_t_cols].min(axis=1)
                uniform_df = tvals[["ts", "delta_T"]]
                uniform_df = thin_df_for_chart(uniform_df)
                uniform_df = uniform_df.set_index("ts")
                st.line_chart(uniform_df, height=250)
                st.caption("ΔT = max(temp_i) - min(temp_i). Чим менша різниця, тим рівномірніший прогрів.")
            else:
                st.info("Недостатньо температурних сенсорів для оцінки рівномірності (потрібно як мінімум 2).")

        # --- Різниця температур сенсорів відносно датчика 1 ---
        with st.expander("Різниця температур сенсорів відносно датчика 1", expanded=False):
            if "temp1" in df.columns and df["temp1"].notna().any():
                diff_cols = {}
                if "temp2" in df.columns:
                    diff_cols["temp2 - temp1"] = df["temp2"] - df["temp1"]
                if "temp3" in df.columns:
                    diff_cols["temp3 - temp1"] = df["temp3"] - df["temp1"]
                if "temp4" in df.columns:
                    diff_cols["temp4 - temp1"] = df["temp4"] - df["temp1"]

                if diff_cols:
                    diff_df = pd.DataFrame({"ts": df["ts"], **diff_cols})
                    diff_df = thin_df_for_chart(diff_df)
                    diff_df = diff_df.set_index("ts")
                    st.line_chart(diff_df, height=250)
                    st.caption("Показано різницю між датчиками та temp1 (°C).")
                else:
                    st.info("Немає інших температурних сенсорів окрім temp1.")
            else:
                st.info("Для обчислення різниці потрібні дані з датчика temp1.")

        # --------- АНАЛІТИКА ЗА ПЕРІОД (Таблиці) ---------
        with st.expander("Детальна аналітика за період", expanded=False):
            st.markdown("### Статистика температури та вологості")

            temp_stats_rows = []
            has_setpoint = "setpoint_temp" in df.columns and df["setpoint_temp"].notna().any()

            for col in temp_sensors:
                if col in df.columns and df[col].notna().any():
                    s = df[col].dropna()
                    mean_val = s.mean()
                    min_val = s.min()
                    max_val = s.max()
                    var_val = s.var()

                    mae_val = None
                    if has_setpoint:
                        valid = df[col].notna() & df["setpoint_temp"].notna()
                        if valid.any():
                            diff = df.loc[valid, col] - df.loc[valid, "setpoint_temp"]
                            mae_val = diff.abs().mean()

                    out_mask = (df[col] < temp_min) | (df[col] > temp_max)
                    out_pct = float(out_mask.mean() * 100.0)

                    temp_stats_rows.append({
                        "Сенсор": col,
                        "Середнє": f"{mean_val:.2f} °C",
                        "Мін": f"{min_val:.2f} °C",
                        "Макс": f"{max_val:.2f} °C",
                        "Дисперсія": f"{var_val:.4f}",
                        "MAE від уставки": f"{mae_val:.3f} °C" if mae_val is not None else "—",
                        "Поза діапазоном": f"{out_pct:.1f} %",
                    })

            if temp_stats_rows:
                st.markdown("**Показники температури (по кожному датчику):**")
                temp_stats_df = pd.DataFrame(temp_stats_rows)
                st.table(temp_stats_df)
            else:
                st.info("Недостатньо даних для розрахунку температурної статистики.")

            hum_stats_rows = []
            for col in hum_sensors:
                if col in df.columns and df[col].notna().any():
                    s = df[col].dropna()
                    mean_val = s.mean()
                    min_val = s.min()
                    max_val = s.max()
                    var_val = s.var()

                    out_mask = (df[col] < hum_min) | (df[col] > hum_max)
                    out_pct = float(out_mask.mean() * 100.0)

                    hum_stats_rows.append({
                        "Сенсор": col,
                        "Середнє": f"{mean_val:.2f} %",
                        "Мін": f"{min_val:.2f} %",
                        "Макс": f"{max_val:.2f} %",
                        "Дисперсія": f"{var_val:.4f}",
                        "Поза діапазоном": f"{out_pct:.1f} %",
                    })

            if hum_stats_rows:
                st.markdown("**Показники вологості:**")
                hum_stats_df = pd.DataFrame(hum_stats_rows)
                st.table(hum_stats_df)
            else:
                st.info("Недостатньо даних для розрахунку статистики вологості.")

        # --------- AI-аналітика / рекомендації ---------
        with st.expander("Рекомендації системи (AI-аналітика)", expanded=True):
            # Візьмемо alerts із БД, щоб враховувати аварії в рекомендаціях
            try:
                alerts_full = load_alerts(limit=500)
            except Exception:
                alerts_full = pd.DataFrame()

            summary, recs = compute_ai_recommendations(
                df=df,
                temp_min=temp_min,
                temp_max=temp_max,
                hum_min=hum_min,
                hum_max=hum_max,
                alerts_df=alerts_full,
            )

            # Загальний статус
            status = summary["status"]
            if status == "critical":
                st.markdown("🔴 **Загальний статус системи: КРИТИЧНИЙ**")
            elif status == "warning":
                st.markdown("🟠 **Загальний статус системи: Є відхилення**")
            else:
                st.markdown("🟢 **Загальний статус системи: В межах норми**")

            # Короткий огляд по параметрах
            col_s1, col_s2, col_s3 = st.columns(3)
            with col_s1:
                st.markdown("**Температура**")
                st.markdown(f"Статус: `{summary['temp']['status']}`")
                st.caption(summary["temp"]["note"])
            with col_s2:
                st.markdown("**Вологість**")
                st.markdown(f"Статус: `{summary['humidity']['status']}`")
                st.caption(summary["humidity"]["note"])
            with col_s3:
                st.markdown("**Живлення**")
                st.markdown(f"Статус: `{summary['power']['status']}`")
                st.caption(summary["power"]["note"])

            st.markdown("---")

            # Детальні рекомендації
            if not recs:
                st.info("Поки що немає рекомендацій.")
            else:
                for r in recs:
                    sev = r["severity"]
                    if sev == "critical":
                        prefix = "🔴 **Критично:** "
                    elif sev == "warning":
                        prefix = "🟠 **Попередження:** "
                    else:
                        prefix = "🟢 **Інформація:** "

                    st.markdown(prefix + r["title"])
                    st.markdown(
                        f"<span style='font-size: 0.9em;'>{r['details']}</span>",
                        unsafe_allow_html=True
                    )
                    st.markdown("---")

        # --------- ПРОФІЛІ ПРОГРАМ ІНКУБАЦІЇ (ТАБЛИЦІ) ---------
        with st.expander("Профілі програм інкубації (курячі, гусині, перепелячі яйця)", expanded=False):
            profiles = load_program_profiles()

            if not profiles:
                st.info("Профілі програм поки не налаштовані. Запусти init_programs.py, щоб їх створити.")
            else:
                # Відсортуємо кодами, щоб порядок був стабільний
                for code in sorted(profiles.keys()):
                    p = profiles[code]
                    st.markdown(f"### {p['name']}  _(код: {p['code']}, тривалість: {p['total_days']} днів)_")

                    if p["description"]:
                        st.caption(p["description"])

                    if p["steps"] is None or p["steps"].empty:
                        st.warning("Для цієї програми ще не задані кроки.")
                    else:
                        st.table(p["steps"])

    # ======================= ТАБ 3: ЖИВЛЕННЯ ТА КЕРУВАННЯ =======================
    with tabs[2]:
        st.subheader("Резервне живлення (напруга акумулятора)")

        backup_df = df[["ts", "backup_voltage"]].copy()
        backup_df["backup_voltage"] = backup_df["backup_voltage"].clip(lower=11.0, upper=12.6)
        backup_df["max_voltage"] = 12.6
        backup_df["charge_threshold"] = 12.4
        backup_df = thin_df_for_chart(backup_df)
        backup_df = backup_df.set_index("ts")

        st.line_chart(backup_df[["backup_voltage", "max_voltage", "charge_threshold"]], height=250)
        st.caption("Лінія 12.6 В — максимальна напруга батареї, 12.4 В — поріг початку заряджання.")

        st.markdown("---")

        # --- Інформація про програму інкубації ---
        st.subheader("Програма інкубації")

        prog_info = get_last_program_start()
        if prog_info:
            program_names = {
                "chicken": "Курячі яйця",
                "goose": "Гусині яйця",
                "quail": "Перепелячі яйця",
            }
            prog_label = program_names.get(prog_info["program"], prog_info["program"] or "невідомо")
            start_ts = prog_info["ts"]

            latest_ts_global = get_global_meas_end_ts()
            if latest_ts_global is None:
                latest_ts_global = df["ts"].max()

            day_num = (latest_ts_global.date() - start_ts.date()).days + 1
            if day_num < 1:
                day_num = 1
            # щоб не показувало більше 25 для симуляції 25 днів
            day_num = min(day_num, 25)

            st.markdown(f"**Активна програма:** {prog_label}")
            st.markdown(f"**Початок програми:** {start_ts.strftime('%Y-%m-%d %H:%M')} (день {day_num})")
        else:
            st.info("Програма інкубації ще не запускалась.")

        st.markdown("### Запустити нову програму")

        with st.form("start_program_form"):
            program = st.selectbox(
                "Тип програми",
                options=["chicken", "goose", "quail"],
                format_func=lambda p: {
                    "chicken": "Курячі яйця",
                    "goose": "Гусині яйця",
                    "quail": "Перепелячі яйця",
                }[p],
            )
            submit_prog = st.form_submit_button("Почати програму")

            if submit_prog:
                meas_start_ts = get_global_meas_start_ts()
                if meas_start_ts is None:
                    meas_start_ts = datetime.utcnow()

                start_ts_str = meas_start_ts.isoformat()
                payload = {"program": program, "start_ts": start_ts_str}
                insert_command("start_program", payload)

                st.success(
                    f"Команду запуску програми ({program}) додано в чергу. "
                    f"Початок програми: {meas_start_ts}."
                )

        st.markdown("### Рестарт програми")

        if st.button("Рестартувати програму інкубації"):
            payload = {"reason": "manual_restart"}
            insert_command("restart_program", payload)
            st.warning("Команду рестарту програми додано в чергу.")

        st.markdown("### Завершити програму")

        if st.button("Завершити програму інкубації"):
            payload = {"reason": "manual_stop"}
            insert_command("stop_program", payload)
            st.info("Команду завершення програми додано в чергу.")

        st.markdown("---")

        # --- Глобальні метрики (легкі) ---
        temp_any = None
        if any(col in df.columns for col in temp_sensors):
            temp_stack = []
            for col in temp_sensors:
                if col in df.columns:
                    temp_stack.append(df[col])
            if temp_stack:
                temp_any_series = pd.concat(temp_stack, axis=1)
                temp_any = (
                    (temp_any_series.lt(temp_min).any(axis=1)) |
                    (temp_any_series.gt(temp_max).any(axis=1))
                )

        hum_any = None
        if any(col in df.columns for col in hum_sensors):
            hum_stack = []
            for col in hum_sensors:
                if col in df.columns:
                    hum_stack.append(df[col])
            if hum_stack:
                hum_any_series = pd.concat(hum_stack, axis=1)
                hum_any = (
                    (hum_any_series.lt(hum_min).any(axis=1)) |
                    (hum_any_series.gt(hum_max).any(axis=1))
                )

        col_a, col_b = st.columns(2)

        if temp_any is not None:
            temp_out_pct = 100.0 * temp_any.mean()
            col_a.metric(
                "Час поза діапазоном температури (хоча б один датчик)",
                f"{temp_out_pct:.1f} %",
                help=f"Відсоток вимірювань, де хоча б один датчик вийшов за [{temp_min}; {temp_max}] °C",
            )

        if hum_any is not None:
            hum_out_pct = 100.0 * hum_any.mean()
            col_b.metric(
                "Час поза діапазоном вологості (хоча б один датчик)",
                f"{hum_out_pct:.1f} %",
                help=f"Відсоток вимірювань, де хоч один датчик вийшов за [{hum_min}; {hum_max}] %",
            )

        st.markdown("---")

        # --------- УПРАВЛІННЯ ІНКУБАТОРОМ ---------
        st.subheader("Управління інкубатором")

        col_ctrl1, col_ctrl2 = st.columns(2)

        with col_ctrl1:
            st.markdown("### Задання нової цільової температури")

            with st.form("set_temp_form"):
                new_temp = st.number_input(
                    "Нова цільова температура, °C",
                    min_value=30.0,
                    max_value=45.0,
                    value=float(latest.get("setpoint_temp", 37.8)) if pd.notna(latest.get("setpoint_temp", None)) else 37.8,
                    step=0.1,
                )
                submit_temp = st.form_submit_button("Надіслати команду на зміну температури")

                if submit_temp:
                    insert_command("set_temp", {"setpoint_temp": new_temp})
                    st.success(f"Команду на зміну температури до {new_temp:.1f} °C додано в чергу.")

            st.markdown("### Режим інкубатора")

            with st.form("mode_form"):
                mode = st.selectbox(
                    "Режим",
                    options=["normal", "pause", "cooling"],
                    format_func=lambda m: {
                        "normal": "Нормальна робота",
                        "pause": "Пауза (утримання стану)",
                        "cooling": "Охолодження"
                    }[m],
                )
                submit_mode = st.form_submit_button("Надіслати команду зміни режиму")

                if submit_mode:
                    insert_command("set_mode", {"mode": mode})
                    st.success("Команду зміни режиму додано в чергу.")

        with col_ctrl2:
            st.markdown("### Останні команди")

            cmd_df = load_recent_commands(20)
            if cmd_df.empty:
                st.info("Поки що команд не відправляли.")
            else:
                st.dataframe(cmd_df)

        st.markdown("---")
        with st.expander("Показати сирі дані (таблиця)", expanded=False):
            st.dataframe(df.tail(200))

    # ======================= ТАБ 4: ЖУРНАЛ ПОДІЙ =======================
    with tabs[3]:
        st.subheader("Журнал подій та аварій")

        col_f1, col_f2 = st.columns(2)
        with col_f1:
            st.markdown("**Фільтри для аварій**")
            severities = st.multiselect(
                "Рівень важливості",
                options=["critical", "warning", "info"],
                default=["critical", "warning"],
            )
            parameters = st.multiselect(
                "Параметри",
                options=["temperature", "humidity", "power"],
                default=["temperature", "humidity", "power"],
            )

        with col_f2:
            st.markdown("**Обмеження кількості записів**")
            limit_alerts = st.slider(
                "Скільки останніх аварій показувати",
                min_value=50,
                max_value=1000,
                value=300,
                step=50,
            )
            limit_events = st.slider(
                "Скільки останніх подій показувати",
                min_value=50,
                max_value=1000,
                value=300,
                step=50,
            )

        st.markdown("---")

        # ----- АВАРІЇ -----
        st.markdown("### Аварії та попередження (alerts)")
        alerts_df = load_alerts(limit_alerts)

        if alerts_df.empty:
            st.info("Аварій поки немає. Запусти generate_events_and_alerts.py, щоб проаналізувати дані.")
        else:
            if severities:
                alerts_df = alerts_df[alerts_df["severity"].isin(severities)]
            if parameters:
                alerts_df = alerts_df[alerts_df["parameter"].isin(parameters)]

            alerts_df = alerts_df.sort_values("ts", ascending=False)
            alerts_df = alerts_df.rename(columns={
                "ts": "Час",
                "severity": "Рівень",
                "parameter": "Параметр",
                "message": "Повідомлення",
                "measurement_id": "ID вимірювання",
            })

            st.dataframe(alerts_df, height=300, width='stretch')

        st.markdown("---")

        # ----- ПОДІЇ -----
        st.markdown("### Події системи (events)")
        events_df = load_events(limit_events)

        if events_df.empty:
            st.info("Подій поки немає. Запусти generate_events_and_alerts.py, щоб заповнити журнал.")
        else:
            events_df = events_df.sort_values("ts", ascending=False)
            events_df = events_df.rename(columns={
                "ts": "Час",
                "event_type": "Тип події",
                "source": "Джерело",
                "description": "Опис",
            })
            st.dataframe(events_df, height=300, width='stretch')


if __name__ == "__main__":
    main()
