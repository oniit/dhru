from __future__ import annotations

import json
import sqlite3
from unittest.mock import patch

import pytest

from bot import kic_card, kts_card, settings
from bot.database import (
    CHOICES_MIGRATION_KEY,
    ROLE_BEM,
    ROLE_CHARYARTHI,
    ROLE_INTERNAL,
    ROLE_STUDENT,
    SCHEMA,
    Database,
    normalize_profile_choice_fields,
)
from bot.handlers import ai, attendance, common, tugas


class _AsyncCursor:
    def __init__(self, cur: sqlite3.Cursor) -> None:
        self._cur = cur
        self.rowcount = cur.rowcount
        self.lastrowid = cur.lastrowid

    async def fetchone(self):
        return self._cur.fetchone()

    async def fetchall(self):
        return self._cur.fetchall()


class _MemConn:
    def __init__(self) -> None:
        self.raw = sqlite3.connect(":memory:")
        self.raw.row_factory = sqlite3.Row
        self.raw.executescript(SCHEMA)
        self.executes: list[str] = []

    async def execute(self, sql: str, params=()):
        self.executes.append(sql)
        cur = self.raw.execute(sql, params)
        return _AsyncCursor(cur)

    async def commit(self):
        self.raw.commit()

    async def close(self):
        self.raw.close()


def test_choices_canonical_ids_legacy_fallback_and_labels():
    # Kelas kod & fallback ID lama kdo
    assert settings.canonical_choice_id("classes", "kdo") == "kod"
    assert settings.canonical_choice_id("classes", "kod") == "kod"
    assert settings.choice_label("classes", "kod") == "Kimia Organik Dasar"
    assert settings.choice_label("classes", "kdo") == "Kimia Organik Dasar"
    assert settings.multi_choice_labels("classes", ["kd", "kdo", "kod"]) == "Kimia Dasar, Kimia Organik Dasar"
    assert attendance._class_label("kdo") == "Kimia Organik Dasar"
    assert tugas._class_label("kdo") == "Kimia Organik Dasar"

    # Kabiro Akademik & Kabiro Umum + fallback warek1/warek2
    assert settings.canonical_choice_id("positions", "warek1") == "kabiro_akademik"
    assert settings.canonical_choice_id("positions", "warek2") == "kabiro_umum"
    assert settings.canonical_choice_id("position_details", "d_warek1") == "d_kabiro_akademik"
    assert settings.canonical_choice_id("position_details", "d_warek2") == "d_kabiro_umum"
    assert settings.choice_label("position_details", "d_kabiro_akademik") == "Kepala Biro Akademik"
    assert settings.choice_label("position_details", "d_warek1") == "Kepala Biro Akademik"
    assert settings.choice_label("position_details", "d_kabiro_umum") == "Kepala Biro Umum"
    assert settings.choice_label("position_details", "d_warek2") == "Kepala Biro Umum"
    assert settings.resolve_highest_position_id(["d_dosen", "d_warek1"]) == "kabiro_akademik"

    # BEM tanpa kata Hara + fallback ID lama
    assert settings.canonical_choice_id("bem_positions", "bem_hara_vistara") == "bem_vistara"
    assert settings.choice_label("bem_positions", "bem_hara_vistara") == "Vistara"
    assert settings.choice_label("bem_positions", "bem_samvada") == "Samvāda"

    # Unknown custom ID passes through untouched
    assert settings.canonical_choice_id("classes", "if101") == "if101"


