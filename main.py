from __future__ import annotations

import json
import base64
import os
import secrets
import sqlite3
from io import BytesIO
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import bcrypt
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from starlette.templating import Jinja2Templates

from i18n import CBIS_SCALE, CBIS_SECTIONS, QUESTIONS, tr

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "portal.db"
TEMPLATES = Jinja2Templates(directory=str(BASE_DIR / "templates"))
TEMPLATES.env.globals["tr"] = tr
LOCAL_TZ = ZoneInfo("Asia/Singapore")
RAFFLE_POOL_SIZE = 5
RAFFLE_WEEKS = [
    {"id": "pilot_1", "label": "raffle_pilot_1", "start": date(2027, 1, 4), "end": date(2027, 1, 10), "required": ("pre",)},
    {"id": "pilot_2", "label": "raffle_pilot_2", "start": date(2027, 1, 11), "end": date(2027, 1, 17), "required": ("pre", "over")},
    {"id": "pilot_3", "label": "raffle_pilot_3", "start": date(2027, 1, 18), "end": date(2027, 1, 22), "required": ("over",)},
    {"id": "window_1", "label": "raffle_window_1", "start": date(2027, 3, 3), "end": date(2027, 3, 4), "required": ("pre",)},
    {"id": "window_2", "label": "raffle_window_2", "start": date(2027, 3, 10), "end": date(2027, 3, 11), "required": ("pre", "over")},
    {"id": "window_3", "label": "raffle_window_3", "start": date(2027, 3, 17), "end": date(2027, 3, 18), "required": ("pre", "over")},
    {"id": "window_4", "label": "raffle_window_4", "start": date(2027, 3, 24), "end": date(2027, 3, 25), "required": ("pre", "over")},
    {"id": "window_5", "label": "raffle_window_5", "start": date(2027, 3, 31), "end": date(2027, 4, 1), "required": ("over",)},
]
RAFFLE_FINAL = {
    "id": "final_draw", "label": "raffle_final", "start": date(2027, 4, 2),
    "end": date(2027, 4, 2), "required": (), "is_final": True,
}


def _session_secret() -> str:
    secret_path = BASE_DIR / ".session-secret"
    if secret_path.exists():
        return secret_path.read_text(encoding="utf-8").strip()
    secret = secrets.token_urlsafe(48)
    secret_path.write_text(secret, encoding="utf-8")
    try:
        secret_path.chmod(0o600)
    except OSError:
        pass
    return secret


app = FastAPI(title="Student Overworking Prediction Portal", docs_url=None, redoc_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("PORTAL_SESSION_SECRET") or _session_secret(),
    session_cookie="sop_portal_session",
    max_age=60 * 60 * 24 * 365,
    same_site="lax",
    https_only=False,  # local HTTP development only
)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
PENDING_PASSWORD_RESETS: dict[str, tuple[int, str]] = {}


def connect() -> sqlite3.Connection:
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    return db


REVERSE_CBIS_IDS = {
    question["id"]
    for section in CBIS_SECTIONS
    for question in section["questions"]
    if question.get("reverse")
}


def compute_cbis_overwork(answers: dict, questions: list[dict] | None = None) -> tuple[float | None, str | None]:
    reverse_ids = set(REVERSE_CBIS_IDS)
    if isinstance(questions, list):
        for question in questions:
            if isinstance(question, dict) and question.get("reverse") is True and question.get("id"):
                reverse_ids.add(question["id"])
        items = [
            (question["id"], answers[question["id"]])
            for question in questions
            if isinstance(question, dict)
            and question.get("kind", "scale") == "scale"
            and question.get("id") in answers
        ]
    else:
        items = list(answers.items())

    points: list[int] = []
    for qid, raw in items:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value not in (1, 2, 3, 4, 5):
            continue
        points.append((5 - value) * 25 if qid in reverse_ids else (value - 1) * 25)

    if not points:
        return None, None
    score = round(sum(points) / len(points), 2)
    if score < 50:
        label = "low"
    elif score < 75:
        label = "medium"
    else:
        label = "high"
    return score, label


