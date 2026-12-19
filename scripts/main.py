#!/usr/bin/env python3
"""Daily sleep analysis pipeline for Health Connect backups.

Incorporates Prof. Masashi Yanagisawa's (University of Tsukuba / IIIS) sleep science:
- Quantity before quality ("質よりまず量") & subtractive sleep hygiene ("睡眠は減点法")
- Sleep midpoint & Social Jetlag (SJL: weekday vs. weekend midpoint difference)
- Debt repayment pacing (sleep debt cannot be banked; ~4 days per 1h of debt)
- Evening wind-down timeline computed backwards from recommended bedtime

Pipeline:
1. Fetch the latest Health Connect ZIP backup from Google Drive (or local file for testing).
2. Extract SQLite DB and parse sleep sessions, stages, and app metadata dynamically via PRAGMA.
3. Aggregate recent 14 days of daily sleep summaries & midpoints in Asia/Tokyo timezone.
4. Calculate tonight's recommended bedtime, SJL, star rating, action timeline, and tailored advice.
5. Write dashboard JSON to docs/data.json.
6. Send Web Push notification via pywebpush (gracefully skipping if subscription is unset).
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sqlite3
import tempfile
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("sleep_pipeline")

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "config.json"
DEFAULT_OUTPUT_PATH = REPO_ROOT / "docs" / "data.json"

# Android Health Connect SleepSessionRecord.StageType mapping
STAGE_TYPE_MAP: dict[int, str] = {
    1: "awake",  # AWAKE
    2: "light",  # SLEEPING
    3: "awake",  # OUT_OF_BED
    4: "light",  # LIGHT
    5: "deep",   # DEEP
    6: "rem",    # REM
    7: "awake",  # AWAKE_IN_BED
}

WEEKDAY_JA = ["月", "火", "水", "木", "金", "土", "日"]


@dataclass
class SleepSession:
    session_id: int
    start_dt: datetime
    end_dt: datetime
    wake_date: date
    sleep_min: float
    deep_min: float = 0.0
    light_min: float = 0.0
    rem_min: float = 0.0
    awake_min: float = 0.0
    has_stages: bool = False
    source_app: str | None = None


@dataclass
class DailySleepSummary:
    wake_date: date
    sleep_min: int
    deep_min: int
    light_min: int
    rem_min: int
    awake_min: int
    has_stages: bool
    bedtime: str
    wake_time: str
    midpoint: str
    midpoint_offset_min: float  # unwrapped minutes relative to 00:00 (-720..+720)
    session_count: int
    deep_ratio_pct: float | None
    achievement_pct: float
    source_apps: list[str] = field(default_factory=list)


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    with config_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def epoch_to_datetime(raw_value: int | float, tz: ZoneInfo) -> datetime:
    """Convert Unix epoch (auto-detecting seconds, milliseconds, or microseconds) to tz-aware datetime."""
    val = float(raw_value)
    abs_val = abs(val)
    if abs_val >= 1e14:
        seconds = val / 1_000_000.0
    elif abs_val >= 1e11:
        seconds = val / 1_000.0
    else:
        seconds = val
    return datetime.fromtimestamp(seconds, tz=tz)


def format_duration_ja(minutes: int) -> str:
    minutes = max(0, int(round(minutes)))
    hours, mins = divmod(minutes, 60)
    if hours > 0:
        return f"{hours}時間{mins}分"
    return f"{mins}分"


def format_stars(stars: int) -> str:
    clamped = max(1, min(5, int(stars)))
    return "⭐" * clamped + "☆" * (5 - clamped)


def _midpoint_offset_from_midnight(start_dt: datetime, end_dt: datetime) -> float:
    """Return midpoint of a sleep session in unwrapped minutes relative to midnight (-720..+720)."""
    mid_dt = start_dt + (end_dt - start_dt) / 2
    minutes_in_day = mid_dt.hour * 60.0 + mid_dt.minute + mid_dt.second / 60.0
    # Unwrap around noon (720) so late-evening midpoints (e.g. 23:30) become -30
    if minutes_in_day >= 720.0:
        return minutes_in_day - 1440.0
    return minutes_in_day


def _format_offset_hhmm(offset_min: float) -> str:
    norm = int(round(offset_min)) % 1440
    return f"{norm // 60:02d}:{norm % 60:02d}"


def _get_table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()
    return {row[0] for row in rows}


def _get_table_columns(conn: sqlite3.Connection, table_name: str) -> list[str]:
    rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    return [row[1] for row in rows]


def _resolve_column(
    columns: list[str],
    candidates: list[str],
    *,
    allow_rowid_fallback: bool = False,
    required: bool = True,
    context: str = "",
) -> str | None:
    col_map = {col.lower(): col for col in columns}
    for cand in candidates:
        if cand.lower() in col_map:
            return col_map[cand.lower()]
    if allow_rowid_fallback and "rowid" in [c.lower() for c in candidates]:
        return "rowid"
    if required:
        raise ValueError(
            f"Required column not found in {context}. Tried {candidates}, available={columns}"
        )
    return None


def find_sqlite_in_zip(zip_path: Path, extract_dir: Path) -> Path:
    """Extract and locate the SQLite database file inside a Health Connect backup ZIP."""
    with zipfile.ZipFile(zip_path, "r") as zf:
        members = [m for m in zf.infolist() if not m.is_dir()]
        preferred = [
            m
            for m in members
            if m.filename.lower().endswith((".db", ".sqlite", ".sqlite3"))
        ]
        ordered_candidates = preferred + [m for m in members if m not in preferred]

        for member in ordered_candidates:
            with zf.open(member, "r") as src:
                header = src.read(16)
            if header.startswith(b"SQLite format 3\x00"):
                target_path = extract_dir / Path(member.filename).name
                with zf.open(member, "r") as src, target_path.open("wb") as dst:
                    dst.write(src.read())
                logger.info("Extracted SQLite DB from ZIP: %s", member.filename)
                return target_path

    raise FileNotFoundError(f"No valid SQLite database found inside ZIP: {zip_path}")


def parse_sleep_sessions_from_db(
    db_path: Path,
    tz_name: str = "Asia/Tokyo",
) -> list[SleepSession]:
    """Read sleep_session_record_table, sleep_stages_table, and app_info_table dynamically."""
    tz = ZoneInfo(tz_name)
    conn = sqlite3.connect(str(db_path))
    try:
        tables = _get_table_names(conn)
        if "sleep_session_record_table" not in tables:
            logger.warning("Table sleep_session_record_table not found in %s", db_path)
            return []

        # 1. Read app_info_table if available
        app_map: dict[int, str] = {}
        if "app_info_table" in tables:
            app_cols = _get_table_columns(conn, "app_info_table")
            app_id_col = _resolve_column(
                app_cols,
                ["row_id", "rowid", "id", "_id"],
                allow_rowid_fallback=True,
                required=False,
                context="app_info_table",
            )
            app_name_col = _resolve_column(
                app_cols,
                ["app_name", "package_name", "name"],
                required=False,
                context="app_info_table",
            )
            if app_id_col and app_name_col:
                for row_id, name in conn.execute(
                    f'SELECT "{app_id_col}", "{app_name_col}" FROM "app_info_table"'
                ):
                    if row_id is not None and name:
                        app_map[int(row_id)] = str(name)

        # 2. Read sleep_stages_table if available
        stages_by_session: dict[int, list[tuple[float, float, int]]] = defaultdict(list)
        if "sleep_stages_table" in tables:
            stage_cols = _get_table_columns(conn, "sleep_stages_table")
            parent_col = _resolve_column(
                stage_cols,
                ["parent_key", "session_id", "sleep_session_id", "parent_id"],
                required=True,
                context="sleep_stages_table",
            )
            stage_start_col = _resolve_column(
                stage_cols,
                ["stage_start_time", "start_time", "start_time_millis"],
                required=True,
                context="sleep_stages_table",
            )
            stage_end_col = _resolve_column(
                stage_cols,
                ["stage_end_time", "end_time", "end_time_millis"],
                required=True,
                context="sleep_stages_table",
            )
            stage_type_col = _resolve_column(
                stage_cols,
                ["stage_type", "stage", "type"],
                required=True,
                context="sleep_stages_table",
            )
            stage_query = (
                f'SELECT "{parent_col}", "{stage_start_col}", '
                f'"{stage_end_col}", "{stage_type_col}" FROM "sleep_stages_table"'
            )
            for parent_key, st_start, st_end, st_type in conn.execute(stage_query):
                if (
                    parent_key is None
                    or st_start is None
                    or st_end is None
                    or st_type is None
                ):
                    continue
                stages_by_session[int(parent_key)].append(
                    (float(st_start), float(st_end), int(st_type))
                )

        # 3. Read sleep_session_record_table
        session_cols = _get_table_columns(conn, "sleep_session_record_table")
        sess_id_col = _resolve_column(
            session_cols,
            ["row_id", "rowid", "id", "_id"],
            allow_rowid_fallback=True,
            required=True,
            context="sleep_session_record_table",
        )
        sess_start_col = _resolve_column(
            session_cols,
            ["start_time", "start_time_millis", "session_start_time"],
            required=True,
            context="sleep_session_record_table",
        )
        sess_end_col = _resolve_column(
            session_cols,
            ["end_time", "end_time_millis", "session_end_time"],
            required=True,
            context="sleep_session_record_table",
        )
        sess_app_col = _resolve_column(
            session_cols,
            ["app_info_id", "data_origin_id"],
            required=False,
            context="sleep_session_record_table",
        )

        if sess_app_col:
            sess_query = (
                f'SELECT "{sess_id_col}", "{sess_start_col}", "{sess_end_col}", '
                f'"{sess_app_col}" FROM "sleep_session_record_table"'
            )
        else:
            sess_query = (
                f'SELECT "{sess_id_col}", "{sess_start_col}", "{sess_end_col}", '
                f'NULL FROM "sleep_session_record_table"'
            )

        sessions: list[SleepSession] = []
        for sess_id, raw_start, raw_end, app_info_id in conn.execute(sess_query):
            if sess_id is None or raw_start is None or raw_end is None:
                continue
            start_dt = epoch_to_datetime(raw_start, tz)
            end_dt = epoch_to_datetime(raw_end, tz)
            if end_dt <= start_dt:
                continue

            stage_rows = stages_by_session.get(int(sess_id), [])
            stage_totals = {"deep": 0.0, "light": 0.0, "rem": 0.0, "awake": 0.0}
            valid_stage_count = 0

            for st_start_raw, st_end_raw, st_type in stage_rows:
                stage_name = STAGE_TYPE_MAP.get(st_type)
                if not stage_name:
                    continue
                st_start_dt = epoch_to_datetime(st_start_raw, tz)
                st_end_dt = epoch_to_datetime(st_end_raw, tz)
                dur_min = max(0.0, (st_end_dt - st_start_dt).total_seconds() / 60.0)
                stage_totals[stage_name] += dur_min
                valid_stage_count += 1

            has_stages = valid_stage_count > 0
            if has_stages:
                actual_sleep_min = (
                    stage_totals["light"] + stage_totals["deep"] + stage_totals["rem"]
                )
            else:
                actual_sleep_min = (end_dt - start_dt).total_seconds() / 60.0

            source_app = app_map.get(int(app_info_id)) if app_info_id is not None else None

            sessions.append(
                SleepSession(
                    session_id=int(sess_id),
                    start_dt=start_dt,
                    end_dt=end_dt,
                    wake_date=end_dt.date(),
                    sleep_min=actual_sleep_min,
                    deep_min=stage_totals["deep"],
                    light_min=stage_totals["light"],
                    rem_min=stage_totals["rem"],
                    awake_min=stage_totals["awake"],
                    has_stages=has_stages,
                    source_app=source_app,
                )
            )

        sessions.sort(key=lambda s: (s.end_dt, s.start_dt))
        return sessions
    finally:
        conn.close()


def aggregate_daily_summaries(
    sessions: list[SleepSession],
    reference_date: date,
    target_sleep_min: int,
    days_window: int = 14,
) -> dict[date, DailySleepSummary]:
    """Aggregate sleep sessions by JST wake-up date over the recent 14 days."""
    window_start = reference_date - timedelta(days=days_window - 1)
    grouped: dict[date, list[SleepSession]] = defaultdict(list)

    for sess in sessions:
        if window_start <= sess.wake_date <= reference_date:
            grouped[sess.wake_date].append(sess)

    summaries: dict[date, DailySleepSummary] = {}
    for wake_day, day_sessions in sorted(grouped.items()):
        total_sleep = round(sum(s.sleep_min for s in day_sessions))
        total_deep = round(sum(s.deep_min for s in day_sessions))
        total_light = round(sum(s.light_min for s in day_sessions))
        total_rem = round(sum(s.rem_min for s in day_sessions))
        total_awake = round(sum(s.awake_min for s in day_sessions))
        has_stages = any(s.has_stages for s in day_sessions)

        # Use the primary (longest) session for bedtime/wake_time/midpoint so afternoon naps
        # do not distort circadian midpoint / social jetlag calculations.
        primary_session = max(
            day_sessions,
            key=lambda s: (s.sleep_min, (s.end_dt - s.start_dt).total_seconds()),
        )
        midpoint_offset = _midpoint_offset_from_midnight(
            primary_session.start_dt, primary_session.end_dt
        )

        deep_ratio_pct: float | None = None
        if has_stages and total_sleep > 0:
            deep_ratio_pct = round((total_deep / total_sleep) * 100.0, 1)

        achievement_pct = (
            round((total_sleep / target_sleep_min) * 100.0, 1)
            if target_sleep_min > 0
            else 0.0
        )

        apps = sorted({s.source_app for s in day_sessions if s.source_app})

        summaries[wake_day] = DailySleepSummary(
            wake_date=wake_day,
            sleep_min=total_sleep,
            deep_min=total_deep,
            light_min=total_light,
            rem_min=total_rem,
            awake_min=total_awake,
            has_stages=has_stages,
            bedtime=primary_session.start_dt.strftime("%H:%M"),
            wake_time=primary_session.end_dt.strftime("%H:%M"),
            midpoint=_format_offset_hhmm(midpoint_offset),
            midpoint_offset_min=round(midpoint_offset, 1),
            session_count=len(day_sessions),
            deep_ratio_pct=deep_ratio_pct,
            achievement_pct=achievement_pct,
            source_apps=apps,
        )

    return summaries


def calculate_rhythm_metrics(
    summaries: dict[date, DailySleepSummary],
    reference_date: date,
    total_debt_min: int,
    config: dict[str, Any],
) -> dict[str, Any]:
    """Compute Prof. Yanagisawa's circadian rhythm & Social Jetlag (SJL) metrics."""
    sjl_caution_min = int(config.get("sjl_caution_min", 60))
    sjl_warning_min = int(config.get("sjl_warning_min", 120))

    weekday_offsets: list[float] = []
    weekend_offsets: list[float] = []
    for wake_day, summary in sorted(summaries.items()):
        if wake_day.weekday() in (5, 6):
            weekend_offsets.append(summary.midpoint_offset_min)
        else:
            weekday_offsets.append(summary.midpoint_offset_min)

    weekday_avg = (
        sum(weekday_offsets) / len(weekday_offsets) if weekday_offsets else None
    )
    weekend_avg = (
        sum(weekend_offsets) / len(weekend_offsets) if weekend_offsets else None
    )

    social_jetlag_min: int | None = None
    if weekday_avg is not None and weekend_avg is not None:
        social_jetlag_min = round(abs(weekend_avg - weekday_avg))

    if social_jetlag_min is None:
        sjl_level = "insufficient"
        sjl_label = "計測中"
        sjl_color = "#94a3b8"
        sjl_note = "平日と休日の両方の睡眠記録が揃うと、社会的時差ボケを自動算出します。"
    elif social_jetlag_min < sjl_caution_min:
        sjl_level = "good"
        sjl_label = "体内時計 安定"
        sjl_color = "#34d399"
        sjl_note = "平日と休日の睡眠中央時刻のズレが1時間未満で、体内時計が安定しています。"
    elif social_jetlag_min < sjl_warning_min:
        sjl_level = "caution"
        sjl_label = "やや時差ボケ"
        sjl_color = "#fbbf24"
        sjl_note = "平日と休日のズレが1時間以上あります。休日は遅起きだけでなく「早寝遅起き」を意識しましょう。"
    else:
        sjl_level = "warning"
        sjl_label = "社会的時差ボケ注意"
        sjl_color = "#f87171"
        sjl_note = "平日と休日のズレが2時間以上あり、月曜のだるさや不調の原因になります。休日の起床を近づけ、早寝で補いましょう。"

    # 7-day regularity (spread of sleep midpoint) & 7-day average sleep duration
    recent_7_start = reference_date - timedelta(days=6)
    recent_7_list = [s for d, s in sorted(summaries.items()) if d >= recent_7_start]
    spread_pool = recent_7_list if len(recent_7_list) >= 2 else list(summaries.values())

    if len(spread_pool) >= 2:
        offsets = [s.midpoint_offset_min for s in spread_pool]
        midpoint_spread_min: int | None = round(max(offsets) - min(offsets))
        if midpoint_spread_min <= 60:
            regularity_label = "規則的"
        elif midpoint_spread_min <= 120:
            regularity_label = "やや変動"
        else:
            regularity_label = "不規則"
    else:
        midpoint_spread_min = None
        regularity_label = "計測中"

    avg_sleep_7d_min: int | None = (
        round(sum(s.sleep_min for s in recent_7_list) / len(recent_7_list))
        if recent_7_list
        else None
    )

    # Prof. Yanagisawa's debt recovery rule of thumb: ~4 days per 1 hour of sleep debt
    repay_days_estimate = (
        max(1, math.ceil((total_debt_min / 60.0) * 4.0)) if total_debt_min > 0 else 0
    )

    return {
        "weekday_midpoint": _format_offset_hhmm(weekday_avg) if weekday_avg is not None else None,
        "weekend_midpoint": _format_offset_hhmm(weekend_avg) if weekend_avg is not None else None,
        "weekday_count": len(weekday_offsets),
        "weekend_count": len(weekend_offsets),
        "social_jetlag_min": social_jetlag_min,
        "social_jetlag_level": sjl_level,
        "social_jetlag_label": sjl_label,
        "social_jetlag_color": sjl_color,
        "social_jetlag_note": sjl_note,
        "caution_threshold_min": sjl_caution_min,
        "warning_threshold_min": sjl_warning_min,
        "midpoint_spread_min": midpoint_spread_min,
        "regularity_label": regularity_label,
        "avg_sleep_7d_min": avg_sleep_7d_min,
        "repay_days_estimate": repay_days_estimate,
    }