def test_yaml_driven_divisions_aliases_and_capabilities():
    divs = settings.get_charyarthi_divisions()
    div_ids = {d[0] for d in divs}
    for must_have in ("d_dekan", "d_guru_besar", "d_dosen", "d_coach", "d_pembina", "d_editor", "d_hrd", "d_sarpras", "d_mpps"):
        assert must_have in div_ids
    for must_exclude in ("d_rektor", "d_sekre", "d_kabiro_akademik", "d_kabiro_umum", "d_warek3", "d_pr", "d_pfp", "d_eksternal", "d_lain", "p_panitia_ospek"):
        assert must_exclude not in div_ids

    # Resolusi divisi sepenuhnya berbasis YAML (aliases, diacritics, legacy_ids, labels)
    assert settings.resolve_division_id("mpps") == "d_mpps"
    assert settings.resolve_division_id("eksternal") == "d_mpps"
    assert settings.resolve_division_id("hubungan_eksternal") == "d_mpps"
    assert settings.resolve_division_id("editorial") == "d_editor"
    assert settings.resolve_division_id("konten") == "d_editor"
    assert settings.resolve_division_id("sdm") == "d_hrd"
    assert settings.resolve_division_id("gurubesar") == "d_guru_besar"
    assert settings.resolve_division_id("karyacharya") == "d_mpps"
    assert settings.resolve_division_id("humas") is None
    assert settings.resolve_division_id("pfp") is None

    # Capabilities & card cache fingerprint
    assert settings.profile_has_capability({"position_detail": ["d_dekan"]}, "dekan") is True
    assert settings.profile_has_capability({"position_detail": ["d_hrd"]}, "sdm") is True
    assert settings.profile_has_capability({"position_detail": ["d_umum_sdm"]}, "sdm") is True
    assert settings.profile_has_capability({"position_detail": ["d_guru_besar"]}, "general_classes") is True
    assert common.is_pfp_division_profile({"position": "pfp", "position_detail": ["d_pfp"]}) is False

    fp1 = settings.compute_choices_fingerprint(settings.CHOICES)
    kic_p1 = kic_card.cache_payload_for_profile({"position_detail": ["d_warek1"]}, 10, ROLE_INTERNAL)
    kts_p1 = kts_card.cache_payload_for_profile({"bem_position": "bem_hara_nirmana"}, 20)
    assert kic_p1["choices_fp"] == fp1
    assert kts_p1["choices_fp"] == fp1
    assert kts_p1["bem_position"] == "bem_nirmana"

    # Simulasikan perubahan label tanpa ubah ID -> fingerprint & summary AI ikut berubah
    mutated = json.loads(json.dumps(settings.CHOICES))
    mutated["classes"][5]["label"] = "Kimia Organik Lanjutan"
    fp2 = settings.compute_choices_fingerprint(mutated)
    assert fp2 != fp1
    with patch.object(settings, "CHOICES", mutated):
        summary = ai._build_choices_summary()
        assert "Kimia Organik Lanjutan" in summary


