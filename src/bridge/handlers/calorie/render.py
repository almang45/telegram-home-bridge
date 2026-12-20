"""Every text the calorie handler sends: fixed strings and templates filled from stored fields."""

from collections.abc import Sequence
from datetime import date
from zoneinfo import ZoneInfo

from bridge.core.updates import Button, Command
from bridge.handlers.calorie.estimate import ClarifyTopic, one_line
from bridge.handlers.calorie.photos import RejectReason
from bridge.storage.calorie_repo import Meal, Preset, User

MAX_ITEMS_SHOWN = 12
# Item names per meal on one /today line.
MAX_NAMES_PER_LINE = 3
# A daily target outside this is a typo, not a plan (config allows a wider starting range).
TARGET_MIN_KCAL = 1000
TARGET_MAX_KCAL = 5000
PRESET_NAME_MAX = 32
MAX_RECAP_NAME = 32
UNNAMED_USER = "Tanpa nama"
_WEEKDAYS = ("Sen", "Sel", "Rab", "Kam", "Jum", "Sab", "Min")

COMMANDS = (
    Command("today", "Ringkasan makan hari ini"),
    Command("week", "Total kalori 7 hari terakhir"),
    Command("target", "Ubah target harian, misalnya /target 1800"),
    Command("undo", "Hapus catatan terakhirmu"),
    Command("save", "Balas catatan: simpan sebagai preset, /save nama"),
    Command("eat", "Catat preset, misalnya /eat sarapan-biasa"),
    Command("presets", "Daftar presetmu"),
    Command("delpreset", "Hapus preset, /delpreset nama"),
)

OUT_OF_SCOPE_TEXT = (
    "Grup ini khusus untuk mencatat makanan. Kirim foto makanan atau tulis yang kamu makan, "
    'misalnya "nasi goreng 1 piring, telur ceplok 1".'
)
ESTIMATE_FAILED_TEXT = "Maaf, perkiraan kalori gagal dibuat. Coba kirim ulang sebentar lagi."
NOT_OWNER_TEXT = "Hanya pemilik catatan ini yang bisa memakai tombolnya."
UNKNOWN_BUTTON_TEXT = "Tombol ini sudah tidak berlaku."
ALREADY_DONE_TEXT = "Catatan ini sudah diproses."

PHOTO_TEXT: dict[RejectReason, str] = {
    "not_image": "File ini bukan gambar. Kirim foto makanan (JPEG, PNG atau WebP).",
    "too_large": "Gambarnya terlalu besar (maks. 10 MB). Kirim sebagai foto biasa, bukan file.",
    "unreadable": "Gambarnya tidak bisa dibaca. Coba kirim ulang sebagai foto.",
    "download_failed": "Foto gagal diambil dari Telegram. Coba kirim ulang.",
    "too_slow": "Fotonya terlalu lama diproses. Coba kirim lebih sedikit foto atau foto biasa.",
}

CLARIFY_TEXT: dict[ClarifyTopic, str] = {
    ClarifyTopic.PORTION_SIZE: (
        "Aku kurang yakin porsinya. Kirim ulang dengan keterangan porsi, "
        'misalnya "nasi 1 piring, ayam goreng 1 potong".'
    ),
    ClarifyTopic.DISH_IDENTITY: (
        "Aku belum yakin ini makanan apa. Kirim ulang dengan nama makanannya, "
        'misalnya "soto ayam 1 mangkuk".'
    ),
    ClarifyTopic.COOKING_METHOD: (
        "Aku kurang yakin cara masaknya. Kirim ulang dengan keterangan, "
        'misalnya "ayam goreng" atau "ayam bakar".'
    ),
}

SAVED_NOTICE = "Tersimpan."
CANCELLED_NOTICE = "Dibatalkan."
CORRECT_NOTICE = 'Balas (reply) pesan ini dengan koreksinya, misalnya "nasinya cuma 100 g".'

CANCELLED_TEXT = "🗑️ Dibatalkan, tidak dicatat."
CORRECTED_HEADER = "✏️ Dikoreksi"
CORRECTED_TEXT = "✏️ Catatan diperbarui."
NOT_OWNER_CORRECT_TEXT = "Hanya pemilik catatan ini yang bisa mengoreksinya."
# Not CLARIFY_TEXT: that says "send again", which would log the correction as a new meal.
CORRECT_CLARIFY_TEXT = (
    "Aku kurang yakin dengan koreksinya, catatan belum diubah. Balas (reply) lagi pesan "
    'catatan makanannya dengan koreksi yang lebih jelas, misalnya "nasinya cuma 100 g".'
)
CORRECT_DELETED_TEXT = "Catatan ini sudah dibatalkan. Kirim ulang makanannya untuk mencatat."
SAVED_HEADER = "✅ Tersimpan"
AUTO_SAVED_HEADER = "✅ Tersimpan otomatis"


