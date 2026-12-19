"""Load env + YAML config. Edit config/*.yaml to change fields and dropdowns."""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


@dataclass
class FieldDef:
    key: str
    label: str
    type: str  # text | choice | multi_choice
    choices_key: str | None
    required: bool
    # Jika diisi (mis. faculty): hanya opsi yang punya `faculty: <id>` sama di choices.yaml
    filter_by_field: str | None = None
    # Jika None, field berlaku untuk semua peran. Contoh: roles: [student]
    roles: tuple[str, ...] | None = None


def _load_yaml(name: str) -> dict:
    path = ROOT / "config" / name
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_choices() -> dict[str, list[dict]]:
    data = _load_yaml("choices.yaml")
    out: dict[str, list[dict]] = {}
    for k, v in data.items():
        if isinstance(v, list):
            out[k] = v
    return out


def load_profile_fields() -> tuple[list[FieldDef], list[str]]:
    data = _load_yaml("profile_fields.yaml")
    raw_fields = data.get("fields") or []
    fields: list[FieldDef] = []
    for row in raw_fields:
        r = row.get("roles")
        roles_tuple: tuple[str, ...] | None = None
        if isinstance(r, list) and r:
            roles_tuple = tuple(str(x) for x in r)
        fields.append(
            FieldDef(
                key=row["key"],
                label=row.get("label", row["key"]),
                type=row.get("type", "text"),
                choices_key=row.get("choices_key"),
                required=bool(row.get("required", False)),
                filter_by_field=row.get("filter_by_field"),
                roles=roles_tuple,
            )
        )
    display = data.get("profile_display") or [f.key for f in fields]
    return fields, display


CHOICES = load_choices()
PROFILE_FIELDS, PROFILE_DISPLAY_KEYS = load_profile_fields()


def compute_choices_fingerprint(choices: dict | None = None) -> str:
    data = CHOICES if choices is None else choices
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


CHOICES_FINGERPRINT = compute_choices_fingerprint(CHOICES)

_raw_token = os.environ.get("BOT_TOKEN", "").strip()
BOT_TOKEN = _raw_token.split("#")[0].strip() if _raw_token else ""
OWNER_ID = int(os.environ.get("OWNER_ID", "0") or 0)
TESTER_ID = int(os.environ.get("TESTER_ID", "0") or 0)
GENERATION_CODE = (os.environ.get("GENERATION_CODE") or "01").strip().zfill(2)

_api_id = os.environ.get("API_ID", "").strip()
API_ID = int(_api_id) if _api_id else 0
API_HASH = os.environ.get("API_HASH", "").strip()

_fg = os.environ.get("PETINGGI_GID", "").strip()
PETINGGI_GID = int(_fg) if _fg else None

_bc = os.environ.get("BACKUP_CH_ID", "").strip()
BACKUP_CH_ID = int(_bc) if _bc else None

_pc = os.environ.get("PRESENCE_CH_ID", "").strip()
PRESENCE_CH_ID = int(_pc) if _pc else None

_tc = os.environ.get("TASK_CH_ID", "").strip()
TASK_CH_ID = int(_tc) if _tc else None

_eg = os.environ.get("EDITOR_GID", "").strip()
EDITOR_GID = int(_eg) if _eg else None

_mc = os.environ.get("MENFESS_CH_ID", "").strip()
MENFESS_CH_ID = int(_mc) if _mc else None

_manos = os.environ.get("MANOS_CH_ID", "").strip()
MANOS_CH_ID = int(_manos) if _manos else None

_keep_c = os.environ.get("KEEP_CH_ID", "").strip()
KEEP_CH_ID = int(_keep_c) if _keep_c else None

_post_c = os.environ.get("POST_CH_ID", "").strip()
POST_CH_ID = int(_post_c) if _post_c else None

# Jadwal kloter otomatis Keep -> Poster (jam, menit) dalam WIB (Asia/Jakarta).
KEEP_KLOTER_TIMES: tuple[tuple[int, int], ...] = (
    (15, 0),
    (17, 59),
    (19, 0),
    (22, 5),
)


