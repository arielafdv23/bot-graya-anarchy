"""Consistent Anarchy chat text styling for Stella."""
from __future__ import annotations

import re
import unicodedata


_TAG = re.compile(r"^\[(?:CB|C)\]\s*", re.IGNORECASE)
_BULLET = re.compile(r"^(?:[-*•▪◦▸]|\d+[.)])\s+")
_CODE_FENCE = re.compile(r"^\s*```")
_TITLE_PUNCTUATION = (".", "!", "?", "…")


_DISPLAY_NAME_TRANSLATION = str.maketrans({
    "\u0060": "ˋ",
    "*": "＊",
    "_": "＿",
    "~": "～",
    "\\": "＼",
    "[": "［",
    "]": "］",
})


def safe_display_name(value: object, *, fallback: str = "Usuario", max_length: int = 80) -> str:
    """Normalize account labels and remove unsafe markup and decorative combining marks."""
    raw = unicodedata.normalize("NFC", str(value or ""))
    cleaned: list[str] = []
    for character in raw:
        category = unicodedata.category(character)
        codepoint = ord(character)
        if category in {"Cf", "Cs"}:
            continue
        if category in {"Mn", "Me"} and not (
            codepoint == 0x20E3
            or 0xFE00 <= codepoint <= 0xFE0F
            or 0xE0100 <= codepoint <= 0xE01EF
        ):
            # Decorative accents and overlay marks are not needed to identify
            # an account and can make Anarchy reject outbound mention text.
            # Keep emoji variation selectors and the keycap mark.
            continue
        if category in {"Cc", "Zl", "Zp"}:
            cleaned.append(" ")
            continue
        if character in {"@", "<", ">"}:
            continue
        cleaned.append(character)
    text = " ".join("".join(cleaned).split()).translate(_DISPLAY_NAME_TRANSLATION)
    return text[:max(1, int(max_length))] or fallback

def _is_heading(line: str, *, first_content_line: bool, line_count: int) -> bool:
    value = line.strip()
    if not value or len(value) > 88 or _BULLET.match(value):
        return False
    if value.startswith(("http://", "https://", "`", "[", "{")):
        return False
    if value.endswith(_TITLE_PUNCTUATION):
        return False
    if value.endswith(":"):
        return True

    letters = [char for char in value if char.isalpha()]
    if not letters:
        return False
    uppercase_ratio = sum(char.isupper() for char in letters) / len(letters)
    if len(letters) >= 4 and uppercase_ratio >= 0.72:
        return True

    return first_content_line and line_count > 1 and len(value) <= 68


def normalize_message_text(content: str) -> str:
    """Turn escaped line-break sequences into real newlines before sending chat text."""
    text = str(content or "")
    # Providers can return JSON-escaped line breaks as visible backslash sequences.
    text = re.sub(r"\\+r\\+n", "\n", text)
    text = re.sub(r"\\+n", "\n", text)
    text = re.sub(r"\\+r", "\n", text)
    text = re.sub(r"\\+t", "    ", text)
    return text.replace("\r\n", "\n").replace("\r", "\n")


def format_stella_text(content: str) -> str:
    """Center message text and emphasize headings without rewriting its words."""
    text = normalize_message_text(content)
    if not text.strip():
        return text

    lines = text.splitlines()
    nonempty = [line.strip() for line in lines if line.strip()]
    if not nonempty or any(_CODE_FENCE.match(line) for line in lines):
        return text

    tagged = sum(1 for line in nonempty if _TAG.match(line))
    if tagged == len(nonempty):
        return text

    first_line_index = next(
        (index for index, line in enumerate(lines) if line.strip()), -1
    )
    output: list[str] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            output.append("")
            continue
        if _TAG.match(stripped):
            output.append(stripped)
            continue

        heading = _is_heading(
            stripped,
            first_content_line=index == first_line_index,
            line_count=len(nonempty),
        )
        if heading and index == first_line_index:
            output.append(f"[CB] ✦ {stripped} ✦")
        elif heading:
            output.append(f"[CB] ◈ {stripped}")
        else:
            output.append(f"[C] {stripped}")

    return "\n".join(output)