def calculate_star_rating(
    summary: DailySleepSummary,
    target_sleep_min: int,
    *,
    social_jetlag_min: int | None = None,
    sjl_warning_min: int = 120,
) -> tuple[int, list[dict[str, str]]]:
    """Compute a 1–5 star rating and transparent factor breakdown.

    Factors (grounded in Yanagisawa sleep science):
    - Sleep quantity (primary): achievement % vs target_sleep_min
    - Deep sleep ratio >= 20%: +1
    - Awake time >= 30 min: -1
    - Social Jetlag >= 120 min (2h+ weekday/weekend midpoint shift): -1
    """
    ratio = summary.sleep_min / target_sleep_min if target_sleep_min > 0 else 0.0
    factors: list[dict[str, str]] = []

    if ratio >= 1.0:
        factors.append({"label": f"睡眠量 {summary.achievement_pct:.0f}%", "tone": "good"})
    elif ratio >= 0.9:
        factors.append({"label": f"睡眠量 {summary.achievement_pct:.0f}%", "tone": "warn"})
    else:
        factors.append({"label": f"睡眠量不足 {summary.achievement_pct:.0f}%", "tone": "alert"})

    if not summary.has_stages:
        if ratio >= 1.0:
            score = 5
        elif ratio >= 0.9:
            score = 4
        elif ratio >= 0.8:
            score = 3
        elif ratio >= 0.7:
            score = 2
        else:
            score = 1
    else:
        if ratio >= 1.0:
            score = 4
        elif ratio >= 0.9:
            score = 3
        elif ratio >= 0.8:
            score = 2
        else:
            score = 1

        if summary.deep_ratio_pct is not None and summary.deep_ratio_pct >= 20.0:
            score += 1
            factors.append({"label": f"深睡眠 {summary.deep_ratio_pct:.0f}% (+1)", "tone": "good"})
        elif summary.deep_ratio_pct is not None:
            factors.append({"label": f"深睡眠 {summary.deep_ratio_pct:.0f}%", "tone": "warn"})

        if summary.awake_min >= 30:
            score -= 1
            factors.append({"label": f"中途覚醒 {summary.awake_min}分 (-1)", "tone": "alert"})

    if social_jetlag_min is not None:
        if social_jetlag_min >= sjl_warning_min:
            score -= 1
            factors.append({"label": f"時差ボケ {format_duration_ja(social_jetlag_min)} (-1)", "tone": "alert"})
        elif social_jetlag_min >= 60:
            factors.append({"label": f"時差ボケ {format_duration_ja(social_jetlag_min)}", "tone": "warn"})
        else:
            factors.append({"label": f"時差ボケ {social_jetlag_min}分", "tone": "good"})

    return max(1, min(5, score)), factors