@pytest.mark.asyncio
async def test_forced_db_migration_and_idempotency():
    conn = _MemConn()
    db = Database()
    try:
        # Seed legacy data in all affected tables
        users_seed = [
            (101, ROLE_INTERNAL, {"full_name": "Kabiro Acad", "position": "warek1", "position_detail": ["d_warek1", "d_pfp"]}),
            (102, ROLE_INTERNAL, {"full_name": "Ex PFP Only", "position": "pfp", "position_detail": ["d_pfp"]}),
            (103, ROLE_INTERNAL, {"full_name": "Dosen Kimia", "position": "dosen", "position_detail": ["d_dosen"], "teaching_classes": ["kdo", "kd"]}),
            (104, ROLE_BEM, {"full_name": "Anak BEM", "major": "ik", "faculty": "fmipa", "bem_position": "bem_hara_samvada", "class_enrolled": ["kdo"]}),
            (105, ROLE_CHARYARTHI, {"full_name": "Pelamar", "target_division_1": "d_pr", "target_division_2": "d_warek2", "accepted_division": "d_pfp"}),
            (106, ROLE_STUDENT, {"full_name": "Student Kimia", "major": "ik", "faculty": "fmipa", "class_enrolled": ["kdo"]}),
        ]
        for uid, role, prof in users_seed:
            await conn.execute(
                "INSERT INTO users (telegram_id, username, first_name, role, profile_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (uid, f"u{uid}", f"N{uid}", role, json.dumps(prof), 10.0 + uid, 10.0 + uid),
            )

        await conn.execute(
            "INSERT INTO profile_change_requests (telegram_id, proposed_json, status, created_at) VALUES (?, ?, ?, ?)",
            (103, json.dumps({"teaching_classes": ["kdo"], "position_detail": ["d_warek1", "d_pr"]}), "pending", 100.0),
        )
        await conn.execute(
            "INSERT INTO attendance_sessions (class_id, title, opened_by, opened_at) VALUES (?, ?, ?, ?)",
            ("kdo", "Sesi Kimia", 103, 100.0),
        )
        await conn.execute(
            "INSERT INTO task_assignments (class_id, title, created_by, created_at) VALUES (?, ?, ?, ?)",
            ("kdo", "Tugas 1", 103, 100.0),
        )
        for div_id, qtxt in (("d_pr", "Soal Humas"), ("d_pfp", "Soal PFP"), ("d_dosen", "Soal Dosen"), ("d_warek1", "Soal Lama")):
            await conn.execute(
                "INSERT INTO charyarthi_questions (division_id, question_order, question_text, created_at) VALUES (?, ?, ?, ?)",
                (div_id, 1, qtxt, 100.0),
            )
            await conn.execute(
                "INSERT INTO charyarthi_answers (telegram_id, division_id, question_id, answer_text, updated_at) VALUES (?, ?, ?, ?, ?)",
                (105, div_id, 1, "Jawaban", 100.0),
            )
        await conn.execute(
            "INSERT INTO warkat_codes (code, created_at, created_by, expires_charya, created_gen, max_generasi, charya_div_1, charya_div_2, charya_div_3) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("WRK001", 100.0, 1, 200.0, 1, 2, "d_pr", "d_warek2", "d_pfp"),
        )
        await conn.commit()

        # Run migration
        stats = await db.ensure_choices_migrated(conn)
        assert stats is not None
        assert stats["users_updated"] == 6
        assert stats["requests_updated"] == 1
        assert stats["attendance_sessions_updated"] == 1
        assert stats["task_assignments_updated"] == 1
        assert stats["warkat_codes_updated"] >= 2

        # Verify users migrated accurately
        p101 = json.loads((await (await conn.execute("SELECT profile_json FROM users WHERE telegram_id=101")).fetchone())["profile_json"])
        assert p101["position"] == "kabiro_akademik"
        assert p101["position_detail"] == ["d_kabiro_akademik"]

        p102 = json.loads((await (await conn.execute("SELECT profile_json FROM users WHERE telegram_id=102")).fetchone())["profile_json"])
        assert p102.get("position") is None
        assert p102["position_detail"] == []

        p103 = json.loads((await (await conn.execute("SELECT profile_json FROM users WHERE telegram_id=103")).fetchone())["profile_json"])
        assert p103["teaching_classes"] == ["kod", "kd"]

        p104 = json.loads((await (await conn.execute("SELECT profile_json FROM users WHERE telegram_id=104")).fetchone())["profile_json"])
        assert p104["bem_position"] == "bem_samvada"
        assert p104["class_enrolled"] == ["kod"]

        p105 = json.loads((await (await conn.execute("SELECT profile_json FROM users WHERE telegram_id=105")).fetchone())["profile_json"])
        assert "target_division_1" not in p105
        assert p105["target_division_2"] == "d_kabiro_umum"
        assert "accepted_division" not in p105

        # Verify requests, sessions, assignments, charyarthi, warkat
        req_p = json.loads((await (await conn.execute("SELECT proposed_json FROM profile_change_requests")).fetchone())["proposed_json"])
        assert req_p["teaching_classes"] == ["kod"]
        assert req_p["position_detail"] == ["d_kabiro_akademik"]

        assert (await (await conn.execute("SELECT class_id FROM attendance_sessions")).fetchone())["class_id"] == "kod"
        assert (await (await conn.execute("SELECT class_id FROM task_assignments")).fetchone())["class_id"] == "kod"

        rem_q = {r["division_id"] for r in await (await conn.execute("SELECT division_id FROM charyarthi_questions")).fetchall()}
        assert rem_q == {"d_dosen", "d_kabiro_akademik"}

        w_row = await (await conn.execute("SELECT charya_div_1, charya_div_2, charya_div_3 FROM warkat_codes")).fetchone()
        assert w_row["charya_div_1"] is None
        assert w_row["charya_div_2"] == "d_kabiro_umum"
        assert w_row["charya_div_3"] is None

        # Verify idempotency flag prevents full-table scans on next startup
        flag_row = await (await conn.execute("SELECT setting_value FROM bot_settings WHERE setting_key = ?", (CHOICES_MIGRATION_KEY,))).fetchone()
        assert flag_row["setting_value"] == "done"

        conn.executes.clear()
        second_run = await db.ensure_choices_migrated(conn)
        assert second_run is None
        assert len(conn.executes) == 1  # single PK check in bot_settings only!
        assert "bot_settings" in conn.executes[0]

        # Normal helper unit check
        norm, chg = normalize_profile_choice_fields({"teaching_classes": "kdo"}, strip_removed=False)
        assert chg is True and norm["teaching_classes"] == "kod"
    finally:
        await conn.close()
