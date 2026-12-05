"""SQLite persistence (async)."""

from __future__ import annotations

import json
import os
import time
import asyncio
import logging
from pathlib import Path

import aiosqlite

try:
    import libsql_client
except ImportError:
    libsql_client = None

log = logging.getLogger(__name__)


def _is_integrity_error(e: Exception) -> bool:
    """Check if an exception is a UNIQUE constraint violation.

    Works with both aiosqlite (local) and libsql_client (Turso).
    Turso raises KeyError('result') instead of aiosqlite.IntegrityError
    when a UNIQUE constraint is violated.
    """
    if isinstance(e, aiosqlite.IntegrityError):
        return True
    if isinstance(e, KeyError) and str(e) == "'result'":
        return True
    err_str = str(e).lower()
    if "unique constraint" in err_str or "constraint failed" in err_str:
        return True
    return False


from bot.settings import (
    ADMIN_IDS,
    CHOICES,
    OWNER_ID,
    GENERATION_CODE,
    canonical_choice_id,
    canonical_choice_ids,
    is_general_class_item,
    is_maba_class_item,
    legacy_id_map,
    resolve_highest_position_id,
)

CHOICES_MIGRATION_KEY = "choices_migration_2026_v1"
REMOVED_POSITION_DETAIL_IDS = frozenset({"d_warek3", "d_pr", "d_pfp"})
REMOVED_POSITION_IDS = frozenset({"warek3", "pr", "pfp", "citrayacharya", "taryacharya"})


def normalize_profile_choice_fields(
    profile: dict | None,
    *,
    strip_removed: bool = False,
) -> tuple[dict, bool]:
    """Normalisasi ID pilihan lama (`legacy_ids`) & bersihkan jabatan yang dihapus jika diminta."""
    if not isinstance(profile, dict):
        return {}, False
    out = dict(profile)
    changed = False

    def _norm_multi_or_str(key: str, choices_key: str, *, removed: frozenset[str] = frozenset()) -> None:
        nonlocal changed
        if key not in out:
            return
        raw = out[key]
        if isinstance(raw, list):
            new_list: list[str] = []
            for item in raw:
                s = str(item or "").strip()
                if not s:
                    continue
                if strip_removed and s in removed:
                    continue
                mapped = canonical_choice_id(choices_key, s)
                if strip_removed and mapped in removed:
                    continue
                if mapped not in new_list:
                    new_list.append(mapped)
            if new_list != raw:
                out[key] = new_list
                changed = True
        elif isinstance(raw, str):
            s = raw.strip()
            if not s:
                return
            if strip_removed and s in removed:
                out.pop(key, None)
                changed = True
                return
            mapped = canonical_choice_id(choices_key, s)
            if strip_removed and mapped in removed:
                out.pop(key, None)
                changed = True
                return
            if mapped != raw:
                out[key] = mapped
                changed = True

    _norm_multi_or_str("teaching_classes", "classes")
    _norm_multi_or_str("class_enrolled", "classes")
    _norm_multi_or_str("bem_position", "bem_positions")

    old_pd = out.get("position_detail")
    _norm_multi_or_str("position_detail", "position_details", removed=REMOVED_POSITION_DETAIL_IDS)
    pd_changed = out.get("position_detail") != old_pd

    for div_key in ("target_division_1", "target_division_2", "target_division_3", "accepted_division"):
        if div_key in out and out[div_key] is not None:
            raw_v = str(out[div_key]).strip()
            if not raw_v:
                continue
            if strip_removed and raw_v in REMOVED_POSITION_DETAIL_IDS:
                out.pop(div_key, None)
                changed = True
            else:
                mapped_v = canonical_choice_id("position_details", raw_v)
                if mapped_v != out[div_key]:
                    out[div_key] = mapped_v
                    changed = True

    if "position" in out and out["position"] is not None:
        raw_pos = str(out["position"]).strip()
        if raw_pos:
            mapped_pos = canonical_choice_id("positions", raw_pos)
            if mapped_pos == "karyacharya":
                mapped_pos = "mpps"
            if strip_removed and (raw_pos in REMOVED_POSITION_IDS or mapped_pos in REMOVED_POSITION_IDS or pd_changed):
                recomputed = resolve_highest_position_id(out.get("position_detail"))
                if recomputed:
                    if out["position"] != recomputed:
                        out["position"] = recomputed
                        changed = True
                elif raw_pos in REMOVED_POSITION_IDS or mapped_pos in REMOVED_POSITION_IDS:
                    out.pop("position", None)
                    changed = True
            elif mapped_pos != out["position"]:
                out["position"] = mapped_pos
                changed = True

    return out, changed

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "bot.db"


ROLE_OWNER = "owner"
ROLE_ADMIN = "admin"
ROLE_INTERNAL = "internal"
ROLE_STUDENT = "student"
ROLE_BEM = "bem"
ROLE_MABA = "maba"
ROLE_CHARYARTHI = "charyarthi"
ROLE_PURNA = "purna"
ROLE_PUBLIC = "public"

ROLES_ORDER = (ROLE_OWNER, ROLE_ADMIN, ROLE_INTERNAL, ROLE_BEM, ROLE_STUDENT, ROLE_PURNA, ROLE_MABA, ROLE_CHARYARTHI, ROLE_PUBLIC)


def _choice_position_code(choices_key: str, choice_id: str, width: int) -> str | None:
    for idx, item in enumerate(CHOICES.get(choices_key, []), start=1):
        if str(item.get("id")) == choice_id:
            return f"{idx:0{width}d}"
    return None


async def _start_order_code(
    conn: aiosqlite.Connection, telegram_id: int
) -> str | None:
    cur = await conn.execute(
        "SELECT created_at FROM users WHERE telegram_id = ?",
        (telegram_id,),
    )
    row = await cur.fetchone()
    if not row:
        return None
    created_at = row["created_at"]
    cur = await conn.execute(
        """
        SELECT COUNT(*) AS n
        FROM users
        WHERE created_at < ? OR (created_at = ? AND telegram_id <= ?)
        """,
        (created_at, created_at, telegram_id),
    )
    rank_row = await cur.fetchone()
    return f"{int(rank_row['n'] or 0):04d}"


async def _apply_generated_profile_fields(
    conn: aiosqlite.Connection,
    telegram_id: int,
    role: str,
    profile: dict,
) -> dict:
    out, _ = normalize_profile_choice_fields(profile, strip_removed=False)

    # Calc SKS: kelas otomatis dari jurusan + kelas manual + club/UKM.
    major_id = str(out.get("major") or "").strip()
    enrolled_class_ids: set[str] = set(canonical_choice_ids("classes", out.get("class_enrolled")))
    if role in (ROLE_STUDENT, ROLE_BEM):
        for item in CHOICES.get("classes", []):
            cid = str(item.get("id") or "").strip()
            if not cid:
                continue
            if is_maba_class_item(item):
                continue
            if is_general_class_item(item):
                if major_id:
                    enrolled_class_ids.add(cid)
                continue
            item_major = str(item.get("majors") or "").strip()
            if major_id and item_major == major_id:
                enrolled_class_ids.add(cid)

    sks_total = 0
    for item in CHOICES.get("classes", []):
        cid = str(item.get("id") or "").strip()
        if cid and (cid in enrolled_class_ids or any(str(leg) in enrolled_class_ids for leg in (item.get("legacy_ids") or []))):
            sks_total += int(item.get("sks", 0) or 0)

    enrolled_club_ids = set(canonical_choice_ids("clubs", out.get("club_enrolled")))
    for item in CHOICES.get("clubs", []):
        cid = str(item.get("id") or "").strip()
        if cid and cid in enrolled_club_ids:
            sks_total += int(item.get("sks", 0) or 0)

    accumulated = int(out.get("accumulated_sks", 0))
    out["total_sks"] = accumulated + sks_total

    if role not in (ROLE_STUDENT, ROLE_BEM, ROLE_PURNA):
        out.pop("student_id", None)
        return out

    if role == ROLE_PURNA:
        # Pertahankan NIM resmi lulusan (student_id) untuk arsip ijazah & transkrip
        return out

    faculty_id = str(out.get("faculty") or "").strip()
    if not faculty_id or not major_id:
        out.pop("student_id", None)
        return out

    faculty_code = _choice_position_code("faculties", faculty_id, 2)
    major_code = _choice_position_code("majors", major_id, 3)
    start_order_code = await _start_order_code(conn, telegram_id)
    if not faculty_code or not major_code or not start_order_code:
        out.pop("student_id", None)
        return out

    out["student_id"] = f"{faculty_code}{major_code}{GENERATION_CODE}{start_order_code}"
    return out


def _initial_role_for_telegram_id(tg_id: int) -> str:
    if OWNER_ID and tg_id == OWNER_ID:
        return ROLE_OWNER
    if tg_id in ADMIN_IDS:
        return ROLE_ADMIN
    return ROLE_PUBLIC


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    telegram_id INTEGER PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    last_name TEXT,
    language_code TEXT,
    is_premium INTEGER DEFAULT 0,
    is_bot INTEGER DEFAULT 0,
    raw_profile_json TEXT,
    role TEXT NOT NULL DEFAULT 'public',
    profile_json TEXT NOT NULL DEFAULT '{}',
    onboarding_step TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS profile_change_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id INTEGER NOT NULL,
    proposed_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL,
    decided_at REAL,
    decided_by INTEGER,
    moderator_prompt_text TEXT,
    FOREIGN KEY (telegram_id) REFERENCES users(telegram_id)
);

CREATE TABLE IF NOT EXISTS profile_request_mod_messages (
    request_id INTEGER NOT NULL,
    mod_chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    PRIMARY KEY (request_id, mod_chat_id),
    FOREIGN KEY (request_id) REFERENCES profile_change_requests(id)
);

CREATE TABLE IF NOT EXISTS agra_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_telegram_id INTEGER NOT NULL,
    actor_telegram_id INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    description TEXT NOT NULL,
    chat_id INTEGER,
    message_id INTEGER,
    created_at REAL NOT NULL,
    FOREIGN KEY (target_telegram_id) REFERENCES users(telegram_id)
);

CREATE TABLE IF NOT EXISTS attendance_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id TEXT NOT NULL,
    title TEXT,
    opened_by INTEGER NOT NULL,
    chat_id INTEGER,
    opened_at REAL NOT NULL,
    closed_at REAL,
    announce_message_id INTEGER,
    extra_data TEXT,
    FOREIGN KEY (opened_by) REFERENCES users(telegram_id)
);

CREATE TABLE IF NOT EXISTS attendance_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    telegram_id INTEGER NOT NULL,
    recorded_at REAL NOT NULL,
    UNIQUE(session_id, telegram_id),
    FOREIGN KEY (session_id) REFERENCES attendance_sessions(id),
    FOREIGN KEY (telegram_id) REFERENCES users(telegram_id)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_id INTEGER,
    action TEXT NOT NULL,
    detail TEXT,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agra_target ON agra_ledger(target_telegram_id);
CREATE INDEX IF NOT EXISTS idx_pending_profile ON profile_change_requests(status);
CREATE INDEX IF NOT EXISTS idx_attendance_session ON attendance_records(session_id);
CREATE INDEX IF NOT EXISTS idx_users_student_id ON users(json_extract(profile_json, '$.student_id'));

CREATE TABLE IF NOT EXISTS access_codes (
    code TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    used_by INTEGER,
    used_at REAL,
    target_role TEXT NOT NULL DEFAULT 'student'
);
CREATE INDEX IF NOT EXISTS idx_access_codes_used_by ON access_codes(used_by);

CREATE TABLE IF NOT EXISTS triggers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    keyword TEXT NOT NULL,
    actions_json TEXT NOT NULL,
    created_by INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS bot_chats (
    chat_id INTEGER PRIMARY KEY,
    type TEXT,
    title TEXT,
    is_active INTEGER DEFAULT 1,
    greeting_message TEXT,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS task_assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id TEXT NOT NULL,
    title TEXT NOT NULL,
    created_by INTEGER NOT NULL,
    created_at REAL NOT NULL,
    is_open INTEGER NOT NULL DEFAULT 1,
    FOREIGN KEY (created_by) REFERENCES users(telegram_id)
);

CREATE TABLE IF NOT EXISTS task_submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    student_id INTEGER NOT NULL,
    content TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'submitted',
    reject_reason TEXT,
    channel_message_id INTEGER,
    reviewed_by INTEGER,
    submitted_at REAL NOT NULL,
    reviewed_at REAL,
    UNIQUE(task_id, student_id),
    FOREIGN KEY (task_id) REFERENCES task_assignments(id),
    FOREIGN KEY (student_id) REFERENCES users(telegram_id)
);

CREATE INDEX IF NOT EXISTS idx_task_class ON task_assignments(class_id);
CREATE INDEX IF NOT EXISTS idx_task_sub ON task_submissions(task_id);

CREATE TABLE IF NOT EXISTS group_seen_users (
    chat_id INTEGER NOT NULL,
    telegram_id INTEGER NOT NULL,
    username TEXT,
    first_name TEXT,
    last_name TEXT,
    is_bot INTEGER NOT NULL DEFAULT 0,
    last_seen_at REAL NOT NULL,
    PRIMARY KEY (chat_id, telegram_id)
);

CREATE TABLE IF NOT EXISTS game_settings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_name TEXT NOT NULL,
    setting_name TEXT NOT NULL,
    data_json TEXT NOT NULL,
    UNIQUE(game_name, setting_name)
);

CREATE TABLE IF NOT EXISTS game_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    game_name TEXT NOT NULL,
    setting_name TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    state_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS group_game_permissions (
    chat_id INTEGER NOT NULL,
    game_name TEXT NOT NULL,
    is_allowed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, game_name)
);

CREATE TABLE IF NOT EXISTS menfess_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sender_id INTEGER NOT NULL,
    receiver_id INTEGER NOT NULL,
    message_text TEXT NOT NULL,
    gift_agra INTEGER DEFAULT 0,
    created_at REAL NOT NULL,
    FOREIGN KEY (sender_id) REFERENCES users(telegram_id),
    FOREIGN KEY (receiver_id) REFERENCES users(telegram_id)
);

CREATE INDEX IF NOT EXISTS idx_menfess_sender ON menfess_history(sender_id);
CREATE INDEX IF NOT EXISTS idx_menfess_receiver ON menfess_history(receiver_id);

CREATE TABLE IF NOT EXISTS manosraya_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sender_id INTEGER NOT NULL,
    message_text TEXT NOT NULL,
    created_at REAL NOT NULL,
    FOREIGN KEY (sender_id) REFERENCES users(telegram_id)
);
CREATE INDEX IF NOT EXISTS idx_manosraya_sender ON manosraya_history(sender_id);

CREATE TABLE IF NOT EXISTS promo_verifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    link TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    promo_type TEXT NOT NULL DEFAULT 'lpm',
    created_at REAL NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(telegram_id)
);

CREATE TABLE IF NOT EXISTS linked_accounts (
    main_user_id INTEGER NOT NULL,
    promo_user_id INTEGER NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (main_user_id, promo_user_id),
    FOREIGN KEY (main_user_id) REFERENCES users(telegram_id)
);

CREATE TABLE IF NOT EXISTS bot_settings (
    setting_key TEXT PRIMARY KEY,
    setting_value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS userbot_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL,
    action TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    result TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS user_chat_stats (
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    message_count INTEGER NOT NULL DEFAULT 0,
    last_active_at REAL NOT NULL,
    PRIMARY KEY (user_id, chat_id)
);

CREATE TABLE IF NOT EXISTS broadcast_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_text TEXT NOT NULL,
    target_users_json TEXT NOT NULL,
    processed_users_json TEXT NOT NULL DEFAULT '[]',
    reporter_id INTEGER,
    status TEXT DEFAULT 'pending'
);

CREATE TABLE IF NOT EXISTS charyarthi_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    division_id TEXT NOT NULL,
    question_order INTEGER NOT NULL,
    question_text TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS charyarthi_answers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id INTEGER NOT NULL,
    division_id TEXT NOT NULL,
    question_id INTEGER NOT NULL,
    answer_text TEXT NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE (telegram_id, division_id, question_id)
);