def format_keep_kloter_label(hour: int, minute: int) -> str:
    """Format label kloter Keep -> Poster, misal '15:00 WIB'."""
    return f"{hour:02d}:{minute:02d} WIB"


def format_keep_kloter_schedule_text(
    times: tuple[tuple[int, int], ...] = KEEP_KLOTER_TIMES,
) -> str:
    """Format daftar jadwal kloter otomatis untuk tampilan HTML Telegram."""
    labels = [f"<b>{format_keep_kloter_label(h, m)}</b>" for h, m in times]
    if not labels:
        return "—"
    if len(labels) == 1:
        return labels[0]
    return ", ".join(labels[:-1]) + f" dan {labels[-1]}"


_maba_chs = os.environ.get("MABA_CH_IDS", "").strip()
MABA_CH_IDS = [int(x.strip()) for x in _maba_chs.split(",") if x.strip()] if _maba_chs else []

_pendaftar_ch = os.environ.get("PENDAFTAR_CH_ID", "").strip()
PENDAFTAR_CH_ID = int(_pendaftar_ch) if _pendaftar_ch else None

_kelompok_gid = os.environ.get("KELOMPOK_GID", "").strip()
KELOMPOK_GID = int(_kelompok_gid) if _kelompok_gid else None

_ospek_gid = os.environ.get("OSPEK_GID", "").strip()
OSPEK_GID = int(_ospek_gid) if _ospek_gid else None

MABA_GROUP_LINK = os.environ.get("MABA_GROUP_LINK", "").strip()

_sdm_ch = os.environ.get("SDM_CH_ID", "").strip()
_sdm_gid = os.environ.get("SDM_GID", "").strip()
SDM_CH_ID = int(_sdm_ch) if _sdm_ch else (int(_sdm_gid) if _sdm_gid else None)
SDM_GID = SDM_CH_ID
SDM_GROUP_ID = int(_sdm_gid) if _sdm_gid else None

CHARYARTHI_GFORM_LINK = os.environ.get("CHARYARTHI_GFORM_LINK", "https://s.id/DhruvaForm").strip()
_charyarthi_open = os.environ.get("CHARYARTHI_OPREC_OPEN", "1").strip().lower()
CHARYARTHI_OPREC_OPEN = _charyarthi_open in ("1", "true", "yes")

# Gemini Public AI (/ai) Configuration
def _parse_pos_int_env(name: str, default: int, minimum: int = 0) -> int:
    raw = os.environ.get(name, "").strip().split("#", 1)[0].strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip().split("#", 1)[0].strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip().split("#", 1)[0].strip() or "gemini-3.5-flash-lite"
GEMINI_THINKING_LEVEL = os.environ.get("GEMINI_THINKING_LEVEL", "MINIMAL").strip().split("#", 1)[0].strip().upper() or "MINIMAL"
GEMINI_SYSTEM_PROMPT = os.environ.get(
    "GEMINI_SYSTEM_PROMPT",
    "Jawab ringkas dan ramah dalam Bahasa Indonesia klasik-akademik (EYD modern, diksi sopan berwibawa seperti warta/terhimpun/kiranya/perkenankan, tanpa ejaan oe/dj, tidak lebay).",
).strip()
GEMINI_MAX_TOKENS = _parse_pos_int_env("GEMINI_MAX_TOKENS", 800, minimum=64)
AI_HISTORY_TURNS = _parse_pos_int_env("AI_HISTORY_TURNS", 4, minimum=0)
AI_COOLDOWN_SEC = _parse_pos_int_env("AI_COOLDOWN_SEC", 10, minimum=0)


_LEGACY_CHARYARTHI_EXCLUDED = frozenset({
    "d_rektor", "d_sekre", "d_kabiro_akademik", "d_kabiro_umum",
    "d_warek1", "d_warek2", "d_warek3",
    "p_panitia_ospek", "d_eksternal", "d_lain",
})

