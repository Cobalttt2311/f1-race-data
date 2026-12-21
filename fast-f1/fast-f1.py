import argparse
import json
import os
import shutil
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import fastf1
import pandas as pd
import psycopg2
import schedule
from psycopg2.extras import Json, execute_values
from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent
PARENT_DIR = BASE_DIR.parent
CACHE_DIR = BASE_DIR / ".fastf1_cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

# Load .env from fast-f1/ first, then parent f1-race-data/
for env_candidate in (BASE_DIR / ".env", PARENT_DIR / ".env"):
    if env_candidate.exists():
        load_dotenv(dotenv_path=env_candidate)
        break
else:
    load_dotenv()

DB_USER = os.getenv("DB_USER")
DB_PASSWORD = os.getenv("DB_PASSWORD")
DB_HOST = os.getenv("DB_HOST")
DB_PORT = int(os.getenv("DB_PORT", "5432"))
DB_NAME = os.getenv("DB_NAME")

if not all([DB_USER, DB_PASSWORD, DB_HOST, DB_NAME]):
    raise ValueError("Missing DB_USER, DB_PASSWORD, DB_HOST, or DB_NAME in environment.")

fastf1.Cache.enable_cache(str(CACHE_DIR))


def get_conn():
    return psycopg2.connect(
        dbname=DB_NAME,
        user=DB_USER,
        password=DB_PASSWORD,
        host=DB_HOST,
        port=DB_PORT,
    )