UNDO_NOTHING_TEXT = "Tidak ada catatan yang bisa dihapus."
PRESET_NAME_TEXT = (
    f"Nama preset 1-{PRESET_NAME_MAX} karakter: huruf kecil, angka, - atau _, "
    "misalnya sarapan-biasa."
)
SAVE_NEEDS_REPLY_TEXT = (
    "Balas (reply) pesan catatan makanmu dengan /save <nama> untuk menyimpannya sebagai preset."
)
SAVE_NOT_OWN_TEXT = "Hanya catatanmu sendiri yang bisa disimpan sebagai preset."
PRESETS_EMPTY_TEXT = (
    "Belum ada preset. Balas pesan catatan makanmu dengan /save <nama> untuk membuatnya."
)


def pending_header(auto_confirm_min: int) -> str:
    return f"🍽️ Perkiraan kalori (tersimpan otomatis dalam {auto_confirm_min} menit)"


# Callback data: "cal:<action>:<meal id>", well under the Bot API's 64 bytes.
ACTION_SAVE = "s"
ACTION_CORRECT = "k"
ACTION_CANCEL = "b"
_PREFIX = "cal"
_ACTIONS = frozenset({ACTION_SAVE, ACTION_CORRECT, ACTION_CANCEL})
ACTION_NOTICE = {
    ACTION_SAVE: SAVED_NOTICE,
    ACTION_CORRECT: CORRECT_NOTICE,
    ACTION_CANCEL: CANCELLED_NOTICE,
}


def buttons(meal_id: int) -> tuple[Button, ...]:
    return (
        Button("Simpan", f"{_PREFIX}:{ACTION_SAVE}:{meal_id}"),
        Button("Koreksi", f"{_PREFIX}:{ACTION_CORRECT}:{meal_id}"),
        Button("Batal", f"{_PREFIX}:{ACTION_CANCEL}:{meal_id}"),
    )


def parse_callback(data: str | None) -> tuple[str, int] | None:
    """(action, meal id) for one of our buttons, else None."""
    prefix, _, rest = (data or "").partition(":")
    action, _, meal_id = rest.partition(":")
    if prefix != _PREFIX or action not in _ACTIONS or not meal_id.isdigit():
        return None
    return action, int(meal_id)


def number(value: float) -> str:
    # Indonesian groups thousands with a dot.
    return f"{round(value):,}".replace(",", ".")


def meal_text(meal: Meal, *, header: str, day_total_kcal: float, target_kcal: int) -> str:
    """Item names and assumptions are model strings already flattened to one line; the rest is
    numbers and fixed words, so a reply never carries free model text."""
    lines = [header]
    lines += [
        f"• {i.name} — {number(i.portion_g)} g — {number(i.kcal)} kkal"
        for i in meal.items[:MAX_ITEMS_SHOWN]
    ]
    hidden = len(meal.items) - MAX_ITEMS_SHOWN
    if hidden > 0:
        lines.append(f"• +{hidden} item lain")
    lines.append(f"Total: {number(meal.total_kcal)} kkal")
    lines.append(
        f"Protein {number(meal.protein_g)} g · Karbo {number(meal.carbs_g)} g"
        f" · Lemak {number(meal.fat_g)} g"
    )
    if meal.assumptions:
        lines.append("Asumsi:")
        lines += [f"- {a}" for a in meal.assumptions]
    lines.append(
        f"Hari ini: {number(day_total_kcal)} / {number(target_kcal)} kkal"
        f" ({_balance(day_total_kcal, target_kcal)} kkal)"
    )
    return "\n".join(lines)


def _balance(total_kcal: float, target_kcal: int) -> str:
    left = target_kcal - total_kcal
    return f"sisa {number(left)}" if left >= 0 else f"lebih {number(-left)}"


def _names(meal: Meal) -> str:
    names = [i.name for i in meal.items[:MAX_NAMES_PER_LINE]]
    hidden = len(meal.items) - MAX_NAMES_PER_LINE
    return ", ".join(names) + (f" +{hidden}" if hidden > 0 else "")


def _day(day: date) -> str:
    return f"{_WEEKDAYS[day.weekday()]} {day:%d/%m}"