def build_action_timeline(
    recommended_bedtime_dt: datetime,
    target_wake_dt: datetime,
    config: dict[str, Any],
) -> list[dict[str, str]]:
    """Build evening-to-morning subtractive sleep hygiene timeline based on Yanagisawa's method."""
    caffeine_before = int(config.get("caffeine_before_min", 360))
    dinner_before = int(config.get("dinner_before_min", 240))
    bath_before = int(config.get("bath_before_min", 90))
    wind_down_before = int(config.get("wind_down_before_min", 30))

    caffeine_dt = recommended_bedtime_dt - timedelta(minutes=caffeine_before)
    dinner_dt = recommended_bedtime_dt - timedelta(minutes=dinner_before)
    bath_dt = recommended_bedtime_dt - timedelta(minutes=bath_before)
    wind_down_dt = recommended_bedtime_dt - timedelta(minutes=wind_down_before)

    return [
        {
            "key": "caffeine",
            "time": caffeine_dt.strftime("%H:%M"),
            "title": "カフェイン終了",
            "detail": f"就寝{caffeine_before // 60}時間前まで（コーヒー・緑茶・エナジードリンク）",
        },
        {
            "key": "dinner",
            "time": dinner_dt.strftime("%H:%M"),
            "title": "夕食を終える目安",
            "detail": f"就寝{dinner_before // 60}時間前までに消化を落ち着かせる（寝酒はNG）",
        },
        {
            "key": "bath",
            "time": bath_dt.strftime("%H:%M"),
            "title": "入浴（40℃・10〜15分）",
            "detail": f"就寝{bath_before}分前までに浸かり、深部体温の放熱で自然な眠気へ",
        },
        {
            "key": "wind_down",
            "time": wind_down_dt.strftime("%H:%M"),
            "title": "消灯・入眠ルーティン",
            "detail": f"就寝{wind_down_before}分前にスマホ終了・照明を暖色/暗めへ",
        },
        {
            "key": "bedtime",
            "time": recommended_bedtime_dt.strftime("%H:%M"),
            "title": "推奨就寝時刻",
            "detail": "寝室は「暗い・静か・快適温度」に整えて就寝",
        },
        {
            "key": "morning_light",
            "time": target_wake_dt.strftime("%H:%M"),
            "title": "起床＆朝の太陽光を浴びる",
            "detail": "起床後すぐカーテンを開け、体内時計をリセット",
        },
    ]