def ensure_tables(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS public.fastf1_practice_results (
            year INTEGER NOT NULL,
            round INTEGER NOT NULL,
            session_type VARCHAR(10) NOT NULL,
            position INTEGER,
            driver_id INTEGER,
            driver_code VARCHAR(10) NOT NULL,
            driver_name TEXT,
            constructor_id INTEGER,
            team_name TEXT,
            best_lap_ms DOUBLE PRECISION,
            best_lap_str VARCHAR(32),
            gap_str VARCHAR(32),
            compound VARCHAR(32),
            laps_completed INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_ff1_prac_yr_rnd
            ON public.fastf1_practice_results (year, round, session_type);

        CREATE TABLE IF NOT EXISTS public.fastf1_tyre_stints (
            year INTEGER NOT NULL,
            round INTEGER NOT NULL,
            session_type VARCHAR(10) NOT NULL,
            driver_id INTEGER,
            driver_code VARCHAR(10) NOT NULL,
            stint_number INTEGER NOT NULL,
            compound VARCHAR(32),
            lap_start INTEGER,
            lap_end INTEGER,
            tyre_life INTEGER,
            fresh_tyre BOOLEAN
        );
        CREATE INDEX IF NOT EXISTS idx_ff1_stints_yr_rnd
            ON public.fastf1_tyre_stints (year, round, session_type);

        CREATE TABLE IF NOT EXISTS public.fastf1_lap_details (
            year INTEGER NOT NULL,
            round INTEGER NOT NULL,
            session_type VARCHAR(10) NOT NULL,
            driver_id INTEGER,
            driver_code VARCHAR(10) NOT NULL,
            best_s1_ms DOUBLE PRECISION,
            best_s2_ms DOUBLE PRECISION,
            best_s3_ms DOUBLE PRECISION,
            speed_i1 DOUBLE PRECISION,
            speed_i2 DOUBLE PRECISION,
            speed_fl DOUBLE PRECISION,
            speed_st DOUBLE PRECISION,
            is_purple_s1 BOOLEAN DEFAULT FALSE,
            is_purple_s2 BOOLEAN DEFAULT FALSE,
            is_purple_s3 BOOLEAN DEFAULT FALSE
        );
        CREATE INDEX IF NOT EXISTS idx_ff1_lapdet_yr_rnd
            ON public.fastf1_lap_details (year, round, session_type);

        CREATE TABLE IF NOT EXISTS public.fastf1_car_telemetry (
            year INTEGER NOT NULL,
            round INTEGER NOT NULL,
            session_type VARCHAR(10) NOT NULL,
            driver_id INTEGER,
            driver_code VARCHAR(10) NOT NULL,
            lap_number INTEGER,
            lap_time_ms DOUBLE PRECISION,
            lap_time_str VARCHAR(32),
            points_json JSONB NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ff1_cartel_yr_rnd
            ON public.fastf1_car_telemetry (year, round, session_type);

        CREATE TABLE IF NOT EXISTS public.fastf1_circuit_corners (
            year INTEGER NOT NULL,
            round INTEGER NOT NULL,
            corners_json JSONB NOT NULL,
            PRIMARY KEY (year, round)
        );

        CREATE TABLE IF NOT EXISTS public.fastf1_weather (
            year INTEGER NOT NULL,
            round INTEGER NOT NULL,
            session_type VARCHAR(10) NOT NULL,
            air_temp_avg DOUBLE PRECISION,
            track_temp_avg DOUBLE PRECISION,
            humidity_avg DOUBLE PRECISION,
            wind_speed_avg DOUBLE PRECISION,
            rainfall BOOLEAN DEFAULT FALSE,
            PRIMARY KEY (year, round, session_type)
        );

        CREATE TABLE IF NOT EXISTS public.fastf1_race_laps (
            year INTEGER NOT NULL,
            round INTEGER NOT NULL,
            session_type VARCHAR(10) NOT NULL,
            driver_id INTEGER,
            driver_code VARCHAR(10) NOT NULL,
            lap_number INTEGER NOT NULL,
            lap_time_ms DOUBLE PRECISION,
            lap_time_sec DOUBLE PRECISION,
            is_pit_out BOOLEAN DEFAULT FALSE,
            is_pit_in BOOLEAN DEFAULT FALSE,
            compound VARCHAR(32)
        );
        CREATE INDEX IF NOT EXISTS idx_ff1_racelaps_yr_rnd
            ON public.fastf1_race_laps (year, round, session_type);

        CREATE TABLE IF NOT EXISTS public.fastf1_sprint_qualifying (
            year INTEGER NOT NULL,
            round INTEGER NOT NULL,
            position INTEGER,
            driver_id INTEGER,
            car_number INTEGER,
            driver_code VARCHAR(10) NOT NULL,
            driver_name TEXT,
            constructor_id INTEGER,
            team_name TEXT,
            sq1_ms DOUBLE PRECISION,
            sq1_str VARCHAR(32),
            sq2_ms DOUBLE PRECISION,
            sq2_str VARCHAR(32),
            sq3_ms DOUBLE PRECISION,
            sq3_str VARCHAR(32),
            PRIMARY KEY (year, round, driver_code)
        );
        CREATE INDEX IF NOT EXISTS idx_ff1_sq_yr_rnd
            ON public.fastf1_sprint_qualifying (year, round, position);
    """)


def load_id_lookups(cur) -> Dict[str, Dict[str, int]]:
    cur.execute('SELECT "driverId", "code", "forename" || \' \' || "surname" AS full_name FROM public.drivers;')
    drivers_by_code: Dict[str, int] = {}
    drivers_by_name: Dict[str, int] = {}
    for d_id, code, full_name in cur.fetchall():
        if code and str(code).strip():
            drivers_by_code[str(code).strip().upper()] = int(d_id)
        if full_name:
            drivers_by_name[str(full_name).strip().lower()] = int(d_id)

    cur.execute('SELECT "constructorId", "name" FROM public.constructors;')
    teams_by_name: Dict[str, int] = {}
    for c_id, name in cur.fetchall():
        if name:
            teams_by_name[str(name).strip().lower()] = int(c_id)

    return {
        "drivers_by_code": drivers_by_code,
        "drivers_by_name": drivers_by_name,
        "teams_by_name": teams_by_name,
    }


TEAM_ALIAS_MAP = {
    "red bull racing": "red bull",
    "oracle red bull racing": "red bull",
    "visa cash app rb": "rb f1 team",
    "racing bulls": "rb f1 team",
    "rb": "rb f1 team",
    "kick sauber": "sauber",
    "stake f1 team kick sauber": "sauber",
    "aston martin aramco": "aston martin",
    "alpine f1 team": "alpine",
    "moneygram haas f1 team": "haas f1 team",
    "haas": "haas f1 team",
    "scuderia ferrari": "ferrari",
    "mercedes-amg petronas": "mercedes",
}


def resolve_team_id(team_name: Optional[str], teams_by_name: Dict[str, int]) -> Optional[int]:
    if not team_name:
        return None
    t = str(team_name).strip().lower()
    if t in teams_by_name:
        return teams_by_name[t]
    alias = TEAM_ALIAS_MAP.get(t)
    if alias and alias in teams_by_name:
        return teams_by_name[alias]
    for db_name, cid in teams_by_name.items():
        if db_name in t or t in db_name:
            return cid
    return None


def td_to_ms(td) -> Optional[float]:
    if td is None or pd.isna(td):
        return None
    try:
        return round(float(td.total_seconds() * 1000.0), 3)
    except Exception:
        return None


def format_lap_ms(ms: Optional[float]) -> Optional[str]:
    if ms is None:
        return None
    total_s = ms / 1000.0
    mins = int(total_s // 60)
    secs = total_s - mins * 60
    if mins > 0:
        return f"{mins}:{secs:06.3f}"
    return f"{secs:.3f}"


def safe_float(val) -> Optional[float]:
    if val is None or pd.isna(val):
        return None
    try:
        return round(float(val), 2)
    except Exception:
        return None


def safe_int(val) -> Optional[int]:
    if val is None or pd.isna(val):
        return None
    try:
        return int(val)
    except Exception:
        return None


def sync_weather(cur, year: int, rnd: int, session_type: str, session) -> None:
    try:
        wd = session.weather_data
    except Exception:
        return
    if wd is None or wd.empty:
        return

    cur.execute(
        "DELETE FROM public.fastf1_weather WHERE year = %s AND round = %s AND session_type = %s;",
        (year, rnd, session_type),
    )
    cur.execute(
        """
        INSERT INTO public.fastf1_weather
            (year, round, session_type, air_temp_avg, track_temp_avg, humidity_avg, wind_speed_avg, rainfall)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s);
        """,
        (
            year,
            rnd,
            session_type,
            safe_float(wd["AirTemp"].mean()) if "AirTemp" in wd else None,
            safe_float(wd["TrackTemp"].mean()) if "TrackTemp" in wd else None,
            safe_float(wd["Humidity"].mean()) if "Humidity" in wd else None,
            safe_float(wd["WindSpeed"].mean()) if "WindSpeed" in wd else None,
            bool(wd["Rainfall"].astype(bool).any()) if "Rainfall" in wd else False,
        ),
    )


def get_laps_safe(session) -> Optional[pd.DataFrame]:
    try:
        laps = session.laps
        if laps is None or laps.empty:
            return None
        return laps
    except Exception:
        return None


def sync_practice_results(cur, year: int, rnd: int, session_type: str, session, lookups) -> int:
    laps = get_laps_safe(session)
    if laps is None:
        return 0

    rows = []
    for drv_code, drv_laps in laps.groupby("Driver"):
        code = str(drv_code).strip().upper()
        valid = drv_laps.dropna(subset=["LapTime"])
        fastest = valid.loc[valid["LapTime"].idxmin()] if not valid.empty else None
        best_ms = td_to_ms(fastest["LapTime"]) if fastest is not None else None
        team_name = str(drv_laps["Team"].dropna().iloc[0]) if not drv_laps["Team"].dropna().empty else None
        compound = str(fastest["Compound"]) if fastest is not None and pd.notna(fastest.get("Compound")) else None

        driver_name = None
        try:
            d_info = session.get_driver(code)
            if d_info is not None and pd.notna(d_info.get("FullName")):
                driver_name = str(d_info["FullName"])
        except Exception:
            pass

        d_id = lookups["drivers_by_code"].get(code)
        if not d_id and driver_name:
            d_id = lookups["drivers_by_name"].get(driver_name.lower())
        c_id = resolve_team_id(team_name, lookups["teams_by_name"])

        rows.append({
            "driver_id": d_id,
            "driver_code": code,
            "driver_name": driver_name or code,
            "constructor_id": c_id,
            "team_name": team_name,
            "best_lap_ms": best_ms,
            "best_lap_str": format_lap_ms(best_ms),
            "compound": compound,
            "laps_completed": int(len(drv_laps)),
        })

    rows.sort(key=lambda r: (r["best_lap_ms"] is None, r["best_lap_ms"] or 1e12))
    leader_ms = rows[0]["best_lap_ms"] if rows else None

    cur.execute(
        "DELETE FROM public.fastf1_practice_results WHERE year = %s AND round = %s AND session_type = %s;",
        (year, rnd, session_type),
    )
    for idx, r in enumerate(rows, start=1):
        gap_str = None
        if r["best_lap_ms"] is not None and leader_ms is not None:
            if idx == 1:
                gap_str = "LEADER"
            else:
                gap_str = f"+{(r['best_lap_ms'] - leader_ms) / 1000.0:.3f}s"
        cur.execute(
            """
            INSERT INTO public.fastf1_practice_results
                (year, round, session_type, position, driver_id, driver_code, driver_name,
                 constructor_id, team_name, best_lap_ms, best_lap_str, gap_str, compound, laps_completed)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
            """,
            (
                year,
                rnd,
                session_type,
                idx,
                r["driver_id"],
                r["driver_code"],
                r["driver_name"],
                r["constructor_id"],
                r["team_name"],
                r["best_lap_ms"],
                r["best_lap_str"],
                gap_str,
                r["compound"],
                r["laps_completed"],
            ),
        )
    return len(rows)


def sync_sprint_qualifying_results(cur, year: int, rnd: int, session, lookups) -> int:
    results = getattr(session, "results", None)
    laps = get_laps_safe(session)

    # Build fallback SQ1/SQ2/SQ3 times from split_qualifying_sessions if needed
    split_times: Dict[str, Dict[str, Optional[float]]] = {}
    if laps is not None:
        try:
            sq1_laps, sq2_laps, sq3_laps = laps.split_qualifying_sessions()
            for key, sub_df in (("sq1", sq1_laps), ("sq2", sq2_laps), ("sq3", sq3_laps)):
                if sub_df is None or sub_df.empty:
                    continue
                for drv_code, grp in sub_df.groupby("Driver"):
                    code = str(drv_code).strip().upper()
                    valid = grp.dropna(subset=["LapTime"])
                    if not valid.empty:
                        ms = td_to_ms(valid["LapTime"].min())
                        split_times.setdefault(code, {})[key] = ms
        except Exception:
            pass

    rows = []
    if results is not None and not results.empty:
        for idx, (_, row) in enumerate(results.iterrows(), start=1):
            code = str(row.get("Abbreviation") or "").strip().upper()
            if not code:
                continue
            driver_name = (
                str(row["FullName"]).strip()
                if pd.notna(row.get("FullName"))
                else code
            )
            team_name = (
                str(row["TeamName"]).strip()
                if pd.notna(row.get("TeamName"))
                else None
            )
            pos = safe_int(row.get("Position")) or idx
            car_num = safe_int(row.get("DriverNumber"))

            sq1_ms = td_to_ms(row.get("Q1")) or split_times.get(code, {}).get("sq1")
            sq2_ms = td_to_ms(row.get("Q2")) or split_times.get(code, {}).get("sq2")
            sq3_ms = td_to_ms(row.get("Q3")) or split_times.get(code, {}).get("sq3")

            d_id = lookups["drivers_by_code"].get(code)
            if not d_id and driver_name:
                d_id = lookups["drivers_by_name"].get(driver_name.lower())
            c_id = resolve_team_id(team_name, lookups["teams_by_name"])

            rows.append({
                "position": pos,
                "driver_id": d_id,
                "car_number": car_num,
                "driver_code": code,
                "driver_name": driver_name,
                "constructor_id": c_id,
                "team_name": team_name,
                "sq1_ms": sq1_ms,
                "sq1_str": format_lap_ms(sq1_ms),
                "sq2_ms": sq2_ms,
                "sq2_str": format_lap_ms(sq2_ms),
                "sq3_ms": sq3_ms,
                "sq3_str": format_lap_ms(sq3_ms),
            })

    if not rows:
        return 0

    cur.execute(
        "DELETE FROM public.fastf1_sprint_qualifying WHERE year = %s AND round = %s;",
        (year, rnd),
    )
    for r in rows:
        cur.execute(
            """
            INSERT INTO public.fastf1_sprint_qualifying
                (year, round, position, driver_id, car_number, driver_code, driver_name,
                 constructor_id, team_name, sq1_ms, sq1_str, sq2_ms, sq2_str, sq3_ms, sq3_str)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
            """,
            (
                year,
                rnd,
                r["position"],
                r["driver_id"],
                r["car_number"],
                r["driver_code"],
                r["driver_name"],
                r["constructor_id"],
                r["team_name"],
                r["sq1_ms"],
                r["sq1_str"],
                r["sq2_ms"],
                r["sq2_str"],
                r["sq3_ms"],
                r["sq3_str"],
            ),
        )
    return len(rows)


def sync_stints(cur, year: int, rnd: int, session_type: str, session, lookups) -> int:
    laps = get_laps_safe(session)
    if laps is None or "Stint" not in laps.columns:
        return 0

    cur.execute(
        "DELETE FROM public.fastf1_tyre_stints WHERE year = %s AND round = %s AND session_type = %s;",
        (year, rnd, session_type),
    )
    count = 0
    for (drv_code, stint_no), grp in laps.groupby(["Driver", "Stint"]):
        code = str(drv_code).strip().upper()
        stint_int = safe_int(stint_no)
        if stint_int is None:
            continue
        d_id = lookups["drivers_by_code"].get(code)
        compounds = grp["Compound"].dropna()
        compound = str(compounds.iloc[0]) if not compounds.empty else None
        fresh_vals = grp["FreshTyre"].dropna() if "FreshTyre" in grp else pd.Series([], dtype=bool)
        fresh = bool(fresh_vals.iloc[0]) if not fresh_vals.empty else None
        tyre_life = safe_int(grp["TyreLife"].max()) if "TyreLife" in grp else None

        cur.execute(
            """
            INSERT INTO public.fastf1_tyre_stints
                (year, round, session_type, driver_id, driver_code, stint_number,
                 compound, lap_start, lap_end, tyre_life, fresh_tyre)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
            """,
            (
                year,
                rnd,
                session_type,
                d_id,
                code,
                stint_int,
                compound,
                safe_int(grp["LapNumber"].min()),
                safe_int(grp["LapNumber"].max()),
                tyre_life,
                fresh,
            ),
        )
        count += 1
    return count


def sync_race_laps(cur, year: int, rnd: int, session_type: str, session, lookups) -> int:
    laps = get_laps_safe(session)
    if laps is None or "LapNumber" not in laps.columns:
        return 0

    cur.execute(
        "DELETE FROM public.fastf1_race_laps WHERE year = %s AND round = %s AND session_type = %s;",
        (year, rnd, session_type),
    )
    rows_to_insert = []
    for _, row in laps.iterrows():
        code = str(row.get("Driver", "")).strip().upper()
        lap_no = safe_int(row.get("LapNumber"))
        if not code or lap_no is None:
            continue
        d_id = lookups["drivers_by_code"].get(code)
        lap_ms = td_to_ms(row.get("LapTime"))
        lap_sec = round(lap_ms / 1000.0, 3) if lap_ms is not None else None
        is_po = bool(pd.notna(row.get("PitOutTime"))) and lap_no > 1
        is_pi = bool(pd.notna(row.get("PitInTime")))
        comp = str(row.get("Compound")) if pd.notna(row.get("Compound")) else None

        rows_to_insert.append(
            (year, rnd, session_type, d_id, code, lap_no, lap_ms, lap_sec, is_po, is_pi, comp)
        )

    if rows_to_insert:
        execute_values(
            cur,
            """
            INSERT INTO public.fastf1_race_laps
                (year, round, session_type, driver_id, driver_code, lap_number,
                 lap_time_ms, lap_time_sec, is_pit_out, is_pit_in, compound)
            VALUES %s;
            """,
            rows_to_insert,
            page_size=500,
        )
    return len(rows_to_insert)


def sync_lap_details(cur, year: int, rnd: int, session_type: str, session, lookups) -> int:
    laps = get_laps_safe(session)
    if laps is None:
        return 0

    rows = []
    for drv_code, grp in laps.groupby("Driver"):
        code = str(drv_code).strip().upper()
        d_id = lookups["drivers_by_code"].get(code)
        s1 = td_to_ms(grp["Sector1Time"].min()) if "Sector1Time" in grp else None
        s2 = td_to_ms(grp["Sector2Time"].min()) if "Sector2Time" in grp else None
        s3 = td_to_ms(grp["Sector3Time"].min()) if "Sector3Time" in grp else None
        rows.append({
            "driver_id": d_id,
            "driver_code": code,
            "s1": s1,
            "s2": s2,
            "s3": s3,
            "speed_i1": safe_float(grp["SpeedI1"].max()) if "SpeedI1" in grp else None,
            "speed_i2": safe_float(grp["SpeedI2"].max()) if "SpeedI2" in grp else None,
            "speed_fl": safe_float(grp["SpeedFL"].max()) if "SpeedFL" in grp else None,
            "speed_st": safe_float(grp["SpeedST"].max()) if "SpeedST" in grp else None,
        })

    min_s1 = min((r["s1"] for r in rows if r["s1"] is not None), default=None)
    min_s2 = min((r["s2"] for r in rows if r["s2"] is not None), default=None)
    min_s3 = min((r["s3"] for r in rows if r["s3"] is not None), default=None)

    cur.execute(
        "DELETE FROM public.fastf1_lap_details WHERE year = %s AND round = %s AND session_type = %s;",
        (year, rnd, session_type),
    )
    for r in rows:
        cur.execute(
            """
            INSERT INTO public.fastf1_lap_details
                (year, round, session_type, driver_id, driver_code,
                 best_s1_ms, best_s2_ms, best_s3_ms,
                 speed_i1, speed_i2, speed_fl, speed_st,
                 is_purple_s1, is_purple_s2, is_purple_s3)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
            """,
            (
                year,
                rnd,
                session_type,
                r["driver_id"],
                r["driver_code"],
                r["s1"],
                r["s2"],
                r["s3"],
                r["speed_i1"],
                r["speed_i2"],
                r["speed_fl"],
                r["speed_st"],
                bool(min_s1 is not None and r["s1"] == min_s1),
                bool(min_s2 is not None and r["s2"] == min_s2),
                bool(min_s3 is not None and r["s3"] == min_s3),
            ),
        )
    return len(rows)


def sync_car_telemetry_and_corners(
    cur, year: int, rnd: int, session_type: str, session, lookups, step_meters: float = 12.0
) -> int:
    laps = get_laps_safe(session)
    if laps is None:
        return 0

    # Save circuit corners once per (year, round)
    try:
        cinfo = session.get_circuit_info()
        if cinfo is not None and cinfo.corners is not None and not cinfo.corners.empty:
            corners_list = []
            for _, crow in cinfo.corners.iterrows():
                corners_list.append({
                    "number": safe_int(crow.get("Number")),
                    "letter": str(crow.get("Letter") or "").strip(),
                    "distance": safe_float(crow.get("Distance")),
                    "x": safe_float(crow.get("X")),
                    "y": safe_float(crow.get("Y")),
                })
            cur.execute(
                """
                INSERT INTO public.fastf1_circuit_corners (year, round, corners_json)
                VALUES (%s, %s, %s)
                ON CONFLICT (year, round) DO UPDATE SET corners_json = EXCLUDED.corners_json;
                """,
                (year, rnd, Json(corners_list)),
            )
    except Exception:
        pass

    cur.execute(
        "DELETE FROM public.fastf1_car_telemetry WHERE year = %s AND round = %s AND session_type = %s;",
        (year, rnd, session_type),
    )

    inserted = 0
    for drv_code, grp in laps.groupby("Driver"):
        code = str(drv_code).strip().upper()
        try:
            fastest = grp.pick_fastest()
            if fastest is None or pd.isna(fastest.get("LapTime")):
                continue
            tel = fastest.get_telemetry()
            if tel is None or tel.empty:
                continue
        except Exception:
            continue

        # Downsample telemetry by Distance (~every step_meters)
        points: List[Dict[str, Any]] = []
        last_dist = -1e9
        n_rows = len(tel)
        for i, (_, pt) in enumerate(tel.iterrows()):
            dist = safe_float(pt.get("Distance"))
            if dist is None:
                continue
            if i != 0 and i != n_rows - 1 and (dist - last_dist) < step_meters:
                continue
            last_dist = dist
            points.append({
                "d": dist,
                "t": td_to_ms(pt.get("Time")),
                "s": safe_float(pt.get("Speed")),
                "th": safe_float(pt.get("Throttle")),
                "b": bool(pt.get("Brake")) if pd.notna(pt.get("Brake")) else False,
                "g": safe_int(pt.get("nGear")),
                "x": safe_float(pt.get("X")),
                "y": safe_float(pt.get("Y")),
            })

        if not points:
            continue

        lap_ms = td_to_ms(fastest.get("LapTime"))
        d_id = lookups["drivers_by_code"].get(code)
        cur.execute(
            """
            INSERT INTO public.fastf1_car_telemetry
                (year, round, session_type, driver_id, driver_code,
                 lap_number, lap_time_ms, lap_time_str, points_json)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s);
            """,
            (
                year,
                rnd,
                session_type,
                d_id,
                code,
                safe_int(fastest.get("LapNumber")),
                lap_ms,
                format_lap_ms(lap_ms),
                Json(points),
            ),
        )
        inserted += 1
    return inserted


def sync_round(
    year: int,
    rnd: int,
    laps_only: bool = False,
    sq_only: bool = False,
    target_sessions: Optional[List[str]] = None,
) -> bool:
    """Sync one round. Returns False if FastF1 rate limit was hit so caller can stop."""
    mode_lbl = " (sq-only)" if sq_only else (" (laps-only)" if laps_only else "")
    print(f"\n[FastF1] Syncing {year} Round {rnd}{mode_lbl}...")
    rate_limited = False

    # Initialize tables & load driver/constructor ID lookups once using a short-lived connection
    init_conn = get_conn()
    try:
        with init_conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '120s';")
            if not laps_only:
                ensure_tables(cur)
            lookups = load_id_lookups(cur)
        init_conn.commit()
    finally:
        init_conn.close()

    if sq_only:
        session_list = ("SQ",)
    elif target_sessions:
        session_list = tuple(target_sessions)
    else:
        session_list = ("FP1", "FP2", "FP3", "Q", "SQ", "S", "R")
    for session_type in session_list:
        try:
            session = fastf1.get_session(year, rnd, session_type)
            load_tel = (not laps_only) and (session_type in ("Q", "SQ", "R"))
            session.load(laps=True, telemetry=load_tel, weather=(not laps_only), messages=False)
        except Exception as exc:
            msg = str(exc)
            print(f"  - [{session_type}] skipped ({msg})")
            if "calls/h" in msg or "RateLimitExceededError" in type(exc).__name__:
                rate_limited = True
                break
            continue

        # Open a fresh DB connection after the slow FastF1 download finishes so poolers never time out
        sess_conn = get_conn()
        sess_conn.autocommit = False
        try:
            with sess_conn.cursor() as cur:
                if laps_only:
                    rlaps_cnt = sync_race_laps(cur, year, rnd, session_type, session, lookups)
                    print(f"  - [{session_type}] laps={rlaps_cnt}")
                else:
                    sync_weather(cur, year, rnd, session_type, session)

                    if session_type in ("FP1", "FP2", "FP3"):
                        cnt = sync_practice_results(cur, year, rnd, session_type, session, lookups)
                        rlaps_cnt = sync_race_laps(cur, year, rnd, session_type, session, lookups)
                        print(f"  - [{session_type}] practice rows: {cnt}, laps={rlaps_cnt}")
                    elif session_type == "SQ":
                        sq_cnt = sync_sprint_qualifying_results(cur, year, rnd, session, lookups)
                        det_cnt = sync_lap_details(cur, year, rnd, session_type, session, lookups)
                        rlaps_cnt = sync_race_laps(cur, year, rnd, session_type, session, lookups)
                        tel_cnt = sync_car_telemetry_and_corners(cur, year, rnd, session_type, session, lookups)
                        print(f"  - [SQ] sq_rows={sq_cnt}, sectors={det_cnt}, race_laps={rlaps_cnt}, car_tel={tel_cnt}")
                    else:
                        det_cnt = sync_lap_details(cur, year, rnd, session_type, session, lookups)
                        stint_cnt = sync_stints(cur, year, rnd, session_type, session, lookups) if session_type in ("R", "S") else 0
                        rlaps_cnt = sync_race_laps(cur, year, rnd, session_type, session, lookups)
                        tel_cnt = sync_car_telemetry_and_corners(cur, year, rnd, session_type, session, lookups) if session_type in ("Q", "R") else 0
                        print(f"  - [{session_type}] sectors={det_cnt}, stints={stint_cnt}, race_laps={rlaps_cnt}, car_tel={tel_cnt}")
            sess_conn.commit()
        except Exception:
            try:
                sess_conn.rollback()
            except Exception:
                pass
            raise
        finally:
            try:
                sess_conn.close()
            except Exception:
                pass

    print(f"[FastF1] Committed {year} Round {rnd} successfully.")
    if not rate_limited:
        clear_fastf1_cache()
    return not rate_limited


SESSION_NAME_MAP = {
    "practice 1": "FP1",
    "practice 2": "FP2",
    "practice 3": "FP3",
    "qualifying": "Q",
    "sprint qualifying": "SQ",
    "sprint shootout": "SQ",
    "sprint": "S",
    "race": "R",
}


def get_schedule_completed_sessions(year: int) -> Dict[int, List[str]]:
    """
    Fetch the official season schedule directly from FastF1 and return
    {round_number: [session_types...]} for sessions whose scheduled UTC time has passed.
    Falls back to public.races if FastF1 schedule lookup fails.
    """
    now_utc = datetime.now(timezone.utc)
    completed: Dict[int, List[str]] = {}
    try:
        schedule_df = fastf1.get_event_schedule(year, include_testing=False)
        if schedule_df is not None and not schedule_df.empty:
            for _, row in schedule_df.iterrows():
                rnd_val = safe_int(row.get("RoundNumber"))
                if not rnd_val or rnd_val <= 0:
                    continue
                sessions_for_round: List[str] = []
                for idx in range(1, 6):
                    s_name = row.get(f"Session{idx}")
                    s_date = row.get(f"Session{idx}DateUtc")
                    if pd.isna(s_name) or pd.isna(s_date):
                        continue
                    code = SESSION_NAME_MAP.get(str(s_name).strip().lower())
                    if not code:
                        continue
                    dt = pd.Timestamp(s_date)
                    if dt.tzinfo is None:
                        dt = dt.tz_localize(timezone.utc)
                    else:
                        dt = dt.tz_convert(timezone.utc)
                    if dt.to_pydatetime() <= now_utc:
                        sessions_for_round.append(code)
                if sessions_for_round:
                    completed[rnd_val] = sessions_for_round
            if completed:
                return completed
    except Exception as exc:
        print(f"[FastF1 Warning] Could not fetch FastF1 schedule ({exc}); falling back to DB races.")

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT rc."round"::int
                FROM public.races rc
                WHERE rc."year" = %s
                  AND rc."date"::date <= %s
                ORDER BY rc."round"::int ASC;
                """,
                (year, date.today()),
            )
            for (rnd_no,) in cur.fetchall():
                completed[int(rnd_no)] = ["FP1", "FP2", "FP3", "Q", "SQ", "S", "R"]
    finally:
        conn.close()
    return completed