def today_text(meals: Sequence[Meal], *, day: date, tz: ZoneInfo, target_kcal: int) -> str:
    """Stored meals only: item names were flattened when saved, the rest is numbers."""
    if not meals:
        return f"Belum ada catatan hari ini ({_day(day)}). Target: {number(target_kcal)} kkal."
    total = sum(m.total_kcal for m in meals)
    lines = [f"📋 Hari ini ({_day(day)})"]
    lines += [
        f"• {m.eaten_at.astimezone(tz):%H:%M} {_names(m)} — {number(m.total_kcal)} kkal"
        for m in meals
    ]
    lines.append(f"Total: {number(total)} kkal")
    lines.append(
        f"Protein {number(sum(m.protein_g for m in meals))} g"
        f" · Karbo {number(sum(m.carbs_g for m in meals))} g"
        f" · Lemak {number(sum(m.fat_g for m in meals))} g"
    )
    lines.append(f"Target: {number(target_kcal)} kkal ({_balance(total, target_kcal)} kkal)")
    return "\n".join(lines)


def week_text(days: Sequence[tuple[date, float | None]], *, target_kcal: int) -> str:
    """One line per day, oldest first; None marks a day without any counted meal."""
    lines = ["📅 7 hari terakhir"]
    lines += [f"{_day(d)}: {'—' if kcal is None else number(kcal) + ' kkal'}" for d, kcal in days]
    logged = [kcal for _, kcal in days if kcal is not None]
    if logged:
        # Days without a log are unknown, not zero, so they stay out of the average.
        lines.append(
            f"Rata-rata: {number(sum(logged) / len(logged))} kkal/hari"
            f" ({len(logged)} hari tercatat) · target {number(target_kcal)} kkal"
        )
    else:
        lines.append("Belum ada catatan dalam 7 hari terakhir.")
    return "\n".join(lines)


def target_usage_text(current_kcal: int) -> str:
    return (
        f"Target harianmu {number(current_kcal)} kkal. Untuk mengubahnya tulis /target <kkal>"
        f" dengan angka {number(TARGET_MIN_KCAL)}-{number(TARGET_MAX_KCAL)},"
        " misalnya /target 1800."
    )


def target_set_text(kcal: int, day_total_kcal: float) -> str:
    return (
        f"🎯 Target harian sekarang {number(kcal)} kkal."
        f"\nHari ini: {number(day_total_kcal)} / {number(kcal)} kkal"
        f" ({_balance(day_total_kcal, kcal)} kkal)"
    )


def undo_text(meal: Meal, *, day_total_kcal: float, target_kcal: int) -> str:
    return (
        f"↩️ Dihapus: {_names(meal)} — {number(meal.total_kcal)} kkal"
        f"\nHari ini: {number(day_total_kcal)} / {number(target_kcal)} kkal"
        f" ({_balance(day_total_kcal, target_kcal)} kkal)"
    )


# Preset names below are validated by the handler (lowercase letters, digits, - and _).


def preset_header(name: str) -> str:
    return f"✅ Tercatat dari preset {name}"


def preset_saved_text(preset: Preset, *, replaced: bool) -> str:
    verb = "diperbarui" if replaced else "disimpan"
    return (
        f"⭐ Preset {preset.name} {verb}: {len(preset.items)} item, {number(preset.total_kcal)}"
        f" kkal. Catat lagi dengan /eat {preset.name}"
    )


def preset_missing_text(name: str) -> str:
    return f"Preset {name} tidak ada. Lihat daftarnya dengan /presets."


def preset_deleted_text(name: str) -> str:
    return f"🗑️ Preset {name} dihapus."


def presets_text(presets: Sequence[Preset]) -> str:
    if not presets:
        return PRESETS_EMPTY_TEXT
    lines = ["⭐ Presetmu"]
    lines += [f"• {p.name} — {number(p.total_kcal)} kkal" for p in presets]
    lines.append("Catat dengan /eat <nama>, hapus dengan /delpreset <nama>.")
    return "\n".join(lines)


def recap_text(day: date, users: Sequence[tuple[User, Sequence[Meal]]]) -> str:
    """One message for the group; names are Telegram first names flattened to one line."""
    if not any(meals for _, meals in users):
        return (
            f"📝 Belum ada catatan makan untuk {_day(day)}. Kirim foto atau tulis makananmu"
            " supaya tercatat."
        )
    lines = [f"📊 Rekap {_day(day)}"]
    for user, meals in users:
        name = one_line(user.name or "", MAX_RECAP_NAME) or UNNAMED_USER
        if not meals:
            lines.append(f"• {name}: belum ada catatan, jangan lupa dicatat.")
            continue
        total = sum(m.total_kcal for m in meals)
        target = user.daily_target_kcal
        lines.append(
            f"• {name}: {number(total)} / {number(target)} kkal"
            f" ({_balance(total, target)} kkal), {len(meals)} catatan"
        )
        lines.append(
            f"  Protein {number(sum(m.protein_g for m in meals))} g"
            f" · Karbo {number(sum(m.carbs_g for m in meals))} g"
            f" · Lemak {number(sum(m.fat_g for m in meals))} g"
        )
    return "\n".join(lines)
