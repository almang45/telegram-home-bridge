"""Every text the calorie handler sends: fixed strings and templates filled from stored fields."""

from bridge.core.updates import Button
from bridge.handlers.calorie.estimate import ClarifyTopic
from bridge.handlers.calorie.photos import RejectReason
from bridge.storage.calorie_repo import Meal

MAX_ITEMS_SHOWN = 12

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
CORRECT_NOTICE = "Silakan kirim ulang."

CANCELLED_TEXT = "🗑️ Dibatalkan, tidak dicatat."
CORRECT_TEXT = (
    "✏️ Dibatalkan untuk dikoreksi. Kirim ulang foto atau tulis makanannya dengan porsi yang "
    'benar, misalnya "nasi 1 piring, ayam goreng 1 potong".'
)
SAVED_HEADER = "✅ Tersimpan"
AUTO_SAVED_HEADER = "✅ Tersimpan otomatis"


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
    left = target_kcal - day_total_kcal
    balance = f"sisa {number(left)}" if left >= 0 else f"lebih {number(-left)}"
    lines.append(
        f"Hari ini: {number(day_total_kcal)} / {number(target_kcal)} kkal ({balance} kkal)"
    )
    return "\n".join(lines)
