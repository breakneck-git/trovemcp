"""Which characters the name of a collection holds, and the one spelling of a text."""

from __future__ import annotations

import re
import unicodedata
from typing import Any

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


# The nine Greek letters of two marks whose capital Unicode has as two characters alone:
# `casefold` makes of that pair another text than of the letter.
_CAPITALS = {
    "\u03aa\u0301": "\u0390", "\u03ab\u0301": "\u03b0", "\u1fbc\u0342": "\u1fb7",
    "\u1fcc\u0342": "\u1fc7", "\u03aa\u0300": "\u1fd2", "\u03aa\u0342": "\u1fd7",
    "\u03ab\u0300": "\u1fe2", "\u03ab\u0342": "\u1fe7", "\u1ffc\u0342": "\u1ff7",
}
_CAPITAL = re.compile("|".join(_CAPITALS))
# One letter as `caseless` reads it: such a pair, or a character.
LETTER = re.compile(f"{_CAPITAL.pattern}|.", re.DOTALL)


def caseless(text: str) -> str:
    """A text as `spelled` gives it with the case of its letters aside."""
    if "\u0301" in text or "\u0300" in text or "\u0342" in text:
        text = _CAPITAL.sub(lambda pair: _CAPITALS[pair[0]], text)
    return text.casefold()


def folded(text: str) -> str:
    """A text as a search for a part of it compares it: spelled one way, case aside."""
    return caseless(spelled(text))


def spelled_in(value: Any) -> Any:
    """`value` with every text in it `spelled`, in lists and in the values of objects; the
    keys of an object are names of fields and operators, and stay."""
    if isinstance(value, str):
        return spelled(value)
    if type(value) is list:
        return [spelled_in(each) for each in value]
    if isinstance(value, dict):
        return {key: spelled_in(each) for key, each in value.items()}
    return value


def all_spelled(values: list[Any]) -> bool:
    """Whether `values` are texts alone, each as `spelled` gives it: asked of all at once,
    which is quicker than to spell each. False too where one ends in a letter that the next
    begins with a mark of."""
    try:
        return unicodedata.is_normalized("NFC", "".join(values))
    except TypeError:
        return False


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