def build_yanagisawa_advice(
    *,
    synced: bool,
    latest: DailySleepSummary | None,
    target_sleep_min: int,
    total_debt_min: int,
    rhythm: dict[str, Any],
    is_weekend_tomorrow: bool,
    quality_bonus_reasons: list[str],
) -> list[dict[str, str]]:
    """Select the top 2–3 actionable coaching points grounded in Prof. Yanagisawa's sleep theory."""
    tips: list[dict[str, str]] = []

    if not synced or latest is None:
        return [
            {
                "principle": "質よりまず量",
                "title": "まずは目標睡眠時間を確保しましょう",
                "body": "睡眠は質の工夫だけで短時間を補うことはできません。今夜は基準どおりの就寝時刻を目安に休みましょう。",
                "tone": "info",
            },
            {
                "principle": "減点法の睡眠",
                "title": "眠りを妨げる要因を1つ減らす",
                "body": "就寝6時間前以降のカフェイン、寝酒、就寝直前の強い光を避けるだけで入眠と深い睡眠が安定します。",
                "tone": "info",
            },
        ]

    sjl = rhythm.get("social_jetlag_min")
    if sjl is not None and sjl >= rhythm["warning_threshold_min"]:
        tips.append(
            {
                "principle": "社会的時差ボケ対策",
                "title": f"平日と休日のズレが {format_duration_ja(sjl)} あります",
                "body": "休日の「遅寝遅起き」は時差ボケと同じ負担を体内時計にかけます。休日に長く眠りたいときは、遅起きではなく「早寝遅起き」で中央時刻のズレを抑えましょう。",
                "tone": "alert",
            }
        )
    elif sjl is not None and sjl >= rhythm["caution_threshold_min"]:
        tips.append(
            {
                "principle": "早寝遅起き",
                "title": f"睡眠リズムに {format_duration_ja(sjl)} のズレが出ています",
                "body": "理想は平日と休日のズレを1時間未満に収めることです。休日前夜も夜更かしを控え、起床時刻の差を縮めてみましょう。",
                "tone": "warn",
            }
        )

    if total_debt_min >= 60:
        est_days = rhythm.get("repay_days_estimate", 4)
        tips.append(
            {
                "principle": "睡眠負債の返済",
                "title": f"負債 {total_debt_min}分は週末1日では完済できません",
                "body": f"1時間の睡眠負債を返すには約4日かかるとされます（目安：約{est_days}日）。睡眠は貯金できないため、今夜から毎日少しずつ前倒しして返済しましょう。",
                "tone": "alert" if total_debt_min >= 120 else "warn",
            }
        )

    if latest.sleep_min < target_sleep_min and len(tips) < 3:
        tips.append(
            {
                "principle": "質よりまず量",
                "title": "ショートスリーパー化より「量の確保」が最優先",
                "body": f"最新睡眠は目標より {target_sleep_min - latest.sleep_min}分不足しています。質を上げる工夫より先に、就寝時刻を前倒しして必要時間を確保するのが最も効果的です。",
                "tone": "warn",
            }
        )

    if quality_bonus_reasons and len(tips) < 3:
        tips.append(
            {
                "principle": "睡眠は減点法",
                "title": "眠りの妨害要因を今夜1つだけ外しましょう",
                "body": f"直近記録で「{'・'.join(quality_bonus_reasons)}」が見られました。夕方以降のカフェイン・寝酒・室温の暑さ/寒さ・寝床スマホのどれか1つを止めると改善しやすくなります。",
                "tone": "warn",
            }
        )

    if is_weekend_tomorrow and len(tips) < 3:
        tips.append(
            {
                "principle": "休日前夜のコツ",
                "title": "明日は休日：夜更かしせず早寝でリカバリー",
                "body": "休日前につい夜更かしすると月曜の朝がつらくなります。今夜いつもより早めに眠れば、体内時計を崩さずにしっかり回復できます。",
                "tone": "info",
            }
        )

    if not tips:
        tips.append(
            {
                "principle": "リズム維持",
                "title": "量とリズムのバランスが非常に良好です",
                "body": "睡眠負債がなく体内時計も安定しています。起床後の太陽光と、就寝30分前からの入眠ルーティンをそのまま続けましょう。",
                "tone": "good",
            }
        )

    if len(tips) < 2:
        tips.append(
            {
                "principle": "睡眠は減点法",
                "title": "毎晩同じ入眠ルーティンで脳に眠る合図を",
                "body": "照明を落とす・歯磨き・ストレッチなど就寝前の手順を一定にすると、自然と眠気が訪れやすくなります。",
                "tone": "info",
            }
        )

    return tips[:3]


def _determine_status(
    sleep_debt_min: int,
    quality_bonus_min: int,
    debt_repay_min: int,
    quality_reasons: list[str],
    lookback_days: int,
    social_jetlag_min: int | None = None,
    sjl_warning_min: int = 120,
) -> dict[str, str]:
    total_advance = debt_repay_min + quality_bonus_min
    sjl_suffix = ""
    if social_jetlag_min is not None and social_jetlag_min >= sjl_warning_min:
        sjl_suffix = f" また平日と休日のズレ（{format_duration_ja(social_jetlag_min)}）が大きいため、早寝でリズムを整えましょう。"

    if sleep_debt_min == 0 and quality_bonus_min == 0:
        return {
            "key": "good",
            "label": "良好",
            "color": "#34d399",
            "comment": (
                "睡眠量・リズムともに良好です。このペースをキープしましょう。"
                + sjl_suffix
            ),
        }

    if sleep_debt_min >= 120:
        return {
            "key": "recovery_needed",
            "label": "要回復",
            "color": "#f87171",
            "comment": (
                f"直近{lookback_days}日間で{sleep_debt_min}分の睡眠負債が溜まっています。"
                f"今夜は{total_advance}分早めに布団に入り、数日かけて返済しましょう。"
                + sjl_suffix
            ),
        }

    if sleep_debt_min >= 60:
        return {
            "key": "accumulating",
            "label": "負債蓄積中",
            "color": "#fb923c",
            "comment": (
                f"直近{lookback_days}日間で{sleep_debt_min}分の睡眠負債があります。"
                f"今夜は{total_advance}分前倒しして早めに休みましょう。"
                + sjl_suffix
            ),
        }

    if sleep_debt_min > 0 and quality_bonus_min > 0:
        reason_text = "・".join(quality_reasons)
        comment = (
            f"睡眠負債{sleep_debt_min}分に加え{reason_text}のため、"
            f"今夜は{total_advance}分早めに就寝して回復を促しましょう。"
            + sjl_suffix
        )
    elif quality_bonus_min > 0:
        reason_text = "・".join(quality_reasons)
        comment = (
            f"睡眠時間は確保できていますが、{reason_text}のため"
            f"今夜は{quality_bonus_min}分長めに休みましょう。"
            + sjl_suffix
        )
    else:
        comment = (
            f"直近{lookback_days}日間で{sleep_debt_min}分の睡眠負債があります。"
            f"今夜は{debt_repay_min}分早めに就寝するのがおすすめです。"
            + sjl_suffix
        )

    return {
        "key": "slightly_short",
        "label": "やや不足",
        "color": "#fbbf24",
        "comment": comment,
    }