def get_synced_sessions(year: int) -> Dict[int, Set[str]]:
    """Query PostgreSQL for all (round, session_type) pairs already synced."""
    synced: Dict[int, Set[str]] = {}
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            table_checks = [
                ("public.fastf1_practice_results", ("FP1", "FP2", "FP3")),
                ("public.fastf1_car_telemetry", ("Q", "SQ", "R")),
                ("public.fastf1_lap_details", ("S",)),
            ]
            for tbl, valid_sessions in table_checks:
                cur.execute("SELECT to_regclass(%s) AS tbl;", (tbl,))
                reg = cur.fetchone()
                if not reg or not reg[0]:
                    continue
                cur.execute(
                    f"""
                    SELECT DISTINCT round::int, session_type
                    FROM {tbl}
                    WHERE year = %s AND session_type = ANY(%s);
                    """,
                    (year, list(valid_sessions)),
                )
                for rnd_no, sess_type in cur.fetchall():
                    synced.setdefault(int(rnd_no), set()).add(str(sess_type).upper())
    except Exception:
        pass
    finally:
        conn.close()
    return synced


def clear_fastf1_cache() -> None:
    if not CACHE_DIR.exists():
        return
    try:
        fastf1.Cache.clear_cache(str(CACHE_DIR))
    except Exception:
        pass
    for item in CACHE_DIR.iterdir():
        try:
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
            else:
                item.unlink(missing_ok=True)
        except Exception:
            pass
    print("[Cache] Cleared temporary .fastf1_cache files.")