def init_db() -> None:
    with connect() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS portal_users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token TEXT NOT NULL UNIQUE,
                password_hash BLOB NOT NULL,
                created_at TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'participant',
                active INTEGER NOT NULL DEFAULT 1
            )
        """)
        # Older portal databases predate roles; keep them participant accounts.
        user_columns = {row["name"] for row in db.execute("PRAGMA table_info(portal_users)").fetchall()}
        if "role" not in user_columns:
            db.execute("ALTER TABLE portal_users ADD COLUMN role TEXT NOT NULL DEFAULT 'participant'")
        if "active" not in user_columns:
            db.execute("ALTER TABLE portal_users ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
        db.execute("""
            CREATE TABLE IF NOT EXISTS precondition_submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                window_id TEXT NOT NULL DEFAULT 'legacy',
                created_at TEXT NOT NULL,
                answers_json TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES portal_users(id)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS overwork_submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                window_id TEXT NOT NULL DEFAULT 'legacy',
                created_at TEXT NOT NULL,
                answers_json TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES portal_users(id)
            )
        """)
        for table_name in ("precondition_submissions", "overwork_submissions"):
            submission_columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table_name})").fetchall()}
            if "window_id" not in submission_columns:
                db.execute(f"ALTER TABLE {table_name} ADD COLUMN window_id TEXT NOT NULL DEFAULT 'legacy'")
            if "question_version" not in submission_columns:
                db.execute(f"ALTER TABLE {table_name} ADD COLUMN question_version INTEGER NOT NULL DEFAULT 1")
            if "question_snapshot_json" not in submission_columns:
                db.execute(f"ALTER TABLE {table_name} ADD COLUMN question_snapshot_json TEXT NOT NULL DEFAULT '[]'")
            if table_name == "overwork_submissions":
                if "overwork_score" not in submission_columns:
                    db.execute("ALTER TABLE overwork_submissions ADD COLUMN overwork_score REAL")
                if "overwork_label" not in submission_columns:
                    db.execute("ALTER TABLE overwork_submissions ADD COLUMN overwork_label TEXT")
            kind = "pre" if table_name == "precondition_submissions" else "over"
            legacy_rows = db.execute(f"SELECT id, created_at FROM {table_name} WHERE window_id='legacy'").fetchall()
            for legacy in legacy_rows:
                try:
                    submitted = datetime.fromisoformat(legacy["created_at"].replace("Z", "+00:00"))
                    if submitted.tzinfo is None:
                        submitted = submitted.replace(tzinfo=timezone.utc)
                    submitted_day = submitted.astimezone(LOCAL_TZ).date()
                    inferred = next((week["id"] for week in RAFFLE_WEEKS if kind in week["required"] and week["start"] <= submitted_day <= week["end"]), None)
                    if inferred:
                        db.execute(f"UPDATE {table_name} SET window_id=? WHERE id=?", (inferred, legacy["id"]))
                except (TypeError, ValueError):
                    pass
        # Keep the one-response-per-participant/type/window rule in SQLite so
        # concurrent form posts cannot create duplicate records. Existing
        # historical duplicates are retained; the trigger only guards inserts.
        for table_name in ("precondition_submissions", "overwork_submissions"):
            db.execute(f"""
                CREATE TRIGGER IF NOT EXISTS {table_name}_one_per_window
                BEFORE INSERT ON {table_name}
                WHEN EXISTS (
                    SELECT 1 FROM {table_name}
                    WHERE user_id = NEW.user_id AND window_id = NEW.window_id
                )
                BEGIN
                    SELECT RAISE(ABORT, 'duplicate questionnaire submission');
                END
            """)
        initial_definitions = default_questionnaire_definitions()
        for table_name, kind in (("precondition_submissions", "pre"), ("overwork_submissions", "over")):
            db.execute(
                f"UPDATE {table_name} SET question_snapshot_json=?, question_version=1 WHERE question_snapshot_json='[]'",
                (json.dumps(initial_definitions[kind], ensure_ascii=False, separators=(",", ":")),),
            )
            for saved_row in db.execute(f"SELECT id, question_snapshot_json FROM {table_name} WHERE question_version=1").fetchall():
                try:
                    snapshot = json.loads(saved_row["question_snapshot_json"])
                    changed = False
                    defaults_by_id = {question["id"]: question for question in initial_definitions[kind]}
                    for question in snapshot:
                        if question.get("id") in defaults_by_id and "min_exclusive" not in question:
                            question["min_exclusive"] = defaults_by_id[question["id"]].get("min_exclusive", False)
                            changed = True
                    if changed:
                        db.execute(f"UPDATE {table_name} SET question_snapshot_json=? WHERE id=?", (json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")), saved_row["id"]))
                except (TypeError, ValueError, AttributeError):
                    pass
        for saved_row in db.execute(
            "SELECT id, answers_json, question_snapshot_json FROM overwork_submissions WHERE overwork_score IS NULL OR overwork_label IS NULL"
        ).fetchall():
            try:
                answers = json.loads(saved_row["answers_json"] or "{}")
                snapshot = json.loads(saved_row["question_snapshot_json"] or "[]")
                if not isinstance(answers, dict):
                    continue
                score, label = compute_cbis_overwork(answers, snapshot if isinstance(snapshot, list) else None)
                if score is not None and label is not None:
                    db.execute(
                        "UPDATE overwork_submissions SET overwork_score=?, overwork_label=? WHERE id=?",
                        (score, label, saved_row["id"]),
                    )
            except (TypeError, ValueError):
                pass
        db.execute("""
            CREATE TABLE IF NOT EXISTS raffle_draws (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                window_id TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                won INTEGER NOT NULL DEFAULT 1,
                FOREIGN KEY(user_id) REFERENCES portal_users(id),
                UNIQUE(window_id, user_id)
            )
        """)
        raffle_columns = {row["name"] for row in db.execute("PRAGMA table_info(raffle_draws)").fetchall()}
        if "won" not in raffle_columns:
            db.execute("ALTER TABLE raffle_draws ADD COLUMN won INTEGER NOT NULL DEFAULT 1")
        if "claim_code" not in raffle_columns:
            db.execute("ALTER TABLE raffle_draws ADD COLUMN claim_code TEXT")
        if "voucher_count" not in raffle_columns:
            db.execute("ALTER TABLE raffle_draws ADD COLUMN voucher_count INTEGER NOT NULL DEFAULT 1")
        if "redeemed_at" not in raffle_columns:
            db.execute("ALTER TABLE raffle_draws ADD COLUMN redeemed_at TEXT")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS raffle_claim_code_unique ON raffle_draws(claim_code) WHERE claim_code IS NOT NULL")
        db.execute("""
            CREATE TABLE IF NOT EXISTS raffle_claims (
                claim_code TEXT PRIMARY KEY,
                voucher_count INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                redeemed_at TEXT
            )
        """)
        db.execute("UPDATE raffle_draws SET voucher_count = 0 WHERE won = 0")
        db.execute("UPDATE raffle_draws SET voucher_count = 2 WHERE won = 1 AND window_id = 'final_draw'")
        legacy_claims = db.execute(
            "SELECT id, claim_code, voucher_count, created_at, redeemed_at FROM raffle_draws WHERE won = 1 AND claim_code IS NOT NULL"
        ).fetchall()
        for row in legacy_claims:
            db.execute(
                "INSERT OR IGNORE INTO raffle_claims(claim_code, voucher_count, created_at, redeemed_at) VALUES (?, ?, ?, ?)",
                (row["claim_code"], row["voucher_count"], row["created_at"], row["redeemed_at"]),
            )
            db.execute("UPDATE raffle_draws SET claim_code = NULL, redeemed_at = NULL WHERE id = ?", (row["id"],))
        db.execute("""
            CREATE TABLE IF NOT EXISTS raffle_boxes (
                window_id TEXT PRIMARY KEY,
                participant_count INTEGER NOT NULL,
                winning_count INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS raffle_tickets (
                window_id TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                won INTEGER NOT NULL,
                PRIMARY KEY(window_id, user_id),
                FOREIGN KEY(user_id) REFERENCES portal_users(id)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS portal_settings (
                setting_key TEXT PRIMARY KEY,
                setting_value TEXT NOT NULL
            )
        """)
        # Provision the requested admin account once. The password is stored only
        # as a bcrypt hash and can be overridden for deployments with env vars.
        admin_name = os.getenv("PORTAL_ADMIN_USERNAME", "admin")
        admin = db.execute("SELECT id FROM portal_users WHERE token = ?", (admin_name,)).fetchone()
        if admin:
            db.execute("UPDATE portal_users SET role = 'admin' WHERE id = ?", (admin["id"],))
        else:
            admin_password = os.getenv("PORTAL_ADMIN_PASSWORD")
            if not admin_password:
                # No hard-coded default: generate a one-time random password.
                admin_password = secrets.token_urlsafe(12)
                print(f"[portal] Generated admin password for '{admin_name}': {admin_password}\n"
                      "[portal] Shown once only; set PORTAL_ADMIN_PASSWORD to choose your own.")
            password_hash = bcrypt.hashpw(admin_password.encode("utf-8")[:72], bcrypt.gensalt())
            db.execute(
                "INSERT INTO portal_users(token, password_hash, created_at, role) VALUES (?, ?, ?, 'admin')",
                (admin_name, password_hash, datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )


def get_portal_settings() -> dict:
    with connect() as db:
        row = db.execute("SELECT setting_value FROM portal_settings WHERE setting_key='admin_config'").fetchone()
    settings = json.loads(row["setting_value"]) if row else {}
    settings.setdefault("question_texts", {})
    settings.setdefault("survey_windows", {})
    settings.setdefault("survey_windows_by_window", {})
    settings.setdefault("raffle_enabled", True)
    settings.setdefault("raffle_window_enabled", {})
    settings.setdefault("raffle_windows", {})
    settings.setdefault("raffle_pool_targets", {})
    return settings


def save_portal_settings(settings: dict) -> None:
    with connect() as db:
        db.execute(
            "INSERT INTO portal_settings(setting_key, setting_value) VALUES('admin_config', ?) "
            "ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value",
            (json.dumps(settings, ensure_ascii=False, separators=(",", ":")),),
        )


def current_raffle_windows(settings: dict | None = None) -> list[dict]:
    settings = settings or get_portal_settings()
    overrides = settings.get("raffle_windows", {})
    windows = []
    for source in [*RAFFLE_WEEKS, RAFFLE_FINAL]:
        week = dict(source)
        override = overrides.get(week["id"], {})
        start = override.get("start") or datetime.combine(week["start"], datetime.min.time()).strftime("%Y-%m-%dT%H:%M")
        end = override.get("end") or datetime.combine(week["end"], datetime.max.time().replace(second=0, microsecond=0)).strftime("%Y-%m-%dT%H:%M")
        try:
            week["start_at"] = datetime.fromisoformat(start)
            week["end_at"] = datetime.fromisoformat(end)
        except ValueError:
            week["start_at"] = datetime.combine(week["start"], datetime.min.time())
            week["end_at"] = datetime.combine(week["end"], datetime.max.time().replace(second=0, microsecond=0))
        week["start"] = week["start_at"].date()
        week["end"] = week["end_at"].date()
        week["window_enabled"] = bool(settings.get("raffle_window_enabled", {}).get(week["id"], True))
        week["enabled"] = bool(settings.get("raffle_enabled", True)) and week["window_enabled"]
        windows.append(week)
    return windows


def questionnaire_windows(kind: str, settings: dict | None = None) -> list[dict]:
    settings = settings or get_portal_settings()
    configured = settings.get("survey_windows_by_window", {}).get(kind, {})
    periods = []
    for week in current_raffle_windows(settings)[:-1]:
        if kind not in week["required"]:
            continue
        override = configured.get(week["id"], {})
        item = dict(week)
        item["enabled"] = True
        try:
            item["start_at"] = datetime.fromisoformat(override["opens"]) if override.get("opens") else week["start_at"]
            item["end_at"] = datetime.fromisoformat(override["closes"]) if override.get("closes") else week["end_at"]
        except ValueError:
            item["start_at"] = item["end_at"] = None
        periods.append(item)
    return periods


def survey_is_open(kind: str, window_id: str | None = None, settings: dict | None = None) -> bool:
    settings = settings or get_portal_settings()
    global_window = settings.get("survey_windows", {}).get(kind, {})
    now = datetime.now(LOCAL_TZ).replace(tzinfo=None)
    try:
        global_opens = datetime.fromisoformat(global_window["opens"]) if global_window.get("opens") else None
        global_closes = datetime.fromisoformat(global_window["closes"]) if global_window.get("closes") else None
    except ValueError:
        return False
    if (global_opens and now < global_opens) or (global_closes and now > global_closes):
        return False
    periods = questionnaire_windows(kind, settings)
    if window_id is not None:
        period = next((item for item in periods if item["id"] == window_id), None)
        return bool(period and period["start_at"] and period["end_at"] and period["enabled"] and period["start_at"] <= now <= period["end_at"])
    return any(item["start_at"] and item["end_at"] and item["enabled"] and item["start_at"] <= now <= item["end_at"] for item in periods)


def survey_schedule_status(kind: str, settings: dict, now: datetime | None = None) -> str:
    now = now or datetime.now(LOCAL_TZ).replace(tzinfo=None)
    global_window = settings.get("survey_windows", {}).get(kind, {})
    try:
        opens = datetime.fromisoformat(global_window["opens"]) if global_window.get("opens") else None
        closes = datetime.fromisoformat(global_window["closes"]) if global_window.get("closes") else None
    except ValueError:
        return "closed"
    if opens and now < opens:
        return "waiting"
    if closes and now > closes:
        return "closed"
    periods = [item for item in questionnaire_windows(kind, settings) if item["start_at"] and item["end_at"]]
    if any(item["start_at"] <= now <= item["end_at"] for item in periods):
        return "open"
    if any(item["start_at"] > now for item in periods):
        return "waiting"
    return "closed"


def raffle_schedule_status(settings: dict, now: datetime | None = None) -> str:
    now = now or datetime.now(LOCAL_TZ).replace(tzinfo=None)
    windows = [item for item in current_raffle_windows(settings) if item["enabled"]]
    if any(item["start_at"] <= now <= item["end_at"] for item in windows):
        return "open"
    if any(item["start_at"] > now for item in windows):
        return "waiting"
    return "closed"


def current_question_labels(lang: str, settings: dict | None = None) -> dict[str, str]:
    settings = settings or get_portal_settings()
    overrides = settings.get("question_texts", {})
    keys = [q["id"] for q in QUESTIONS] + [q["id"] for section in CBIS_SECTIONS for q in section["questions"]]
    return {key: overrides.get(key, {}).get(lang) or tr(key, lang) for key in keys}


def default_questionnaire_definitions() -> dict[str, list[dict]]:
    pre = []
    for q in QUESTIONS:
        pre.append({
            "id": q["id"], "zh": tr(q["id"], "zh"), "en": tr(q["id"], "en"),
            "kind": q["kind"], "min": q.get("min", "1"), "max": q.get("max"),
            "min_exclusive": bool(q.get("min_exclusive", False)), "step": q.get("step", "1"), "options": list(range(1, 7)) if q["kind"] == "scale" else [],
            "unit_zh": tr(q.get("unit", ""), "zh") if q.get("unit") else "",
            "unit_en": tr(q.get("unit", ""), "en") if q.get("unit") else "",
            "low_zh": tr(q.get("low", ""), "zh") if q.get("low") else "",
            "low_en": tr(q.get("low", ""), "en") if q.get("low") else "",
            "high_zh": tr(q.get("high", ""), "zh") if q.get("high") else "",
            "high_en": tr(q.get("high", ""), "en") if q.get("high") else "",
        })
    over = []
    for section in CBIS_SECTIONS:
        for q in section["questions"]:
            over.append({
                "id": q["id"], "zh": tr(q["id"], "zh"), "en": tr(q["id"], "en"), "kind": "scale",
                "min": "1", "max": "5", "step": "1", "options": [1, 2, 3, 4, 5],
                "unit_zh": "", "unit_en": "", "low_zh": "", "low_en": "", "high_zh": "", "high_en": "",
            })
    return {"pre": pre, "over": over}


def questionnaire_definitions(settings: dict | None = None) -> dict[str, list[dict]]:
    settings = settings or get_portal_settings()
    saved = settings.get("questionnaire_definitions")
    return saved if isinstance(saved, dict) and isinstance(saved.get("pre"), list) and isinstance(saved.get("over"), list) else default_questionnaire_definitions()


def questionnaire_version(settings: dict, kind: str) -> int:
    return int(settings.get("questionnaire_versions", {}).get(kind, 1))


def validate_dynamic_answers(definitions: list[dict], form) -> tuple[dict, bool]:
    answers = {}
    valid = True
    for question in definitions:
        qid = question["id"]
        raw = str(form.get(qid, "")).strip()
        if not raw:
            valid = False
            continue
        try:
            if question["kind"] == "scale":
                allowed = {str(value) for value in question.get("options", [])}
                if raw not in allowed:
                    valid = False
                else:
                    answers[qid] = int(raw)
            else:
                value = Decimal(raw)
                if not value.is_finite():
                    valid = False
                elif question.get("min") not in (None, "") and (value <= Decimal(str(question["min"])) if question.get("min_exclusive") else value < Decimal(str(question["min"]))):
                    valid = False
                elif question.get("max") not in (None, "") and value > Decimal(str(question["max"])):
                    valid = False
                else:
                    step = str(question.get("step", "1"))
                    if step != "any":
                        quantum = Decimal(step)
                        origin = Decimal(str(question["min"])) if question.get("min") not in (None, "") else Decimal(0)
                        if quantum <= 0 or (value - origin) % quantum != 0:
                            valid = False
                            continue
                    answers[qid] = int(value) if value == value.to_integral_value() else str(value)
        except (InvalidOperation, ValueError, TypeError):
            valid = False
    return answers, valid and len(answers) == len(definitions)


def parse_question_snapshot(row, fallback: list[dict]) -> list[dict]:
    try:
        snapshot = json.loads(row["question_snapshot_json"])
        return snapshot if isinstance(snapshot, list) and snapshot else fallback
    except (KeyError, TypeError, ValueError):
        return fallback


def page_window(request: Request, key: str = "page") -> tuple[int, int, int]:
    try:
        page = max(1, int(request.query_params.get(key, "1")))
    except (TypeError, ValueError):
        page = 1
    page = min(page, 20)
    return page, (page - 1) * 50, 50


def participant_submitted_windows(user_id: int, kind: str) -> set[str]:
    table = "precondition_submissions" if kind == "pre" else "overwork_submissions"
    with connect() as db:
        rows = db.execute(f"SELECT DISTINCT window_id FROM {table} WHERE user_id = ?", (user_id,)).fetchall()
    return {row["window_id"] for row in rows}


def page_metadata(total: int, page: int) -> dict:
    capped_total = min(total, 1000)
    pages = max(1, (capped_total + 49) // 50)
    page = min(max(1, page), pages)
    return {"page": page, "pages": pages, "total": total, "shown_total": capped_total,
            "has_prev": page > 1, "has_next": page < pages}


@app.on_event("startup")
def startup() -> None:
    init_db()


def language(request: Request) -> str:
    return "en" if request.cookies.get("portal_lang") == "en" else "zh"


def signed_in_user(request: Request) -> sqlite3.Row | None:
    user_id = request.session.get("user_id")
    if not user_id:
        return None
    with connect() as db:
        return db.execute(
            "SELECT id, token, created_at, role, active FROM portal_users WHERE id = ?", (user_id,)
        ).fetchone()


def _local_submission_dates(rows) -> set[date]:
    result: set[date] = set()
    for row in rows:
        value = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        result.add(value.astimezone(LOCAL_TZ).date())
    return result


def _submission_dates_by_user(rows) -> dict[int, dict[str, set]]:
    result: dict[int, dict[str, set]] = {}
    for row in rows:
        value = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        item = result.setdefault(row["user_id"], {"window_ids": set(), "legacy_dates": set()})
        window_id = row["window_id"] if "window_id" in row.keys() else "legacy"
        if window_id and window_id != "legacy":
            item["window_ids"].add(window_id)
        else:
            item["legacy_dates"].add(value.astimezone(LOCAL_TZ).date())
    return result


def _has_window_submission(by_user: dict, user_id: int, week: dict) -> bool:
    data = by_user.get(user_id, {"window_ids": set(), "legacy_dates": set()})
    return week["id"] in data["window_ids"] or any(
        week["start"] <= item <= week["end"] for item in data["legacy_dates"]
    )


def _eligible_raffle_users(db: sqlite3.Connection, week: dict) -> set[int]:
    user_ids = {row["id"] for row in db.execute("SELECT id FROM portal_users WHERE role = 'participant' AND active=1").fetchall()}
    pre_dates = _submission_dates_by_user(db.execute(
        "SELECT user_id, created_at, window_id FROM precondition_submissions"
    ).fetchall())
    over_dates = _submission_dates_by_user(db.execute(
        "SELECT user_id, created_at, window_id FROM overwork_submissions"
    ).fetchall())
    eligible = set()
    for user_id in user_ids:
        completed = {"pre": _has_window_submission(pre_dates, user_id, week), "over": _has_window_submission(over_dates, user_id, week)}
        if all(completed[key] for key in week["required"]):
            eligible.add(user_id)
    return eligible


def _ensure_raffle_box(
    db: sqlite3.Connection,
    window_id: str,
    participant_ids: set[int] | None = None,
    target_winners: int | None = None,
) -> None:
    """Seal one fixed, no-replacement ticket box for the week's participants."""
    if db.execute("SELECT 1 FROM raffle_boxes WHERE window_id = ?", (window_id,)).fetchone():
        return

    participant_ids = set(participant_ids) if participant_ids is not None else {
        row["id"] for row in db.execute("SELECT id FROM portal_users WHERE role = 'participant' AND active=1").fetchall()
    }
    prior_draws = {
        row["user_id"]: bool(row["won"])
        for row in db.execute(
            "SELECT user_id, won FROM raffle_draws WHERE window_id = ?", (window_id,)
        ).fetchall()
    }
    participant_ids.update(prior_draws)
    already_won = sum(prior_draws.values())
    total_winners = min(len(participant_ids), target_winners if target_winners is not None else RAFFLE_POOL_SIZE)
    winner_slots = max(0, total_winners - already_won)
    undrawn_ids = list(participant_ids - set(prior_draws))
    winners = set(secrets.SystemRandom().sample(undrawn_ids, min(winner_slots, len(undrawn_ids))))

    for participant_id in participant_ids:
        won = prior_draws.get(participant_id, participant_id in winners)
        db.execute(
            "INSERT INTO raffle_tickets(window_id, user_id, won) VALUES (?, ?, ?)",
            (window_id, participant_id, int(won)),
        )
    db.execute(
        "INSERT INTO raffle_boxes(window_id, participant_count, winning_count, created_at) VALUES (?, ?, ?, ?)",
        (window_id, len(participant_ids), already_won + len(winners), datetime.now(timezone.utc).isoformat(timespec="seconds")),
    )


def _new_claim_code(db: sqlite3.Connection) -> str:
    for _ in range(10):
        code = secrets.token_hex(8).upper()
        if not db.execute("SELECT 1 FROM raffle_claims WHERE claim_code = ?", (code,)).fetchone():
            return code
    raise RuntimeError("Unable to create a unique raffle redemption code")


def _qr_svg_data_url(value: str) -> str:
    """Build a compact, dependency-free version 1-L QR for short claim codes."""
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:"
    if not value or len(value) > 25 or any(char not in alphabet for char in value):
        raise ValueError("Claim code is outside the QR alphanumeric range")

    bits: list[int] = []

    def append_bits(number: int, length: int) -> None:
        bits.extend((number >> shift) & 1 for shift in range(length - 1, -1, -1))

    append_bits(0b0010, 4)  # QR alphanumeric mode
    append_bits(len(value), 9)
    for index in range(0, len(value) - 1, 2):
        append_bits(alphabet.index(value[index]) * 45 + alphabet.index(value[index + 1]), 11)
    if len(value) % 2:
        append_bits(alphabet.index(value[-1]), 6)
    bits.extend([0] * min(4, 152 - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    data = [sum(bits[i + j] << (7 - j) for j in range(8)) for i in range(0, len(bits), 8)]
    pad_bytes = [0xEC, 0x11]
    while len(data) < 19:
        data.append(pad_bytes[(len(data) - ((len(bits) + 7) // 8)) % 2])

    def gf_multiply(left: int, right: int) -> int:
        result = 0
        while right:
            if right & 1:
                result ^= left
            right >>= 1
            left <<= 1
            if left & 0x100:
                left ^= 0x11D
        return result

    generator = [1]
    root = 1
    for _ in range(7):
        expanded = [0] * (len(generator) + 1)
        for index, coefficient in enumerate(generator):
            expanded[index] ^= coefficient
            expanded[index + 1] ^= gf_multiply(coefficient, root)
        generator = expanded
        root = gf_multiply(root, 2)
    remainder = data + [0] * 7
    for index in range(19):
        factor = remainder[index]
        if factor:
            for offset, coefficient in enumerate(generator):
                remainder[index + offset] ^= gf_multiply(coefficient, factor)
    codewords = data + remainder[-7:]
    stream = [((byte >> shift) & 1) for byte in codewords for shift in range(7, -1, -1)]

    size = 21
    matrix: list[list[int | None]] = [[None] * size for _ in range(size)]

    def finder(center_row: int, center_col: int) -> None:
        for dr in range(-4, 5):
            for dc in range(-4, 5):
                row, col = center_row + dr, center_col + dc
                if 0 <= row < size and 0 <= col < size:
                    radius = max(abs(dr), abs(dc))
                    matrix[row][col] = int(radius != 2 and radius <= 3)

    finder(3, 3)
    finder(3, 17)
    finder(17, 3)
    for index in range(8, 13):
        matrix[6][index] = int(index % 2 == 0)
        matrix[index][6] = int(index % 2 == 0)

    format_positions_a = [(8, col) for col in range(6)] + [(8, 7), (8, 8), (7, 8)] + [(row, 8) for row in range(5, -1, -1)]
    format_positions_b = [(8, col) for col in range(20, 12, -1)] + [(row, 8) for row in range(14, 21)]
    for row, col in format_positions_a + format_positions_b:
        matrix[row][col] = 0
    matrix[13][8] = 1

    bit_index = 0
    upward = True
    right = size - 1
    while right > 0:
        if right == 6:
            right -= 1
        for vertical in range(size):
            row = size - 1 - vertical if upward else vertical
            for col in (right, right - 1):
                if matrix[row][col] is None:
                    bit = stream[bit_index] if bit_index < len(stream) else 0
                    bit_index += 1
                    if (row + col) % 2 == 0:  # mask 0
                        bit ^= 1
                    matrix[row][col] = bit
        upward = not upward
        right -= 2

    format_data = (0b01 << 3) | 0  # error correction L, mask 0
    format_value = format_data << 10
    for bit_position in range(14, 9, -1):
        if (format_value >> bit_position) & 1:
            format_value ^= 0x537 << (bit_position - 10)
    format_bits = ((format_data << 10) | format_value) ^ 0x5412
    for index, (row, col) in enumerate(format_positions_a):
        matrix[row][col] = (format_bits >> index) & 1
    for index, (row, col) in enumerate(format_positions_b):
        matrix[row][col] = (format_bits >> index) & 1

    commands = []
    for row in range(size):
        for col in range(size):
            if matrix[row][col]:
                commands.append(f"M{col + 4},{row + 4}h1v1h-1z")
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 29 29" shape-rendering="crispEdges">'
        '<rect width="29" height="29" fill="#fff"/><path fill="#132d4b" d="'
        + "".join(commands)
        + '"/></svg>'
    )
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")


def _completed_window(user_id: int, week: dict, pre_dates_by_user: dict, over_dates_by_user: dict) -> bool:
    pre_done = _has_window_submission(pre_dates_by_user, user_id, week)
    over_done = _has_window_submission(over_dates_by_user, user_id, week)
    completed = {"pre": pre_done, "over": over_done}
    return all(completed[key] for key in week["required"])


def _final_eligible_users(pre_dates_by_user: dict, over_dates_by_user: dict, extra_user_ids=(), windows=None) -> set[int]:
    candidate_ids = set(pre_dates_by_user) | set(over_dates_by_user) | set(extra_user_ids)
    required_windows = windows if windows is not None else RAFFLE_WEEKS
    return {
        candidate_id for candidate_id in candidate_ids
        if all(_completed_window(candidate_id, week, pre_dates_by_user, over_dates_by_user) for week in required_windows)
    }


def raffle_dashboard(user_id: int) -> list[dict]:
    settings = get_portal_settings()
    windows = current_raffle_windows(settings)
    survey_periods = {kind: questionnaire_windows(kind, settings) for kind in ("pre", "over")}
    raffle_weeks = windows[:-1]
    with connect() as db:
        pre_dates_by_user = _submission_dates_by_user(db.execute(
            "SELECT user_id, created_at, window_id FROM precondition_submissions"
        ).fetchall())
        over_dates_by_user = _submission_dates_by_user(db.execute(
            "SELECT user_id, created_at, window_id FROM overwork_submissions"
        ).fetchall())
        draw_stats = {row["window_id"]: {"used": row["used"], "won": row["won"]} for row in db.execute(
            "SELECT window_id, COUNT(*) AS used, SUM(won) AS won FROM raffle_draws GROUP BY window_id"
        ).fetchall()}
        box_stats = {row["window_id"]: row for row in db.execute(
            "SELECT window_id, participant_count, winning_count FROM raffle_boxes"
        ).fetchall()}
        ticketed_users = {}
        for row in db.execute("SELECT window_id, user_id FROM raffle_tickets").fetchall():
            ticketed_users.setdefault(row["window_id"], set()).add(row["user_id"])
        drawn_by_week = {}
        for row in db.execute("SELECT window_id, user_id, won FROM raffle_draws").fetchall():
            drawn_by_week.setdefault(row["window_id"], {})[row["user_id"]] = bool(row["won"])

        participant_ids = {row["id"] for row in db.execute("SELECT id FROM portal_users WHERE role = 'participant' AND active=1").fetchall()}

    now = datetime.now(LOCAL_TZ).replace(tzinfo=None)
    today = now.date()
    result = []
    final_eligible_users = _final_eligible_users(pre_dates_by_user, over_dates_by_user, participant_ids, raffle_weeks)
    for week in windows:
        is_final = bool(week.get("is_final"))
        if is_final:
            tasks = [
                {"label": window["label"], "done": _completed_window(user_id, window, pre_dates_by_user, over_dates_by_user)}
                for window in raffle_weeks
            ]
            eligible_users = final_eligible_users
        else:
            pre_done = _has_window_submission(pre_dates_by_user, user_id, week)
            over_done = _has_window_submission(over_dates_by_user, user_id, week)
            tasks = [
                {"label": f"raffle_task_{key}", "done": pre_done if key == "pre" else over_done}
                for key in week["required"]
            ]
            eligible_users = _eligible_raffle_users_for_snapshot(
                user_id, week, pre_dates_by_user, over_dates_by_user, drawn_by_week.get(week["id"], {})
            )
        stat = draw_stats.get(week["id"], {"used": 0, "won": 0})
        drawn_users = drawn_by_week.get(week["id"], {})
        already_drawn = user_id in drawn_users
        box = box_stats.get(week["id"])
        if is_final and box:
            eligible_users = ticketed_users.get(week["id"], set())
        default_winning_count = (len(eligible_users) + 1) // 2 if is_final else RAFFLE_POOL_SIZE
        winning_count = box["winning_count"] if box else int(
            settings.get("raffle_pool_targets", {}).get(week["id"], default_winning_count)
        )
        remaining_prizes = max(0, winning_count - stat["won"])
        qualified_not_drawn = len(eligible_users - set(drawn_users))
        if already_drawn:
            status = "won" if drawn_users[user_id] else "lost"
        elif box and user_id not in ticketed_users.get(week["id"], set()):
            status = "not_in_box"
        elif not week["enabled"]:
            status = "disabled"
        elif now < week["start_at"]:
            status = "upcoming"
        elif now > week["end_at"]:
            status = "closed"
        elif remaining_prizes <= 0:
            status = "sold_out"
        elif all(task["done"] for task in tasks):
            status = "available"
        else:
            status = "incomplete"
        result.append({
            **week,
            "tasks": tasks,
            "used": stat["used"],
            "remaining": remaining_prizes,
            "qualified_remaining": qualified_not_drawn,
            "drawn": already_drawn,
            "status": status,
            "is_final": is_final,
            "winning_count": winning_count,
            "period_text": (
                f"{week['start'].month}/{week['start'].day}"
                if week["start"] == week["end"]
                else f"{week['start'].month}/{week['start'].day}–{week['end'].month}/{week['end'].day}"
            ),
        })
    return result


def _eligible_raffle_users_for_snapshot(user_id, week, pre_dates_by_user, over_dates_by_user, drawn_users):
    result = set()
    for candidate_id in set(pre_dates_by_user) | set(over_dates_by_user) | set(drawn_users) | {user_id}:
        if candidate_id in drawn_users:
            continue
        pre_done = _has_window_submission(pre_dates_by_user, candidate_id, week)
        over_done = _has_window_submission(over_dates_by_user, candidate_id, week)
        completed = {"pre": pre_done, "over": over_done}
        if all(completed[key] for key in week["required"]):
            result.add(candidate_id)
    return result


def participant_has_pending_raffle(user_id: int) -> bool:
    return any(week["status"] == "available" for week in raffle_dashboard(user_id))


def render(request: Request, template: str, user: sqlite3.Row, **context):
    lang = language(request)
    raffle_pending = context.pop("raffle_pending", None)
    if raffle_pending is None:
        raffle_pending = participant_has_pending_raffle(user["id"])
    return TEMPLATES.TemplateResponse(
        request,
        template,
        {"user": user, "active": context.pop("active", ""), "lang": lang, "raffle_pending": raffle_pending, **context},
    )


def auth_page(request: Request, mode: str, *, error: str | None = None, new_token: str | None = None):
    lang = language(request)
    return TEMPLATES.TemplateResponse(
        request,
        "auth.html",
        {"mode": mode, "error": error, "new_token": new_token, "lang": lang},
        status_code=400 if error and mode == "register" else 401 if error else 200,
    )


def auth_redirect() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


@app.get("/", response_class=HTMLResponse)
def root(request: Request):
    user = signed_in_user(request)
    if user:
        return RedirectResponse("/admin" if user["role"] == "admin" else "/home", status_code=303)
    return auth_redirect()


@app.get("/language/{code}")
def set_language(code: str, request: Request):
    if code not in {"zh", "en"}:
        code = "zh"
    referer = request.headers.get("referer", "")
    parsed = urlsplit(referer)
    return_to = (parsed.path or "/") + (("?" + parsed.query) if parsed.query else "")
    if not return_to.startswith("/") or return_to.startswith("//"):
        current = signed_in_user(request)
        return_to = ("/admin" if current["role"] == "admin" else "/home") if current else "/login"
    response = RedirectResponse(return_to, status_code=303)
    response.set_cookie(
        "portal_lang", code, max_age=60 * 60 * 24 * 365,
        httponly=True, samesite="lax", secure=False,
    )
    return response


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    user = signed_in_user(request)
    if user:
        return RedirectResponse("/admin" if user["role"] == "admin" else "/home", status_code=303)
    return auth_page(request, "login")


@app.post("/login", response_class=HTMLResponse)
async def login(request: Request):
    form = await request.form()
    token = str(form.get("token", "")).strip()
    password = str(form.get("password", ""))
    with connect() as db:
        user = db.execute(
            "SELECT id, token, password_hash, role, active FROM portal_users WHERE token = ?", (token,)
        ).fetchone()
    valid = False
    if user:
        try:
            valid = bool(user["active"]) and bcrypt.checkpw(password.encode("utf-8")[:72], user["password_hash"])
        except (ValueError, TypeError):
            valid = False
    if not valid:
        return auth_page(request, "login", error=tr("bad_login", language(request)))
    request.session.clear()
    request.session["user_id"] = user["id"]
    return RedirectResponse("/admin" if user["role"] == "admin" else "/home", status_code=303)


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request):
    user = signed_in_user(request)
    if user:
        return RedirectResponse("/admin" if user["role"] == "admin" else "/home", status_code=303)
    return auth_page(request, "register")


@app.post("/register", response_class=HTMLResponse)
async def register(request: Request):
    form = await request.form()
    password = str(form.get("password", ""))
    confirm_password = str(form.get("confirm_password", ""))
    lang = language(request)
    if len(password.encode("utf-8")) < 8:
        return auth_page(request, "register", error=tr("password_short", lang))
    if len(password.encode("utf-8")) > 72:
        return auth_page(request, "register", error=tr("password_long", lang))
    if password != confirm_password:
        return auth_page(request, "register", error=tr("password_mismatch", lang))

    token = "SOP-" + secrets.token_urlsafe(18)
    password_hash = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt())
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with connect() as db:
        cur = db.execute(
            "INSERT INTO portal_users(token, password_hash, created_at) VALUES (?, ?, ?)",
            (token, password_hash, created_at),
        )
        user_id = cur.lastrowid
    request.session.clear()
    request.session["user_id"] = user_id
    return auth_page(request, "registered", new_token=token)


def admin_user(request: Request) -> sqlite3.Row | None:
    user = signed_in_user(request)
    return user if user and user["role"] == "admin" else None


def participant_user(request: Request) -> sqlite3.Row | RedirectResponse:
    user = signed_in_user(request)
    if not user:
        return auth_redirect()
    if user["role"] == "admin":
        return RedirectResponse("/admin", status_code=303)
    if not user["active"]:
        request.session.clear()
        return auth_redirect()
    return user


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/home", response_class=HTMLResponse)
def home(request: Request):
    user = participant_user(request)
    if isinstance(user, RedirectResponse): return user
    settings = get_portal_settings()
    schedule_status = {
        "pre": survey_schedule_status("pre", settings),
        "over": survey_schedule_status("over", settings),
        "raffle": raffle_schedule_status(settings),
    }
    return render(request, "home.html", user, active="home", schedule_status=schedule_status)


def validate_precondition_form(form) -> tuple[dict[str, int | str], bool]:
    answers: dict[str, int | str] = {}
    valid = True
    for question in QUESTIONS:
        qid = question["id"]
        raw = str(form.get(qid, "")).strip()
        if not raw:
            valid = False
            continue
        if question["kind"] == "scale":
            if raw not in {str(n) for n in range(1, 7)}:
                valid = False
            else:
                answers[qid] = int(raw)
            continue
        if question["step"] == "1" and not (raw.isascii() and raw.isdigit()):
            valid = False
            continue
        try:
            value = Decimal(raw)
            if not value.is_finite():
                valid = False
                continue
            minimum = Decimal(question["min"])
            maximum = question.get("max")
            below_minimum = value <= minimum if question.get("min_exclusive") else value < minimum
            if below_minimum or (maximum is not None and value > Decimal(maximum)):
                valid = False
                continue
        except (InvalidOperation, ValueError):
            valid = False
            continue
        answers[qid] = str(value)
    return answers, valid and len(answers) == len(QUESTIONS)


@app.get("/preconditions", response_class=HTMLResponse)
def preconditions(request: Request):
    user = participant_user(request)
    if isinstance(user, RedirectResponse): return user
    lang = language(request)
    settings = get_portal_settings()
    questions = questionnaire_definitions(settings)["pre"]
    submitted_windows = participant_submitted_windows(user["id"], "pre")
    scheduled_windows = [week for week in questionnaire_windows("pre", settings) if survey_is_open("pre", week["id"], settings)]
    available_windows = [week for week in scheduled_windows if week["id"] not in submitted_windows]
    with connect() as db:
        submissions = db.execute(
            "SELECT id, window_id, created_at FROM precondition_submissions WHERE user_id = ? ORDER BY id DESC LIMIT 10",
            (user["id"],),
        ).fetchall()
        total = db.execute(
            "SELECT COUNT(*) FROM precondition_submissions WHERE user_id = ?", (user["id"],)
        ).fetchone()[0]
    return render(
        request, "preconditions.html", user, active="preconditions", questions=questions,
        question_version=questionnaire_version(settings, "pre"), lang=lang, survey_open=bool(scheduled_windows),
        available_windows=available_windows,
        selected_window=request.query_params.get("window", available_windows[0]["id"] if available_windows else ""),
        survey_closed=request.query_params.get("closed") == "1",
        error=request.query_params.get("error") == "1",
        submitted=request.query_params.get("submitted") == "1",
        duplicate=request.query_params.get("duplicate") == "1",
        submissions=submissions, total=total,
    )


@app.post("/preconditions", response_class=HTMLResponse)
async def submit_preconditions(request: Request):
    user = participant_user(request)
    if isinstance(user, RedirectResponse): return user
    form = await request.form()
    settings = get_portal_settings()
    questions = questionnaire_definitions(settings)["pre"]
    window_id = str(form.get("window_id", "")).strip()
    if not survey_is_open("pre", window_id):
        return RedirectResponse("/preconditions?closed=1", status_code=303)
    if window_id in participant_submitted_windows(user["id"], "pre"):
        return RedirectResponse(f"/preconditions?duplicate=1&window={window_id}", status_code=303)
    answers, valid = validate_dynamic_answers(questions, form)
    if not valid:
        with connect() as db:
            submissions = db.execute(
                "SELECT id, window_id, created_at FROM precondition_submissions WHERE user_id = ? ORDER BY id DESC LIMIT 10",
                (user["id"],),
            ).fetchall()
            total = db.execute(
                "SELECT COUNT(*) FROM precondition_submissions WHERE user_id = ?", (user["id"],)
            ).fetchone()[0]
        return render(
            request, "preconditions.html", user, active="preconditions", questions=questions,
            error=True, submitted=False, submissions=submissions, total=total,
            question_version=questionnaire_version(settings, "pre"), lang=language(request), survey_open=True,
            available_windows=[week for week in questionnaire_windows("pre") if survey_is_open("pre", week["id"])
                               and week["id"] not in participant_submitted_windows(user["id"], "pre")],
            selected_window=window_id,
            values={question["id"]: str(form.get(question["id"], "")) for question in QUESTIONS},
        )
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        with connect() as db:
            db.execute(
                "INSERT INTO precondition_submissions(user_id, window_id, created_at, answers_json, question_version, question_snapshot_json) VALUES (?, ?, ?, ?, ?, ?)",
                (user["id"], window_id, created_at, json.dumps(answers, ensure_ascii=False, separators=(",", ":")),
                 questionnaire_version(settings, "pre"), json.dumps(questions, ensure_ascii=False, separators=(",", ":"))),
            )
    except sqlite3.IntegrityError:
        return RedirectResponse(f"/preconditions?duplicate=1&window={window_id}", status_code=303)
    return RedirectResponse(f"/preconditions?submitted=1&window={window_id}", status_code=303)


@app.get("/overwork", response_class=HTMLResponse)
def overwork(request: Request):
    user = participant_user(request)
    if isinstance(user, RedirectResponse): return user
    lang = language(request)
    settings = get_portal_settings()
    questions = questionnaire_definitions(settings)["over"]
    submitted_windows = participant_submitted_windows(user["id"], "over")
    scheduled_windows = [week for week in questionnaire_windows("over", settings) if survey_is_open("over", week["id"], settings)]
    available_windows = [week for week in scheduled_windows if week["id"] not in submitted_windows]
    with connect() as db:
        submissions = db.execute(
            "SELECT id, window_id, created_at FROM overwork_submissions WHERE user_id = ? ORDER BY id DESC LIMIT 10",
            (user["id"],),
        ).fetchall()
        total = db.execute(
            "SELECT COUNT(*) FROM overwork_submissions WHERE user_id = ?", (user["id"],)
        ).fetchone()[0]
    return render(
        request, "overwork.html", user, active="overwork", questions=questions,
        cbis_scale=CBIS_SCALE,
        question_version=questionnaire_version(settings, "over"), lang=lang, survey_open=bool(scheduled_windows),
        available_windows=available_windows,
        selected_window=request.query_params.get("window", available_windows[0]["id"] if available_windows else ""),
        survey_closed=request.query_params.get("closed") == "1",
        error=request.query_params.get("error") == "1",
        submitted=request.query_params.get("submitted") == "1", duplicate=request.query_params.get("duplicate") == "1",
        submissions=submissions, total=total,
    )


@app.post("/overwork", response_class=HTMLResponse)
async def submit_overwork(request: Request):
    user = participant_user(request)
    if isinstance(user, RedirectResponse): return user
    form = await request.form()
    settings = get_portal_settings()
    questions = questionnaire_definitions(settings)["over"]
    window_id = str(form.get("window_id", "")).strip()
    if not survey_is_open("over", window_id):
        return RedirectResponse("/overwork?closed=1", status_code=303)
    if window_id in participant_submitted_windows(user["id"], "over"):
        return RedirectResponse(f"/overwork?duplicate=1&window={window_id}", status_code=303)
    answers, valid = validate_dynamic_answers(questions, form)
    with connect() as db:
        submissions = db.execute(
            "SELECT id, window_id, created_at FROM overwork_submissions WHERE user_id = ? ORDER BY id DESC LIMIT 10",
            (user["id"],),
        ).fetchall()
        total = db.execute(
            "SELECT COUNT(*) FROM overwork_submissions WHERE user_id = ?", (user["id"],)
        ).fetchone()[0]
        if valid:
            created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            overwork_score, overwork_label = compute_cbis_overwork(answers, questions)
            try:
                db.execute(
                    "INSERT INTO overwork_submissions(user_id, window_id, created_at, answers_json, question_version, question_snapshot_json, overwork_score, overwork_label) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (user["id"], window_id, created_at, json.dumps(answers, ensure_ascii=False, separators=(",", ":")),
                     questionnaire_version(settings, "over"), json.dumps(questions, ensure_ascii=False, separators=(",", ":")),
                     overwork_score, overwork_label),
                )
            except sqlite3.IntegrityError:
                return RedirectResponse(f"/overwork?duplicate=1&window={window_id}", status_code=303)
    if valid:
        return RedirectResponse(f"/overwork?submitted=1&window={window_id}", status_code=303)
    return render(
        request, "overwork.html", user, active="overwork", questions=questions,
        cbis_scale=CBIS_SCALE,
        error=True, submitted=False, submissions=submissions, total=total,
        values=answers, question_version=questionnaire_version(settings, "over"), lang=language(request), survey_open=True,
        available_windows=[week for week in questionnaire_windows("over") if survey_is_open("over", week["id"])
                           and week["id"] not in participant_submitted_windows(user["id"], "over")],
        selected_window=window_id,
    )


@app.get("/raffle", response_class=HTMLResponse)
def raffle(request: Request):
    user = participant_user(request)
    if isinstance(user, RedirectResponse): return user
    weeks = raffle_dashboard(user["id"])
    claim_result = request.session.pop("raffle_claim_result", None)
    if claim_result:
        claim_result["qr_data_url"] = _qr_svg_data_url(claim_result["code"])
    return render(
        request, "raffle.html", user, active="raffle", weeks=weeks,
        raffle_pending=any(week["status"] == "available" for week in weeks),
        notice=request.query_params.get("notice", ""),
        final_draw=request.query_params.get("final") == "1",
        claim_result=claim_result,
    )


@app.post("/raffle/draw/{window_id}")
def draw_raffle(request: Request, window_id: str):
    user = participant_user(request)
    if isinstance(user, RedirectResponse): return user
    settings = get_portal_settings()
    week = next((item for item in current_raffle_windows(settings) if item["id"] == window_id), None)
    if not week:
        return RedirectResponse("/raffle?notice=unavailable", status_code=303)
    if not week["enabled"]:
        return RedirectResponse("/raffle?notice=closed", status_code=303)
    is_final = bool(week.get("is_final"))

    now = datetime.now(LOCAL_TZ).replace(tzinfo=None)
    if now < week["start_at"] or now > week["end_at"]:
        return RedirectResponse("/raffle?notice=closed", status_code=303)

    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute(
            "SELECT id FROM raffle_draws WHERE window_id = ? AND user_id = ?",
            (window_id, user["id"]),
        ).fetchone()
        if previous:
            return RedirectResponse("/raffle?notice=already", status_code=303)
        if is_final:
            pre_dates_by_user = _submission_dates_by_user(db.execute(
                "SELECT user_id, created_at, window_id FROM precondition_submissions"
            ).fetchall())
            over_dates_by_user = _submission_dates_by_user(db.execute(
                "SELECT user_id, created_at, window_id FROM overwork_submissions"
            ).fetchall())
            eligible_users = _final_eligible_users(pre_dates_by_user, over_dates_by_user, windows=current_raffle_windows(settings)[:-1])
            if user["id"] not in eligible_users:
                return RedirectResponse("/raffle?notice=incomplete", status_code=303)
            default_target = (len(eligible_users) + 1) // 2
            target_winners = int(settings.get("raffle_pool_targets", {}).get(window_id, default_target))
            _ensure_raffle_box(db, window_id, eligible_users, target_winners)
        else:
            pre_dates = _submission_dates_by_user(db.execute(
                "SELECT user_id, created_at, window_id FROM precondition_submissions WHERE user_id = ?", (user["id"],)
            ).fetchall())
            over_dates = _submission_dates_by_user(db.execute(
                "SELECT user_id, created_at, window_id FROM overwork_submissions WHERE user_id = ?", (user["id"],)
            ).fetchall())
            completed = {
                "pre": _has_window_submission(pre_dates, user["id"], week),
                "over": _has_window_submission(over_dates, user["id"], week),
            }
            if not all(completed[key] for key in week["required"]):
                return RedirectResponse("/raffle?notice=incomplete", status_code=303)
            target_winners = int(settings.get("raffle_pool_targets", {}).get(window_id, RAFFLE_POOL_SIZE))
            _ensure_raffle_box(db, window_id, target_winners=target_winners)
        ticket = db.execute(
            "SELECT won FROM raffle_tickets WHERE window_id = ? AND user_id = ?",
            (window_id, user["id"]),
        ).fetchone()
        if not ticket:
            return RedirectResponse("/raffle?notice=unavailable", status_code=303)
        won = bool(ticket["won"])
        box = db.execute(
            "SELECT winning_count FROM raffle_boxes WHERE window_id = ?", (window_id,)
        ).fetchone()
        won_so_far = db.execute(
            "SELECT COUNT(*) FROM raffle_draws WHERE window_id = ? AND won = 1", (window_id,)
        ).fetchone()[0]
        if won_so_far >= box["winning_count"]:
            return RedirectResponse("/raffle?notice=sold_out", status_code=303)
        created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        voucher_count = 2 if is_final else 1
        claim_code = _new_claim_code(db) if won else None
        db.execute(
            "INSERT INTO raffle_draws(window_id, user_id, created_at, won, voucher_count) VALUES (?, ?, ?, ?, ?)",
            (window_id, user["id"], created_at, int(won), voucher_count if won else 0),
        )
        if won:
            db.execute(
                "INSERT INTO raffle_claims(claim_code, voucher_count, created_at) VALUES (?, ?, ?)",
                (claim_code, voucher_count, created_at),
            )
    if won:
        request.session["raffle_claim_result"] = {
            "code": claim_code,
            "voucher_count": voucher_count,
            "is_final": is_final,
        }
    extra = "&final=1" if won and is_final else ""
    return RedirectResponse(f"/raffle?notice={'won' if won else 'lost'}{extra}", status_code=303)


@app.get("/prediction", response_class=HTMLResponse)
def prediction(request: Request):
    user = participant_user(request)
    if isinstance(user, RedirectResponse): return user
    return render(request, "section.html", user, active="prediction", section="prediction")


@app.get("/account", response_class=HTMLResponse)
def account(request: Request):
    user = participant_user(request)
    if isinstance(user, RedirectResponse): return user
    return render(request, "account.html", user, active="account")


@app.get("/admin", response_class=HTMLResponse)
def admin_dashboard(request: Request):
    admin = admin_user(request)
    if not admin:
        return auth_redirect()
    with connect() as db:
        participants = db.execute("""
            SELECT u.id, u.token, u.created_at, u.active,
              (SELECT COUNT(*) FROM precondition_submissions p WHERE p.user_id=u.id) AS pre_count,
              (SELECT COUNT(*) FROM overwork_submissions o WHERE o.user_id=u.id) AS over_count,
              (SELECT COUNT(*) FROM raffle_draws r WHERE r.user_id=u.id) AS raffle_count
            FROM portal_users u WHERE u.role='participant' ORDER BY u.id DESC
        """).fetchall()
        stats = {
            "participants": len(participants),
            "pre": db.execute("SELECT COUNT(*) FROM precondition_submissions").fetchone()[0],
            "over": db.execute("SELECT COUNT(*) FROM overwork_submissions").fetchone()[0],
            "raffle": db.execute("SELECT COUNT(*) FROM raffle_draws").fetchone()[0],
        }
        recent_raffles = db.execute("""
            SELECT r.*, u.token FROM raffle_draws r JOIN portal_users u ON u.id=r.user_id
            WHERE u.role='participant' ORDER BY r.id DESC LIMIT 10
        """).fetchall()
    return TEMPLATES.TemplateResponse(request, "admin.html", {
        "user": admin, "lang": language(request), "active": "dashboard", "stats": stats,
        "participants": participants, "recent_raffles": recent_raffles,
        "raffle_weeks": {week["id"]: week for week in current_raffle_windows()},
    })


def _numeric_export_value(value):
    if value is None or value == "":
        return None
    if isinstance(value, bool) or isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        try:
            number = float(value)
            return int(number) if number.is_integer() else number
        except ValueError:
            return value
    return value


def _utc_excel_datetime(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def _style_export_sheet(sheet, freeze_panes="A2"):
    from openpyxl.styles import Alignment, Font, PatternFill

    sheet.freeze_panes = freeze_panes
    sheet.sheet_view.showGridLines = False
    sheet.auto_filter.ref = sheet.dimensions
    header_fill = PatternFill("solid", fgColor="233B50")
    header_font = Font(name="Helvetica Neue", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="Helvetica Neue", size=10, color="243746")
    for cell in sheet[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    utc_columns = {cell.column for cell in sheet[1] if cell.value and str(cell.value).endswith("_utc")}
    sheet.row_dimensions[1].height = 30
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            cell.font = body_font
            cell.alignment = Alignment(vertical="top")
            if cell.column in utc_columns:
                cell.number_format = "yyyy-mm-dd hh:mm:ss"
    for column in sheet.columns:
        letter = column[0].column_letter
        maximum = max((len(str(cell.value)) if cell.value is not None else 0 for cell in column), default=10)
        sheet.column_dimensions[letter].width = min(max(maximum + 2, 12), 48)


def _build_dataset_workbook() -> bytes:
    from openpyxl import Workbook

    buffer = BytesIO()
    settings = get_portal_settings()
    raffle_windows = current_raffle_windows(settings)
    definitions = questionnaire_definitions(settings)
    workbook = Workbook()
    dataset = workbook.active
    dataset.title = "ML_Dataset"
    pre_ids = list(dict.fromkeys(question["id"] for question in definitions["pre"]))
    over_ids = list(dict.fromkeys(question["id"] for question in definitions["over"]))
    with connect() as db:
        participants = db.execute("""
            SELECT u.id, u.token, u.created_at, u.active,
              (SELECT COUNT(*) FROM precondition_submissions p WHERE p.user_id=u.id) AS pre_count,
              (SELECT COUNT(*) FROM overwork_submissions o WHERE o.user_id=u.id) AS over_count,
              (SELECT COUNT(*) FROM raffle_draws r WHERE r.user_id=u.id) AS raffle_count
            FROM portal_users u WHERE u.role='participant' ORDER BY u.id
        """).fetchall()
        pre_records = db.execute("""
            SELECT s.id, s.user_id, u.token, s.window_id, s.created_at, s.answers_json, s.question_version, s.question_snapshot_json
            FROM precondition_submissions s JOIN portal_users u ON u.id=s.user_id
            WHERE u.role='participant' ORDER BY s.user_id, s.window_id, s.created_at, s.id
        """).fetchall()
        over_records = db.execute("""
            SELECT s.id, s.user_id, u.token, s.window_id, s.created_at, s.answers_json, s.question_version, s.question_snapshot_json, s.overwork_score, s.overwork_label
            FROM overwork_submissions s JOIN portal_users u ON u.id=s.user_id
            WHERE u.role='participant' ORDER BY s.user_id, s.window_id, s.created_at, s.id
        """).fetchall()
        draws = db.execute("""
            SELECT r.id, r.user_id, u.token, r.window_id, r.created_at, r.won, r.voucher_count
            FROM raffle_draws r JOIN portal_users u ON u.id=r.user_id
            WHERE u.role='participant' ORDER BY r.user_id, r.window_id, r.created_at, r.id
        """).fetchall()
        pools = db.execute("SELECT window_id, participant_count, winning_count, created_at FROM raffle_boxes ORDER BY window_id").fetchall()
        claims = db.execute("SELECT claim_code, voucher_count, created_at, redeemed_at FROM raffle_claims ORDER BY created_at, claim_code").fetchall()

    for row in pre_records:
        for question in json.loads(row["question_snapshot_json"] or "[]"):
            if isinstance(question, dict) and question.get("id") not in pre_ids:
                pre_ids.append(question["id"])
    for row in over_records:
        for question in json.loads(row["question_snapshot_json"] or "[]"):
            if isinstance(question, dict) and question.get("id") not in over_ids:
                over_ids.append(question["id"])
    dataset.append([
        "participant_id", "participant_token", "window_id", "questionnaire_type",
        "record_id", "submitted_at_utc", "question_version", "overwork_score", "overwork_label_y",
        *[f"pre_{qid}" for qid in pre_ids], *[f"over_{qid}" for qid in over_ids],
        "raw_answers_json", "question_snapshot_json",
    ])

    for kind, records, question_ids in (("precondition", pre_records, pre_ids), ("overwork", over_records, over_ids)):
        for row in records:
            answers = json.loads(row["answers_json"])
            if kind == "overwork":
                overwork_score = row["overwork_score"]
                overwork_label = row["overwork_label"]
                if overwork_score is None or overwork_label is None:
                    snapshot = json.loads(row["question_snapshot_json"] or "[]")
                    overwork_score, overwork_label = compute_cbis_overwork(answers, snapshot if isinstance(snapshot, list) else None)
            else:
                overwork_score = None
                overwork_label = None
            relevant = [_numeric_export_value(answers.get(field)) for field in question_ids]
            other = [None] * (len(over_ids) if kind == "precondition" else len(pre_ids))
            values = [
                row["user_id"], row["token"], row["window_id"], kind,
                f"{kind}:{row['id']}", _utc_excel_datetime(row["created_at"]),
                row["question_version"], overwork_score, overwork_label,
            ]
            values.extend(relevant if kind == "precondition" else other)
            values.extend(other if kind == "precondition" else relevant)
            values.append(row["answers_json"])
            values.append(row["question_snapshot_json"])
            dataset.append(values)
    _style_export_sheet(dataset, "E2")

    participant_sheet = workbook.create_sheet("Participants")
    participant_sheet.append(["participant_id", "participant_token", "registered_at_utc", "active", "precondition_submissions", "overwork_submissions", "raffle_draws"])
    for row in participants:
        participant_sheet.append([row["id"], row["token"], _utc_excel_datetime(row["created_at"]), bool(row["active"]), row["pre_count"], row["over_count"], row["raffle_count"]])
    _style_export_sheet(participant_sheet, "C2")

    raffle_sheet = workbook.create_sheet("RaffleRecords")
    raffle_sheet.append(["draw_id", "participant_id", "participant_token", "window_id", "drawn_at_utc", "won", "voucher_count"])
    for row in draws:
        raffle_sheet.append([row["id"], row["user_id"], row["token"], row["window_id"], _utc_excel_datetime(row["created_at"]), bool(row["won"]), row["voucher_count"]])
    _style_export_sheet(raffle_sheet, "D2")

    pools_sheet = workbook.create_sheet("RafflePools")
    pools_sheet.append(["window_id", "participant_count", "winning_count", "sealed_at_utc"])
    for row in pools:
        pools_sheet.append([row["window_id"], row["participant_count"], row["winning_count"], _utc_excel_datetime(row["created_at"])])
    _style_export_sheet(pools_sheet, "B2")

    claims_sheet = workbook.create_sheet("VoucherClaims")
    claims_sheet.append(["claim_code", "voucher_count", "created_at_utc", "redeemed_at_utc"])
    for row in claims:
        claims_sheet.append([row["claim_code"], row["voucher_count"], _utc_excel_datetime(row["created_at"]), _utc_excel_datetime(row["redeemed_at"])])
    _style_export_sheet(claims_sheet, "B2")

    windows_sheet = workbook.create_sheet("WindowDefinitions")
    windows_sheet.append(["window_id", "questionnaire_type", "window_label", "questionnaire_opens_singapore", "questionnaire_closes_singapore", "questionnaire_master_opens_singapore", "questionnaire_master_closes_singapore", "raffle_enabled", "raffle_opens_singapore", "raffle_closes_singapore"])
    for week in raffle_windows[:-1]:
        for kind in week["required"]:
            period = next((item for item in questionnaire_windows(kind, settings) if item["id"] == week["id"]), None)
            master_window = settings.get("survey_windows", {}).get(kind, {})
            windows_sheet.append([
                week["id"], "precondition" if kind == "pre" else "overwork", tr(week["label"], "en"),
                period["start_at"].strftime("%Y-%m-%dT%H:%M:%S+08:00") if period else None,
                period["end_at"].strftime("%Y-%m-%dT%H:%M:%S+08:00") if period else None,
                master_window.get("opens") or None, master_window.get("closes") or None,
                bool(week["enabled"]), week["start_at"].strftime("%Y-%m-%dT%H:%M:%S+08:00"),
                week["end_at"].strftime("%Y-%m-%dT%H:%M:%S+08:00"),
            ])
    final_window = raffle_windows[-1]
    windows_sheet.append([
        final_window["id"], "raffle_final", tr(final_window["label"], "en"), None, None, None, None,
        bool(final_window["enabled"]), final_window["start_at"].strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        final_window["end_at"].strftime("%Y-%m-%dT%H:%M:%S+08:00"),
    ])
    _style_export_sheet(windows_sheet, "C2")

    dictionary = workbook.create_sheet("DataDictionary")
    dictionary.append(["sheet", "field", "meaning", "type", "missing_value"])
    descriptions = [
        ("ML_Dataset", "participant_id", "Stable participant database ID", "integer", "never blank for a submission"),
        ("ML_Dataset", "participant_token", "Anonymous participant token", "text", "never blank for a submission"),
        ("ML_Dataset", "window_id", "Collection window assigned at submission time", "category", "legacy means submitted before window IDs were stored"),
        ("ML_Dataset", "questionnaire_type", "precondition or overwork", "category", "never blank"),
        ("ML_Dataset", "record_id", "Unique questionnaire record key including questionnaire type", "text", "never blank"),
        ("ML_Dataset", "submitted_at_utc", "Submission timestamp in UTC", "datetime", "never blank"),
        ("ML_Dataset", "question_version", "Question definition version stored at submission time", "integer", "never blank; version 1 for legacy rows"),
        ("ML_Dataset", "overwork_score", "CBIS average score (0-100): 1/2/3/4/5 mapped to 0/25/50/75/100; cbis_q10 reverse-scored", "float", "blank for precondition rows"),
        ("ML_Dataset", "overwork_label_y", "3-class overworking target label Y from overwork_score (<50: low, 50-74.99: medium, >=75: high)", "category", "blank for precondition rows"),
        ("ML_Dataset", "raw_answers_json", "Original stored answer object", "JSON text", "never blank"),
        ("ML_Dataset", "question_snapshot_json", "Bilingual question definitions and answer rules for this exact submission", "JSON text", "version 1 snapshot is backfilled for legacy rows"),
        ("WindowDefinitions", "window_id", "Stable collection window key used by ML_Dataset", "category", "legacy for submissions made before window assignment was added"),
        ("WindowDefinitions", "questionnaire_opens_singapore", "Questionnaire window opening time in Asia/Singapore", "ISO 8601 text", "blank for raffle-only windows"),
        ("WindowDefinitions", "questionnaire_closes_singapore", "Questionnaire window closing time in Asia/Singapore", "ISO 8601 text", "blank for raffle-only windows"),
        ("Participants", "registered_at_utc", "Account creation timestamp in UTC", "datetime", "never blank"),
        ("RaffleRecords", "won", "Whether the participant won", "boolean", "never blank"),
        ("RaffleRecords", "voucher_count", "Number of vouchers awarded", "integer", "0 for non-winners"),
        ("VoucherClaims", "claim_code", "Anonymous voucher redemption code; not linked to participant in this sheet", "text", "never blank"),
        ("VoucherClaims", "redeemed_at_utc", "Redemption timestamp in UTC ISO 8601 format", "text", "blank when not redeemed"),
    ]
    for kind in ("pre", "over"):
        versions = settings.get("questionnaire_version_history", {}).get(kind, [])
        if not versions:
            versions = [{"version": questionnaire_version(settings, kind), "questions": definitions[kind]}]
        for item in versions:
            for question in item.get("questions", []):
                descriptions.append(("ML_Dataset", f"{kind}_{question['id']}", f"v{item.get('version')}: {question['zh']} / {question['en']}", "scale" if question["kind"] == "scale" else "numeric", "blank when not applicable to questionnaire_type"))
    for item in descriptions:
        dictionary.append(item)
    _style_export_sheet(dictionary, "C2")
    value_codes = workbook.create_sheet("ValueCodes")
    value_codes.append(["questionnaire_type", "field_id", "code", "meaning_zh", "meaning_en"])
    for kind in ("pre", "over"):
        for question in definitions[kind]:
            if question["kind"] != "scale":
                continue
            for code in question["options"]:
                value_codes.append([kind, question["id"], code, f"{question.get('low_zh','')} {code} {question.get('high_zh','')}".strip(), f"{question.get('low_en','')} {code} {question.get('high_en','')}".strip()])
    _style_export_sheet(value_codes, "C2")
    versions_sheet = workbook.create_sheet("QuestionnaireVersions")
    versions_sheet.append(["questionnaire_type", "version", "current", "saved_at_utc", "question_id", "question_text_zh", "question_text_en", "kind", "minimum", "maximum", "step", "options"])
    for kind in ("pre", "over"):
        version = questionnaire_version(settings, kind)
        history = list(settings.get("questionnaire_version_history", {}).get(kind, []))
        if not any(item.get("version") == version for item in history):
            history.append({"version": version, "saved_at_utc": "", "questions": definitions[kind]})
        for item in history:
            for question in item.get("questions", []):
                versions_sheet.append([kind, item.get("version"), item.get("version") == version, item.get("saved_at_utc"), question.get("id"), question.get("zh"), question.get("en"), question.get("kind"), question.get("min"), question.get("max"), question.get("step"), ",".join(str(value) for value in question.get("options", []))])
    _style_export_sheet(versions_sheet, "E2")
    workbook.properties.title = "Student Fatigue Prediction ML Dataset Export"
    workbook.properties.subject = "Questionnaire records by participant and collection window"
    workbook.save(buffer)
    return buffer.getvalue()


@app.get("/admin/export.xlsx")
def admin_export_dataset(request: Request):
    if not admin_user(request):
        return auth_redirect()
    payload = _build_dataset_workbook()
    filename = f"fatigue_prediction_dataset_{datetime.now(LOCAL_TZ).date().isoformat()}.xlsx"
    return StreamingResponse(
        iter([payload]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/admin/participants", response_class=HTMLResponse)
def admin_participants(request: Request):
    admin = admin_user(request)
    if not admin:
        return auth_redirect()
    page, offset, limit = page_window(request)
    with connect() as db:
        total = db.execute("SELECT COUNT(*) FROM portal_users WHERE role='participant'").fetchone()[0]
        page = min(page, max(1, (min(total, 1000) + 49) // 50))
        offset = (page - 1) * 50
        participants = db.execute("""
            SELECT u.id, u.token, u.created_at, u.active,
              (SELECT COUNT(*) FROM precondition_submissions p WHERE p.user_id=u.id) AS pre_count,
              (SELECT COUNT(*) FROM overwork_submissions o WHERE o.user_id=u.id) AS over_count,
              (SELECT COUNT(*) FROM raffle_draws r WHERE r.user_id=u.id) AS raffle_count
            FROM portal_users u WHERE u.role='participant' ORDER BY u.id DESC LIMIT ? OFFSET ?
        """, (limit, offset)).fetchall()
    return TEMPLATES.TemplateResponse(request, "admin.html", {
        "user": admin, "lang": language(request), "active": "participants", "participants": participants,
        "pagination": page_metadata(total, page), "page_base": "/admin/participants",
    })


@app.get("/admin/participant/{participant_id}", response_class=HTMLResponse)
def admin_participant_detail(request: Request, participant_id: int):
    admin = admin_user(request)
    if not admin:
        return auth_redirect()
    with connect() as db:
        participant = db.execute("SELECT id, token, created_at, active FROM portal_users WHERE id=? AND role='participant'", (participant_id,)).fetchone()
        if not participant:
            return RedirectResponse("/admin/participants", status_code=303)
        pages = {kind: page_window(request, f"{kind}_page") for kind in ("pre", "over", "raffle")}
        counts = {
            "pre": db.execute("SELECT COUNT(*) FROM precondition_submissions WHERE user_id=?", (participant_id,)).fetchone()[0],
            "over": db.execute("SELECT COUNT(*) FROM overwork_submissions WHERE user_id=?", (participant_id,)).fetchone()[0],
            "raffle": db.execute("SELECT COUNT(*) FROM raffle_draws WHERE user_id=?", (participant_id,)).fetchone()[0],
        }
        for kind in pages:
            requested = pages[kind][0]
            bounded = min(requested, max(1, (min(counts[kind], 1000) + 49) // 50))
            pages[kind] = (bounded, (bounded - 1) * 50, 50)
        pre_records = db.execute("SELECT * FROM precondition_submissions WHERE user_id=? ORDER BY id DESC LIMIT ? OFFSET ?", (participant_id, pages["pre"][2], pages["pre"][1])).fetchall()
        over_records = db.execute("SELECT * FROM overwork_submissions WHERE user_id=? ORDER BY id DESC LIMIT ? OFFSET ?", (participant_id, pages["over"][2], pages["over"][1])).fetchall()
        draw_records = db.execute("SELECT * FROM raffle_draws WHERE user_id=? ORDER BY id DESC LIMIT ? OFFSET ?", (participant_id, pages["raffle"][2], pages["raffle"][1])).fetchall()
    settings = get_portal_settings()
    definitions = questionnaire_definitions(settings)
    pre_records = [(row, json.loads(row["answers_json"]), parse_question_snapshot(row, definitions["pre"])) for row in pre_records]
    over_records = [(row, json.loads(row["answers_json"]), parse_question_snapshot(row, definitions["over"])) for row in over_records]
    admin_notice = request.session.pop("participant_admin_notice", None)
    if isinstance(admin_notice, dict) and admin_notice.get("state") == "password_reset":
        reset = PENDING_PASSWORD_RESETS.pop(admin_notice.get("key", ""), None)
        admin_notice = {"state": "password_reset", "password": reset[1]} if reset and reset[0] == participant_id else "password_reset_expired"
    return TEMPLATES.TemplateResponse(request, "admin.html", {
        "user": admin, "lang": language(request), "active": "participants", "participant": participant,
        "pre_records": pre_records, "over_records": over_records,
        "draw_records": draw_records,
        "raffle_weeks": {week["id"]: week for week in current_raffle_windows()},
        "pagination": {kind: page_metadata(counts[kind], pages[kind][0]) for kind in counts},
        "admin_notice": admin_notice,
    })


@app.post("/admin/participant/{participant_id}/status")
async def admin_toggle_participant(request: Request, participant_id: int):
    if not admin_user(request):
        return auth_redirect()
    form = await request.form()
    active = str(form.get("active", "0")) == "1"
    with connect() as db:
        db.execute("UPDATE portal_users SET active=? WHERE id=? AND role='participant'", (int(active), participant_id))
    request.session["participant_admin_notice"] = "reactivated" if active else "deactivated"
    return RedirectResponse(f"/admin/participant/{participant_id}", status_code=303)


@app.post("/admin/participant/{participant_id}/reset-password")
def admin_reset_participant_password(request: Request, participant_id: int):
    if not admin_user(request):
        return auth_redirect()
    new_password = secrets.token_urlsafe(12)
    password_hash = bcrypt.hashpw(new_password.encode("utf-8"), bcrypt.gensalt())
    with connect() as db:
        updated = db.execute("UPDATE portal_users SET password_hash=? WHERE id=? AND role='participant'", (password_hash, participant_id)).rowcount
    if not updated:
        return RedirectResponse("/admin/participants", status_code=303)
    reset_key = secrets.token_urlsafe(18)
    PENDING_PASSWORD_RESETS[reset_key] = (participant_id, new_password)
    request.session["participant_admin_notice"] = {"state": "password_reset", "key": reset_key}
    return RedirectResponse(f"/admin/participant/{participant_id}", status_code=303)


def _safe_admin_redirect(target: str | None, fallback: str) -> str:
    if not target:
        return fallback
    parsed = urlsplit(str(target).strip())
    if parsed.scheme or parsed.netloc or not parsed.path.startswith("/admin") or parsed.path.startswith("//"):
        return fallback
    return parsed.path + (f"?{parsed.query}" if parsed.query else "")


def admin_question_records(request: Request, kind: str):
    admin = admin_user(request)
    if not admin:
        return auth_redirect()
    table = "precondition_submissions" if kind == "pre" else "overwork_submissions"
    page, offset, limit = page_window(request)
    with connect() as db:
        total = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        page = min(page, max(1, (min(total, 1000) + 49) // 50))
        offset = (page - 1) * 50
        records = db.execute(f"""
            SELECT s.*, u.token FROM {table} s JOIN portal_users u ON u.id=s.user_id
            WHERE u.role='participant' ORDER BY s.id DESC LIMIT ? OFFSET ?
        """, (limit, offset)).fetchall()
    settings = get_portal_settings()
    questions = questionnaire_definitions(settings)[kind]
    records = [(row, json.loads(row["answers_json"]), parse_question_snapshot(row, questions)) for row in records]
    return TEMPLATES.TemplateResponse(request, "admin.html", {
        "user": admin, "lang": language(request), "active": kind,
        "records": records, "kind": kind, "questions": questions,
        "pagination": page_metadata(total, page), "page_base": f"/admin/{'preconditions' if kind == 'pre' else 'overwork'}",
        "record_notice": request.session.pop("admin_record_notice", None),
    })


@app.post("/admin/submissions/{kind}/{record_id}/delete")
async def admin_delete_submission(request: Request, kind: str, record_id: int):
    if not admin_user(request):
        return auth_redirect()
    if kind not in {"pre", "over"}:
        return RedirectResponse("/admin", status_code=303)
    form = await request.form()
    fallback = "/admin/preconditions" if kind == "pre" else "/admin/overwork"
    redirect_to = _safe_admin_redirect(form.get("next"), fallback)
    table = "precondition_submissions" if kind == "pre" else "overwork_submissions"
    with connect() as db:
        deleted = db.execute(f"DELETE FROM {table} WHERE id = ?", (record_id,)).rowcount
    notice = "submission_deleted" if deleted else "submission_not_found"
    if redirect_to.startswith("/admin/participant/"):
        request.session["participant_admin_notice"] = notice
    else:
        request.session["admin_record_notice"] = notice
    return RedirectResponse(redirect_to, status_code=303)


@app.get("/admin/preconditions", response_class=HTMLResponse)
def admin_preconditions(request: Request):
    return admin_question_records(request, "pre")


@app.get("/admin/overwork", response_class=HTMLResponse)
def admin_overwork(request: Request):
    return admin_question_records(request, "over")


@app.get("/admin/settings", response_class=HTMLResponse)
def admin_settings(request: Request):
    admin = admin_user(request)
    if not admin:
        return auth_redirect()
    lang = language(request)
    settings = get_portal_settings()
    definitions = questionnaire_definitions(settings)
    windows = current_raffle_windows(settings)
    survey_periods = {kind: questionnaire_windows(kind, settings) for kind in ("pre", "over")}
    notice = request.query_params.get("notice", "")
    error = request.query_params.get("error", "")
    return TEMPLATES.TemplateResponse(request, "admin.html", {
        "user": admin, "lang": lang, "active": "settings", "question_definitions": definitions,
        "question_versions": settings.get("questionnaire_versions", {"pre": 1, "over": 1}),
        "survey_windows": settings.get("survey_windows", {}), "windows": windows,
        "survey_periods": survey_periods,
        "raffle_enabled": settings.get("raffle_enabled", True), "notice": notice, "settings_error": error,
    })


@app.post("/admin/settings/questions")
async def admin_save_questions(request: Request):
    if not admin_user(request):
        return auth_redirect()
    form = await request.form()
    settings = get_portal_settings()
    kind = str(form.get("kind", ""))
    if kind not in {"pre", "over"}:
        return RedirectResponse("/admin/settings?error=question#questions", status_code=303)
    try:
        count = min(max(int(form.get("question_count", "0")), 0), 80)
        saved = []
        seen = set()
        for index in range(count):
            if str(form.get(f"q_{index}_delete", "")) == "1":
                continue
            qid = str(form.get(f"q_{index}_id", "")).strip().lower()
            zh = str(form.get(f"q_{index}_zh", "")).strip()
            en = str(form.get(f"q_{index}_en", "")).strip()
            qkind = str(form.get(f"q_{index}_kind", ""))
            minimum = str(form.get(f"q_{index}_min", "")).strip()
            maximum = str(form.get(f"q_{index}_max", "")).strip()
            step = str(form.get(f"q_{index}_step", "1")).strip() or "1"
            min_exclusive = str(form.get(f"q_{index}_min_exclusive", "")) == "1"
            options_raw = str(form.get(f"q_{index}_options", "")).strip()
            if not qid or not qid.isascii() or not qid[0].isalpha() or not qid.replace("_", "").isalnum() or len(qid) > 40 or qid in seen:
                raise ValueError("id")
            if not zh or not en or len(zh) > 500 or len(en) > 500 or qkind not in {"number", "scale"}:
                raise ValueError("question")
            seen.add(qid)
            options = []
            if qkind == "scale":
                options = [int(value.strip()) for value in options_raw.split(",") if value.strip()]
                if len(options) < 2 or len(options) > 12 or len(options) != len(set(options)):
                    raise ValueError("options")
            if qkind == "number":
                if step not in {"1", "any", "0.1", "0.01"}:
                    raise ValueError("step")
                if minimum:
                    Decimal(minimum)
                if maximum:
                    Decimal(maximum)
                if minimum and maximum and Decimal(maximum) < Decimal(minimum):
                    raise ValueError("range")
            saved.append({
                "id": qid, "zh": zh, "en": en, "kind": qkind, "min": minimum or None,
                "max": maximum or None, "step": step, "options": options,
                "min_exclusive": min_exclusive,
                "unit_zh": str(form.get(f"q_{index}_unit_zh", "")).strip(),
                "unit_en": str(form.get(f"q_{index}_unit_en", "")).strip(),
                "low_zh": str(form.get(f"q_{index}_low_zh", "")).strip(),
                "low_en": str(form.get(f"q_{index}_low_en", "")).strip(),
                "high_zh": str(form.get(f"q_{index}_high_zh", "")).strip(),
                "high_en": str(form.get(f"q_{index}_high_en", "")).strip(),
            })
        if not saved:
            raise ValueError("empty")
    except (ValueError, InvalidOperation, TypeError):
        return RedirectResponse("/admin/settings?error=question#questions", status_code=303)
    current = questionnaire_definitions(settings)
    if saved != current[kind]:
        versions = settings.setdefault("questionnaire_versions", {"pre": 1, "over": 1})
        old_version = int(versions.get(kind, 1))
        history = settings.setdefault("questionnaire_version_history", {"pre": [], "over": []})
        version_history = history.setdefault(kind, [])
        if not any(item.get("version") == old_version for item in version_history):
            version_history.append({"version": old_version, "saved_at_utc": "", "questions": current[kind]})
        versions[kind] = old_version + 1
        version_history.append({"version": versions[kind], "saved_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), "questions": saved})
    current[kind] = saved
    settings["questionnaire_definitions"] = current
    save_portal_settings(settings)
    return RedirectResponse("/admin/settings?notice=saved#questions", status_code=303)


@app.post("/admin/settings/schedule")
async def admin_save_schedule(request: Request):
    if not admin_user(request):
        return auth_redirect()
    form = await request.form()
    settings = get_portal_settings()
    survey_windows = {}
    survey_windows_by_window = {}
    try:
        for kind in ("pre", "over"):
            opens = str(form.get(f"{kind}_opens", "")).strip()
            closes = str(form.get(f"{kind}_closes", "")).strip()
            open_dt = datetime.fromisoformat(opens) if opens else None
            close_dt = datetime.fromisoformat(closes) if closes else None
            if open_dt and close_dt and close_dt < open_dt:
                raise ValueError
            survey_windows[kind] = {"opens": opens, "closes": closes}
            survey_windows_by_window[kind] = {}
            for week in questionnaire_windows(kind, settings):
                window_id = week["id"]
                window_opens = str(form.get(f"survey_{kind}_{window_id}_opens", "")).strip()
                window_closes = str(form.get(f"survey_{kind}_{window_id}_closes", "")).strip()
                window_open_dt = datetime.fromisoformat(window_opens)
                window_close_dt = datetime.fromisoformat(window_closes)
                if window_close_dt < window_open_dt:
                    raise ValueError
                survey_windows_by_window[kind][window_id] = {"opens": window_opens, "closes": window_closes}
        raffle_windows = {}
        for week in [*RAFFLE_WEEKS, RAFFLE_FINAL]:
            window_id = week["id"]
            start = str(form.get(f"raffle_start_{window_id}", "")).strip()
            end = str(form.get(f"raffle_end_{window_id}", "")).strip()
            start_dt, end_dt = datetime.fromisoformat(start), datetime.fromisoformat(end)
            if end_dt < start_dt:
                raise ValueError
            raffle_windows[window_id] = {"start": start, "end": end}
    except (ValueError, TypeError):
        return RedirectResponse("/admin/settings?error=schedule#schedule", status_code=303)
    settings["survey_windows"] = survey_windows
    settings["survey_windows_by_window"] = survey_windows_by_window
    settings["raffle_enabled"] = str(form.get("raffle_enabled", "")) == "1"
    settings["raffle_window_enabled"] = {
        week["id"]: str(form.get(f"raffle_enabled_{week['id']}", "")) == "1"
        for week in [*RAFFLE_WEEKS, RAFFLE_FINAL]
    }
    settings["raffle_windows"] = raffle_windows
    save_portal_settings(settings)
    return RedirectResponse("/admin/settings?notice=saved#schedule", status_code=303)


@app.get("/admin/raffle", response_class=HTMLResponse)
def admin_raffle(request: Request):
    admin = admin_user(request)
    if not admin:
        return auth_redirect()
    page, offset, limit = page_window(request)
    with connect() as db:
        total = db.execute("SELECT COUNT(*) FROM raffle_draws r JOIN portal_users u ON u.id=r.user_id WHERE u.role='participant'").fetchone()[0]
        page = min(page, max(1, (min(total, 1000) + 49) // 50))
        offset = (page - 1) * 50
        draw_records = db.execute("""
            SELECT r.*, u.token FROM raffle_draws r JOIN portal_users u ON u.id=r.user_id
            WHERE u.role='participant' ORDER BY r.id DESC LIMIT ? OFFSET ?
        """, (limit, offset)).fetchall()
        boxes = {row["window_id"]: row for row in db.execute("SELECT * FROM raffle_boxes").fetchall()}
        draw_stats = {row["window_id"]: row for row in db.execute(
            "SELECT window_id, COUNT(*) AS used, COALESCE(SUM(won), 0) AS won FROM raffle_draws GROUP BY window_id"
        ).fetchall()}
        pre_dates = _submission_dates_by_user(db.execute(
            "SELECT user_id, created_at, window_id FROM precondition_submissions"
        ).fetchall())
        over_dates = _submission_dates_by_user(db.execute(
            "SELECT user_id, created_at, window_id FROM overwork_submissions"
        ).fetchall())
    settings = get_portal_settings()
    windows = current_raffle_windows(settings)
    final_eligible = _final_eligible_users(pre_dates, over_dates, windows=windows[:-1])
    pool_rows = []
    for week in windows:
        box = boxes.get(week["id"])
        stats = draw_stats.get(week["id"])
        drawn_winners = int(stats["won"]) if stats else 0
        default_target = (len(final_eligible) + 1) // 2 if week.get("is_final") else RAFFLE_POOL_SIZE
        configured_target = settings["raffle_pool_targets"].get(week["id"])
        target_winners = int(box["winning_count"]) if box else int(configured_target if configured_target is not None else default_target)
        per_winner = 2 if week.get("is_final") else 1
        pool_rows.append({
            "window_id": week["id"], "is_final": bool(week.get("is_final")),
            "participant_count": box["participant_count"] if box else None,
            "winning_count": target_winners,
            "remaining": max(0, target_winners - drawn_winners) * per_winner,
            "used": int(stats["used"]) if stats else 0,
            "created_at": box["created_at"] if box else None,
            "has_custom_target": configured_target is not None,
        })
    return TEMPLATES.TemplateResponse(request, "admin.html", {
        "user": admin, "lang": language(request), "active": "raffle",
        "draw_records": draw_records, "pool_rows": pool_rows,
        "pagination": page_metadata(total, page),
        "raffle_weeks": {week["id"]: week for week in current_raffle_windows()},
        "redeem_result": request.session.pop("admin_redeem_result", None),
        "pool_notice": request.query_params.get("pool", ""),
        "draw_notice": request.session.pop("raffle_draw_notice", None),
    })


@app.post("/admin/raffle/draw/{draw_id}/delete")
async def admin_delete_raffle_draw(request: Request, draw_id: int):
    if not admin_user(request):
        return auth_redirect()
    form = await request.form()
    redirect_to = _safe_admin_redirect(form.get("next"), "/admin/raffle")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        deleted = db.execute("DELETE FROM raffle_draws WHERE id = ?", (draw_id,)).rowcount
    notice = "draw_deleted" if deleted else "draw_not_found"
    if redirect_to.startswith("/admin/participant/"):
        request.session["participant_admin_notice"] = notice
    else:
        request.session["raffle_draw_notice"] = notice
    return RedirectResponse(redirect_to, status_code=303)


@app.post("/admin/raffle/pool/reset")
async def admin_reset_raffle_pool(request: Request):
    if not admin_user(request):
        return auth_redirect()
    form = await request.form()
    window_id = str(form.get("window_id", "")).strip()
    settings = get_portal_settings()
    week = next((item for item in current_raffle_windows(settings) if item["id"] == window_id), None)
    if not week:
        return RedirectResponse("/admin/raffle?pool=invalid", status_code=303)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM raffle_tickets WHERE window_id = ?", (window_id,))
        db.execute("DELETE FROM raffle_boxes WHERE window_id = ?", (window_id,))
        settings.setdefault("raffle_pool_targets", {}).pop(window_id, None)
        db.execute(
            "INSERT INTO portal_settings(setting_key, setting_value) VALUES('admin_config', ?) "
            "ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value",
            (json.dumps(settings, ensure_ascii=False, separators=(",", ":")),),
        )
    return RedirectResponse("/admin/raffle?pool=reset", status_code=303)


@app.post("/admin/raffle/pool")
async def admin_update_raffle_pool(request: Request):
    admin = admin_user(request)
    if not admin:
        return auth_redirect()
    form = await request.form()
    window_id = str(form.get("window_id", "")).strip()
    try:
        remaining = int(str(form.get("remaining", "")).strip())
    except (TypeError, ValueError):
        return RedirectResponse("/admin/raffle?pool=invalid", status_code=303)
    settings = get_portal_settings()
    week = next((item for item in current_raffle_windows(settings) if item["id"] == window_id), None)
    if not week or remaining < 0 or remaining > 1000:
        return RedirectResponse("/admin/raffle?pool=invalid", status_code=303)
    per_winner = 2 if week.get("is_final") else 1
    if remaining % per_winner:
        return RedirectResponse("/admin/raffle?pool=invalid", status_code=303)

    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        box = db.execute("SELECT participant_count FROM raffle_boxes WHERE window_id=?", (window_id,)).fetchone()
        stats = db.execute(
            "SELECT COUNT(*) AS used, COALESCE(SUM(won), 0) AS won FROM raffle_draws WHERE window_id=?",
            (window_id,),
        ).fetchone()
        used, drawn_winners = int(stats["used"]), int(stats["won"])
        target_winners = drawn_winners + remaining // per_winner
        if box:
            max_remaining = max(0, int(box["participant_count"]) - used) * per_winner
            if remaining > max_remaining:
                return RedirectResponse("/admin/raffle?pool=too_many", status_code=303)
            ticket_rows = db.execute(
                "SELECT user_id FROM raffle_tickets WHERE window_id=? ORDER BY user_id", (window_id,)
            ).fetchall()
            drawn = {row["user_id"]: bool(row["won"]) for row in db.execute(
                "SELECT user_id, won FROM raffle_draws WHERE window_id=?", (window_id,)
            ).fetchall()}
            undrawn_ids = [row["user_id"] for row in ticket_rows if row["user_id"] not in drawn]
            needed_undrawn_winners = target_winners - drawn_winners
            if needed_undrawn_winners > len(undrawn_ids):
                return RedirectResponse("/admin/raffle?pool=too_many", status_code=303)
            selected = set(secrets.SystemRandom().sample(undrawn_ids, needed_undrawn_winners))
            for user_id in undrawn_ids:
                db.execute(
                    "UPDATE raffle_tickets SET won=? WHERE window_id=? AND user_id=?",
                    (int(user_id in selected), window_id, user_id),
                )
            db.execute("UPDATE raffle_boxes SET winning_count=? WHERE window_id=?", (target_winners, window_id))

        settings.setdefault("raffle_pool_targets", {})[window_id] = target_winners
        db.execute(
            "INSERT INTO portal_settings(setting_key, setting_value) VALUES('admin_config', ?) "
            "ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value",
            (json.dumps(settings, ensure_ascii=False, separators=(",", ":")),),
        )
    return RedirectResponse("/admin/raffle?pool=saved", status_code=303)


@app.post("/admin/raffle/redeem")
async def admin_redeem_raffle(request: Request):
    admin = admin_user(request)
    if not admin:
        return auth_redirect()
    form = await request.form()
    code = str(form.get("claim_code", "")).strip().upper()
    result = {"state": "invalid", "voucher_count": 0}
    if len(code) in {10, 16} and all(char in "0123456789ABCDEF" for char in code):
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            claim = db.execute(
                "SELECT claim_code, voucher_count, redeemed_at FROM raffle_claims WHERE claim_code = ?",
                (code,),
            ).fetchone()
            if claim:
                if claim["redeemed_at"]:
                    result = {"state": "already", "voucher_count": claim["voucher_count"]}
                else:
                    redeemed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    db.execute(
                        "UPDATE raffle_claims SET redeemed_at = ? WHERE claim_code = ? AND redeemed_at IS NULL",
                        (redeemed_at, claim["claim_code"]),
                    )
                    result = {"state": "success", "voucher_count": claim["voucher_count"]}
    request.session["admin_redeem_result"] = result
    return RedirectResponse("/admin/raffle", status_code=303)


@app.get("/health")
def health():
    return {"status": "ok"}
