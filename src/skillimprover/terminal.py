from __future__ import annotations

import unicodedata

# Control, format, private-use and unassigned characters, and line separators.
_HIDDEN_CATEGORIES = {"Cc", "Cf", "Co", "Cn", "Zl", "Zp"}
# Also invisible, though Unicode files them as letters or marks.
_HIDDEN_RANGES = ((0x034F, 0x034F), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x2800, 0x2800), (0x3164, 0x3164), (0xFFA0, 0xFFA0), (0xFE00, 0xFE0F), (0xE0000, 0xE0FFF))
_JOINERS = {"\u200c", "\u200d", "\ufe0f"}  # ordinary inside Indic scripts and emoji


# The England, Scotland and Wales flags are spelled with otherwise invisible tag characters.
_TAG_FLAGS = tuple(
    "\U0001f3f4" + "".join(chr(0xE0000 + ord(c)) for c in code) + "\U000e007f" for code in ("gbeng", "gbsct", "gbwls")
)


def _part_of_a_flag(text: str, index: int) -> bool:
    start = text.rfind("\U0001f3f4", 0, index)
    return start >= 0 and any(text.startswith(f, start) and index < start + len(f) for f in _TAG_FLAGS)


def is_hidden(text: str, index: int) -> bool:
    char = text[index]
    if char in "\n\t":
        return False
    if char in _JOINERS and index:
        before = text[index - 1]
        # One joiner after a real character; a run of them is a hidden message.
        if ord(before) > 127 and (before not in _JOINERS or (before == "\ufe0f" and char == "\u200d")):
            return False
    if char == "\ufe0f" and text[index + 1 : index + 2] == "\u20e3":  # keycap emoji
        return False
    if "\U000e0000" <= char <= "\U000e007f" and _part_of_a_flag(text, index):
        return False
    return unicodedata.category(char) in _HIDDEN_CATEGORIES or any(a <= ord(char) <= b for a, b in _HIDDEN_RANGES)


def printable(text: str) -> str:
    """Shows hidden characters as escapes, so model or web text cannot erase,
    reorder or smuggle anything past what a person is about to approve."""
    if text.isascii() and text.isprintable():
        return text
    return "".join(
        char.encode("unicode_escape").decode("ascii") if is_hidden(text, i) else char for i, char in enumerate(text)
    )