_DEFAULT_CAPABILITIES: dict[str, set[str]] = {
    "sekre": {"d_sekre"},
    "dekan": {"d_dekan"},
    "staff_faculty": {"d_dekan"},
    "lecturer": {"d_dosen", "d_guru_besar", "d_coach", "p_panitia_ospek"},
    "general_classes": {"d_guru_besar"},
    "major_classes": {"d_dosen"},
    "club_enrolled": {"d_coach"},
    "pembina_bem": {"d_pembina"},
    "sdm": {"d_hrd", "d_umum_sdm"},
    "ospek": {"p_panitia_ospek"},
}


def _fold_choice_text(text: str | None) -> str:
    """Normalisasi teks pilihan (hapus diakritik, samakan pemisah _/- menjadi spasi, lowercase)."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", plain.replace("_", " ").replace("-", " ")).strip().lower()


def _normalize_id_list_arg(raw) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if x is not None and str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    return []


def find_choice_item(choices_key: str, choice_id: str | None) -> dict | None:
    """Cari entri YAML berdasarkan `id` kanonik maupun `legacy_ids`."""
    target = str(choice_id or "").strip()
    if not target:
        return None
    items = CHOICES.get(choices_key, [])
    for item in items:
        if str(item.get("id") or "") == target:
            return item
    for item in items:
        legacy = item.get("legacy_ids") or []
        if target in [str(x) for x in legacy]:
            return item
    return None


def canonical_choice_id(choices_key: str, choice_id: str | None) -> str:
    """Petakan ID lama (`legacy_ids`) ke ID kanonik saat ini; biarkan apa adanya jika tak dikenal."""
    target = str(choice_id or "").strip()
    if not target:
        return ""
    item = find_choice_item(choices_key, target)
    if item and item.get("id"):
        return str(item["id"])
    return target


def canonical_choice_ids(choices_key: str, raw) -> list[str]:
    """Normalisasi list/string ID pilihan menjadi list ID kanonik tanpa duplikat."""
    out: list[str] = []
    for x in _normalize_id_list_arg(raw):
        cid = canonical_choice_id(choices_key, x)
        if cid and cid not in out:
            out.append(cid)
    return out


def legacy_id_map(choices_key: str) -> dict[str, str]:
    """Bangun peta `{legacy_id: canonical_id}` langsung dari `config/choices.yaml`."""
    mapping: dict[str, str] = {}
    for item in CHOICES.get(choices_key, []):
        cid = str(item.get("id") or "").strip()
        if not cid:
            continue
        for old_id in item.get("legacy_ids") or []:
            old_s = str(old_id).strip()
            if old_s and old_s != cid:
                mapping[old_s] = cid
    return mapping


def is_general_class_item(item: dict) -> bool:
    cid = str(item.get("id") or "")
    return bool(item.get("is_general")) or cid.startswith("umum_")


def is_maba_class_item(item: dict) -> bool:
    cid = str(item.get("id") or "")
    return bool(item.get("is_maba_only")) or cid == "ospek_maba"


def choice_ids_with_capability(capability: str, *, choices_key: str = "position_details") -> set[str]:
    """Kembalikan seluruh ID jabatan yang memiliki capability tertentu dari YAML (plus fallback default)."""
    ids = set(_DEFAULT_CAPABILITIES.get(capability, set()))
    for item in CHOICES.get(choices_key, []):
        iid = str(item.get("id") or "").strip()
        if not iid:
            continue
        caps = [str(c) for c in (item.get("capabilities") or [])]
        if capability in caps:
            ids.add(iid)
            for leg in item.get("legacy_ids") or []:
                ids.add(str(leg).strip())
    return ids


def profile_has_capability(profile: dict | None, capability: str) -> bool:
    """Cek apakah profil punya jabatan (termasuk `legacy_ids` & kompatibilitas `bem_position`) dengan capability tertentu."""
    if not profile:
        return False
    raw_jabs = _normalize_id_list_arg(profile.get("position_detail")) + _normalize_id_list_arg(profile.get("bem_position"))
    jabs = set(raw_jabs) | set(canonical_choice_ids("position_details", raw_jabs))
    cap_ids = choice_ids_with_capability(capability)
    if jabs & cap_ids:
        return True
    if capability == "pembina_bem" and canonical_choice_id("positions", profile.get("position")) == "pembina":
        return True
    return False


def resolve_highest_position_id(position_detail_ids) -> str | None:
    """Tentukan `position` (पदवी) prioritas tertinggi dari daftar `position_detail`."""
    detail_ids = canonical_choice_ids("position_details", position_detail_ids)
    if not detail_ids:
        return None
    detail_set = set(detail_ids)
    positions: list[str] = []
    for item in CHOICES.get("position_details", []):
        iid = str(item.get("id") or "")
        if iid in detail_set:
            pos = canonical_choice_id("positions", item.get("position"))
            if pos and pos not in positions:
                positions.append(pos)
    if not positions:
        return None
    pos_order = {str(item.get("id")): i for i, item in enumerate(CHOICES.get("positions", []))}
    return min(positions, key=lambda p: pos_order.get(p, 999))


def get_charyarthi_divisions() -> list[tuple[str, str]]:
    """Daftar divisi yang terbuka untuk pendaftaran Chāryārthī (dikontrol via `charyarthi_open` di YAML)."""
    items = []
    for item in CHOICES.get("position_details", []):
        iid = str(item.get("id", ""))
        if not iid:
            continue
        if "charyarthi_open" in item:
            if not item.get("charyarthi_open"):
                continue
        elif iid in _LEGACY_CHARYARTHI_EXCLUDED:
            continue
        items.append((iid, str(item.get("label", iid))))
    return items


def get_division_label(div_id: str | None) -> str:
    if not div_id:
        return "—"
    return choice_label("position_details", div_id)


def resolve_division_id(query: str | None) -> str | None:
    """Resolusi input divisi berdasarkan ID, prefix, `legacy_ids`, `aliases`, maupun label di YAML."""
    if not query:
        return None
    q_raw = query.strip().lower()
    q_fold = _fold_choice_text(query)
    if not q_fold:
        return None

    open_ids = {did for did, _ in get_charyarthi_divisions()}
    pos_labels = {
        str(p.get("id")): _fold_choice_text(str(p.get("label", "")))
        for p in CHOICES.get("positions", [])
        if p.get("id")
    }
    candidates = [
        item for item in CHOICES.get("position_details", [])
        if str(item.get("id") or "") in open_ids
    ]

    # 1. Exact ID / tanpa prefix d_ atau p_ / legacy_ids
    for item in candidates:
        did = str(item.get("id") or "")
        clean = did[2:] if did.startswith(("d_", "p_")) else did
        legacy_norms = {_fold_choice_text(str(x)) for x in (item.get("legacy_ids") or [])}
        legacy_stripped = {
            _fold_choice_text(str(x)[2:] if str(x).startswith(("d_", "p_")) else str(x))
            for x in (item.get("legacy_ids") or [])
        }
        if did.lower() == q_raw or clean.lower() == q_raw or q_fold in legacy_norms or q_fold in legacy_stripped:
            return did

    # 2. Exact match pada aliases atau label (setelah fold diakritik & pemisah)
    for item in candidates:
        did = str(item.get("id") or "")
        lbl_fold = _fold_choice_text(str(item.get("label") or did))
        alias_folds = {_fold_choice_text(str(a)) for a in (item.get("aliases") or [])}
        pos_fold = pos_labels.get(str(item.get("position") or ""), "")
        if q_fold == lbl_fold or q_fold in alias_folds or (pos_fold and q_fold in pos_fold.split()):
            return did

    # 3. Substring fallback pada label, alias, atau nama posisi Sansekerta
    for item in candidates:
        did = str(item.get("id") or "")
        lbl_fold = _fold_choice_text(str(item.get("label") or did))
        alias_folds = [_fold_choice_text(str(a)) for a in (item.get("aliases") or [])]
        pos_fold = pos_labels.get(str(item.get("position") or ""), "")
        if q_fold in lbl_fold or any(q_fold in a for a in alias_folds) or (pos_fold and q_fold in pos_fold):
            return did
    return None

# Agra Rewards Configuration
_rewards = _load_yaml("rewards.yaml")
AGRA_REWARD_CLASS_HADIR = int(_rewards.get("class_hadir", 25))
AGRA_REWARD_CLASS_IZIN = int(_rewards.get("class_izin", 10))
AGRA_REWARD_STAFF_AUTO = int(_rewards.get("staff_auto", 2))
AGRA_REWARD_LENGKAPI = int(_rewards.get("lengkapi", 15))
AGRA_REWARD_TUGAS = int(_rewards.get("tugas", 35))
AGRA_REWARD_TUGAS_MABA = int(_rewards.get("tugas_maba", 15))
AGRA_REWARD_MABA_AUTO = int(_rewards.get("maba_auto", 5))

_maba_gids = os.environ.get("MABA_GROUP_GIDS", "").strip()
MABA_GROUP_GIDS = [int(x.strip()) for x in _maba_gids.split(",") if x.strip()] if _maba_gids else []

MABA_GROUP_NAMES = {
    1: "Pramoerdita",
    2: "Nusapraja",
    3: "Candrakirana",
    4: "Purnawijaya",
}



def _parse_id_list(s: str | None) -> set[int]:
    if not s:
        return set()
    out: set[int] = set()
    for part in s.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.add(int(part))
        except ValueError:
            pass
    return out


ADMIN_IDS = _parse_id_list(os.environ.get("ADMIN_IDS"))

# Legacy placeholder from spec — map to OWNER_ID in docs; runtime uses OWNER_ID + ADMIN_IDS


def is_owner(user_id: int) -> bool:
    return user_id == OWNER_ID and OWNER_ID != 0


def is_admin_elevated(user_id: int) -> bool:
    return is_owner(user_id) or user_id in ADMIN_IDS


def choice_label(choices_key: str, choice_id: str | None) -> str:
    if not choice_id:
        return "—"
    item = find_choice_item(choices_key, choice_id)
    if item:
        return str(item.get("label", choice_id))
    return str(choice_id)


def filtered_choice_items(field_def: FieldDef, profile: dict) -> list[dict]:
    """Opsi untuk field choice/multi_choice; filter by `faculty` di tiap item jika filter_by_field di-set."""
    key = field_def.choices_key or ""
    raw = list(CHOICES.get(key, []))

    if key == "classes":
        is_gb = profile_has_capability(profile, "general_classes")
        filtered = []
        for item in raw:
            gen = is_general_class_item(item)
            if is_gb and not gen:
                continue
            if not is_gb and gen:
                continue
            filtered.append(item)
        raw = filtered

    parent_key = field_def.filter_by_field
    if not parent_key:
        return raw
    parent_val = profile.get(parent_key)
    if not parent_val:
        return []
    out: list[dict] = []
    for item in raw:
        fac = item.get("faculty")
        if fac is None or fac == "":
            out.append(item)
        elif fac == parent_val:
            out.append(item)
    return out


def is_choice_allowed_for_profile(
    field_def: FieldDef, profile: dict, choice_id: str
) -> bool:
    key = field_def.choices_key or ""
    allowed = {str(x.get("id")) for x in filtered_choice_items(field_def, profile)}
    canon = canonical_choice_id(key, choice_id) if key else choice_id
    return choice_id in allowed or canon in allowed


def field_applies_to_role(field_def: FieldDef, role: str, profile: dict | None = None) -> bool:
    if field_def.key == "staff_faculty":
        return profile_has_capability(profile, "staff_faculty")

    if field_def.key == "club_enrolled":
        if role in ("student", "bem"):
            return True
        return profile_has_capability(profile, "club_enrolled")

    if field_def.key == "teaching_classes":
        return (
            profile_has_capability(profile, "major_classes")
            or profile_has_capability(profile, "general_classes")
        )

    if field_def.roles is None:
        return True
    return role in field_def.roles


def multi_choice_labels(choices_key: str, ids: list[str] | None) -> str:
    if not ids:
        return "—"
    order = [str(x.get("id")) for x in CHOICES.get(choices_key, [])]
    rank = {cid: i for i, cid in enumerate(order)}
    deduped = canonical_choice_ids(choices_key, ids)
    sorted_ids = sorted(deduped, key=lambda x: rank.get(x, 999))
    return ", ".join(choice_label(choices_key, i) for i in sorted_ids)