CREATE INDEX IF NOT EXISTS idx_users_username_lower ON users(lower(username));
CREATE INDEX IF NOT EXISTS idx_group_seen_username_lower ON group_seen_users(lower(username));
CREATE INDEX IF NOT EXISTS idx_group_seen_chat_bot ON group_seen_users(chat_id, is_bot, last_seen_at);
CREATE INDEX IF NOT EXISTS idx_promo_status ON promo_verifications(status);
CREATE INDEX IF NOT EXISTS idx_promo_link ON promo_verifications(link);
CREATE INDEX IF NOT EXISTS idx_promo_user_status ON promo_verifications(user_id, status);
CREATE INDEX IF NOT EXISTS idx_userbot_requests_status ON userbot_requests(status);
CREATE INDEX IF NOT EXISTS idx_broadcast_jobs_status ON broadcast_jobs(status, id);
CREATE INDEX IF NOT EXISTS idx_attendance_sessions_class_closed ON attendance_sessions(class_id, closed_at);
CREATE INDEX IF NOT EXISTS idx_attendance_sessions_closed_opened ON attendance_sessions(closed_at, opened_at);
CREATE INDEX IF NOT EXISTS idx_attendance_sessions_opened_by ON attendance_sessions(opened_by);
CREATE INDEX IF NOT EXISTS idx_attendance_records_user ON attendance_records(telegram_id);
CREATE INDEX IF NOT EXISTS idx_task_open ON task_assignments(is_open, created_at);
CREATE INDEX IF NOT EXISTS idx_game_sessions_active ON game_sessions(chat_id, is_active);
CREATE INDEX IF NOT EXISTS idx_audit_log_actor ON audit_log(actor_id);
CREATE INDEX IF NOT EXISTS idx_linked_accounts_promo ON linked_accounts(promo_user_id);
CREATE INDEX IF NOT EXISTS idx_bot_chats_active_type ON bot_chats(is_active, type);
CREATE INDEX IF NOT EXISTS idx_charyarthi_q_div_order ON charyarthi_questions(division_id, question_order);
CREATE INDEX IF NOT EXISTS idx_agra_actor ON agra_ledger(actor_telegram_id);
CREATE INDEX IF NOT EXISTS idx_users_role ON users(role);

