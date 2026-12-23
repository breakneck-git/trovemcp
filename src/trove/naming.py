"""Which characters the name of a collection holds, and its one spelling."""

from __future__ import annotations

import unicodedata

# Letters and marks that show nothing (Default_Ignorable_Code_Point of Unicode): the
# combining grapheme joiner, Hangul fillers, Khmer inherent vowels, Mongolian and other
# variation selectors. The invisible format characters are the category Cf.
_UNSEEN = frozenset(map(chr, (
    0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, *range(0x180B, 0x1810), 0x3164,
    *range(0xFE00, 0xFE10), 0xFFA0, *range(0xE0100, 0xE01F0),
)))


def spelled(name: str) -> str:
    """A name as it is compared and stored: `é` typed as one character or as two is one
    name. Every name that comes from outside goes through here before it is looked for."""
    return unicodedata.normalize("NFC", name)


def is_name(text: str) -> bool:
    """Whether `text`, as `spelled` gives it, holds the characters of a name alone."""
    return bool(text) and text == lettered(text)

# A letter to Unicode, an apostrophe to who types it: a title has one name with it and
# with the typographic one, U+2019. Not every modifier letter is so: the mark of a long
# vowel in Japanese is one, and stays.
_APOSTROPHE = "\u02bc"


def is_letter(ch: str) -> bool:
    """Whether `ch` is a letter or a digit of any script, and is seen."""
    return (unicodedata.category(ch)[0] in "LN" and ch not in _UNSEEN
            and ch != _APOSTROPHE)


def lettered(text: str) -> str:
    """The text in the characters of a name: lower-case letters, digits and the marks
    combined with them, of any script, in the one form Unicode has for each. What is not
    seen is left out, and `_` stands for each other character."""
    lowered = unicodedata.normalize("NFKC", text).lower()
    return unicodedata.normalize("NFC", "".join(map(_kept, lowered)))


def _kept(ch: str) -> str:
    if ch in _UNSEEN or unicodedata.category(ch) == "Cf":
        return ""
    # Not `\w`: it leaves out the vowel signs of Hindi.
    return ch if is_letter(ch) or unicodedata.category(ch) in ("Mn", "Mc") else "_"
