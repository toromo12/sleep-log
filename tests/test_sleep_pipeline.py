"""Automated tests for Health Connect sleep extraction, recommendation logic, and JSON output."""

from __future__ import annotations

import json
import sqlite3
import sys
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.generate_vapid import generate_vapid_keypair
from scripts.main import (
    build_dashboard_data,
    load_config,
    parse_sleep_sessions_from_db,
    run_pipeline,
    send_web_push,
)

JST = ZoneInfo("Asia/Tokyo")


def _to_epoch(dt: datetime, *, millis: bool = True) -> int:
    sec = int(dt.timestamp())
    return sec * 1000 if millis else sec


def _create_dummy_health_connect_db(
    db_path: Path,
    sessions_spec: list[dict],
    *,
    schema_variant: str = "modern",
    millis: bool = True,
) -> Path:
    """Create a realistic Health Connect SQLite DB in two possible Android schema variants.

    schema_variant="modern":
        sleep_session_record_table(row_id, start_time, end_time, app_info_id)
        sleep_stages_table(parent_key, stage_start_time, stage_end_time, stage_type)
        app_info_table(row_id, package_name, app_name)

    schema_variant="legacy":
        sleep_session_record_table(start_time, end_time, app_info_id)  # implicit rowid
        sleep_stages_table(session_id, start_time, end_time, stage)
        app_info_table(id, app_name)
    """
    conn = sqlite3.connect(str(db_path))
    try:
        if schema_variant == "modern":
            conn.execute(
                """
                CREATE TABLE app_info_table (
                    row_id INTEGER PRIMARY KEY,
                    package_name TEXT,
                    app_name TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE sleep_session_record_table (
                    row_id INTEGER PRIMARY KEY,
                    start_time INTEGER NOT NULL,
                    end_time INTEGER NOT NULL,
                    app_info_id INTEGER
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE sleep_stages_table (
                    parent_key INTEGER NOT NULL,
                    stage_start_time INTEGER NOT NULL,
                    stage_end_time INTEGER NOT NULL,
                    stage_type INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT INTO app_info_table (row_id, package_name, app_name) VALUES (1, 'com.fitbit.FitbitMobile', 'Fitbit')"
            )
        else:
            conn.execute(
                """
                CREATE TABLE app_info_table (
                    id INTEGER PRIMARY KEY,
                    app_name TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE sleep_session_record_table (
                    start_time INTEGER NOT NULL,
                    end_time INTEGER NOT NULL,
                    app_info_id INTEGER
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE sleep_stages_table (
                    session_id INTEGER NOT NULL,
                    start_time INTEGER NOT NULL,
                    end_time INTEGER NOT NULL,
                    stage INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT INTO app_info_table (id, app_name) VALUES (1, 'Pixel Watch')"
            )

        for idx, spec in enumerate(sessions_spec, start=1):
            start_dt: datetime = spec["start"]
            end_dt: datetime = spec["end"]
            if schema_variant == "modern":
                conn.execute(
                    "INSERT INTO sleep_session_record_table (row_id, start_time, end_time, app_info_id) VALUES (?, ?, ?, 1)",
                    (idx, _to_epoch(start_dt, millis=millis), _to_epoch(end_dt, millis=millis)),
                )
                sess_id = idx
            else:
                cur = conn.execute(
                    "INSERT INTO sleep_session_record_table (start_time, end_time, app_info_id) VALUES (?, ?, 1)",
                    (_to_epoch(start_dt, millis=millis), _to_epoch(end_dt, millis=millis)),
                )
                sess_id = cur.lastrowid

            cursor_dt = start_dt
            for stage_type, duration_min in spec.get("stages", []):
                next_dt = cursor_dt + timedelta(minutes=duration_min)
                if schema_variant == "modern":
                    conn.execute(
                        "INSERT INTO sleep_stages_table (parent_key, stage_start_time, stage_end_time, stage_type) VALUES (?, ?, ?, ?)",
                        (
                            sess_id,
                            _to_epoch(cursor_dt, millis=millis),
                            _to_epoch(next_dt, millis=millis),
                            stage_type,
                        ),
                    )
                else:
                    conn.execute(
                        "INSERT INTO sleep_stages_table (session_id, start_time, end_time, stage) VALUES (?, ?, ?, ?)",
                        (
                            sess_id,
                            _to_epoch(cursor_dt, millis=millis),
                            _to_epoch(next_dt, millis=millis),
                            stage_type,
                        ),
                    )
                cursor_dt = next_dt

        conn.commit()
    finally:
        conn.close()
    return db_path


def _zip_db(db_path: Path, zip_path: Path) -> Path:
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(db_path, arcname="health_connect_export.db")
    return zip_path


def test_end_to_end_zip_pipeline_matches_recommendation_math(tmp_path: Path) -> None:
    """Verify full ZIP -> SQLite -> recommendation -> data.json pipeline matches spec formulas."""
    # Reference execution: Wed 2026-12-16 19:50 JST (tomorrow Thu is weekday -> wake 08:00)
    now = datetime(2026, 12, 16, 19, 50, tzinfo=JST)

    sessions_spec = [
        # 2026-12-14: 460 min sleep (debt 0)
        {
            "start": datetime(2026, 12, 14, 0, 10, tzinfo=JST),
            "end": datetime(2026, 12, 14, 8, 0, tzinfo=JST),
            "stages": [(5, 100), (4, 260), (6, 100), (1, 10)],
        },
        # 2026-12-15: 450 min sleep (debt 0)
        {
            "start": datetime(2026, 12, 15, 0, 20, tzinfo=JST),
            "end": datetime(2026, 12, 15, 8, 0, tzinfo=JST),
            "stages": [(5, 95), (4, 255), (6, 100), (7, 10)],
        },
        # 2026-12-16: 409 min real sleep (deep=89 [21.8%], light=225, rem=95, awake=15 via OUT_OF_BED+AWAKE)
        # Debt = 450 - 409 = 41 min
        # Debt repay = min(round(41 * 0.4), 45) = 16 min
        # Quality bonus = 0 (deep 21.8% >= 20%, awake 15 < 30)
        # Recommended sleep = 450 + 16 = 466 min (7h46m)
        # Target wake = 08:00 -> Recommended bedtime = 00:14, Wind-down = 23:44
        # Stars = 3 (90.9% >= 90%) + 1 (deep >= 20%) = 4 stars
        {
            "start": datetime(2026, 12, 16, 0, 56, tzinfo=JST),
            "end": datetime(2026, 12, 16, 8, 0, tzinfo=JST),
            "stages": [(5, 89), (2, 100), (4, 125), (6, 95), (1, 10), (3, 5)],
        },
    ]

    db_path = _create_dummy_health_connect_db(
        tmp_path / "hc.db", sessions_spec, schema_variant="modern", millis=True
    )
    zip_path = _zip_db(db_path, tmp_path / "Health Connect.zip")
    output_json = tmp_path / "data.json"

    result = run_pipeline(
        config_path=REPO_ROOT / "config.json",
        output_path=output_json,
        local_zip=zip_path,
        now=now,
        skip_push=True,
    )

    assert output_json.exists()
    loaded = json.loads(output_json.read_text(encoding="utf-8"))
    assert loaded == result

    assert loaded["synced"] is True
    assert loaded["recommendation"]["bedtime"] == "00:14"
    assert loaded["recommendation"]["wind_down_time"] == "23:44"
    assert loaded["recommendation"]["target_wake_time"] == "08:00"
    assert loaded["recommendation"]["is_weekend_tomorrow"] is False
    assert loaded["recommendation"]["debt_repay_min"] == 16
    assert loaded["recommendation"]["quality_bonus_min"] == 0
    assert loaded["recommendation"]["recommended_sleep_min"] == 466
    assert loaded["recommendation"]["status"]["key"] == "slightly_short"
    assert loaded["recommendation"]["status"]["label"] == "やや不足"

    latest = loaded["latest_sleep"]
    assert latest["date"] == "2026-12-16"
    assert latest["sleep_min"] == 409
    assert latest["stages"] == {
        "deep_min": 89,
        "light_min": 225,
        "rem_min": 95,
        "awake_min": 15,
    }
    assert latest["stars"] == 4
    assert loaded["debt"]["total_debt_min"] == 41
    assert len(loaded["history_7d"]) == 7
    assert loaded["notification_preview"]["title"] == "🌙 今夜は 00:14 までに就寝がおすすめ"
    assert "消灯目安 23:44" in loaded["notification_preview"]["body"]
    assert "6時間49分（⭐⭐⭐⭐☆）" in loaded["notification_preview"]["body"]
    assert "負債 -41分" in loaded["notification_preview"]["body"]


def test_legacy_schema_seconds_timestamps_and_no_stage_fallback(tmp_path: Path) -> None:
    """Verify dynamic PRAGMA resolution handles legacy column names, epoch seconds, and sessions without stages."""
    now = datetime(2026, 12, 18, 19, 50, tzinfo=JST)  # Fri -> tomorrow Sat is weekend (09:30)

    sessions_spec = [
        # Main night sleep without stage rows -> falls back to end - start = 420 min
        {
            "start": datetime(2026, 12, 18, 1, 0, tzinfo=JST),
            "end": datetime(2026, 12, 18, 8, 0, tzinfo=JST),
            "stages": [],
        },
        # Same-day nap with stages -> adds 30 min real sleep (excluding 5 min awake) -> total 450 min!
        {
            "start": datetime(2026, 12, 18, 14, 0, tzinfo=JST),
            "end": datetime(2026, 12, 18, 14, 35, tzinfo=JST),
            "stages": [(4, 30), (1, 5)],
        },
    ]

    db_path = _create_dummy_health_connect_db(
        tmp_path / "legacy.db", sessions_spec, schema_variant="legacy", millis=False
    )
    sessions = parse_sleep_sessions_from_db(db_path, tz_name="Asia/Tokyo")
    assert len(sessions) == 2
    assert sessions[0].has_stages is False
    assert sessions[0].sleep_min == pytest.approx(420.0)
    assert sessions[1].has_stages is True
    assert sessions[1].sleep_min == pytest.approx(30.0)

    config = load_config(REPO_ROOT / "config.json")
    data = build_dashboard_data(sessions, config, now=now)

    assert data["synced"] is True
    assert data["latest_sleep"]["sleep_min"] == 450
    assert data["latest_sleep"]["session_count"] == 2
    assert data["debt"]["total_debt_min"] == 0
    # Tomorrow is Saturday -> target wake is 09:30; quality bonus applies because deep=0% < 20%
    assert data["recommendation"]["is_weekend_tomorrow"] is True
    assert data["recommendation"]["target_wake_time"] == "09:30"
    assert data["recommendation"]["quality_bonus_min"] == 15
    assert data["recommendation"]["bedtime"] == "01:45"  # 09:30 - (450 + 15) min


def test_quality_bonus_and_heavy_debt_capping(tmp_path: Path) -> None:
    """Verify max_advance_min cap (45m), quality bonus (+15m), recovery_needed status, and star deductions."""
    now = datetime(2026, 12, 16, 19, 50, tzinfo=JST)
    sessions_spec = [
        # 3 consecutive short nights: 350, 350, 360 -> debts 100 + 100 + 90 = 290 min
        # round(290 * 0.4) = 116 -> capped at max_advance_min = 45
        # Latest has low deep (50/360 = 13.9% < 20%) AND high awake (35 >= 30) -> quality bonus +15
        {
            "start": datetime(2026, 12, 14, 2, 0, tzinfo=JST),
            "end": datetime(2026, 12, 14, 8, 0, tzinfo=JST),
            "stages": [(5, 70), (4, 210), (6, 70), (1, 10)],
        },
        {
            "start": datetime(2026, 12, 15, 2, 0, tzinfo=JST),
            "end": datetime(2026, 12, 15, 8, 0, tzinfo=JST),
            "stages": [(5, 70), (4, 210), (6, 70), (1, 10)],
        },
        {
            "start": datetime(2026, 12, 16, 1, 25, tzinfo=JST),
            "end": datetime(2026, 12, 16, 8, 0, tzinfo=JST),
            "stages": [(5, 50), (4, 240), (6, 70), (1, 35)],
        },
    ]

    db_path = _create_dummy_health_connect_db(tmp_path / "heavy.db", sessions_spec)
    sessions = parse_sleep_sessions_from_db(db_path)
    config = load_config(REPO_ROOT / "config.json")
    data = build_dashboard_data(sessions, config, now=now)

    assert data["debt"]["total_debt_min"] == 290
    assert data["recommendation"]["debt_repay_min"] == 45
    assert data["recommendation"]["quality_bonus_min"] == 15
    assert len(data["recommendation"]["quality_bonus_reasons"]) == 2
    assert data["recommendation"]["recommended_sleep_min"] == 510  # 450 + 45 + 15
    assert data["recommendation"]["bedtime"] == "23:30"
    assert data["recommendation"]["wind_down_time"] == "23:00"
    assert data["recommendation"]["status"]["key"] == "recovery_needed"
    assert data["recommendation"]["status"]["label"] == "要回復"
    # 360/450 = 80% -> base 2, deep < 20% (+0), awake >= 30 (-1) -> 1 star
    assert data["latest_sleep"]["stars"] == 1


def test_good_status_and_five_stars(tmp_path: Path) -> None:
    """Verify optimal sleep yields 良好 status, 0 adjustments, and 5 stars."""
    now = datetime(2026, 12, 16, 19, 50, tzinfo=JST)
    sessions_spec = [
        {
            "start": datetime(2026, 12, 16, 0, 10, tzinfo=JST),
            "end": datetime(2026, 12, 16, 8, 0, tzinfo=JST),
            "stages": [(5, 110), (4, 245), (6, 105), (1, 10)],  # 460 min, deep 23.9%
        }
    ]
    db_path = _create_dummy_health_connect_db(tmp_path / "good.db", sessions_spec)
    sessions = parse_sleep_sessions_from_db(db_path)
    config = load_config(REPO_ROOT / "config.json")
    data = build_dashboard_data(sessions, config, now=now)

    assert data["recommendation"]["status"]["key"] == "good"
    assert data["recommendation"]["status"]["label"] == "良好"
    assert data["recommendation"]["debt_repay_min"] == 0
    assert data["recommendation"]["quality_bonus_min"] == 0
    assert data["recommendation"]["bedtime"] == "00:30"
    assert data["latest_sleep"]["stars"] == 5


def test_unsynced_behavior_when_no_recent_data(tmp_path: Path) -> None:
    """Verify empty or stale DB records unsynced status gracefully without crashing."""
    now = datetime(2026, 12, 16, 19, 50, tzinfo=JST)
    # Only stale data from 10 days ago
    sessions_spec = [
        {
            "start": datetime(2026, 12, 6, 0, 0, tzinfo=JST),
            "end": datetime(2026, 12, 6, 7, 30, tzinfo=JST),
            "stages": [(5, 100), (4, 250), (6, 100)],
        }
    ]
    db_path = _create_dummy_health_connect_db(tmp_path / "stale.db", sessions_spec)
    output_json = tmp_path / "unsynced.json"

    data = run_pipeline(
        config_path=REPO_ROOT / "config.json",
        output_path=output_json,
        local_db=db_path,
        now=now,
        skip_push=True,
    )

    assert data["synced"] is False
    assert data["recommendation"]["status"]["key"] == "unsynced"
    assert data["recommendation"]["status"]["label"] == "データ未同期"
    assert data["latest_sleep"] is None
    assert "未同期" in data["notification_preview"]["title"]


def test_send_web_push_skips_gracefully_without_subscription() -> None:
    """Verify missing PUSH_SUBSCRIPTION_JSON logs a warning and returns False instead of crashing."""
    sent = send_web_push(
        {"title": "テスト", "body": "本文"},
        subscription_json="",
        vapid_private_key="dummy",
        vapid_claims_sub="mailto:test@example.com",
    )
    assert sent is False


def test_generate_vapid_keypair_format() -> None:
    """Verify generated VAPID keys have standard base64url uncompressed public and raw private lengths."""
    pub, priv = generate_vapid_keypair()
    assert len(pub) == 87  # 65 bytes uncompressed P-256 point in base64url without padding
    assert len(priv) == 43  # 32 bytes private scalar in base64url without padding
    assert "=" not in pub and "=" not in priv


def test_social_jetlag_star_deduction_and_timeline(tmp_path: Path) -> None:
    """Verify 2h+ Social Jetlag deducts 1 star, triggers warning advice, and computes evening timeline."""
    now = datetime(2026, 12, 16, 19, 50, tzinfo=JST)
    sessions_spec = [
        # Sat 12/12 (weekend): 03:00 - 11:00 -> midpoint 07:00
        {
            "start": datetime(2026, 12, 12, 3, 0, tzinfo=JST),
            "end": datetime(2026, 12, 12, 11, 0, tzinfo=JST),
            "stages": [(5, 110), (4, 260), (6, 110)],
        },
        # Sun 12/13 (weekend): 03:00 - 11:00 -> midpoint 07:00
        {
            "start": datetime(2026, 12, 13, 3, 0, tzinfo=JST),
            "end": datetime(2026, 12, 13, 11, 0, tzinfo=JST),
            "stages": [(5, 110), (4, 260), (6, 110)],
        },
        # Mon 12/14 (weekday): 00:00 - 08:00 -> midpoint 04:00 (diff vs weekend = 180 min >= 120 min!)
        {
            "start": datetime(2026, 12, 14, 0, 0, tzinfo=JST),
            "end": datetime(2026, 12, 14, 8, 0, tzinfo=JST),
            "stages": [(5, 110), (4, 260), (6, 110)],
        },
        # Wed 12/16 (weekday): 00:00 - 08:00 -> 480 min (100%+), deep 22.9% -> normally 5 stars, -1 for SJL = 4 stars
        {
            "start": datetime(2026, 12, 16, 0, 0, tzinfo=JST),
            "end": datetime(2026, 12, 16, 8, 0, tzinfo=JST),
            "stages": [(5, 110), (4, 260), (6, 110)],
        },
    ]

    db_path = _create_dummy_health_connect_db(tmp_path / "sjl.db", sessions_spec)
    sessions = parse_sleep_sessions_from_db(db_path)
    config = load_config(REPO_ROOT / "config.json")
    data = build_dashboard_data(sessions, config, now=now)

    rhythm = data["rhythm"]
    assert rhythm["weekday_midpoint"] == "04:00"
    assert rhythm["weekend_midpoint"] == "07:00"
    assert rhythm["social_jetlag_min"] == 180
    assert rhythm["social_jetlag_level"] == "warning"

    # Normally 5 stars (480m >= 450m + deep >= 20%), reduced by 1 due to 180m SJL -> 4 stars
    assert data["latest_sleep"]["stars"] == 4
    assert any("時差ボケ" in f["label"] and "(-1)" in f["label"] for f in data["latest_sleep"]["star_factors"])
    assert "時差ボケ 3時間0分" in data["notification_preview"]["body"]
    assert any(tip["principle"] == "社会的時差ボケ対策" for tip in data["yanagisawa_advice"])

    # Verify subtractive sleep hygiene timeline relative to bedtime 00:30 & wake 08:00
    timeline_by_key = {item["key"]: item["time"] for item in data["action_timeline"]}
    assert timeline_by_key["caffeine"] == "18:30"
    assert timeline_by_key["dinner"] == "20:30"
    assert timeline_by_key["bath"] == "23:00"
    assert timeline_by_key["wind_down"] == "00:00"
    assert timeline_by_key["bedtime"] == "00:30"
    assert timeline_by_key["morning_light"] == "08:00"


def test_nap_does_not_distort_primary_sleep_midpoint(tmp_path: Path) -> None:
    """Verify an afternoon nap adds to total sleep minutes without shifting circadian sleep midpoint."""
    now = datetime(2026, 12, 16, 19, 50, tzinfo=JST)
    sessions_spec = [
        # Night sleep: 00:00 - 07:30 -> midpoint 03:45
        {
            "start": datetime(2026, 12, 16, 0, 0, tzinfo=JST),
            "end": datetime(2026, 12, 16, 7, 30, tzinfo=JST),
            "stages": [(5, 100), (4, 250), (6, 100)],
        },
        # Afternoon power nap: 14:00 - 14:20
        {
            "start": datetime(2026, 12, 16, 14, 0, tzinfo=JST),
            "end": datetime(2026, 12, 16, 14, 20, tzinfo=JST),
            "stages": [(4, 20)],
        },
    ]
    db_path = _create_dummy_health_connect_db(tmp_path / "nap.db", sessions_spec)
    sessions = parse_sleep_sessions_from_db(db_path)
    config = load_config(REPO_ROOT / "config.json")
    data = build_dashboard_data(sessions, config, now=now)

    assert data["latest_sleep"]["sleep_min"] == 470
    assert data["latest_sleep"]["midpoint"] == "03:45"
    assert data["rhythm"]["weekday_midpoint"] == "03:45"


def test_morning_noon_evening_slot_notifications(tmp_path: Path) -> None:
    """Verify morning (08:30), noon (12:30), and evening (19:50) slots produce tailored notifications."""
    sessions_spec = [
        {
            "start": datetime(2026, 12, 16, 0, 30, tzinfo=JST),
            "end": datetime(2026, 12, 16, 8, 0, tzinfo=JST),
            "stages": [(5, 100), (4, 250), (6, 100)],
        }
    ]
    db_path = _create_dummy_health_connect_db(tmp_path / "slots.db", sessions_spec)
    sessions = parse_sleep_sessions_from_db(db_path)
    config = load_config(REPO_ROOT / "config.json")

    morning = build_dashboard_data(
        sessions, config, now=datetime(2026, 12, 16, 8, 30, tzinfo=JST)
    )
    assert morning["update_slot"] == "morning"
    assert morning["update_slot_label"] == "朝"
    assert morning["notification_preview"]["title"].startswith("☀️ おはよう！")
    assert "今夜の就寝目安" in morning["notification_preview"]["body"]

    noon = build_dashboard_data(
        sessions, config, now=datetime(2026, 12, 16, 12, 30, tzinfo=JST)
    )
    assert noon["update_slot"] == "noon"
    assert noon["update_slot_label"] == "昼"
    assert noon["notification_preview"]["title"].startswith("🕛 お昼の睡眠更新")
    assert "カフェインは" in noon["notification_preview"]["title"]

    evening = build_dashboard_data(
        sessions, config, now=datetime(2026, 12, 16, 19, 50, tzinfo=JST)
    )
    assert evening["update_slot"] == "evening"
    assert evening["update_slot_label"] == "晩"
    assert evening["notification_preview"]["title"].startswith("🌙 今夜は")


def test_normalize_vapid_sub_passes_py_vapid_validation() -> None:
    """Ensure https:// URLs with paths/slashes and mailto variants pass py_vapid._check_sub."""
    import py_vapid
    from scripts.main import normalize_vapid_sub

    cases = [
        ("https://toromo12.github.io/sleep-log/", "https://toromo12.github.io"),
        ("https://toromo12.github.io/", "https://toromo12.github.io"),
        ("https://toromo12.github.io", "https://toromo12.github.io"),
        ("http://toromo12.github.io/sleep-log", "https://toromo12.github.io"),
        ("mailto:user@example.com", "mailto:user@example.com"),
        ("mailto: user@example.com ", "mailto:user@example.com"),
        ("user@example.com", "mailto:user@example.com"),
        ("", "mailto:sleep-log@example.com"),
        ("invalid-without-domain", "mailto:sleep-log@example.com"),
    ]
    for raw, expected in cases:
        normalized = normalize_vapid_sub(raw)
        assert normalized == expected
        assert py_vapid._check_sub(normalized), f"py_vapid rejected {normalized!r}"


def test_push_only_reads_existing_data_json_without_modifying_it(tmp_path: Path) -> None:
    """Verify 10:20 sync-only + 10:30 morning push-only + 19:50 evening push-only flow."""
    sessions_spec = [
        {
            "start": datetime(2026, 12, 16, 0, 30, tzinfo=JST),
            "end": datetime(2026, 12, 16, 7, 30, tzinfo=JST),
            "stages": [(5, 90), (4, 240), (6, 90)],
        }
    ]
    db_path = _create_dummy_health_connect_db(tmp_path / "sync1020.db", sessions_spec)
    out_json = tmp_path / "data.json"

    # 10:20 JST: sync only (skip_push=True)
    run_pipeline(
        config_path=REPO_ROOT / "config.json",
        output_path=out_json,
        local_db=db_path,
        now=datetime(2026, 12, 16, 10, 20, tzinfo=JST),
        skip_push=True,
        slot="morning",
    )
    saved_before = out_json.read_text(encoding="utf-8")

    # 10:30 JST: morning push_only (no Drive access, data.json untouched)
    morning_res = run_pipeline(
        config_path=REPO_ROOT / "config.json",
        output_path=out_json,
        now=datetime(2026, 12, 16, 10, 30, tzinfo=JST),
        skip_push=True,
        push_only=True,
        slot="morning",
    )
    assert morning_res["notification_preview"]["title"].startswith("☀️ おはよう！")
    assert out_json.read_text(encoding="utf-8") == saved_before

    # 19:50 JST: evening push_only (no Drive access, data.json untouched)
    evening_res = run_pipeline(
        config_path=REPO_ROOT / "config.json",
        output_path=out_json,
        now=datetime(2026, 12, 16, 19, 50, tzinfo=JST),
        skip_push=True,
        push_only=True,
        slot="evening",
    )
    assert evening_res["notification_preview"]["title"].startswith("🌙 今夜は")
    assert "消灯目安" in evening_res["notification_preview"]["body"]
    assert out_json.read_text(encoding="utf-8") == saved_before