CREATE TABLE IF NOT EXISTS graduation_records (
    nim TEXT PRIMARY KEY,
    nama TEXT NOT NULL,
    generasi TEXT NOT NULL,
    data_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_grad_records_nama ON graduation_records(nama);
CREATE INDEX IF NOT EXISTS idx_grad_records_gen ON graduation_records(generasi);

CREATE TABLE IF NOT EXISTS pfp_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    channel_id TEXT NOT NULL,
    first_msg_id INTEGER NOT NULL,
    last_msg_id INTEGER NOT NULL,
    forwarded_count INTEGER NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pfp_logs_created_at ON pfp_logs(created_at);
CREATE INDEX IF NOT EXISTS idx_pfp_logs_user_date ON pfp_logs(user_id, created_at);

CREATE TABLE IF NOT EXISTS warkat_codes (
    code TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    created_by INTEGER NOT NULL,
    expires_charya REAL NOT NULL,
    created_gen INTEGER NOT NULL DEFAULT 1,
    max_generasi INTEGER NOT NULL,
    used_by INTEGER,
    used_at REAL,
    chosen_track TEXT,
    charya_div_1 TEXT,
    charya_div_2 TEXT,
    charya_div_3 TEXT
);
CREATE INDEX IF NOT EXISTS idx_warkat_used_by ON warkat_codes(used_by);
CREATE INDEX IF NOT EXISTS idx_warkat_created_at ON warkat_codes(created_at);
"""

class AiosqliteRowMock:
    def __init__(self, libsql_row, columns):
        self._row = libsql_row
        self._keys = columns

    def keys(self):
        return self._keys

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                idx = self._keys.index(key)
                return self._row[idx]
            except ValueError:
                raise KeyError(key)
        return self._row[key]
        
    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def __iter__(self):
        return iter(self._keys)

class AiosqliteCursorMock:
    def __init__(self, result_set):
        self.rs = result_set
        self._idx = 0
        self.lastrowid = getattr(result_set, 'last_insert_rowid', None)
        affected = getattr(result_set, 'rows_affected', getattr(result_set, 'affected_rows', None))
        if affected is None and self.lastrowid is not None and self.lastrowid > 0:
            affected = 1
        self.rowcount = affected if affected is not None else 0

    async def fetchone(self):
        if self._idx < len(self.rs.rows):
            row = self.rs.rows[self._idx]
            self._idx += 1
            return AiosqliteRowMock(row, self.rs.columns)
        return None

    async def fetchall(self):
        rows = []
        while self._idx < len(self.rs.rows):
            rows.append(AiosqliteRowMock(self.rs.rows[self._idx], self.rs.columns))
            self._idx += 1
        return rows

def _is_transient_db_error(e: Exception) -> bool:
    if isinstance(e, (ConnectionError, OSError, asyncio.TimeoutError)):
        return True
    mod = getattr(type(e), "__module__", "")
    if "aiohttp" in mod or "libsql" in mod:
        return True
    msg = str(e).lower()
    if any(k in msg for k in ("connection", "disconnected", "reset", "closed", "timeout", "broken pipe", "handshake")):
        return True
    return False

class AiosqliteConnectionMock:
    def __init__(self, client, url: str | None = None, auth_token: str | None = None):
        self.client = client
        self.url = url
        self.auth_token = auth_token
        self.row_factory = None

    async def _recreate_client(self):
        if self.url and self.auth_token and libsql_client:
            try:
                await self.client.close()
            except Exception:
                pass
            self.client = libsql_client.create_client(url=self.url, auth_token=self.auth_token)

    async def execute(self, sql, parameters=()):
        params = list(parameters) if parameters else []
        for attempt in range(3):
            try:
                rs = await self.client.execute(sql, params)
                return AiosqliteCursorMock(rs)
            except Exception as e:
                if _is_transient_db_error(e) and attempt < 2:
                    log.warning("Transient Turso error on execute (attempt %d/3): %s", attempt + 1, e)
                    if attempt == 1 and self.url:
                        await self._recreate_client()
                    await asyncio.sleep(0.3 * (attempt + 1))
                    continue
                raise

    async def executemany(self, sql, parameters_seq):
        if hasattr(self.client, "batch"):
            from libsql_client import Statement
            stmts = [Statement(sql, list(p)) for p in parameters_seq]
            for attempt in range(3):
                try:
                    await self.client.batch(stmts)
                    return
                except Exception as e:
                    if _is_transient_db_error(e) and attempt < 2:
                        log.warning("Transient Turso error on executemany (attempt %d/3): %s", attempt + 1, e)
                        if attempt == 1 and self.url:
                            await self._recreate_client()
                        await asyncio.sleep(0.3 * (attempt + 1))
                        continue
                    raise
        else:
            for p in parameters_seq:
                await self.execute(sql, p)

    async def executescript(self, sql_script):
        # Hindari memecah titik koma di dalam string literal.
        # SQLite membolehkan mengeksekusi banyak statement dalam satu execute di bbrp driver.
        try:
            statements = [s.strip() for s in sql_script.split(";") if s.strip()]
                
            if hasattr(self.client, "batch"):
                for attempt in range(3):
                    try:
                        await self.client.batch(statements)
                        return
                    except Exception as e:
                        if _is_transient_db_error(e) and attempt < 2:
                            log.warning("Transient Turso error on executescript batch (attempt %d/3): %s", attempt + 1, e)
                            if attempt == 1 and self.url:
                                await self._recreate_client()
                            await asyncio.sleep(0.3 * (attempt + 1))
                            continue
                        raise
            else:
                for s in statements:
                    if s:
                        await self.execute(s)
        except Exception as e:
            log.error("executescript error: %s", e)
            raise e

    async def commit(self):
        pass

    async def close(self):
        await self.client.close()


class Database:
    def __init__(self, path: Path = DB_PATH) -> None:
        self.path = path

    async def connect(self) -> aiosqlite.Connection:
        turso_url = os.environ.get("TURSO_DB_URL")
        turso_token = os.environ.get("TURSO_AUTH_TOKEN")
        
        if turso_url and turso_token and libsql_client:
            client = libsql_client.create_client(url=turso_url, auth_token=turso_token)
            conn = AiosqliteConnectionMock(client, url=turso_url, auth_token=turso_token)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = await aiosqlite.connect(self.path)
            conn.row_factory = aiosqlite.Row
            
        await conn.executescript(SCHEMA)
        try:
            await conn.execute("ALTER TABLE attendance_sessions ADD COLUMN extra_data TEXT")
        except Exception:
            pass
        
        if not hasattr(conn, "client"):  # Not Turso
            tagall_path = self.path.parent / "tagall.db"
            if tagall_path.exists():
                try:
                    safe_path = str(tagall_path).replace("'", "''")
                    await conn.execute(f"ATTACH DATABASE '{safe_path}' AS tagall")
                    await conn.execute("INSERT OR IGNORE INTO group_seen_users SELECT * FROM tagall.group_seen_users")
                    await conn.execute("DETACH DATABASE tagall")
                    tagall_path.rename(tagall_path.parent / "tagall.db.bak")
                except Exception:
                    pass
        migrations = [
            ("attendance_sessions", "announce_message_id", "ALTER TABLE attendance_sessions ADD COLUMN announce_message_id INTEGER"),
            ("profile_change_requests", "moderator_prompt_text", "ALTER TABLE profile_change_requests ADD COLUMN moderator_prompt_text TEXT"),
            ("attendance_records", "status", "ALTER TABLE attendance_records ADD COLUMN status TEXT NOT NULL DEFAULT 'hadir'"),
            ("access_codes", "target_role", "ALTER TABLE access_codes ADD COLUMN target_role TEXT NOT NULL DEFAULT 'student'"),
            ("promo_verifications", "promo_type", "ALTER TABLE promo_verifications ADD COLUMN promo_type TEXT NOT NULL DEFAULT 'lpm'"),
            ("bot_chats", "greeting_message", "ALTER TABLE bot_chats ADD COLUMN greeting_message TEXT"),
            ("manosraya_history", "id", "CREATE TABLE IF NOT EXISTS manosraya_history (id INTEGER PRIMARY KEY AUTOINCREMENT, sender_id INTEGER NOT NULL, message_text TEXT NOT NULL, created_at REAL NOT NULL, FOREIGN KEY (sender_id) REFERENCES users(telegram_id))"),
            ("charyarthi_questions", "id", "CREATE TABLE IF NOT EXISTS charyarthi_questions (id INTEGER PRIMARY KEY AUTOINCREMENT, division_id TEXT NOT NULL, question_order INTEGER NOT NULL, question_text TEXT NOT NULL, created_at REAL NOT NULL)"),
            ("charyarthi_answers", "id", "CREATE TABLE IF NOT EXISTS charyarthi_answers (id INTEGER PRIMARY KEY AUTOINCREMENT, telegram_id INTEGER NOT NULL, division_id TEXT NOT NULL, question_id INTEGER NOT NULL, answer_text TEXT NOT NULL, updated_at REAL NOT NULL, UNIQUE (telegram_id, division_id, question_id))"),
            ("graduation_records", "nim", "CREATE TABLE IF NOT EXISTS graduation_records (nim TEXT PRIMARY KEY, nama TEXT NOT NULL, generasi TEXT NOT NULL, data_json TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL)"),
            ("pfp_logs", "id", "CREATE TABLE IF NOT EXISTS pfp_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, channel_id TEXT NOT NULL, first_msg_id INTEGER NOT NULL, last_msg_id INTEGER NOT NULL, forwarded_count INTEGER NOT NULL, created_at REAL NOT NULL)"),
            ("warkat_codes", "code", "CREATE TABLE IF NOT EXISTS warkat_codes (code TEXT PRIMARY KEY, created_at REAL NOT NULL, created_by INTEGER NOT NULL, expires_charya REAL NOT NULL, created_gen INTEGER NOT NULL DEFAULT 1, max_generasi INTEGER NOT NULL, used_by INTEGER, used_at REAL, chosen_track TEXT, charya_div_1 TEXT, charya_div_2 TEXT, charya_div_3 TEXT)"),
        ]
        for tbl, col, sql in migrations:
            try:
                cur = await conn.execute(f"PRAGMA table_info({tbl})")
                cols = {str(r[1]) for r in await cur.fetchall()}
                if col not in cols:
                    await conn.execute(sql)
            except Exception:
                try:
                    await conn.execute(sql)
                except Exception:
                    pass
            
        try:
            await conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_triggers_keyword ON triggers(keyword)")
        except Exception:
            pass

        try:
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_users_created_at ON users(created_at, telegram_id)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_pcr_telegram_id ON profile_change_requests(telegram_id)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_task_sub_student ON task_submissions(student_id)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_grad_records_nama ON graduation_records(nama)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_grad_records_gen ON graduation_records(generasi)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_users_role ON users(role)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_pfp_logs_created_at ON pfp_logs(created_at)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_pfp_logs_user_date ON pfp_logs(user_id, created_at)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_warkat_used_by ON warkat_codes(used_by)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_warkat_created_at ON warkat_codes(created_at)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_access_codes_used_by ON access_codes(used_by)")
        except Exception:
            pass
            
        try:
            await self.ensure_choices_migrated(conn)
        except Exception as e:
            log.warning("Choices DB migration skipped/failed on connect: %s", e)

        await conn.commit()
        return conn

    async def ensure_choices_migrated(
        self,
        conn: aiosqlite.Connection,
        *,
        force: bool = False,
    ) -> dict[str, int] | None:
        """Jalankan migrasi ID choices (sekali saja per DB; dicek lewat 1 PK lookup di `bot_settings`)."""
        if not force:
            cur = await conn.execute(
                "SELECT setting_value FROM bot_settings WHERE setting_key = ?",
                (CHOICES_MIGRATION_KEY,),
            )
            row = await cur.fetchone()
            if row and str(row[0]) == "done":
                return None

        stats = {
            "users_updated": 0,
            "requests_updated": 0,
            "attendance_sessions_updated": 0,
            "task_assignments_updated": 0,
            "charyarthi_questions_updated": 0,
            "charyarthi_answers_updated": 0,
            "warkat_codes_updated": 0,
        }
        now = time.time()

        # 1. Users profile_json
        cur_u = await conn.execute("SELECT telegram_id, role, profile_json FROM users")
        for r in await cur_u.fetchall():
            uid = int(r[0])
            role = str(r[1] or ROLE_PUBLIC)
            raw_json = r[2] or "{}"
            try:
                prof = json.loads(raw_json)
            except Exception:
                continue
            new_prof, changed = normalize_profile_choice_fields(prof, strip_removed=True)
            if changed:
                new_prof = await _apply_generated_profile_fields(conn, uid, role, new_prof)
                await conn.execute(
                    "UPDATE users SET profile_json = ?, updated_at = ? WHERE telegram_id = ?",
                    (json.dumps(new_prof, ensure_ascii=False), now, uid),
                )
                stats["users_updated"] += 1

        # 2. profile_change_requests proposed_json
        cur_pr = await conn.execute("SELECT id, proposed_json FROM profile_change_requests")
        for r in await cur_pr.fetchall():
            rid = int(r[0])
            try:
                prop = json.loads(r[1] or "{}")
            except Exception:
                continue
            new_prop, changed = normalize_profile_choice_fields(prop, strip_removed=True)
            if changed:
                await conn.execute(
                    "UPDATE profile_change_requests SET proposed_json = ? WHERE id = ?",
                    (json.dumps(new_prop, ensure_ascii=False), rid),
                )
                stats["requests_updated"] += 1

        # 3. Classes IDs in attendance_sessions & task_assignments
        class_map = legacy_id_map("classes") or {"kdo": "kod"}
        for old_id, new_id in class_map.items():
            c1 = await conn.execute(
                "UPDATE attendance_sessions SET class_id = ? WHERE class_id = ?",
                (new_id, old_id),
            )
            stats["attendance_sessions_updated"] += self._rowcount(c1)
            c2 = await conn.execute(
                "UPDATE task_assignments SET class_id = ? WHERE class_id = ?",
                (new_id, old_id),
            )
            stats["task_assignments_updated"] += self._rowcount(c2)

        # 4. Charyarthi questions & answers (cleanup removed divisions + remap legacy IDs)
        if REMOVED_POSITION_DETAIL_IDS:
            placeholders = ",".join("?" for _ in REMOVED_POSITION_DETAIL_IDS)
            removed_args = tuple(sorted(REMOVED_POSITION_DETAIL_IDS))
            c_q = await conn.execute(
                f"DELETE FROM charyarthi_questions WHERE division_id IN ({placeholders})",
                removed_args,
            )
            stats["charyarthi_questions_updated"] += self._rowcount(c_q)
            c_a = await conn.execute(
                f"DELETE FROM charyarthi_answers WHERE division_id IN ({placeholders})",
                removed_args,
            )
            stats["charyarthi_answers_updated"] += self._rowcount(c_a)

        div_map = legacy_id_map("position_details")
        for old_id, new_id in div_map.items():
            c_qm = await conn.execute(
                "UPDATE charyarthi_questions SET division_id = ? WHERE division_id = ?",
                (new_id, old_id),
            )
            stats["charyarthi_questions_updated"] += self._rowcount(c_qm)
            try:
                c_am = await conn.execute(
                    "UPDATE charyarthi_answers SET division_id = ? WHERE division_id = ?",
                    (new_id, old_id),
                )
                stats["charyarthi_answers_updated"] += self._rowcount(c_am)
            except Exception:
                await conn.execute(
                    "DELETE FROM charyarthi_answers WHERE division_id = ?",
                    (old_id,),
                )

        # 5. warkat_codes
        for col in ("charya_div_1", "charya_div_2", "charya_div_3"):
            if REMOVED_POSITION_DETAIL_IDS:
                placeholders = ",".join("?" for _ in REMOVED_POSITION_DETAIL_IDS)
                c_w = await conn.execute(
                    f"UPDATE warkat_codes SET {col} = NULL WHERE {col} IN ({placeholders})",
                    tuple(sorted(REMOVED_POSITION_DETAIL_IDS)),
                )
                stats["warkat_codes_updated"] += self._rowcount(c_w)
            for old_id, new_id in div_map.items():
                c_wm = await conn.execute(
                    f"UPDATE warkat_codes SET {col} = ? WHERE {col} = ?",
                    (new_id, old_id),
                )
                stats["warkat_codes_updated"] += self._rowcount(c_wm)

        if REMOVED_POSITION_DETAIL_IDS:
            removed_setting_keys = tuple(f"charyarthi_div_{did}" for did in sorted(REMOVED_POSITION_DETAIL_IDS))
            placeholders = ",".join("?" for _ in removed_setting_keys)
            c_bs = await conn.execute(
                f"DELETE FROM bot_settings WHERE setting_key IN ({placeholders})",
                removed_setting_keys,
            )
            stats["bot_settings_cleaned"] = self._rowcount(c_bs)

        await conn.execute(
            "INSERT OR REPLACE INTO bot_settings (setting_key, setting_value) VALUES (?, ?)",
            (CHOICES_MIGRATION_KEY, "done"),
        )
        await conn.commit()
        log.info("Choices DB migration completed: %s", stats)
        return stats

    async def _clear_stale_username(
        self,
        conn: aiosqlite.Connection,
        telegram_id: int,
        username: str | None,
        *,
        now: float | None = None,
        clear_users: bool = True,
        clear_group_seen: bool = False,
    ) -> int:
        """Clear stale username on other telegram_id rows when a user holds it."""
        clean_un = (username or "").strip().lstrip("@").lower()
        if not clean_un:
            return 0
        cleared = 0
        if clear_users:
            ts = now if now is not None else time.time()
            cur = await conn.execute(
                "UPDATE users SET username = NULL, updated_at = ? WHERE lower(username) = ? AND telegram_id != ?",
                (ts, clean_un, telegram_id),
            )
            cleared += self._rowcount(cur)
        if clear_group_seen:
            cur_gs = await conn.execute(
                "UPDATE group_seen_users SET username = NULL WHERE lower(username) = ? AND telegram_id != ?",
                (clean_un, telegram_id),
            )
            cleared += self._rowcount(cur_gs)
        return cleared

    async def resolve_usernames_via_ipc(
        self,
        conn: aiosqlite.Connection,
        usernames: list[str],
        *,
        max_wait_seconds: float = 5.0,
        poll_interval: float = 0.5,
    ) -> dict[str, int]:
        """Resolve @usernames globally via userbot IPC (userbot_requests)."""
        cleaned = list(
            dict.fromkeys(
                u.strip().lstrip("@").lower()
                for u in usernames
                if u and u.strip().lstrip("@")
            )
        )
        if not cleaned:
            return {}
        try:
            req_id = await self.create_userbot_request(
                conn, "0", "RESOLVE:" + ",".join(cleaned)
            )
            steps = max(1, int(max_wait_seconds / poll_interval))
            for _ in range(steps):
                await asyncio.sleep(poll_interval)
                req_row = await self.get_userbot_request(conn, req_id)
                if not req_row:
                    continue
                status = req_row["status"]
                if status == "DONE":
                    raw = req_row["result"] or "{}"
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        return {
                            str(k).lower().lstrip("@"): int(v)
                            for k, v in parsed.items()
                            if v is not None
                        }
                    return {}
                if status == "ERROR":
                    return {}
        except Exception as e:
            log.warning("Gagal query IPC userbot saat resolve %s: %s", cleaned, e)
        return {}

    async def upsert_user_from_telegram(
        self,
        conn: aiosqlite.Connection,
        *,
        telegram_id: int,
        username: str | None,
        first_name: str | None,
        last_name: str | None,
        language_code: str | None,
        is_premium: bool,
        is_bot: bool,
        raw_profile: dict,
    ) -> None:
        now = time.time()
        cur = await conn.execute(
            "SELECT role FROM users WHERE telegram_id = ?", (telegram_id,)
        )
        row = await cur.fetchone()
        role = row["role"] if row else _initial_role_for_telegram_id(telegram_id)
        raw_json = json.dumps(raw_profile, ensure_ascii=False)
        if row:
            await conn.execute(
                """
                UPDATE users SET
                    username = ?, first_name = ?, last_name = ?,
                    language_code = ?, is_premium = ?, is_bot = ?,
                    raw_profile_json = ?, updated_at = ?
                WHERE telegram_id = ?
                """,
                (
                    username,
                    first_name,
                    last_name,
                    language_code,
                    1 if is_premium else 0,
                    1 if is_bot else 0,
                    raw_json,
                    now,
                    telegram_id,
                ),
            )
        else:
            await conn.execute(
                """
                INSERT INTO users (
                    telegram_id, username, first_name, last_name, language_code,
                    is_premium, is_bot, raw_profile_json, role, profile_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', ?, ?)
                """,
                (
                    telegram_id,
                    username,
                    first_name,
                    last_name,
                    language_code,
                    1 if is_premium else 0,
                    1 if is_bot else 0,
                    raw_json,
                    role,
                    now,
                    now,
                ),
            )
        if username:
            await self._clear_stale_username(
                conn,
                telegram_id,
                username,
                now=now,
                clear_users=True,
                clear_group_seen=True,
            )
        await conn.commit()

    async def sync_user_basic_info(
        self,
        conn: aiosqlite.Connection,
        telegram_id: int,
        username: str | None,
        first_name: str | None,
        last_name: str | None,
    ) -> None:
        now = time.time()
        cur = await conn.execute(
            "SELECT username, first_name, last_name FROM users WHERE telegram_id = ?",
            (telegram_id,)
        )
        row = await cur.fetchone()
        if not row:
            if username:
                cleared = await self._clear_stale_username(
                    conn,
                    telegram_id,
                    username,
                    now=now,
                    clear_users=True,
                    clear_group_seen=False,
                )
                if cleared > 0:
                    await self._clear_stale_username(
                        conn,
                        telegram_id,
                        username,
                        now=now,
                        clear_users=False,
                        clear_group_seen=True,
                    )
                    await conn.commit()
            return

        username_changed = (row["username"] or "").lower() != (username or "").lower()
        info_changed = (
            row["username"] != username
            or row["first_name"] != first_name
            or row["last_name"] != last_name
        )
        cleared = 0
        if username:
            cleared = await self._clear_stale_username(
                conn,
                telegram_id,
                username,
                now=now,
                clear_users=True,
                clear_group_seen=username_changed,
            )
            if cleared > 0 and not username_changed:
                await self._clear_stale_username(
                    conn,
                    telegram_id,
                    username,
                    now=now,
                    clear_users=False,
                    clear_group_seen=True,
                )
        if info_changed:
            await conn.execute(
                "UPDATE users SET username = ?, first_name = ?, last_name = ?, updated_at = ? WHERE telegram_id = ?",
                (username, first_name, last_name, now, telegram_id)
            )
        if info_changed or cleared > 0:
            await conn.commit()

    async def get_user(self, conn: aiosqlite.Connection, telegram_id: int) -> aiosqlite.Row | None:
        cur = await conn.execute(
            "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
        )
        row = await cur.fetchone()
        return row

    async def get_profile_dict(self, conn: aiosqlite.Connection, telegram_id: int) -> dict:
        row = await self.get_user(conn, telegram_id)
        if not row:
            return {}
        return json.loads(row["profile_json"] or "{}")

    async def set_profile_partial(
        self, conn: aiosqlite.Connection, telegram_id: int, updates: dict
    ) -> None:
        current = await self.get_profile_dict(conn, telegram_id)
        current.update(updates)
        row = await self.get_user(conn, telegram_id)
        role = row["role"] if row else ROLE_STUDENT
        current = await _apply_generated_profile_fields(
            conn, telegram_id, role, current
        )
        now = time.time()
        await conn.execute(
            "UPDATE users SET profile_json = ?, updated_at = ? WHERE telegram_id = ?",
            (json.dumps(current, ensure_ascii=False), now, telegram_id),
        )
        await conn.commit()

    async def remove_profile_keys(
        self, conn: aiosqlite.Connection, telegram_id: int, keys: list[str]
    ) -> None:
        if not keys:
            return
        current = await self.get_profile_dict(conn, telegram_id)
        for k in keys:
            current.pop(k, None)
        row = await self.get_user(conn, telegram_id)
        role = row["role"] if row else ROLE_STUDENT
        current = await _apply_generated_profile_fields(
            conn, telegram_id, role, current
        )
        now = time.time()
        await conn.execute(
            "UPDATE users SET profile_json = ?, updated_at = ? WHERE telegram_id = ?",
            (json.dumps(current, ensure_ascii=False), now, telegram_id),
        )
        await conn.commit()

    async def set_onboarding_step(
        self, conn: aiosqlite.Connection, telegram_id: int, step: str | None
    ) -> None:
        now = time.time()
        await conn.execute(
            "UPDATE users SET onboarding_step = ?, updated_at = ? WHERE telegram_id = ?",
            (step, now, telegram_id),
        )
        await conn.commit()

    async def set_role(
        self, conn: aiosqlite.Connection, telegram_id: int, role: str
    ) -> None:
        cur = await conn.execute("SELECT role FROM users WHERE telegram_id = ?", (telegram_id,))
        row = await cur.fetchone()
        old_role = row["role"] if row else ROLE_PUBLIC
        
        current = await self.get_profile_dict(conn, telegram_id)
        
        if old_role != ROLE_PURNA and role == ROLE_PURNA:
            current["accumulated_sks"] = current.get("total_sks", 0)
            current.pop("major", None)
            current.pop("class_enrolled", None)
            current.pop("club_enrolled", None)
            # student_id (NIM) sengaja dipertahankan sebagai arsip identitas alumni permanen
        current = await _apply_generated_profile_fields(
            conn, telegram_id, role, current
        )
        from bot.handlers.common import missing_required_fields
        if missing_required_fields(current, role):
            current.pop("__lengkapi_done", None)
        now = time.time()
        await conn.execute(
            "UPDATE users SET role = ?, profile_json = ?, updated_at = ? WHERE telegram_id = ?",
            (role, json.dumps(current, ensure_ascii=False), now, telegram_id),
        )
        await conn.commit()

    async def mass_set_role_purna(
        self, conn: aiosqlite.Connection, actor_id: int, target_type: str = "all"
    ) -> tuple[int, dict[str, int], list[dict]]:
        """
        Meluluskan seluruh mahasiswa aktif ke ROLE_PURNA secara massal (Tutup Generasi).
        - Membekukan SKS aktif ke accumulated_sks.
        - Mempertahankan NIM resmi (student_id) untuk akses ijazah & transkrip.
        - Menghapus kelas dan UKM aktif.
        - Mencatat audit log untuk setiap perubahan.
        """
        tt = (target_type or "all").lower().strip()
        if tt in ("student", "shishya", "students", "shishyas"):
            target_roles = (ROLE_STUDENT,)
        elif tt in ("bem",):
            target_roles = (ROLE_BEM,)
        else:
            target_roles = (ROLE_STUDENT, ROLE_BEM)

        placeholders = ",".join("?" for _ in target_roles)
        cur = await conn.execute(
            f"SELECT telegram_id, role, username, first_name, last_name, profile_json "
            f"FROM users WHERE role IN ({placeholders}) ORDER BY telegram_id ASC",
            target_roles,
        )
        rows = await cur.fetchall()
        if not rows:
            return 0, {}, []

        counts: dict[str, int] = {}
        processed: list[dict] = []

        for row in rows:
            tid = row["telegram_id"]
            old_role = row["role"]
            prof = json.loads(row["profile_json"] or "{}")
            full_name = (
                prof.get("full_name")
                or f"{row['first_name'] or ''} {row['last_name'] or ''}".strip()
                or (f"@{row['username']}" if row["username"] else str(tid))
            )
            nim = prof.get("student_id") or "-"

            await self.set_role(conn, tid, ROLE_PURNA)
            await self.add_audit(conn, actor_id, "mass_set_role_purna", f"{tid}:{old_role}->purna")

            counts[old_role] = counts.get(old_role, 0) + 1
            processed.append({
                "telegram_id": tid,
                "full_name": full_name,
                "username": row["username"],
                "old_role": old_role,
                "nim": nim,
            })

        if processed:
            try:
                cur_gen = int(await self.get_setting(conn, "current_generasi", "1"))
                await self.set_setting(conn, "current_generasi", str(cur_gen + 1))
            except Exception:
                pass

        return len(processed), counts, processed

    async def list_pending_profile_requests(
        self, conn: aiosqlite.Connection
    ) -> list[aiosqlite.Row]:
        cur = await conn.execute(
            """
            SELECT * FROM profile_change_requests
            WHERE status = 'pending' ORDER BY id ASC
            """
        )
        return await cur.fetchall()

    async def add_profile_request(
        self, conn: aiosqlite.Connection, telegram_id: int, proposed: dict
    ) -> int:
        now = time.time()
        cur = await conn.execute(
            """
            INSERT INTO profile_change_requests (telegram_id, proposed_json, status, created_at)
            VALUES (?, ?, 'pending', ?)
            """,
            (telegram_id, json.dumps(proposed, ensure_ascii=False), now),
        )
        await conn.commit()
        return cur.lastrowid

    async def set_profile_request_moderator_prompt(
        self, conn: aiosqlite.Connection, request_id: int, text: str
    ) -> None:
        await conn.execute(
            """
            UPDATE profile_change_requests
            SET moderator_prompt_text = ?
            WHERE id = ?
            """,
            (text, request_id),
        )
        await conn.commit()

    async def register_profile_request_mod_message(
        self,
        conn: aiosqlite.Connection,
        request_id: int,
        mod_chat_id: int,
        message_id: int,
    ) -> None:
        await conn.execute(
            """
            INSERT OR REPLACE INTO profile_request_mod_messages
            (request_id, mod_chat_id, message_id)
            VALUES (?, ?, ?)
            """,
            (request_id, mod_chat_id, message_id),
        )
        await conn.commit()

    async def list_profile_request_mod_messages(
        self, conn: aiosqlite.Connection, request_id: int
    ) -> list[aiosqlite.Row]:
        cur = await conn.execute(
            """
            SELECT mod_chat_id, message_id
            FROM profile_request_mod_messages
            WHERE request_id = ?
            """,
            (request_id,),
        )
        return await cur.fetchall()

    async def get_profile_request(
        self, conn: aiosqlite.Connection, request_id: int
    ) -> aiosqlite.Row | None:
        cur = await conn.execute(
            "SELECT * FROM profile_change_requests WHERE id = ?", (request_id,)
        )
        return await cur.fetchone()

    async def resolve_profile_request(
        self,
        conn: aiosqlite.Connection,
        request_id: int,
        approve: bool,
        decided_by: int,
    ) -> tuple[bool, int | None, dict | None]:
        cur = await conn.execute(
            "SELECT * FROM profile_change_requests WHERE id = ?", (request_id,)
        )
        row = await cur.fetchone()
        if not row or row["status"] != "pending":
            return False, None, None
        now = time.time()
        tid = row["telegram_id"]
        proposed = json.loads(row["proposed_json"])
        if approve:
            user_row = await self.get_user(conn, tid)
            base = json.loads(user_row["profile_json"] or "{}")
            base.update(proposed)
            role = user_row["role"] if user_row else ROLE_STUDENT
            base = await _apply_generated_profile_fields(conn, tid, role, base)
            await conn.execute(
                "UPDATE users SET profile_json = ?, updated_at = ? WHERE telegram_id = ?",
                (json.dumps(base, ensure_ascii=False), now, tid),
            )
        await conn.execute(
            """
            UPDATE profile_change_requests
            SET status = ?, decided_at = ?, decided_by = ?
            WHERE id = ?
            """,
            ("approved" if approve else "rejected", now, decided_by, request_id),
        )
        await conn.commit()
        return True, tid, proposed

    async def add_audit(
        self,
        conn: aiosqlite.Connection,
        actor_id: int | None,
        action: str,
        detail: str | None = None,
    ) -> None:
        await conn.execute(
            "INSERT INTO audit_log (actor_id, action, detail, created_at) VALUES (?, ?, ?, ?)",
            (actor_id, action, detail, time.time()),
        )
        await conn.commit()

    async def agra_total(self, conn: aiosqlite.Connection, telegram_id: int) -> int:
        cur = await conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS s FROM agra_ledger WHERE target_telegram_id = ?",
            (telegram_id,),
        )
        row = await cur.fetchone()
        return int(row["s"] or 0)

    async def add_agra(
        self,
        conn: aiosqlite.Connection,
        *,
        target_id: int,
        actor_id: int,
        amount: int,
        description: str,
        chat_id: int | None,
        message_id: int | None,
    ) -> None:
        await conn.execute(
            """
            INSERT INTO agra_ledger (
                target_telegram_id, actor_telegram_id, amount, description,
                chat_id, message_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (target_id, actor_id, amount, description, chat_id, message_id, time.time()),
        )
        await conn.commit()

    async def add_agra_cashback_if_first_today(
        self,
        conn: aiosqlite.Connection,
        *,
        target_id: int,
        amount: int,
        description: str,
        start_of_day_utc: float
    ) -> bool:
        # Atomic insert only if this user hasn't received this specific cashback today
        cur = await conn.execute(
            """
            INSERT INTO agra_ledger (
                target_telegram_id, actor_telegram_id, amount, description,
                chat_id, message_id, created_at
            )
            SELECT ?, ?, ?, ?, NULL, NULL, ?
            WHERE (
                SELECT COUNT(*) FROM agra_ledger
                WHERE target_telegram_id = ? AND description = ? AND created_at >= ?
            ) = 0
            """,
            (target_id, target_id, amount, description, time.time(), target_id, description, start_of_day_utc),
        )
        await conn.commit()
        return getattr(cur, "rowcount", 0) > 0 or getattr(cur, "rows_affected", 0) > 0

    async def deduct_agra_if_sufficient(
        self,
        conn: aiosqlite.Connection,
        *,
        target_id: int,
        actor_id: int,
        amount: int,
        description: str,
        chat_id: int | None,
        message_id: int | None,
    ) -> bool:
        """Atomic deduction. Returns True if balance >= amount."""
        cur = await conn.execute(
            """
            INSERT INTO agra_ledger (
                target_telegram_id, actor_telegram_id, amount, description,
                chat_id, message_id, created_at
            )
            SELECT ?, ?, ?, ?, ?, ?, ?
            WHERE (SELECT COALESCE(SUM(amount), 0) FROM agra_ledger WHERE target_telegram_id = ?) >= ?
            """,
            (target_id, actor_id, -amount, description, chat_id, message_id, time.time(), target_id, amount),
        )
        await conn.commit()
        rc = getattr(cur, "rowcount", None)
        if rc is None:
            rc = getattr(cur, "rows_affected", 0)
        return bool(rc and rc > 0)

    async def agra_report(
        self, conn: aiosqlite.Connection, limit: int = 50
    ) -> list[aiosqlite.Row]:
        cur = await conn.execute(
            """
            SELECT l.*, u.username AS target_username, u.first_name AS target_first
            FROM agra_ledger l
            LEFT JOIN users u ON u.telegram_id = l.target_telegram_id
            ORDER BY l.id DESC LIMIT ?
            """,
            (limit,),
        )
        return await cur.fetchall()

    async def agra_report_user(
        self, conn: aiosqlite.Connection, telegram_id: int, limit: int = 50
    ) -> list[aiosqlite.Row]:
        cur = await conn.execute(
            """
            SELECT l.*, u.username AS target_username, u.first_name AS target_first
            FROM agra_ledger l
            LEFT JOIN users u ON u.telegram_id = l.target_telegram_id
            WHERE l.target_telegram_id = ?
            ORDER BY l.id DESC LIMIT ?
            """,
            (telegram_id, limit),
        )
        return await cur.fetchall()

    async def open_attendance_session(
        self,
        conn: aiosqlite.Connection,
        *,
        class_id: str,
        title: str | None,
        opened_by: int,
        chat_id: int | None,
    ) -> int:
        now = time.time()
        await conn.execute(
            """
            UPDATE attendance_sessions SET closed_at = ?
            WHERE class_id = ? AND closed_at IS NULL
            """,
            (now, class_id),
        )
        cur = await conn.execute(
            """
            INSERT INTO attendance_sessions (
                class_id, title, opened_by, chat_id, opened_at, announce_message_id
            )
            VALUES (?, ?, ?, ?, ?, NULL)
            """,
            (class_id, title or "", opened_by, chat_id, now),
        )
        await conn.commit()
        return cur.lastrowid

    async def close_attendance_session(
        self, conn: aiosqlite.Connection, session_id: int
    ) -> None:
        await conn.execute(
            "UPDATE attendance_sessions SET closed_at = ? WHERE id = ? AND closed_at IS NULL",
            (time.time(), session_id),
        )
        await conn.commit()

    async def auto_close_stale_sessions(
        self, conn: aiosqlite.Connection, timeout_seconds: int = 7200
    ) -> list[int]:
        """Close attendance sessions older than timeout_seconds (default 2 hours). Returns list of closed session IDs."""
        cutoff = time.time() - timeout_seconds
        cur = await conn.execute(
            "SELECT id FROM attendance_sessions WHERE closed_at IS NULL AND opened_at < ? AND class_id NOT IN ('staff_auto', 'maba_auto')",
            (cutoff,),
        )
        rows = await cur.fetchall()
        closed_ids = [int(r["id"]) for r in rows]
        if closed_ids:
            ph = ",".join("?" * len(closed_ids))
            await conn.execute(
                f"UPDATE attendance_sessions SET closed_at = opened_at + ? WHERE id IN ({ph})",
                [timeout_seconds] + closed_ids,
            )
            await conn.commit()
        return closed_ids

    async def _auto_close_stale_sessions(self, conn: aiosqlite.Connection) -> None:
        await self.auto_close_stale_sessions(conn)

    async def get_attendance_session(
        self, conn: aiosqlite.Connection, session_id: int
    ) -> aiosqlite.Row | None:
        # stale session check handled by cron
        cur = await conn.execute(
            "SELECT * FROM attendance_sessions WHERE id = ?", (session_id,)
        )
        return await cur.fetchone()

    async def set_attendance_announce_message(
        self,
        conn: aiosqlite.Connection,
        session_id: int,
        message_id: int | None,
    ) -> None:
        await conn.execute(
            "UPDATE attendance_sessions SET announce_message_id = ? WHERE id = ?",
            (message_id, session_id),
        )
        await conn.commit()

    async def set_attendance_extra_data(
        self,
        conn: aiosqlite.Connection,
        session_id: int,
        extra_data: str | None,
    ) -> None:
        await conn.execute(
            "UPDATE attendance_sessions SET extra_data = ? WHERE id = ?",
            (extra_data, session_id),
        )
        await conn.commit()

    async def get_open_session_for_class(
        self, conn: aiosqlite.Connection, class_id: str
    ) -> aiosqlite.Row | None:
        # stale session check handled by cron
        cur = await conn.execute(
            """
            SELECT * FROM attendance_sessions
            WHERE class_id = ? AND closed_at IS NULL
            ORDER BY id DESC LIMIT 1
            """,
            (class_id,),
        )
        return await cur.fetchone()

    async def get_open_session_for_classes(
        self, conn: aiosqlite.Connection, class_ids: list[str]
    ) -> aiosqlite.Row | None:
        # stale session check handled by cron
        if not class_ids:
            return None
        placeholders = ",".join("?" * len(class_ids))
        cur = await conn.execute(
            f"""
            SELECT * FROM attendance_sessions
            WHERE class_id IN ({placeholders}) AND closed_at IS NULL
            ORDER BY id DESC LIMIT 1
            """,
            class_ids,
        )
        return await cur.fetchone()

    async def record_attendance(
        self, conn: aiosqlite.Connection, session_id: int, telegram_id: int, status: str = "hadir"
    ) -> tuple[bool, str]:
        # Lock dihindari, kita gunakan atomic operations
        cur = await conn.execute(
            "SELECT status FROM attendance_records WHERE session_id = ? AND telegram_id = ?",
            (session_id, telegram_id)
        )
        row = await cur.fetchone()
        
        if not row:
            try:
                await conn.execute(
                    """
                    INSERT INTO attendance_records (session_id, telegram_id, recorded_at, status)
                    VALUES (?, ?, ?, ?)
                    """,
                    (session_id, telegram_id, time.time(), status),
                )
                await conn.commit()
                return True, ""
            except Exception as _exc:
                if not _is_integrity_error(_exc):
                    raise
                # Jika terjadi race condition dan insert gagal krn constraint UNIQUE, coba update
                cur = await conn.execute(
                    "UPDATE attendance_records SET status = ?, recorded_at = ? WHERE session_id = ? AND telegram_id = ? AND status != ?",
                    (status, time.time(), session_id, telegram_id, status)
                )
                await conn.commit()
                if cur.rowcount > 0:
                    # Kita asumsikan old_status adalah lawannya
                    old_status = "izin" if status == "hadir" else "hadir"
                    return True, old_status
                return False, status
        else:
            old_status = row["status"]
            if old_status == status:
                return False, old_status
            cur = await conn.execute(
                "UPDATE attendance_records SET status = ?, recorded_at = ? WHERE session_id = ? AND telegram_id = ? AND status = ?",
                (status, time.time(), session_id, telegram_id, old_status)
            )
            await conn.commit()
            if cur.rowcount > 0:
                return True, old_status
            # Jika rowcount 0, berarti status sudah diubah oleh request konkuren
            return False, status

    async def attendance_recap_session(
        self, conn: aiosqlite.Connection, session_id: int
    ) -> tuple[aiosqlite.Row | None, list[aiosqlite.Row]]:
        cur = await conn.execute(
            "SELECT * FROM attendance_sessions WHERE id = ?", (session_id,)
        )
        sess = await cur.fetchone()
        cur = await conn.execute(
            """
            SELECT r.*, u.username, u.first_name, u.profile_json
            FROM attendance_records r
            JOIN users u ON u.telegram_id = r.telegram_id
            WHERE r.session_id = ?
            ORDER BY r.recorded_at ASC
            """,
            (session_id,),
        )
        rows = await cur.fetchall()
        return sess, rows

    async def recent_open_sessions(
        self, conn: aiosqlite.Connection, limit: int = 10
    ) -> list[aiosqlite.Row]:
        # stale session check handled by cron
        cur = await conn.execute(
            """
            SELECT * FROM attendance_sessions WHERE closed_at IS NULL
            ORDER BY id DESC LIMIT ?
            """,
            (limit,),
        )
        return await cur.fetchall()

    async def list_moderator_telegram_ids(
        self, conn: aiosqlite.Connection
    ) -> list[int]:
        cur = await conn.execute(
            """
            SELECT telegram_id FROM users
            WHERE role IN (?, ?) ORDER BY telegram_id
            """,
            (ROLE_OWNER, ROLE_ADMIN),
        )
        rows = await cur.fetchall()
        return [int(r["telegram_id"]) for r in rows]

    async def get_all_staff_ids(
        self, conn: aiosqlite.Connection
    ) -> list[int]:
        cur = await conn.execute(
            """
            SELECT telegram_id FROM users
            WHERE role = ? ORDER BY telegram_id
            """,
            ("internal",),
        )
        rows = await cur.fetchall()
        return [int(r["telegram_id"]) for r in rows]

    async def find_ids_by_usernames(
        self, conn: aiosqlite.Connection, usernames: list[str]
    ) -> list[int]:
        if not usernames:
            return []
        lowered = list(
            dict.fromkeys(
                u.strip().lstrip("@").lower()
                for u in usernames
                if u and u.strip().lstrip("@")
            )
        )
        if not lowered:
            return []
        placeholders = ",".join("?" * len(lowered))
        cur = await conn.execute(
            f"""
            SELECT telegram_id, lower(username) AS uname
            FROM users
            WHERE lower(username) IN ({placeholders})
            ORDER BY updated_at DESC, created_at DESC, telegram_id DESC
            """,
            lowered,
        )
        rows = await cur.fetchall()

        candidates: dict[str, list[int]] = {}
        for r in rows:
            uname = str(r["uname"] or "").lower()
            if uname:
                candidates.setdefault(uname, []).append(int(r["telegram_id"]))

        conflicted = [uname for uname, tids in candidates.items() if len(tids) > 1]
        resolved_ipc: dict[str, int] = {}
        if conflicted:
            resolved_ipc = await self.resolve_usernames_via_ipc(conn, conflicted)
            if resolved_ipc:
                now = time.time()
                for uname, real_tid in resolved_ipc.items():
                    await self._clear_stale_username(
                        conn,
                        real_tid,
                        uname,
                        now=now,
                        clear_users=True,
                        clear_group_seen=True,
                    )
                await conn.commit()

        out: list[int] = []
        seen_ids: set[int] = set()
        for uname in lowered:
            tids = candidates.get(uname, [])
            if not tids:
                continue
            chosen: int | None = None
            if len(tids) > 1 and uname in resolved_ipc:
                real_tid = resolved_ipc[uname]
                if real_tid in tids:
                    chosen = real_tid
                else:
                    real_user = await self.get_user(conn, real_tid)
                    if real_user:
                        if (real_user["username"] or "").lower() != uname:
                            await conn.execute(
                                "UPDATE users SET username = ?, updated_at = ? WHERE telegram_id = ?",
                                (uname, time.time(), real_tid),
                            )
                            await conn.commit()
                        chosen = real_tid
            else:
                chosen = tids[0]
            if chosen is not None and chosen not in seen_ids:
                seen_ids.add(chosen)
                out.append(chosen)
        return out

    async def reset_academic_period(self, conn: aiosqlite.Connection) -> dict[str, int]:
        """
        Reset periode akademik:
        1. Bank SKS: accumulated_sks += current total_sks untuk student/bem.
        2. Reset role student/bem ke public & hapus field period-specific.
        3. Hapus agra_ledger, attendance_records, attendance_sessions.
        """
        # 1. Update users
        cur = await conn.execute("SELECT telegram_id, role, profile_json FROM users")
        rows = await cur.fetchall()
        user_updates = 0
        for row in rows:
            uid = row["telegram_id"]
            role = row["role"]
            if role not in (ROLE_STUDENT, ROLE_BEM):
                continue
            
            prof = json.loads(row["profile_json"] or "{}")
            # Bank SKS
            current_total = int(prof.get("total_sks", 0))
            prof["accumulated_sks"] = current_total
            
            # Clear period-specific fields
            for k in ["class_enrolled", "club_enrolled", "faculty", "major", "bem_position"]:
                prof.pop(k, None)
            
            # Recalculate (will result in accumulated_sks since other fields are gone)
            prof = await _apply_generated_profile_fields(conn, uid, ROLE_PUBLIC, prof)
            
            await conn.execute(
                "UPDATE users SET role = ?, profile_json = ?, onboarding_step = NULL, updated_at = ? WHERE telegram_id = ?",
                (ROLE_PUBLIC, json.dumps(prof, ensure_ascii=False), time.time(), uid)
            )
            user_updates += 1
            
        # 2. Clear tables
        cur = await conn.execute("DELETE FROM agra_ledger")
        agra_count = cur.rowcount
        cur = await conn.execute("DELETE FROM attendance_records")
        att_rec_count = cur.rowcount
        cur = await conn.execute("DELETE FROM attendance_sessions")
        att_sess_count = cur.rowcount
        cur = await conn.execute("DELETE FROM task_submissions")
        task_sub_count = cur.rowcount
        cur = await conn.execute("DELETE FROM task_assignments")
        task_assign_count = cur.rowcount
        
        await conn.commit()
        return {
            "users_reset_to_public": user_updates,
            "agra_records_deleted": agra_count,
            "attendance_records_deleted": att_rec_count,
            "attendance_sessions_deleted": att_sess_count,
            "task_submissions_deleted": task_sub_count,
            "task_assignments_deleted": task_assign_count
        }

    async def touch_group_seen_user(
        self,
        conn: aiosqlite.Connection,
        *,
        chat_id: int,
        telegram_id: int,
        username: str | None,
        first_name: str | None,
        last_name: str | None,
        is_bot: bool,
    ) -> None:
        now = time.time()
        await conn.execute(
            """
            INSERT INTO group_seen_users (
                chat_id, telegram_id, username, first_name, last_name, is_bot, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, telegram_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name,
                last_name = excluded.last_name,
                is_bot = excluded.is_bot,
                last_seen_at = excluded.last_seen_at
            """,
            (
                chat_id,
                telegram_id,
                username,
                first_name,
                last_name,
                1 if is_bot else 0,
                now,
            ),
        )
        if username:
            await self._clear_stale_username(
                conn,
                telegram_id,
                username,
                now=now,
                clear_users=False,
                clear_group_seen=True,
            )
        await conn.commit()

    async def list_group_seen_user_ids(
        self, conn: aiosqlite.Connection, chat_id: int
    ) -> list[int]:
        cur = await conn.execute(
            """
            SELECT telegram_id
            FROM group_seen_users
            WHERE chat_id = ? AND is_bot = 0
            ORDER BY last_seen_at DESC
            """,
            (chat_id,),
        )
        rows = await cur.fetchall()
        return [int(r["telegram_id"]) for r in rows]

    async def upsert_bot_chat(
        self, conn: aiosqlite.Connection, chat_id: int, chat_type: str, title: str, is_active: bool
    ) -> None:
        await conn.execute(
            """
            INSERT INTO bot_chats (chat_id, type, title, is_active, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                type = excluded.type,
                title = excluded.title,
                is_active = excluded.is_active,
                updated_at = excluded.updated_at
            """,
            (chat_id, chat_type, title, 1 if is_active else 0, time.time())
        )
        await conn.commit()

    async def list_active_bot_chats(
        self, conn: aiosqlite.Connection, chat_type: str = "group"
    ) -> list[tuple[int, str]]:
        if chat_type == "group":
            query = "SELECT chat_id, title FROM bot_chats WHERE is_active = 1 AND type IN ('group', 'supergroup')"
            cur = await conn.execute(query)
        else:
            query = "SELECT chat_id, title FROM bot_chats WHERE is_active = 1 AND type = ?"
            cur = await conn.execute(query, (chat_type,))
            
        rows = await cur.fetchall()
        return [(int(r["chat_id"]), r["title"]) for r in rows]

    async def get_bot_chat(
        self, conn: aiosqlite.Connection, chat_id: int
    ) -> aiosqlite.Row | None:
        cur = await conn.execute(
            "SELECT * FROM bot_chats WHERE chat_id = ?", (chat_id,)
        )
        return await cur.fetchone()

    async def update_greeting_message(
        self, conn: aiosqlite.Connection, chat_id: int, greeting_message: str | None, title: str | None = None
    ) -> None:
        await conn.execute(
            """
            INSERT INTO bot_chats (chat_id, type, title, is_active, greeting_message, updated_at)
            VALUES (?, 'supergroup', ?, 1, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                greeting_message = excluded.greeting_message,
                updated_at = excluded.updated_at,
                title = CASE WHEN excluded.title IS NOT NULL AND excluded.title != '' THEN excluded.title ELSE bot_chats.title END
            """,
            (chat_id, title or "", greeting_message, time.time())
        )
        await conn.commit()

    # ── Task Assignment Methods ──────────────────────────────────────

    async def create_task(
        self, conn: aiosqlite.Connection, *, class_id: str, title: str, created_by: int
    ) -> int:
        now = time.time()
        cur = await conn.execute(
            """
            INSERT INTO task_assignments (class_id, title, created_by, created_at, is_open)
            VALUES (?, ?, ?, ?, 1)
            """,
            (class_id, title, created_by, now),
        )
        await conn.commit()
        return cur.lastrowid

    async def get_task(self, conn: aiosqlite.Connection, task_id: int) -> aiosqlite.Row | None:
        cur = await conn.execute("SELECT * FROM task_assignments WHERE id = ?", (task_id,))
        return await cur.fetchone()

    async def list_tasks_for_classes(
        self, conn: aiosqlite.Connection, class_ids: list[str], only_open: bool = True
    ) -> list[aiosqlite.Row]:
        if not class_ids:
            return []
        ph = ",".join("?" * len(class_ids))
        where = f"class_id IN ({ph})"
        if only_open:
            where += " AND is_open = 1"
        cur = await conn.execute(
            f"SELECT * FROM task_assignments WHERE {where} ORDER BY created_at DESC",
            class_ids,
        )
        return await cur.fetchall()

    async def list_tasks_by_lecturer(
        self, conn: aiosqlite.Connection, lecturer_id: int, only_open: bool = False
    ) -> list[aiosqlite.Row]:
        if only_open:
            cur = await conn.execute(
                "SELECT * FROM task_assignments WHERE created_by = ? AND is_open = 1 ORDER BY created_at DESC",
                (lecturer_id,),
            )
        else:
            cur = await conn.execute(
                "SELECT * FROM task_assignments WHERE created_by = ? ORDER BY created_at DESC",
                (lecturer_id,),
            )
        return await cur.fetchall()

    async def submit_task(
        self, conn: aiosqlite.Connection, *, task_id: int, student_id: int, content: str, _retry: bool = False
    ) -> int:
        now = time.time()
        # Upsert: if rejected or already submitted (not accepted), allow resubmit
        cur = await conn.execute(
            "SELECT id, status FROM task_submissions WHERE task_id = ? AND student_id = ?",
            (task_id, student_id),
        )
        existing = await cur.fetchone()
        if existing:
            if existing["status"] == "accepted":
                return -1  # already accepted, cannot resubmit
            await conn.execute(
                """
                UPDATE task_submissions
                SET content = ?, status = 'submitted', reject_reason = NULL,
                    reviewed_by = NULL,
                    submitted_at = ?, reviewed_at = NULL
                WHERE id = ?
                """,
                (content, now, existing["id"]),
            )
            await conn.commit()
            return int(existing["id"])
        try:
            cur = await conn.execute(
                """
                INSERT INTO task_submissions (task_id, student_id, content, status, submitted_at)
                VALUES (?, ?, ?, 'submitted', ?)
                """,
                (task_id, student_id, content, now),
            )
            await conn.commit()
            return cur.lastrowid
        except Exception as e:
            if not _is_integrity_error(e):
                raise
            # Race condition: row inserted by another request between SELECT and INSERT
            # Retry to let the UPDATE logic handle it (only once)
            if not _retry:
                return await self.submit_task(conn, task_id=task_id, student_id=student_id, content=content, _retry=True)
            raise

    async def get_submission(
        self, conn: aiosqlite.Connection, submission_id: int
    ) -> aiosqlite.Row | None:
        cur = await conn.execute("SELECT * FROM task_submissions WHERE id = ?", (submission_id,))
        return await cur.fetchone()

    async def get_submission_by_task_student(
        self, conn: aiosqlite.Connection, task_id: int, student_id: int
    ) -> aiosqlite.Row | None:
        cur = await conn.execute(
            "SELECT * FROM task_submissions WHERE task_id = ? AND student_id = ?",
            (task_id, student_id),
        )
        return await cur.fetchone()

    async def list_submissions_for_task(
        self, conn: aiosqlite.Connection, task_id: int
    ) -> list[aiosqlite.Row]:
        cur = await conn.execute(
            """
            SELECT ts.*, u.username, u.first_name, u.profile_json
            FROM task_submissions ts
            JOIN users u ON u.telegram_id = ts.student_id
            WHERE ts.task_id = ?
            ORDER BY ts.submitted_at DESC
            """,
            (task_id,),
        )
        return await cur.fetchall()

    async def review_submission(
        self,
        conn: aiosqlite.Connection,
        submission_id: int,
        *,
        accept: bool,
        reviewed_by: int,
        reason: str | None = None,
    ) -> bool:
        now = time.time()
        status = "accepted" if accept else "rejected"
        cur = await conn.execute(
            """
            UPDATE task_submissions
            SET status = ?, reviewed_by = ?, reviewed_at = ?, reject_reason = ?
            WHERE id = ? AND status = 'submitted'
            """,
            (status, reviewed_by, now, reason if not accept else None, submission_id),
        )
        await conn.commit()
        return cur.rowcount > 0

    async def set_submission_channel_message(
        self, conn: aiosqlite.Connection, submission_id: int, message_id: int
    ) -> None:
        await conn.execute(
            "UPDATE task_submissions SET channel_message_id = ? WHERE id = ?",
            (message_id, submission_id),
        )
        await conn.commit()

    async def close_task(self, conn: aiosqlite.Connection, task_id: int) -> None:
        await conn.execute(
            "UPDATE task_assignments SET is_open = 0 WHERE id = ?", (task_id,)
        )
        await conn.commit()

    async def auto_close_stale_tasks(self, conn: aiosqlite.Connection) -> list[int]:
        """Close tasks older than 7 days. Returns list of closed task IDs."""
        cutoff = time.time() - 7 * 24 * 3600  # 1 week
        cur = await conn.execute(
            "SELECT id FROM task_assignments WHERE is_open = 1 AND created_at < ?",
            (cutoff,),
        )
        rows = await cur.fetchall()
        closed_ids = [int(r["id"]) for r in rows]
        if closed_ids:
            ph = ",".join("?" * len(closed_ids))
            await conn.execute(
                f"UPDATE task_assignments SET is_open = 0 WHERE id IN ({ph})",
                closed_ids,
            )
            await conn.commit()
        return closed_ids

    @staticmethod
    def _rowcount(cur: aiosqlite.Cursor) -> int:
        rc = getattr(cur, "rowcount", None)
        if rc is None or rc < 0:
            return 0
        return int(rc)

    async def reset_all_data_except_users(
        self, conn: aiosqlite.Connection
    ) -> dict[str, int]:
        """
        Reset data operasional bot (tanpa menghapus tabel/role user).
        Ini dirancang untuk keperluan owner saat debugging/maintenance.
        """
        # Order penting karena foreign key.
        cur = await conn.execute("DELETE FROM attendance_records")
        attendance_records = self._rowcount(cur)
        cur = await conn.execute("DELETE FROM attendance_sessions")
        attendance_sessions = self._rowcount(cur)

        cur = await conn.execute("DELETE FROM agra_ledger")
        agra_ledger = self._rowcount(cur)

        await conn.execute("DELETE FROM profile_request_mod_messages")
        cur = await conn.execute("DELETE FROM profile_change_requests")
        profile_change_requests = self._rowcount(cur)

        cur = await conn.execute("DELETE FROM audit_log")
        audit_log = self._rowcount(cur)

        cur = await conn.execute("DELETE FROM task_submissions")
        task_submissions = self._rowcount(cur)
        cur = await conn.execute("DELETE FROM task_assignments")
        task_assignments = self._rowcount(cur)

        cur = await conn.execute("DELETE FROM charyarthi_answers")
        charyarthi_answers = self._rowcount(cur)

        await conn.execute("DELETE FROM pfp_logs")
        await conn.execute("DELETE FROM warkat_codes")

        await conn.commit()
        return {
            "attendance_records": attendance_records,
            "attendance_sessions": attendance_sessions,
            "agra_ledger": agra_ledger,
            "profile_change_requests": profile_change_requests,
            "audit_log": audit_log,
            "task_submissions": task_submissions,
            "task_assignments": task_assignments,
            "charyarthi_answers": charyarthi_answers,
        }

    async def reset_attendance_all(
        self, conn: aiosqlite.Connection
    ) -> dict[str, int]:
        cur = await conn.execute("DELETE FROM attendance_records")
        attendance_records = self._rowcount(cur)
        cur = await conn.execute("DELETE FROM attendance_sessions")
        attendance_sessions = self._rowcount(cur)
        await conn.commit()
        return {
            "attendance_records": attendance_records,
            "attendance_sessions": attendance_sessions,
        }

    async def reset_attendance_for_user(
        self, conn: aiosqlite.Connection, telegram_id: int
    ) -> dict[str, int]:
        """
        Reset data presensi yang terkait user:
        - hapus attendance_records yang tercatat user itu hadir
        - hapus sesi yang dibuka oleh user itu (termasuk record milik sesi tersebut)
        """
        cur = await conn.execute(
            "DELETE FROM attendance_records WHERE telegram_id = ?", (telegram_id,)
        )
        attendance_records_by_user = self._rowcount(cur)

        cur = await conn.execute(
            """
            DELETE FROM attendance_records
            WHERE session_id IN (
                SELECT id FROM attendance_sessions WHERE opened_by = ?
            )
            """,
            (telegram_id,),
        )
        attendance_records_for_opened_sessions = self._rowcount(cur)

        cur = await conn.execute(
            "DELETE FROM attendance_sessions WHERE opened_by = ?", (telegram_id,)
        )
        attendance_sessions_opened_by = self._rowcount(cur)
        await conn.commit()
        return {
            "attendance_records_by_user": attendance_records_by_user,
            "attendance_records_for_opened_sessions": attendance_records_for_opened_sessions,
            "attendance_sessions_opened_by": attendance_sessions_opened_by,
        }

    async def reset_attendance_for_class(
        self, conn: aiosqlite.Connection, class_id: str
    ) -> dict[str, int]:
        cur = await conn.execute(
            """
            DELETE FROM attendance_records
            WHERE session_id IN (
                SELECT id FROM attendance_sessions WHERE class_id = ?
            )
            """,
            (class_id,),
        )
        attendance_records = self._rowcount(cur)
        cur = await conn.execute(
            "DELETE FROM attendance_sessions WHERE class_id = ?", (class_id,)
        )
        attendance_sessions = self._rowcount(cur)
        await conn.commit()
        return {
            "attendance_records": attendance_records,
            "attendance_sessions": attendance_sessions,
        }

    async def reset_attendance_for_session(
        self, conn: aiosqlite.Connection, session_id: int
    ) -> dict[str, int]:
        cur = await conn.execute(
            "DELETE FROM attendance_records WHERE session_id = ?",
            (session_id,),
        )
        attendance_records = self._rowcount(cur)
        cur = await conn.execute(
            "DELETE FROM attendance_sessions WHERE id = ?",
            (session_id,),
        )
        attendance_sessions = self._rowcount(cur)
        await conn.commit()
        return {
            "attendance_records": attendance_records,
            "attendance_sessions": attendance_sessions,
        }

    async def reset_agra_all(self, conn: aiosqlite.Connection) -> int:
        cur = await conn.execute("DELETE FROM agra_ledger")
        n = self._rowcount(cur)
        await conn.commit()
        return n

    async def reset_tasks_all(self, conn: aiosqlite.Connection) -> dict[str, int]:
        cur = await conn.execute("DELETE FROM task_submissions")
        subs = self._rowcount(cur)
        cur = await conn.execute("DELETE FROM task_assignments")
        tasks = self._rowcount(cur)
        await conn.commit()
        return {"task_submissions": subs, "task_assignments": tasks}

    async def reset_agra_for_user(
        self, conn: aiosqlite.Connection, telegram_id: int
    ) -> int:
        cur = await conn.execute(
            """
            DELETE FROM agra_ledger
            WHERE target_telegram_id = ? OR actor_telegram_id = ?
            """,
            (telegram_id, telegram_id),
        )
        n = self._rowcount(cur)
        await conn.commit()
        return n

    async def reset_profile_change_requests_all(self, conn: aiosqlite.Connection) -> int:
        await conn.execute("DELETE FROM profile_request_mod_messages")
        cur = await conn.execute("DELETE FROM profile_change_requests")
        n = self._rowcount(cur)
        await conn.commit()
        return n

    async def reset_profile_change_requests_for_user(
        self, conn: aiosqlite.Connection, telegram_id: int
    ) -> int:
        await conn.execute(
            """
            DELETE FROM profile_request_mod_messages
            WHERE request_id IN (
                SELECT id FROM profile_change_requests WHERE telegram_id = ?
            )
            """,
            (telegram_id,),
        )
        cur = await conn.execute(
            "DELETE FROM profile_change_requests WHERE telegram_id = ?",
            (telegram_id,),
        )
        n = self._rowcount(cur)
        await conn.commit()
        return n

    async def reset_audit_log_all(self, conn: aiosqlite.Connection) -> int:
        cur = await conn.execute("DELETE FROM audit_log")
        n = self._rowcount(cur)
        await conn.commit()
        return n

    async def reset_audit_log_for_user(
        self, conn: aiosqlite.Connection, telegram_id: int
    ) -> int:
        cur = await conn.execute("DELETE FROM audit_log WHERE actor_id = ?", (telegram_id,))
        n = self._rowcount(cur)
        await conn.commit()
        return n

    async def reset_group_seen_users_all(self, conn: aiosqlite.Connection) -> int:
        cur = await conn.execute("DELETE FROM group_seen_users")
        n = self._rowcount(cur)
        await conn.commit()
        return n

    async def reset_group_seen_users_for_user(
        self, conn: aiosqlite.Connection, telegram_id: int
    ) -> int:
        cur = await conn.execute(
            "DELETE FROM group_seen_users WHERE telegram_id = ?", (telegram_id,)
        )
        n = self._rowcount(cur)
        await conn.commit()
        return n

    async def reset_user_all_data(
        self, conn: aiosqlite.Connection, telegram_id: int
    ) -> dict[str, int]:
        """
        Reset data operasional bot yang terkait user (tanpa menghapus tabel users).
        """
        out: dict[str, int] = {}

        att = await self.reset_attendance_for_user(conn, telegram_id)
        out.update(att)

        out["agra_ledger"] = await self.reset_agra_for_user(conn, telegram_id)
        out["profile_change_requests"] = await self.reset_profile_change_requests_for_user(
            conn, telegram_id
        )
        out["audit_log"] = await self.reset_audit_log_for_user(conn, telegram_id)

        # Reset profil supaya user bisa /lengkapi lagi (seperti akun baru).
        # `group_seen_users` sengaja tidak dihapus agar data "seen" tetap ada.
        cur = await conn.execute(
            """
            UPDATE users
            SET profile_json = '{}',
                onboarding_step = NULL,
                role = 'public',
                updated_at = ?
            WHERE telegram_id = ?
            """,
            (time.time(), telegram_id),
        )
        out["users_profile_reset"] = self._rowcount(cur)

        cur = await conn.execute("DELETE FROM task_submissions WHERE student_id = ?", (telegram_id,))
        out["task_submissions"] = self._rowcount(cur)

        cur = await conn.execute("DELETE FROM promo_verifications WHERE user_id = ?", (telegram_id,))
        out["promo_verifications"] = self._rowcount(cur)
        
        cur = await conn.execute("DELETE FROM linked_accounts WHERE main_user_id = ? OR promo_user_id = ?", (telegram_id, telegram_id))
        out["linked_accounts"] = self._rowcount(cur)

        cur = await conn.execute("DELETE FROM charyarthi_answers WHERE telegram_id = ?", (telegram_id,))
        out["charyarthi_answers"] = self._rowcount(cur)

        return out

    async def reset_all_users_all_data_except_env(
        self, conn: aiosqlite.Connection
    ) -> dict[str, int]:
        """
        Reset operasional "semua user" yang bukan OWNER_ID/ADMIN_IDS dari .env.
        `group_seen_users` sengaja tidak disentuh (biar seen tetap).
        """
        exclude_ids = [i for i in [OWNER_ID, *ADMIN_IDS] if i and int(i) != 0]
        placeholders = ",".join("?" * len(exclude_ids)) if exclude_ids else ""

        if not exclude_ids:
            cur = await conn.execute("SELECT telegram_id FROM users")
        else:
            cur = await conn.execute(
                f"SELECT telegram_id FROM users WHERE telegram_id NOT IN ({placeholders})",
                exclude_ids,
            )
        rows = await cur.fetchall()
        target_ids = [int(r["telegram_id"]) for r in rows]
        if not target_ids:
            return {"users_reset": 0}

        p = ",".join("?" * len(target_ids))
        now = time.time()

        cur = await conn.execute(
            f"DELETE FROM attendance_records WHERE telegram_id IN ({p})",
            target_ids,
        )
        attendance_records_by_user = self._rowcount(cur)

        cur = await conn.execute(
            f"""
            DELETE FROM attendance_records
            WHERE session_id IN (
                SELECT id FROM attendance_sessions WHERE opened_by IN ({p})
            )
            """,
            target_ids,
        )
        attendance_records_for_opened_sessions = self._rowcount(cur)

        cur = await conn.execute(
            f"DELETE FROM attendance_sessions WHERE opened_by IN ({p})",
            target_ids,
        )
        attendance_sessions_opened_by = self._rowcount(cur)

        cur = await conn.execute(
            f"""
            DELETE FROM agra_ledger
            WHERE target_telegram_id IN ({p})
               OR actor_telegram_id IN ({p})
            """,
            (*target_ids, *target_ids),
        )
        agra_ledger_deleted = self._rowcount(cur)

        cur = await conn.execute(
            f"""
            DELETE FROM profile_request_mod_messages
            WHERE request_id IN (
                SELECT id FROM profile_change_requests WHERE telegram_id IN ({p})
            )
            """,
            target_ids,
        )
        cur = await conn.execute(
            f"DELETE FROM profile_change_requests WHERE telegram_id IN ({p})",
            target_ids,
        )
        profile_change_requests_deleted = self._rowcount(cur)

        cur = await conn.execute(
            f"DELETE FROM promo_verifications WHERE user_id IN ({p})",
            target_ids,
        )
        promo_verifications_deleted = self._rowcount(cur)
        
        cur = await conn.execute(
            f"DELETE FROM linked_accounts WHERE main_user_id IN ({p}) OR promo_user_id IN ({p})",
            (*target_ids, *target_ids),
        )
        linked_accounts_deleted = self._rowcount(cur)

        cur = await conn.execute(
            f"DELETE FROM audit_log WHERE actor_id IN ({p})",
            target_ids,
        )
        audit_log_deleted = self._rowcount(cur)

        cur = await conn.execute(
            f"""
            UPDATE users
            SET profile_json = '{{}}',
                onboarding_step = NULL,
                role = 'public',
                updated_at = ?
            WHERE telegram_id IN ({p})
            """,
            (now, *target_ids),
        )
        users_profile_reset = self._rowcount(cur)

        cur = await conn.execute(
            f"DELETE FROM task_submissions WHERE student_id IN ({p})",
            target_ids,
        )
        task_submissions_deleted = self._rowcount(cur)

        cur = await conn.execute(
            f"DELETE FROM charyarthi_answers WHERE telegram_id IN ({p})",
            target_ids,
        )
        charyarthi_answers_deleted = self._rowcount(cur)

        await conn.commit()

        return {
            "users_reset": len(target_ids),
            "attendance_records_by_user": attendance_records_by_user,
            "attendance_records_for_opened_sessions": attendance_records_for_opened_sessions,
            "attendance_sessions_opened_by": attendance_sessions_opened_by,
            "agra_ledger_deleted": agra_ledger_deleted,
            "profile_change_requests_deleted": profile_change_requests_deleted,
            "promo_verifications_deleted": promo_verifications_deleted,
            "linked_accounts_deleted": linked_accounts_deleted,
            "audit_log_deleted": audit_log_deleted,
            "users_profile_reset": users_profile_reset,
            "task_submissions_deleted": task_submissions_deleted,
            "charyarthi_answers_deleted": charyarthi_answers_deleted,
        }

    async def ensure_owner_role(self, conn: aiosqlite.Connection) -> None:
        if not OWNER_ID:
            return
        await conn.execute(
            "UPDATE users SET role = ? WHERE telegram_id = ? AND role != ?",
            (ROLE_OWNER, OWNER_ID, ROLE_OWNER),
        )
        await conn.commit()

    async def user_ids_matching_profile_filter(
        self,
        conn: aiosqlite.Connection,
        *,
        faculty_id: str | None = None,
        major_id: str | None = None,
        class_id: str | None = None,
        ukm_id: str | None = None,
        name_substring: str | None = None,
    ) -> list[int]:
        cur = await conn.execute("SELECT telegram_id, role, profile_json FROM users")
        rows = await cur.fetchall()
        out: list[int] = []
        for r in rows:
            p = json.loads(r["profile_json"] or "{}")
            role = r["role"]
            if faculty_id:
                u_fac = str(p.get("faculty") or p.get("staff_faculty") or "").strip()
                if u_fac != faculty_id:
                    continue
            if major_id:
                u_maj = str(p.get("major") or p.get("staff_major") or "").strip()
                if u_maj != major_id:
                    continue
            if class_id:
                user_classes: set[str] = set(canonical_choice_ids("classes", p.get("class_enrolled")))

                s_major = str(p.get("major") or "").strip()
                for item in CHOICES.get("classes", []):
                    cid = str(item.get("id") or "").strip()
                    if not cid:
                        continue
                    if is_maba_class_item(item):
                        if role == ROLE_MABA:
                            user_classes.add(cid)
                        continue
                    if is_general_class_item(item):
                        if s_major:
                            user_classes.add(cid)
                        continue
                    if s_major and str(item.get("majors") or "").strip() == s_major:
                        user_classes.add(cid)

                user_classes.update(canonical_choice_ids("classes", p.get("teaching_classes")))
                
                staff_maj = str(p.get("staff_major") or "").strip()
                if staff_maj:
                    for item in CHOICES.get("classes", []):
                        cid = str(item.get("id") or "").strip()
                        if str(item.get("majors") or "").strip() == staff_maj:
                            user_classes.add(cid)

                jabs = set(p.get("position_detail") or [])
                if "p_panitia_ospek" in jabs:
                    user_classes.add("ospek_maba")
                raw_club = p.get("club_enrolled")
                if isinstance(raw_club, list):
                    user_classes.update(str(x) for x in raw_club if x is not None and str(x).strip())
                elif isinstance(raw_club, str) and raw_club.strip():
                    user_classes.add(raw_club.strip())
                
                if class_id not in user_classes:
                    continue
            if ukm_id:
                raw = p.get("club_enrolled")
                enrolled: list[str] = []
                if isinstance(raw, list):
                    enrolled = [str(x) for x in raw if x is not None and str(x).strip()]
                elif isinstance(raw, str) and raw.strip():
                    enrolled = [raw.strip()]
                if ukm_id not in enrolled:
                    continue
            if name_substring:
                name = (p.get("full_name") or "").lower()
                if name_substring.lower() not in name:
                    continue
            out.append(int(r["telegram_id"]))
        return out

    async def audit_log_for_actors(
        self,
        conn: aiosqlite.Connection,
        actor_ids: list[int],
        limit: int = 20,
    ) -> list[aiosqlite.Row]:
        if not actor_ids:
            return []
        ph = ",".join("?" * len(actor_ids))
        cur = await conn.execute(
            f"""
            SELECT * FROM audit_log
            WHERE actor_id IN ({ph})
            ORDER BY id DESC LIMIT ?
            """,
            (*actor_ids, limit),
        )
        return await cur.fetchall()

    async def agra_ledger_for_targets(
        self,
        conn: aiosqlite.Connection,
        target_ids: list[int],
        limit: int = 15,
    ) -> list[aiosqlite.Row]:
        if not target_ids:
            return []
        ph = ",".join("?" * len(target_ids))
        cur = await conn.execute(
            f"""
            SELECT l.*, u.username AS target_username, u.first_name AS target_first
            FROM agra_ledger l
            LEFT JOIN users u ON u.telegram_id = l.target_telegram_id
            WHERE l.target_telegram_id IN ({ph})
            ORDER BY l.id DESC LIMIT ?
            """,
            (*target_ids, limit),
        )
        return await cur.fetchall()
    async def get_user_by_username_or_id(
        self, conn: aiosqlite.Connection, query: str
    ) -> aiosqlite.Row | None:
        query = (query or "").strip()
        if query.startswith("@"):
            username = query.lstrip("@").lower()
            if not username:
                return None
            cur = await conn.execute(
                """
                SELECT * FROM users
                WHERE lower(username) = ?
                ORDER BY updated_at DESC, created_at DESC, telegram_id DESC
                LIMIT 2
                """,
                (username,)
            )
            rows = await cur.fetchall()
            if not rows:
                return None
            if len(rows) == 1:
                return rows[0]

            resolved_ipc = await self.resolve_usernames_via_ipc(conn, [username])
            if username in resolved_ipc:
                real_tid = resolved_ipc[username]
                now = time.time()
                await self._clear_stale_username(
                    conn,
                    real_tid,
                    username,
                    now=now,
                    clear_users=True,
                    clear_group_seen=True,
                )
                for r in rows:
                    if int(r["telegram_id"]) == real_tid:
                        await conn.commit()
                        return r
                real_user = await self.get_user(conn, real_tid)
                if real_user:
                    if (real_user["username"] or "").lower() != username:
                        await conn.execute(
                            "UPDATE users SET username = ?, updated_at = ? WHERE telegram_id = ?",
                            (username, now, real_tid),
                        )
                        await conn.commit()
                        real_user = await self.get_user(conn, real_tid)
                    else:
                        await conn.commit()
                    return real_user
                await conn.commit()
                return None

            return rows[0]
        elif query.isdigit():
            return await self.get_user(conn, int(query))
        return None

    async def migrate_user_data(
        self, conn: aiosqlite.Connection, old_id: int, new_id: int
    ) -> bool:
        """
        Migrasi semua data dari old_id ke new_id.
        Jika new_id sudah terdaftar (sudah /start), kita ambil field-field dasarnya
        (seperti username, first_name) lalu hapus, sehingga kita bisa update old_id menjadi new_id.
        """
        cur = await conn.execute("SELECT * FROM users WHERE telegram_id = ?", (new_id,))
        new_user = await cur.fetchone()
        
        cur = await conn.execute("SELECT * FROM users WHERE telegram_id = ?", (old_id,))
        old_user = await cur.fetchone()
        if not old_user:
            return False # user lama tidak ditemukan
            
        username_final = new_user["username"] if new_user and new_user["username"] is not None else old_user["username"]
        first_name_final = new_user["first_name"] if new_user and new_user["first_name"] is not None else old_user["first_name"]
        last_name_final = new_user["last_name"] if new_user and new_user["last_name"] is not None else old_user["last_name"]
        
        if new_user:
            # Delete new_id's existing operational data to avoid UNIQUE constraint conflicts
            await conn.execute("DELETE FROM attendance_records WHERE telegram_id = ?", (new_id,))
            await conn.execute("DELETE FROM attendance_records WHERE session_id IN (SELECT id FROM attendance_sessions WHERE opened_by = ?)", (new_id,))
            await conn.execute("DELETE FROM attendance_sessions WHERE opened_by = ?", (new_id,))
            await conn.execute("DELETE FROM agra_ledger WHERE target_telegram_id = ? OR actor_telegram_id = ?", (new_id, new_id))
            await conn.execute("DELETE FROM profile_request_mod_messages WHERE request_id IN (SELECT id FROM profile_change_requests WHERE telegram_id = ?)", (new_id,))
            await conn.execute("DELETE FROM profile_change_requests WHERE telegram_id = ?", (new_id,))
            await conn.execute("DELETE FROM task_submissions WHERE student_id = ?", (new_id,))
            await conn.execute("DELETE FROM task_assignments WHERE created_by = ?", (new_id,))
            await conn.execute("DELETE FROM audit_log WHERE actor_id = ?", (new_id,))
            await conn.execute("DELETE FROM group_seen_users WHERE telegram_id = ?", (new_id,))
            await conn.execute("DELETE FROM linked_accounts WHERE main_user_id = ? OR promo_user_id = ?", (new_id, new_id))
            await conn.execute("DELETE FROM user_chat_stats WHERE user_id = ?", (new_id,))
            await conn.execute("DELETE FROM charyarthi_answers WHERE telegram_id = ?", (new_id,))
            await conn.execute("DELETE FROM promo_verifications WHERE user_id = ?", (new_id,))
            await conn.execute("DELETE FROM manosraya_history WHERE sender_id = ?", (new_id,))
            
            await conn.execute("DELETE FROM users WHERE telegram_id = ?", (new_id,))

        # 1. Masukkan new_id ke users (duplikasi data dari old_id dengan data identitas new_id)
        # Dengan adanya new_id di users, tabel-tabel anak dapat di-update tanpa melanggar Foreign Key.
        await conn.execute(
            """
            INSERT INTO users (
                telegram_id, username, first_name, last_name, language_code, 
                is_premium, is_bot, raw_profile_json, role, profile_json, 
                onboarding_step, created_at, updated_at
            )
            SELECT 
                ?, ?, ?, ?, language_code, 
                is_premium, is_bot, raw_profile_json, role, profile_json, 
                onboarding_step, created_at, ?
            FROM users WHERE telegram_id = ?
            """,
            (new_id, username_final, first_name_final, last_name_final, time.time(), old_id)
        )

        # 2. Update semua tabel relasi (child tables) dari old_id ke new_id
        await conn.execute("UPDATE profile_change_requests SET telegram_id = ? WHERE telegram_id = ?", (new_id, old_id))
        await conn.execute("UPDATE agra_ledger SET target_telegram_id = ? WHERE target_telegram_id = ?", (new_id, old_id))
        await conn.execute("UPDATE agra_ledger SET actor_telegram_id = ? WHERE actor_telegram_id = ?", (new_id, old_id))
        await conn.execute("UPDATE attendance_sessions SET opened_by = ? WHERE opened_by = ?", (new_id, old_id))
        await conn.execute("UPDATE attendance_records SET telegram_id = ? WHERE telegram_id = ?", (new_id, old_id))
        await conn.execute("UPDATE task_assignments SET created_by = ? WHERE created_by = ?", (new_id, old_id))
        await conn.execute("UPDATE task_submissions SET student_id = ? WHERE student_id = ?", (new_id, old_id))
        await conn.execute("UPDATE audit_log SET actor_id = ? WHERE actor_id = ?", (new_id, old_id))
        await conn.execute("UPDATE group_seen_users SET telegram_id = ? WHERE telegram_id = ?", (new_id, old_id))
        await conn.execute("UPDATE menfess_history SET sender_id = ? WHERE sender_id = ?", (new_id, old_id))
        await conn.execute("UPDATE menfess_history SET receiver_id = ? WHERE receiver_id = ?", (new_id, old_id))
        await conn.execute("UPDATE manosraya_history SET sender_id = ? WHERE sender_id = ?", (new_id, old_id))
        await conn.execute("UPDATE promo_verifications SET user_id = ? WHERE user_id = ?", (new_id, old_id))
        await conn.execute("UPDATE linked_accounts SET main_user_id = ? WHERE main_user_id = ?", (new_id, old_id))
        await conn.execute("UPDATE linked_accounts SET promo_user_id = ? WHERE promo_user_id = ?", (new_id, old_id))
        await conn.execute("UPDATE user_chat_stats SET user_id = ? WHERE user_id = ?", (new_id, old_id))
        await conn.execute("UPDATE charyarthi_answers SET telegram_id = ? WHERE telegram_id = ?", (new_id, old_id))
        await conn.execute("UPDATE pfp_logs SET user_id = ? WHERE user_id = ?", (new_id, old_id))
        
        # 3. Hapus old_id dari users setelah tidak ada lagi tabel yang mereferensikannya
        await conn.execute("DELETE FROM users WHERE telegram_id = ?", (old_id,))

        if username_final:
            await self._clear_stale_username(
                conn,
                new_id,
                username_final,
                clear_users=True,
                clear_group_seen=True,
            )

        await conn.commit()
        return True

    async def add_menfess(
        self,
        conn: aiosqlite.Connection,
        sender_id: int,
        receiver_id: int,
        message_text: str,
        gift_agra: int = 0
    ) -> int:
        now = time.time()
        cur = await conn.execute(
            """
            INSERT INTO menfess_history
            (sender_id, receiver_id, message_text, gift_agra, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (sender_id, receiver_id, message_text, gift_agra, now)
        )
        await conn.commit()
        return cur.lastrowid

    async def get_menfess_inbox(
        self, conn: aiosqlite.Connection, telegram_id: int
    ) -> list[aiosqlite.Row]:
        cur = await conn.execute(
            "SELECT * FROM menfess_history WHERE receiver_id = ? ORDER BY created_at DESC",
            (telegram_id,)
        )
        return await cur.fetchall()

    async def get_menfess_sent(
        self, conn: aiosqlite.Connection, telegram_id: int
    ) -> list[aiosqlite.Row]:
        cur = await conn.execute(
            """
            SELECT h.*, u.username as receiver_username 
            FROM menfess_history h
            LEFT JOIN users u ON h.receiver_id = u.telegram_id
            WHERE h.sender_id = ? 
            ORDER BY h.created_at DESC
            """,
            (telegram_id,)
        )
        return await cur.fetchall()

    async def get_menfess_by_id(
        self, conn: aiosqlite.Connection, menfess_id: int
    ) -> aiosqlite.Row | None:
        cur = await conn.execute(
            "SELECT * FROM menfess_history WHERE id = ?",
            (menfess_id,)
        )
        return await cur.fetchone()

    async def get_menfess_sent_today_count(self, conn: aiosqlite.Connection, telegram_id: int, start_of_day_ts: float) -> int:
        cur = await conn.execute(
            "SELECT COUNT(*) as c FROM menfess_history WHERE sender_id = ? AND created_at >= ?",
            (telegram_id, start_of_day_ts)
        )
        row = await cur.fetchone()
        return row["c"] if row else 0

    async def get_last_n_unique_menfess_receivers(self, conn: aiosqlite.Connection, sender_id: int, n: int) -> list[int]:
        cur = await conn.execute(
            """
            SELECT receiver_id FROM menfess_history 
            WHERE sender_id = ? 
            GROUP BY receiver_id 
            ORDER BY MAX(created_at) DESC 
            LIMIT ?
            """,
            (sender_id, n)
        )
        rows = await cur.fetchall()
        return [r["receiver_id"] for r in rows]
    # --- Games ---
    async def upsert_game_setting(self, conn: aiosqlite.Connection, game_name: str, setting_name: str, data: dict) -> None:
        data_json = json.dumps(data)
        await conn.execute(
            """
            INSERT INTO game_settings (game_name, setting_name, data_json)
            VALUES (?, ?, ?)
            ON CONFLICT(game_name, setting_name) DO UPDATE SET data_json = ?
            """,
            (game_name, setting_name, data_json, data_json)
        )
        await conn.commit()

    async def get_game_setting(self, conn: aiosqlite.Connection, game_name: str, setting_name: str) -> dict | None:
        cur = await conn.execute(
            "SELECT data_json FROM game_settings WHERE game_name = ? AND setting_name = ?",
            (game_name, setting_name)
        )
        row = await cur.fetchone()
        return json.loads(row["data_json"]) if row else None

    async def get_all_game_settings(self, conn: aiosqlite.Connection, game_name: str) -> list[str]:
        cur = await conn.execute(
            "SELECT setting_name FROM game_settings WHERE game_name = ?",
            (game_name,)
        )
        rows = await cur.fetchall()
        return [r["setting_name"] for r in rows]

    async def delete_game_setting(self, conn: aiosqlite.Connection, game_name: str, setting_name: str) -> bool:
        cur = await conn.execute(
            "DELETE FROM game_settings WHERE game_name = ? AND setting_name = ?",
            (game_name, setting_name)
        )
        await conn.commit()
        return cur.rowcount > 0

    async def start_game_session(self, conn: aiosqlite.Connection, chat_id: int, game_name: str, setting_name: str, initial_state: dict) -> int:
        state_json = json.dumps(initial_state)
        now = time.time()
        # Nonaktifkan sesi sebelumnya di chat ini
        await conn.execute(
            "UPDATE game_sessions SET is_active = 0 WHERE chat_id = ? AND is_active = 1",
            (chat_id,)
        )
        cur = await conn.execute(
            """
            INSERT INTO game_sessions (chat_id, game_name, setting_name, is_active, state_json, created_at, updated_at)
            VALUES (?, ?, ?, 1, ?, ?, ?)
            """,
            (chat_id, game_name, setting_name, state_json, now, now)
        )
        await conn.commit()
        return cur.lastrowid

    async def get_active_game_session(self, conn: aiosqlite.Connection, chat_id: int) -> aiosqlite.Row | None:
        cur = await conn.execute(
            "SELECT * FROM game_sessions WHERE chat_id = ? AND is_active = 1",
            (chat_id,)
        )
        return await cur.fetchone()

    async def get_last_ended_game_session(self, conn: aiosqlite.Connection, chat_id: int, game_name: str) -> aiosqlite.Row | None:
        cur = await conn.execute(
            "SELECT * FROM game_sessions WHERE chat_id = ? AND game_name = ? AND is_active = 0 ORDER BY updated_at DESC LIMIT 1",
            (chat_id, game_name)
        )
        return await cur.fetchone()

    async def update_game_session_state(self, conn: aiosqlite.Connection, session_id: int, new_state: dict) -> None:
        state_json = json.dumps(new_state)
        await conn.execute(
            "UPDATE game_sessions SET state_json = ?, updated_at = ? WHERE id = ?",
            (state_json, time.time(), session_id)
        )
        await conn.commit()

    async def end_game_session(self, conn: aiosqlite.Connection, session_id: int, final_state: dict = None) -> None:
        if final_state is not None:
            state_json = json.dumps(final_state)
            await conn.execute(
                "UPDATE game_sessions SET is_active = 0, state_json = ?, updated_at = ? WHERE id = ?",
                (state_json, time.time(), session_id)
            )
        else:
            await conn.execute(
                "UPDATE game_sessions SET is_active = 0, updated_at = ? WHERE id = ?",
                (time.time(), session_id)
            )
        await conn.commit()

    # --- LPM Promo & Linked Accounts ---
    async def add_linked_account(self, conn: aiosqlite.Connection, main_user_id: int, promo_user_id: int) -> bool:
        if main_user_id == promo_user_id:
            return False
        try:
            now = time.time()
            await conn.execute(
                """
                INSERT INTO linked_accounts (main_user_id, promo_user_id, created_at)
                VALUES (?, ?, ?)
                """,
                (main_user_id, promo_user_id, now)
            )
            await conn.commit()
            return True
        except Exception as _exc:
            if not _is_integrity_error(_exc):
                raise
            # Already linked
            return False

    async def get_linked_accounts(self, conn: aiosqlite.Connection, main_user_id: int) -> list[int]:
        cur = await conn.execute(
            "SELECT promo_user_id FROM linked_accounts WHERE main_user_id = ? ORDER BY created_at ASC, promo_user_id ASC",
            (main_user_id,)
        )
        rows = await cur.fetchall()
        return [int(r["promo_user_id"]) for r in rows]

    async def get_main_account_by_linked(self, conn: aiosqlite.Connection, promo_user_id: int) -> int | None:
        cur = await conn.execute(
            "SELECT main_user_id FROM linked_accounts WHERE promo_user_id = ? ORDER BY created_at ASC, main_user_id ASC LIMIT 1",
            (promo_user_id,)
        )
        row = await cur.fetchone()
        return int(row["main_user_id"]) if row else None

    async def remove_linked_account(
        self, conn: aiosqlite.Connection, main_user_id: int, promo_user_id: int
    ) -> bool:
        cur = await conn.execute(
            "DELETE FROM linked_accounts WHERE main_user_id = ? AND promo_user_id = ?",
            (main_user_id, promo_user_id),
        )
        await conn.commit()
        return self._rowcount(cur) > 0

    async def add_promo_verification(self, conn: aiosqlite.Connection, user_id: int, link: str, promo_type: str = 'lpm', status: str = 'PENDING') -> int:
        now = time.time()
        cur = await conn.execute(
            "SELECT id, status FROM promo_verifications WHERE link = ?",
            (link,)
        )
        row = await cur.fetchone()
        if row:
            req_id = row["id"]
            if row["status"] == "VALID":
                return req_id
            await conn.execute(
                "UPDATE promo_verifications SET user_id = ?, status = ?, promo_type = ?, created_at = ? WHERE id = ?",
                (user_id, status, promo_type, now, req_id)
            )
            await conn.commit()
            return req_id
        else:
            cur = await conn.execute(
                """
                INSERT INTO promo_verifications (user_id, link, status, promo_type, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, link, status, promo_type, now)
            )
            await conn.commit()
            return cur.lastrowid

    async def get_promo_link_record(self, conn: aiosqlite.Connection, link: str) -> aiosqlite.Row | None:
        cur = await conn.execute(
            "SELECT * FROM promo_verifications WHERE link = ?",
            (link,)
        )
        return await cur.fetchone()

    async def check_promo_link_exists(self, conn: aiosqlite.Connection, link: str) -> bool:
        cur = await conn.execute(
            "SELECT id FROM promo_verifications WHERE link = ? AND status = 'VALID'",
            (link,)
        )
        row = await cur.fetchone()
        return bool(row)

    async def count_valid_promos(self, conn: aiosqlite.Connection, user_id: int) -> int:
        cur = await conn.execute(
            "SELECT COUNT(id) as cnt FROM promo_verifications WHERE user_id = ? AND status = 'VALID'",
            (user_id,)
        )
        row = await cur.fetchone()
        return row["cnt"] if row else 0
    async def get_setting(self, conn: aiosqlite.Connection, key: str, default: str = "") -> str:
        cur = await conn.execute("SELECT setting_value FROM bot_settings WHERE setting_key = ?", (key,))
        row = await cur.fetchone()
        if row:
            return row["setting_value"]
        return default

    async def create_userbot_request(self, conn: aiosqlite.Connection, chat_id: str, action: str) -> int:
        cur = await conn.execute(
            """
            INSERT INTO userbot_requests (chat_id, action, status, created_at, updated_at)
            VALUES (?, ?, 'PENDING', ?, ?)
            """,
            (chat_id, action, time.time(), time.time())
        )
        await conn.commit()
        return cur.lastrowid

    async def get_userbot_request(self, conn: aiosqlite.Connection, request_id: int) -> aiosqlite.Row | None:
        cur = await conn.execute(
            "SELECT * FROM userbot_requests WHERE id = ?",
            (request_id,)
        )
        return await cur.fetchone()

    async def update_userbot_request(self, conn: aiosqlite.Connection, request_id: int, status: str, result: str = None) -> None:
        await conn.execute(
            """
            UPDATE userbot_requests 
            SET status = ?, result = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, result, time.time(), request_id)
        )
        await conn.commit()

    async def set_setting(self, conn: aiosqlite.Connection, key: str, value: str) -> None:
        await conn.execute(
            """
            INSERT OR REPLACE INTO bot_settings (setting_key, setting_value)
            VALUES (?, ?)
            """,
            (key, value)
        )
        await conn.commit()

    async def get_next_contract_seq(self, conn: aiosqlite.Connection) -> int:
        cur = await conn.execute("SELECT setting_value FROM bot_settings WHERE setting_key = 'contract_last_seq'")
        row = await cur.fetchone()
        if not row:
            # Seed from users table if not initialized yet
            cur_u = await conn.execute("SELECT profile_json FROM users")
            rows_u = await cur_u.fetchall()
            max_seq = 0
            for r in rows_u:
                try:
                    p = json.loads(r["profile_json"] or "{}")
                    s = p.get("contract_seq_no")
                    if s and isinstance(s, int) and s > max_seq:
                        max_seq = s
                except Exception:
                    pass
            next_seq = max_seq + 1
            await conn.execute(
                "INSERT INTO bot_settings (setting_key, setting_value) VALUES ('contract_last_seq', ?) "
                "ON CONFLICT(setting_key) DO UPDATE SET setting_value = excluded.setting_value",
                (str(next_seq),)
            )
            await conn.commit()
            return next_seq
        else:
            await conn.execute(
                "UPDATE bot_settings SET setting_value = CAST(setting_value AS INTEGER) + 1 WHERE setting_key = 'contract_last_seq'"
            )
            await conn.commit()
            cur2 = await conn.execute("SELECT setting_value FROM bot_settings WHERE setting_key = 'contract_last_seq'")
            row2 = await cur2.fetchone()
            return int(row2["setting_value"])

    async def increment_message_count(self, conn: aiosqlite.Connection, user_id: int, chat_id: int) -> None:
        now = time.time()
        await conn.execute(
            """
            INSERT INTO user_chat_stats (user_id, chat_id, message_count, last_active_at)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(user_id, chat_id) DO UPDATE SET
                message_count = message_count + 1,
                last_active_at = excluded.last_active_at
            """,
            (user_id, chat_id, now)
        )
        await conn.commit()

    async def get_all_users_chat_tiers(self, conn: aiosqlite.Connection) -> dict[int, str]:
        cur = await conn.execute(
            "SELECT user_id, SUM(message_count) as total_msg FROM user_chat_stats GROUP BY user_id"
        )
        rows = await cur.fetchall()
        if not rows:
            return {}
        scores = [int(r["total_msg"]) for r in rows]
        scores.sort()
        
        tiers = {}
        n = len(scores)
        for r in rows:
            uid = r["user_id"]
            score = int(r["total_msg"])
            if score == 0:
                tiers[uid] = "C"
                continue
            rank = scores.index(score)
            percentile = rank / n
            if percentile >= 0.66:
                tiers[uid] = "A"
            elif percentile >= 0.33:
                tiers[uid] = "B"
            else:
                tiers[uid] = "C"
        return tiers

    async def get_user_chat_tier(self, conn: aiosqlite.Connection, user_id: int) -> str:
        tiers = await self.get_all_users_chat_tiers(conn)
        return tiers.get(user_id, "C")

    async def add_broadcast_job(
        self,
        conn: aiosqlite.Connection,
        message_text: str,
        target_users: list[int],
        reporter_id: int
    ) -> int:
        cur = await conn.execute(
            """
            INSERT INTO broadcast_jobs (message_text, target_users_json, reporter_id)
            VALUES (?, ?, ?)
            """,
            (message_text, json.dumps(target_users), reporter_id)
        )
        await conn.commit()
        return cur.lastrowid

    async def get_pending_broadcast_job(self, conn: aiosqlite.Connection) -> aiosqlite.Row | None:
        cur = await conn.execute(
            "SELECT * FROM broadcast_jobs WHERE status = 'pending' ORDER BY id ASC LIMIT 1"
        )
        return await cur.fetchone()

    async def update_broadcast_job(
        self,
        conn: aiosqlite.Connection,
        job_id: int,
        processed_users: list[int],
        status: str
    ) -> None:
        await conn.execute(
            "UPDATE broadcast_jobs SET processed_users_json = ?, status = ? WHERE id = ?",
            (json.dumps(processed_users), status, job_id)
        )
        await conn.commit()

    async def get_group_game_permissions(self, conn: aiosqlite.Connection, chat_id: int) -> dict[str, bool]:
        cur = await conn.execute(
            "SELECT game_name, is_allowed FROM group_game_permissions WHERE chat_id = ?",
            (chat_id,)
        )
        rows = await cur.fetchall()
        return {row["game_name"]: bool(row["is_allowed"]) for row in rows}

    async def set_group_game_permission(self, conn: aiosqlite.Connection, chat_id: int, game_name: str, is_allowed: bool) -> None:
        val = 1 if is_allowed else 0
        await conn.execute(
            """
            INSERT INTO group_game_permissions (chat_id, game_name, is_allowed)
            VALUES (?, ?, ?)
            ON CONFLICT(chat_id, game_name) DO UPDATE SET is_allowed = ?
            """,
            (chat_id, game_name, val, val)
        )
        await conn.commit()

    async def is_game_allowed(self, conn: aiosqlite.Connection, chat_id: int, game_name: str) -> bool:
        cur = await conn.execute(
            "SELECT is_allowed FROM group_game_permissions WHERE chat_id = ? AND game_name = ?",
            (chat_id, game_name)
        )
        row = await cur.fetchone()
        if row:
            return bool(row["is_allowed"])
        return False

    async def add_manosraya(
        self, conn: aiosqlite.Connection, sender_id: int, message_text: str
    ) -> int:
        import time
        now = time.time()
        cur = await conn.execute(
            """
            INSERT INTO manosraya_history (sender_id, message_text, created_at)
            VALUES (?, ?, ?)
            """,
            (sender_id, message_text, now)
        )
        await conn.commit()
        return cur.lastrowid
    async def get_charyarthi_questions(
        self, conn: aiosqlite.Connection, division_id: str
    ) -> list[dict]:
        cur = await conn.execute(
            """
            SELECT id, division_id, question_order, question_text
            FROM charyarthi_questions
            WHERE division_id = ?
            ORDER BY question_order ASC, id ASC
            """,
            (division_id,)
        )
        rows = await cur.fetchall()
        return [
            {
                "id": int(r["id"]),
                "division_id": str(r["division_id"]),
                "question_order": int(r["question_order"]),
                "question_text": str(r["question_text"]),
            }
            for r in rows
        ]

    async def get_charyarthi_question_by_id(
        self, conn: aiosqlite.Connection, question_id: int
    ) -> dict | None:
        cur = await conn.execute(
            """
            SELECT id, division_id, question_order, question_text
            FROM charyarthi_questions
            WHERE id = ?
            """,
            (question_id,)
        )
        r = await cur.fetchone()
        if not r:
            return None
        return {
            "id": int(r["id"]),
            "division_id": str(r["division_id"]),
            "question_order": int(r["question_order"]),
            "question_text": str(r["question_text"]),
        }

    async def set_charyarthi_questions_bulk(
        self, conn: aiosqlite.Connection, division_id: str, questions: list[str]
    ) -> None:
        await conn.execute(
            "DELETE FROM charyarthi_questions WHERE division_id = ?",
            (division_id,)
        )
        now = time.time()
        for idx, q_text in enumerate(questions, start=1):
            await conn.execute(
                """
                INSERT INTO charyarthi_questions (division_id, question_order, question_text, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (division_id, idx, q_text.strip(), now)
            )
        await conn.commit()

    async def add_charyarthi_question(
        self, conn: aiosqlite.Connection, division_id: str, question_text: str
    ) -> int:
        cur = await conn.execute(
            "SELECT COALESCE(MAX(question_order), 0) AS max_o FROM charyarthi_questions WHERE division_id = ?",
            (division_id,)
        )
        row = await cur.fetchone()
        next_order = (int(row["max_o"]) if row and row["max_o"] is not None else 0) + 1
        now = time.time()
        cur = await conn.execute(
            """
            INSERT INTO charyarthi_questions (division_id, question_order, question_text, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (division_id, next_order, question_text.strip(), now)
        )
        await conn.commit()
        return cur.lastrowid

    async def delete_charyarthi_question(
        self, conn: aiosqlite.Connection, question_id: int
    ) -> bool:
        q = await self.get_charyarthi_question_by_id(conn, question_id)
        if not q:
            return False
        div_id = q["division_id"]
        await conn.execute("DELETE FROM charyarthi_questions WHERE id = ?", (question_id,))
        cur = await conn.execute(
            "SELECT id FROM charyarthi_questions WHERE division_id = ? ORDER BY question_order ASC, id ASC",
            (div_id,)
        )
        rows = await cur.fetchall()
        for idx, r in enumerate(rows, start=1):
            await conn.execute(
                "UPDATE charyarthi_questions SET question_order = ? WHERE id = ?",
                (idx, r["id"])
            )
        await conn.commit()
        return True

    async def clear_charyarthi_questions(
        self, conn: aiosqlite.Connection, division_id: str
    ) -> None:
        await conn.execute(
            "DELETE FROM charyarthi_questions WHERE division_id = ?",
            (division_id,)
        )
        await conn.commit()

    async def get_charyarthi_answers(
        self, conn: aiosqlite.Connection, telegram_id: int, division_id: str
    ) -> dict[int, str]:
        cur = await conn.execute(
            """
            SELECT question_id, answer_text
            FROM charyarthi_answers
            WHERE telegram_id = ? AND division_id = ?
            """,
            (telegram_id, division_id)
        )
        rows = await cur.fetchall()
        return {int(r["question_id"]): str(r["answer_text"]) for r in rows}

    async def save_charyarthi_answer(
        self,
        conn: aiosqlite.Connection,
        telegram_id: int,
        division_id: str,
        question_id: int,
        answer_text: str,
    ) -> None:
        now = time.time()
        await conn.execute(
            """
            INSERT INTO charyarthi_answers (telegram_id, division_id, question_id, answer_text, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(telegram_id, division_id, question_id)
            DO UPDATE SET answer_text = excluded.answer_text, updated_at = excluded.updated_at
            """,
            (telegram_id, division_id, question_id, answer_text.strip(), now)
        )
        await conn.commit()

    async def clear_charyarthi_user_answers(
        self, conn: aiosqlite.Connection, telegram_id: int, division_id: str | None = None
    ) -> None:
        if division_id:
            await conn.execute(
                "DELETE FROM charyarthi_answers WHERE telegram_id = ? AND division_id = ?",
                (telegram_id, division_id)
            )
        else:
            await conn.execute(
                "DELETE FROM charyarthi_answers WHERE telegram_id = ?",
                (telegram_id,)
            )
        await conn.commit()

    async def upsert_graduation_records(
        self, conn: aiosqlite.Connection, records: list[dict]
    ) -> int:
        if not records:
            return 0
        now = time.time()
        count = 0
        for r in records:
            nim = str(r.get("nim", "")).strip()
            nama = str(r.get("nama", "")).strip()
            generasi = str(r.get("generasi", "1")).strip()
            if not nim or not nama:
                continue
            raw_json = json.dumps(r, ensure_ascii=False)
            await conn.execute(
                """
                INSERT INTO graduation_records (nim, nama, generasi, data_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(nim) DO UPDATE SET
                    nama = excluded.nama,
                    generasi = excluded.generasi,
                    data_json = excluded.data_json,
                    updated_at = excluded.updated_at
                """,
                (nim, nama, generasi, raw_json, now, now),
            )
            count += 1
        await conn.commit()
        return count

    async def get_all_graduation_records_from_db(
        self, conn: aiosqlite.Connection, generasi: str | None = None
    ) -> list[dict]:
        if generasi:
            cur = await conn.execute(
                "SELECT data_json FROM graduation_records WHERE generasi = ?", (str(generasi),)
            )
        else:
            cur = await conn.execute("SELECT data_json FROM graduation_records")
        rows = await cur.fetchall()
        res = []
        for row in rows:
            try:
                res.append(json.loads(row["data_json"]))
            except Exception:
                pass
        return res

    async def log_pfp_forward(
        self,
        conn: aiosqlite.Connection,
        user_id: int,
        chat_id: int,
        channel_id: str,
        first_msg_id: int,
        last_msg_id: int,
        forwarded_count: int,
        created_at: float,
    ) -> None:
        await conn.execute(
            """
            INSERT INTO pfp_logs (
                user_id, chat_id, channel_id, first_msg_id, last_msg_id, forwarded_count, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, chat_id, str(channel_id), first_msg_id, last_msg_id, forwarded_count, created_at),
        )
        await conn.commit()

    async def get_pfp_daily_stats(
        self,
        conn: aiosqlite.Connection,
        start_ts: float,
        end_ts: float,
    ) -> list[dict]:
        cur = await conn.execute(
            """
            SELECT 
                l.user_id,
                COALESCE(u.first_name, '') AS first_name,
                COALESCE(u.username, '') AS username,
                SUM(l.forwarded_count) AS total_posts,
                COUNT(l.id) AS total_commands
            FROM pfp_logs l
            LEFT JOIN users u ON l.user_id = u.telegram_id
            WHERE l.created_at >= ? AND l.created_at <= ?
            GROUP BY l.user_id
            ORDER BY total_posts DESC, l.user_id ASC
            """,
            (start_ts, end_ts),
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_pfp_weekly_stats(
        self,
        conn: aiosqlite.Connection,
        start_ts: float,
        end_ts: float,
    ) -> list[dict]:
        cur = await conn.execute(
            """
            SELECT 
                l.user_id,
                l.forwarded_count,
                l.created_at
            FROM pfp_logs l
            WHERE l.created_at >= ? AND l.created_at <= ?
            ORDER BY l.created_at ASC
            """,
            (start_ts, end_ts),
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_pfp_kloter_stats(
        self,
        conn: aiosqlite.Connection,
        start_ts: float,
        end_ts: float,
    ) -> dict[str, int]:
        """
        Menghitung jumlah perintah /pfp yang berhasil (total_commands) dan total post masuk
        via /pfp (total_posts) pada rentang waktu kloter tertentu.
        Memanfaatkan index idx_pfp_logs_created_at.
        """
        cur = await conn.execute(
            """
            SELECT
                COUNT(id) AS total_commands,
                COALESCE(SUM(forwarded_count), 0) AS total_posts
            FROM pfp_logs
            WHERE created_at > ? AND created_at <= ?
            """,
            (start_ts, end_ts),
        )
        row = await cur.fetchone()
        if not row:
            return {"total_commands": 0, "total_posts": 0}
        return {
            "total_commands": int(row["total_commands"] or 0),
            "total_posts": int(row["total_posts"] or 0),
        }

    async def get_pfp_user_post_counts(
        self,
        conn: aiosqlite.Connection,
        user_id: int,
        start_ts: float,
        end_ts: float,
    ) -> dict[str, int]:
        """
        Post ter-forward satu user: hari ini (start_ts–end_ts, batas WIB pemanggil) dan total sepanjang waktu.
        Satu query; WHERE user_id memakai idx_pfp_logs_user_date.
        """
        cur = await conn.execute(
            """
            SELECT
                COALESCE(SUM(forwarded_count), 0) AS total,
                COALESCE(SUM(
                    CASE WHEN created_at >= ? AND created_at <= ? THEN forwarded_count ELSE 0 END
                ), 0) AS today
            FROM pfp_logs
            WHERE user_id = ?
            """,
            (start_ts, end_ts, user_id),
        )
        row = await cur.fetchone()
        if not row:
            return {"today": 0, "total": 0}
        return {
            "today": int(row["today"] or 0),
            "total": int(row["total"] or 0),
        }

    async def create_warkat_codes(
        self,
        conn: aiosqlite.Connection,
        codes_data: list[tuple[str, float, int, float, int, int]],
    ) -> None:
        """
        Menyimpan banyak kode warkat sekaligus.
        Format tuple: (code, created_at, created_by, expires_charya, created_gen, max_generasi)
        """
        for code, created_at, created_by, expires_charya, created_gen, max_generasi in codes_data:
            await conn.execute(
                """
                INSERT INTO warkat_codes (
                    code, created_at, created_by, expires_charya, created_gen, max_generasi
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (code, created_at, created_by, expires_charya, created_gen, max_generasi),
            )
        await conn.commit()

    async def get_warkat_code(
        self,
        conn: aiosqlite.Connection,
        code: str,
    ) -> dict | None:
        """Mengambil data warkat berdasarkan kodenya."""
        cur = await conn.execute(
            "SELECT * FROM warkat_codes WHERE code = ?",
            (code.strip().upper(),),
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def redeem_warkat_code(
        self,
        conn: aiosqlite.Connection,
        code: str,
        user_id: int,
        chosen_track: str,
        div1: str | None = None,
        div2: str | None = None,
        div3: str | None = None,
    ) -> bool:
        """
        Mengklaim warkat secara atomik.
        Returns True jika berhasil, False jika warkat sudah pernah digunakan.
        """
        cur = await conn.execute(
            """
            UPDATE warkat_codes
            SET used_by = ?, used_at = ?, chosen_track = ?, charya_div_1 = ?, charya_div_2 = ?, charya_div_3 = ?
            WHERE code = ? AND used_by IS NULL
            """,
            (user_id, time.time(), chosen_track, div1, div2, div3, code.strip().upper()),
        )
        await conn.commit()
        return getattr(cur, "rowcount", 0) > 0

    async def get_available_warkat_codes(
        self,
        conn: aiosqlite.Connection,
    ) -> list[dict]:
        """Mengambil daftar kode warkat yang belum digunakan."""
        cur = await conn.execute(
            "SELECT * FROM warkat_codes WHERE used_by IS NULL ORDER BY created_at DESC"
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]


__all__ = [
    "Database",
    "DB_PATH",
    "ROLE_OWNER",
    "ROLE_ADMIN",
    "ROLE_INTERNAL",
    "ROLE_BEM",
    "ROLE_STUDENT",
    "ROLE_PUBLIC",
]