def sync_all_completed(year: int, force: bool = False, limit: Optional[int] = None, laps_only: bool = False, sq_only: bool = False) -> None:
    schedule_map = get_schedule_completed_sessions(year)
    if not schedule_map:
        print(f"[FastF1] No completed rounds/sessions found for {year}.")
        return

    synced_map = {} if (force or laps_only or sq_only) else get_synced_sessions(year)
    pending_rounds: List[tuple] = []

    for rnd in sorted(schedule_map.keys()):
        avail_sessions = schedule_map[rnd]
        if sq_only:
            if "SQ" in avail_sessions:
                pending_rounds.append((rnd, ["SQ"]))
            continue
        already = synced_map.get(rnd, set())
        missing = [s for s in avail_sessions if s not in already]
        if missing:
            pending_rounds.append((rnd, missing))

    print(
        f"[FastF1] {year}: {len(schedule_map)} completed round(s) from FastF1 schedule, "
        f"{len(pending_rounds)} round(s) with pending sessions."
    )

    if limit is not None and limit > 0:
        pending_rounds = pending_rounds[:limit]

    if not pending_rounds:
        print(f"[FastF1] All completed rounds & sessions for {year} are already up to date.")
        return

    for rnd, sessions_to_sync in pending_rounds:
        ok = sync_round(
            year,
            rnd,
            laps_only=laps_only,
            sq_only=sq_only,
            target_sessions=None if (force and not sq_only) else sessions_to_sync,
        )
        if not ok:
            print("[FastF1] Rate limit reached (500 calls/h). Stopping batch; remaining rounds will resume on next run.")
            break