def _parse_hhmm(hhmm: str) -> time:
    hour_str, min_str = hhmm.strip().split(":")
    return time(hour=int(hour_str), minute=int(min_str))


def _build_history_7d(
    summaries: dict[date, DailySleepSummary],
    reference_date: date,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for offset in range(6, -1, -1):
        d = reference_date - timedelta(days=offset)
        day_label = f"{d.month}/{d.day}({WEEKDAY_JA[d.weekday()]})"
        s = summaries.get(d)
        if s:
            items.append(
                {
                    "date": d.isoformat(),
                    "label": day_label,
                    "sleep_min": s.sleep_min,
                    "achievement_pct": s.achievement_pct,
                    "midpoint": s.midpoint,
                    "has_data": True,
                    "stages": {
                        "deep_min": s.deep_min,
                        "light_min": s.light_min,
                        "rem_min": s.rem_min,
                        "awake_min": s.awake_min,
                    },
                }
            )
        else:
            items.append(
                {
                    "date": d.isoformat(),
                    "label": day_label,
                    "sleep_min": None,
                    "achievement_pct": None,
                    "midpoint": None,
                    "has_data": False,
                    "stages": None,
                }
            )
    return items


def _build_history_14d(summaries: dict[date, DailySleepSummary]) -> list[dict[str, Any]]:
    return [
        {
            "date": s.wake_date.isoformat(),
            "bedtime": s.bedtime,
            "wake_time": s.wake_time,
            "midpoint": s.midpoint,
            "sleep_min": s.sleep_min,
            "achievement_pct": s.achievement_pct,
            "has_stages": s.has_stages,
            "deep_ratio_pct": s.deep_ratio_pct,
            "stages": {
                "deep_min": s.deep_min,
                "light_min": s.light_min,
                "rem_min": s.rem_min,
                "awake_min": s.awake_min,
            },
            "session_count": s.session_count,
        }
        for _, s in sorted(summaries.items())
    ]


SLOT_LABELS: dict[str, str] = {
    "morning": "朝",
    "noon": "昼",
    "evening": "晩",
}


def detect_time_slot(now_dt: datetime, slot_override: str | None = None) -> str:
    """Resolve update time slot ('morning', 'noon', 'evening') from override or local hour."""
    if slot_override and slot_override.strip().lower() in SLOT_LABELS:
        return slot_override.strip().lower()
    hour = now_dt.hour
    if 5 <= hour < 11:
        return "morning"
    if 11 <= hour < 17:
        return "noon"
    return "evening"


def build_dashboard_data(
    sessions: list[SleepSession],
    config: dict[str, Any],
    now: datetime | None = None,
    unsynced_reason_override: str | None = None,
    slot_override: str | None = None,
) -> dict[str, Any]:
    """Compute sleep recommendation, social jetlag, star ratings, timeline, and dashboard payload."""
    tz_name = config.get("timezone", "Asia/Tokyo")
    tz = ZoneInfo(tz_name)
    now_dt = now.astimezone(tz) if now is not None else datetime.now(tz)
    today = now_dt.date()
    update_slot = detect_time_slot(now_dt, slot_override)
    update_slot_label = SLOT_LABELS[update_slot]

    target_sleep_min = int(config["target_sleep_min"])
    wake_weekday = str(config["wake_up_weekday"])
    wake_weekend = str(config["wake_up_weekend"])
    debt_lookback_days = int(config["debt_lookback_days"])
    debt_repay_ratio = float(config["debt_repay_ratio"])
    max_advance_min = int(config["max_advance_min"])
    quality_bonus_cfg = int(config["quality_bonus_min"])
    wind_down_before_min = int(config["wind_down_before_min"])
    sjl_warning_min = int(config.get("sjl_warning_min", 120))

    tomorrow = today + timedelta(days=1)
    is_weekend_tomorrow = tomorrow.weekday() in (5, 6)
    target_wake_str = wake_weekend if is_weekend_tomorrow else wake_weekday
    target_wake_time_obj = _parse_hhmm(target_wake_str)
    target_wake_dt = datetime.combine(tomorrow, target_wake_time_obj, tzinfo=tz)

    summaries = aggregate_daily_summaries(
        sessions=sessions,
        reference_date=today,
        target_sleep_min=target_sleep_min,
        days_window=14,
    )

    lookback_dates = [
        today - timedelta(days=offset) for offset in range(debt_lookback_days - 1, -1, -1)
    ]
    recent_summaries = [summaries[d] for d in lookback_dates if d in summaries]

    history_7d = _build_history_7d(summaries, today)
    history_14d = _build_history_14d(summaries)

    # Unsynced branch
    if unsynced_reason_override or not recent_summaries:
        reason = (
            unsynced_reason_override
            or f"直近{debt_lookback_days}日間の睡眠記録が見つかりませんでした。"
        )
        fallback_bedtime_dt = target_wake_dt - timedelta(minutes=target_sleep_min)
        fallback_wind_down_dt = fallback_bedtime_dt - timedelta(
            minutes=wind_down_before_min
        )
        rhythm = calculate_rhythm_metrics(summaries, today, 0, config)
        timeline = build_action_timeline(fallback_bedtime_dt, target_wake_dt, config)
        advice = build_yanagisawa_advice(
            synced=False,
            latest=None,
            target_sleep_min=target_sleep_min,
            total_debt_min=0,
            rhythm=rhythm,
            is_weekend_tomorrow=is_weekend_tomorrow,
            quality_bonus_reasons=[],
        )
        if update_slot == "morning":
            notif_title = "☀️ おはよう！睡眠データが未同期です"
            notif_body = (
                f"昨夜の記録が見つかりません｜10:05ごろの自動エクスポートと同期を確認してください"
                f"（今夜目安 {fallback_bedtime_dt.strftime('%H:%M')}）"
            )
        elif update_slot == "noon":
            notif_title = "🕛 お昼の同期チェック｜データ未同期"
            notif_body = (
                "直近の記録が見つかりません｜19:50の更新までにヘルスコネクトの同期を確認してください"
            )
        else:
            notif_title = "⚠️ 睡眠データが未同期です"
            notif_body = (
                f"直近の記録が見つかりません｜基準就寝目安 {fallback_bedtime_dt.strftime('%H:%M')} "
                f"（消灯 {fallback_wind_down_dt.strftime('%H:%M')}）"
            )
        return {
            "schema_version": 2,
            "generated_at": now_dt.isoformat(timespec="seconds"),
            "date": today.isoformat(),
            "timezone": tz_name,
            "update_slot": update_slot,
            "update_slot_label": update_slot_label,
            "synced": False,
            "unsynced_reason": reason,
            "config": {
                "target_sleep_min": target_sleep_min,
                "wake_up_weekday": wake_weekday,
                "wake_up_weekend": wake_weekend,
                "debt_lookback_days": debt_lookback_days,
                "wind_down_before_min": wind_down_before_min,
            },
            "recommendation": {
                "bedtime": fallback_bedtime_dt.strftime("%H:%M"),
                "wind_down_time": fallback_wind_down_dt.strftime("%H:%M"),
                "target_wake_time": target_wake_str,
                "target_wake_date": tomorrow.isoformat(),
                "is_weekend_tomorrow": is_weekend_tomorrow,
                "recommended_sleep_min": target_sleep_min,
                "debt_repay_min": 0,
                "quality_bonus_min": 0,
                "quality_bonus_reasons": [],
                "status": {
                    "key": "unsynced",
                    "label": "データ未同期",
                    "color": "#94a3b8",
                    "comment": (
                        f"{reason} ヘルスコネクトのエクスポート設定とGoogleドライブ同期を確認してください。"
                    ),
                },
            },
            "latest_sleep": None,
            "debt": {
                "lookback_days": debt_lookback_days,
                "total_debt_min": 0,
                "days_with_data": 0,
                "daily_breakdown": [
                    {"date": d.isoformat(), "sleep_min": None, "debt_min": None}
                    for d in lookback_dates
                ],
            },
            "rhythm": rhythm,
            "action_timeline": timeline,
            "yanagisawa_advice": advice,
            "history_7d": history_7d,
            "history_14d": history_14d,
            "notification_preview": {
                "title": notif_title,
                "body": notif_body,
            },
        }

    # Normal synced branch
    latest = recent_summaries[-1]

    daily_breakdown = []
    total_debt_min = 0
    for d in lookback_dates:
        s = summaries.get(d)
        if s is None:
            daily_breakdown.append({"date": d.isoformat(), "sleep_min": None, "debt_min": None})
        else:
            day_debt = max(0, target_sleep_min - s.sleep_min)
            total_debt_min += day_debt
            daily_breakdown.append(
                {"date": d.isoformat(), "sleep_min": s.sleep_min, "debt_min": day_debt}
            )

    debt_repay_min = min(round(total_debt_min * debt_repay_ratio), max_advance_min)

    quality_bonus_reasons: list[str] = []
    if latest.has_stages:
        if latest.deep_ratio_pct is not None and latest.deep_ratio_pct < 20.0:
            quality_bonus_reasons.append(f"深い睡眠率が20%未満（{latest.deep_ratio_pct:.1f}%）")
        if latest.awake_min >= 30:
            quality_bonus_reasons.append(f"中途覚醒が30分以上（{latest.awake_min}分）")

    quality_bonus_applied = quality_bonus_cfg if quality_bonus_reasons else 0

    recommended_sleep_min = target_sleep_min + debt_repay_min + quality_bonus_applied
    recommended_bedtime_dt = target_wake_dt - timedelta(minutes=recommended_sleep_min)
    wind_down_dt = recommended_bedtime_dt - timedelta(minutes=wind_down_before_min)

    rhythm = calculate_rhythm_metrics(summaries, today, total_debt_min, config)
    timeline = build_action_timeline(recommended_bedtime_dt, target_wake_dt, config)

    status = _determine_status(
        sleep_debt_min=total_debt_min,
        quality_bonus_min=quality_bonus_applied,
        debt_repay_min=debt_repay_min,
        quality_reasons=quality_bonus_reasons,
        lookback_days=debt_lookback_days,
        social_jetlag_min=rhythm["social_jetlag_min"],
        sjl_warning_min=sjl_warning_min,
    )
    stars, star_factors = calculate_star_rating(
        latest,
        target_sleep_min,
        social_jetlag_min=rhythm["social_jetlag_min"],
        sjl_warning_min=sjl_warning_min,
    )
    advice = build_yanagisawa_advice(
        synced=True,
        latest=latest,
        target_sleep_min=target_sleep_min,
        total_debt_min=total_debt_min,
        rhythm=rhythm,
        is_weekend_tomorrow=is_weekend_tomorrow,
        quality_bonus_reasons=quality_bonus_reasons,
    )

    bedtime_str = recommended_bedtime_dt.strftime("%H:%M")
    wind_down_str = wind_down_dt.strftime("%H:%M")
    caffeine_cutoff = next(
        (item["time"] for item in timeline if item["key"] == "caffeine"),
        "",
    )
    debt_label = f"負債 -{total_debt_min}分" if total_debt_min > 0 else "負債 0分"
    sjl_min = rhythm["social_jetlag_min"]
    sjl_part = (
        f"｜時差ボケ {format_duration_ja(sjl_min)}"
        if sjl_min is not None and sjl_min >= sjl_warning_min
        else ""
    )

    if update_slot == "morning":
        notif_title = (
            f"☀️ おはよう！昨夜の睡眠は {format_duration_ja(latest.sleep_min)}"
            f"（{format_stars(stars)}）"
        )
        notif_body = (
            f"達成率 {latest.achievement_pct:.0f}%｜{debt_label}{sjl_part}"
            f"｜今夜の就寝目安 {bedtime_str}"
        )
    elif update_slot == "noon":
        caffeine_part = f"｜カフェインは {caffeine_cutoff} まで" if caffeine_cutoff else ""
        notif_title = f"🕛 お昼の睡眠更新{caffeine_part}"
        notif_body = (
            f"今夜の推奨就寝 {bedtime_str}（消灯 {wind_down_str}）"
            f"｜最新睡眠 {format_duration_ja(latest.sleep_min)}｜{debt_label}"
        )
    else:
        notif_title = f"🌙 今夜は {bedtime_str} までに就寝がおすすめ"
        notif_body = (
            f"消灯目安 {wind_down_str}｜最新睡眠 {format_duration_ja(latest.sleep_min)}"
            f"（{format_stars(stars)}）｜{debt_label}{sjl_part}"
        )

    return {
        "schema_version": 2,
        "generated_at": now_dt.isoformat(timespec="seconds"),
        "date": today.isoformat(),
        "timezone": tz_name,
        "update_slot": update_slot,
        "update_slot_label": update_slot_label,
        "synced": True,
        "unsynced_reason": None,
        "config": {
            "target_sleep_min": target_sleep_min,
            "wake_up_weekday": wake_weekday,
            "wake_up_weekend": wake_weekend,
            "debt_lookback_days": debt_lookback_days,
            "wind_down_before_min": wind_down_before_min,
        },
        "recommendation": {
            "bedtime": bedtime_str,
            "wind_down_time": wind_down_str,
            "target_wake_time": target_wake_str,
            "target_wake_date": tomorrow.isoformat(),
            "is_weekend_tomorrow": is_weekend_tomorrow,
            "recommended_sleep_min": recommended_sleep_min,
            "debt_repay_min": debt_repay_min,
            "quality_bonus_min": quality_bonus_applied,
            "quality_bonus_reasons": quality_bonus_reasons,
            "status": status,
        },
        "latest_sleep": {
            "date": latest.wake_date.isoformat(),
            "bedtime": latest.bedtime,
            "wake_time": latest.wake_time,
            "midpoint": latest.midpoint,
            "sleep_min": latest.sleep_min,
            "target_sleep_min": target_sleep_min,
            "achievement_pct": latest.achievement_pct,
            "stars": stars,
            "star_factors": star_factors,
            "has_stages": latest.has_stages,
            "deep_ratio_pct": latest.deep_ratio_pct,
            "stages": {
                "deep_min": latest.deep_min,
                "light_min": latest.light_min,
                "rem_min": latest.rem_min,
                "awake_min": latest.awake_min,
            },
            "session_count": latest.session_count,
        },
        "debt": {
            "lookback_days": debt_lookback_days,
            "total_debt_min": total_debt_min,
            "days_with_data": len(recent_summaries),
            "daily_breakdown": daily_breakdown,
        },
        "rhythm": rhythm,
        "action_timeline": timeline,
        "yanagisawa_advice": advice,
        "history_7d": history_7d,
        "history_14d": history_14d,
        "notification_preview": {
            "title": notif_title,
            "body": notif_body,
        },
    }


def download_latest_backup_from_drive(
    service_account_json: str,
    folder_id: str,
    dest_dir: Path,
) -> Path | None:
    """Download the latest Health Connect ZIP backup from Google Drive using a service account."""
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaIoBaseDownload

    sa_str = service_account_json.strip()
    if sa_str.startswith("{"):
        info = json.loads(sa_str)
    else:
        info = json.loads(Path(sa_str).read_text(encoding="utf-8"))

    creds = service_account.Credentials.from_service_account_info(
        info,
        scopes=["https://www.googleapis.com/auth/drive.readonly"],
    )
    service = build("drive", "v3", credentials=creds, cache_discovery=False)

    query = f"'{folder_id}' in parents and trashed = false"
    response = (
        service.files()
        .list(
            q=query,
            orderBy="modifiedTime desc",
            pageSize=20,
            fields="files(id, name, mimeType, modifiedTime, size)",
            includeItemsFromAllDrives=True,
            supportsAllDrives=True,
        )
        .execute()
    )
    files = response.get("files", [])
    zip_files = [
        f
        for f in files
        if f.get("name", "").lower().endswith(".zip")
        or f.get("mimeType") == "application/zip"
    ]
    if not zip_files:
        logger.warning("No ZIP files found in Drive folder %s", folder_id)
        return None

    hc_zips = [f for f in zip_files if "health connect" in f.get("name", "").lower()]
    selected = hc_zips[0] if hc_zips else zip_files[0]
    logger.info(
        "Downloading Drive backup: %s (id=%s, modified=%s)",
        selected.get("name"),
        selected.get("id"),
        selected.get("modifiedTime"),
    )

    dest_path = dest_dir / "health_connect_backup.zip"
    request = service.files().get_media(fileId=selected["id"], supportsAllDrives=True)
    with dest_path.open("wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()

    return dest_path


def normalize_vapid_sub(vapid_claims_sub: str | None) -> str:
    """Normalize VAPID `sub` claim to a format accepted by py_vapid._check_sub().

    py_vapid requires either `mailto:<email>` or an origin-only `https://<host>`
    URL with NO path or trailing slash (e.g. `https://toromo12.github.io`).
    """
    default_sub = "mailto:sleep-log@example.com"
    raw = (vapid_claims_sub or "").strip()
    if not raw:
        return default_sub

    lower = raw.lower()
    if lower.startswith("https://") or lower.startswith("http://"):
        parsed = urlsplit(raw)
        host = parsed.netloc.strip()
        if host:
            return f"https://{host}"
        logger.warning("VAPID_CLAIMS_SUB のURL形式が不正なためデフォルト値を使用します。")
        return default_sub

    if lower.startswith("mailto:"):
        addr = raw[7:].strip()
        if "@" in addr and "." in addr.split("@", 1)[1]:
            return f"mailto:{addr}"
        logger.warning("VAPID_CLAIMS_SUB のメール形式が不正なためデフォルト値を使用します。")
        return default_sub

    if "@" in raw and "." in raw.split("@", 1)[1]:
        return f"mailto:{raw}"

    if "." in raw and " " not in raw:
        host = raw.split("/", 1)[0].strip()
        if host:
            return f"https://{host}"

    logger.warning("VAPID_CLAIMS_SUB の形式を解釈できないためデフォルト値を使用します。")
    return default_sub


def send_web_push(
    payload: dict[str, Any],
    *,
    subscription_json: str | None = None,
    vapid_private_key: str | None = None,
    vapid_claims_sub: str | None = None,
) -> bool:
    """Send a Web Push notification via pywebpush. Returns True if sent, False if skipped."""
    sub_raw = (subscription_json or "").strip()
    if not sub_raw:
        logger.warning(
            "PUSH_SUBSCRIPTION_JSON が未設定のため Web Push 送信をスキップします。"
        )
        return False

    priv_raw = (vapid_private_key or "").strip()
    if not priv_raw:
        logger.warning(
            "VAPID_PRIVATE_KEY が未設定のため Web Push 送信をスキップします。"
        )
        return False

    sub_claim = normalize_vapid_sub(vapid_claims_sub)

    if "\\n" in priv_raw and "BEGIN" in priv_raw:
        priv_raw = priv_raw.replace("\\n", "\n")

    subscription_info = json.loads(sub_raw)

    from pywebpush import WebPushException, webpush

    push_body = {
        "title": payload["title"],
        "body": payload["body"],
        "url": payload.get("url", "./"),
        "tag": payload.get("tag", "sleep-advice-daily"),
        "icon": payload.get("icon", "./icon-192.png?v=3"),
        "badge": payload.get("badge", "./badge-96.png"),
    }

    try:
        webpush(
            subscription_info=subscription_info,
            data=json.dumps(push_body, ensure_ascii=False),
            vapid_private_key=priv_raw,
            vapid_claims={"sub": sub_claim},
            ttl=3600,
        )
        logger.info("Web Push 通知を送信しました: %s", push_body["title"])
        return True
    except WebPushException as exc:
        logger.error("Web Push 送信エラー: %s", exc)
        if exc.response is not None:
            logger.error(
                "Response status=%s body=%s",
                exc.response.status_code,
                exc.response.text,
            )
        raise


def build_notification_payload_from_data(
    data: dict[str, Any],
    slot: str,
    config: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Build morning/noon/evening Web Push title & body from an existing docs/data.json dict."""
    rec = data.get("recommendation") or {}
    bedtime_str = str(rec.get("bedtime") or "--:--")
    wind_down_str = str(rec.get("wind_down_time") or "--:--")
    latest = data.get("latest_sleep")

    if data.get("synced") is False or not latest:
        if slot == "morning":
            return {
                "title": "☀️ おはよう！睡眠データが未同期です",
                "body": (
                    f"昨夜の記録が見つかりません｜10:05ごろの自動エクスポートと同期を確認してください"
                    f"（今夜目安 {bedtime_str}）"
                ),
            }
        if slot == "noon":
            return {
                "title": "🕛 お昼の同期チェック｜データ未同期",
                "body": "直近の記録が見つかりません｜ヘルスコネクトの同期を確認してください",
            }
        return {
            "title": "⚠️ 睡眠データが未同期です",
            "body": (
                f"直近の記録が見つかりません｜基準就寝目安 {bedtime_str} "
                f"（消灯 {wind_down_str}）"
            ),
        }

    sleep_min = int(latest.get("sleep_min") or 0)
    achievement_pct = float(latest.get("achievement_pct") or 0.0)
    stars = int(latest.get("stars") or 0)
    debt = data.get("debt") or {}
    total_debt_min = int(debt.get("total_debt_min") or 0)
    debt_label = f"負債 -{total_debt_min}分" if total_debt_min > 0 else "負債 0分"

    rhythm = data.get("rhythm") or {}
    sjl_warning_min = int(
        (config or {}).get("sjl_warning_min", rhythm.get("warning_threshold_min", 120))
    )
    sjl_min = rhythm.get("social_jetlag_min")
    sjl_part = (
        f"｜時差ボケ {format_duration_ja(int(sjl_min))}"
        if sjl_min is not None and int(sjl_min) >= sjl_warning_min
        else ""
    )

    if slot == "morning":
        return {
            "title": (
                f"☀️ おはよう！昨夜の睡眠は {format_duration_ja(sleep_min)}"
                f"（{format_stars(stars)}）"
            ),
            "body": (
                f"達成率 {achievement_pct:.0f}%｜{debt_label}{sjl_part}"
                f"｜今夜の就寝目安 {bedtime_str}"
            ),
        }

    if slot == "noon":
        timeline = data.get("action_timeline") or []
        caffeine_cutoff = next(
            (str(item.get("time") or "") for item in timeline if item.get("key") == "caffeine"),
            "",
        )
        caffeine_part = f"｜カフェインは {caffeine_cutoff} まで" if caffeine_cutoff else ""
        return {
            "title": f"🕛 お昼の睡眠更新{caffeine_part}",
            "body": (
                f"今夜の推奨就寝 {bedtime_str}（消灯 {wind_down_str}）"
                f"｜最新睡眠 {format_duration_ja(sleep_min)}｜{debt_label}"
            ),
        }

    return {
        "title": f"🌙 今夜は {bedtime_str} までに就寝がおすすめ",
        "body": (
            f"消灯目安 {wind_down_str}｜最新睡眠 {format_duration_ja(sleep_min)}"
            f"（{format_stars(stars)}）｜{debt_label}{sjl_part}"
        ),
    }


def run_pipeline(
    *,
    config_path: Path = DEFAULT_CONFIG_PATH,
    output_path: Path = DEFAULT_OUTPUT_PATH,
    local_zip: Path | None = None,
    local_db: Path | None = None,
    now: datetime | None = None,
    skip_push: bool = False,
    push_only: bool = False,
    slot: str | None = None,
) -> dict[str, Any]:
    """Execute the sleep analysis sync and/or Web Push notification pipeline."""
    config = load_config(config_path)
    tz_name = config.get("timezone", "Asia/Tokyo")
    tz = ZoneInfo(tz_name)
    now_dt = now.astimezone(tz) if now is not None else datetime.now(tz)

    resolved_slot = slot or os.environ.get("UPDATE_SLOT", "").strip() or None
    if resolved_slot == "auto":
        resolved_slot = None

    env_skip = os.environ.get("SKIP_PUSH", "").strip().lower() in ("1", "true", "yes")
    env_push_only = os.environ.get("PUSH_ONLY", "").strip().lower() in ("1", "true", "yes")

    if push_only or env_push_only:
        if not output_path.exists():
            raise FileNotFoundError(
                f"push_only モードですが既存データが見つかりません: {output_path}"
            )
        dashboard_data = json.loads(output_path.read_text(encoding="utf-8"))
        notify_slot = detect_time_slot(now_dt, resolved_slot)
        if dashboard_data.get("date") != now_dt.date().isoformat():
            logger.warning(
                "docs/data.json の日付 (%s) が本日 (%s) と異なります（10:20更新前または遅延の可能性があります）",
                dashboard_data.get("date"),
                now_dt.date().isoformat(),
            )
        push_payload = build_notification_payload_from_data(
            dashboard_data, notify_slot, config
        )
        dashboard_data["notification_preview"] = push_payload
        logger.info(
            "push_only モード: 既存の %s から通知を生成しました (slot=%s)",
            output_path,
            notify_slot,
        )
        if skip_push or env_skip:
            logger.info("skip_push が指定されているため Web Push 送信をスキップします。")
        else:
            send_web_push(
                push_payload,
                subscription_json=os.environ.get("PUSH_SUBSCRIPTION_JSON"),
                vapid_private_key=os.environ.get("VAPID_PRIVATE_KEY"),
                vapid_claims_sub=os.environ.get("VAPID_CLAIMS_SUB"),
            )
        return dashboard_data

    sessions: list[SleepSession] = []
    unsynced_reason: str | None = None

    with tempfile.TemporaryDirectory(prefix="sleep_hc_") as tmp:
        tmp_dir = Path(tmp)
        db_path: Path | None = None

        if local_db is not None:
            db_path = local_db
        elif local_zip is not None:
            db_path = find_sqlite_in_zip(local_zip, tmp_dir)
        else:
            sa_json = os.environ.get("GCP_SERVICE_ACCOUNT_JSON", "").strip()
            folder_id = os.environ.get("DRIVE_EXPORT_FOLDER_ID", "").strip()
            if not sa_json or not folder_id:
                unsynced_reason = (
                    "Google Drive 接続設定（GCP_SERVICE_ACCOUNT_JSON / DRIVE_EXPORT_FOLDER_ID）が未設定です。"
                )
                logger.warning(unsynced_reason)
            else:
                downloaded_zip = download_latest_backup_from_drive(
                    service_account_json=sa_json,
                    folder_id=folder_id,
                    dest_dir=tmp_dir,
                )
                if downloaded_zip is None:
                    unsynced_reason = "Googleドライブの指定フォルダにバックアップZIPが見つかりませんでした。"
                else:
                    try:
                        db_path = find_sqlite_in_zip(downloaded_zip, tmp_dir)
                    except FileNotFoundError:
                        unsynced_reason = "バックアップZIP内にSQLiteデータベースが見つかりませんでした。"

        if db_path is not None:
            sessions = parse_sleep_sessions_from_db(db_path, tz_name=tz_name)
            logger.info("Parsed %d sleep sessions from SQLite DB", len(sessions))

    dashboard_data = build_dashboard_data(
        sessions=sessions,
        config=config,
        now=now_dt,
        unsynced_reason_override=unsynced_reason,
        slot_override=resolved_slot,
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(dashboard_data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    logger.info(
        "Wrote dashboard data to %s (slot=%s)",
        output_path,
        dashboard_data.get("update_slot"),
    )

    if skip_push or env_skip:
        logger.info("skip_push が指定されているため Web Push 送信をスキップします。")
    else:
        send_web_push(
            dashboard_data["notification_preview"],
            subscription_json=os.environ.get("PUSH_SUBSCRIPTION_JSON"),
            vapid_private_key=os.environ.get("VAPID_PRIVATE_KEY"),
            vapid_claims_sub=os.environ.get("VAPID_CLAIMS_SUB"),
        )

    return dashboard_data


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Health Connect 睡眠データ解析 & Web Push 通知バッチ"
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="設定ファイルパス (デフォルト: config.json)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help="出力JSONパス (デフォルト: docs/data.json)",
    )
    parser.add_argument(
        "--local-zip",
        type=Path,
        default=None,
        help="Google Drive の代わりにローカルの Health Connect ZIP を読み込む",
    )
    parser.add_argument(
        "--local-db",
        type=Path,
        default=None,
        help="Google Drive の代わりにローカルの SQLite DB を直接読み込む",
    )
    parser.add_argument(
        "--now",
        type=str,
        default=None,
        help="基準日時をISO形式で上書き（テスト用、例: 2026-12-16T19:50:00+09:00）",
    )
    parser.add_argument(
        "--slot",
        choices=["auto", "morning", "noon", "evening"],
        default="auto",
        help="更新・通知時間帯の上書き（デフォルト: auto）",
    )
    parser.add_argument(
        "--skip-push",
        action="store_true",
        help="Web Push 通知の送信をスキップする",
    )
    parser.add_argument(
        "--push-only",
        action="store_true",
        help="Drive同期・data.json更新を行わず、既存のdocs/data.jsonからWeb Push通知のみ送信する",
    )
    args = parser.parse_args()

    now_dt = datetime.fromisoformat(args.now) if args.now else None
    run_pipeline(
        config_path=args.config,
        output_path=args.output,
        local_zip=args.local_zip,
        local_db=args.local_db,
        now=now_dt,
        skip_push=args.skip_push,
        push_only=args.push_only,
        slot=None if args.slot == "auto" else args.slot,
    )


if __name__ == "__main__":
    main()