def main():
    parser = argparse.ArgumentParser(description="Standalone FastF1 Telemetry Sync (Dynamic Schedule)")
    parser.add_argument("--year", type=int, default=date.today().year, help="Season year (default: current year)")
    parser.add_argument("--round", type=int, default=None, help="Specific round number to sync")
    parser.add_argument("--all-completed", action="store_true", help="Sync all completed rounds (default when --round is omitted)")
    parser.add_argument("--force", action="store_true", help="Re-sync rounds even if already present in PostgreSQL")
    parser.add_argument("--laps-only", action="store_true", help="Sync lap-by-lap records only (FP1-FP3, Q, S, R) without heavy car telemetry")
    parser.add_argument("--sq-only", action="store_true", help="Sync Sprint Qualifying (SQ) classification, lap records, and fastest-lap telemetry only")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of rounds to sync")
    parser.add_argument("--schedule", action="store_true", help="Run continuously every 6 hours")
    args = parser.parse_args()

    if args.round is not None:
        sync_round(args.year, args.round, laps_only=args.laps_only, sq_only=args.sq_only)
        return

    sync_all_completed(args.year, force=args.force, limit=args.limit, laps_only=args.laps_only, sq_only=args.sq_only)

    if args.schedule:
        print("[FastF1] Scheduler active: checking for new completed rounds every 6 hours...")
        schedule.every(6).hours.do(sync_all_completed, year=args.year, force=args.force, limit=args.limit)
        while True:
            schedule.run_pending()
            time.sleep(30)


if __name__ == "__main__":
    main()
