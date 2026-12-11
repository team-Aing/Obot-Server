"""Korean → Latin for branch names and slugs (spec §5.3): Revised Romanization of Korean.

Covers the sound changes RR writes down between syllables: liaison (받침 + ㅇ), nasalization
(ㄱ/ㄷ/ㅂ before ㄴ/ㅁ, ㄹ → ㄴ after other consonants) and lateralization (ㄴ/ㄹ + ㄹ/ㄴ → ll).
shortcut: palatalization (굳이 → guji) and ㅎ aspiration (좋고 → joko) are not applied; add them
if users report odd branch names.
"""

import re
import unicodedata

_BASE, _LAST = 0xAC00, 0xD7A3
_INITIAL = "g kk n d tt r m b pp s ss _ j jj ch k t p h".split()  # _ = silent ㅇ
_INITIAL[11] = ""
_MEDIAL = "a ae ya yae eo e yeo ye o wa wae oe yo u wo we wi yu eu ui i".split()
# final index → (sound class when followed by a consonant, consonants carried over before a vowel)
_FINAL: list[tuple[str, tuple[str, str]]] = [
    ("", ("", "")),  # none
    ("k", ("", "g")),  # ㄱ
    ("k", ("", "kk")),  # ㄲ
    ("k", ("k", "s")),  # ㄳ
    ("n", ("", "n")),  # ㄴ
    ("n", ("n", "j")),  # ㄵ
    ("n", ("", "n")),  # ㄶ (ㅎ silent)
    ("t", ("", "d")),  # ㄷ
    ("l", ("", "r")),  # ㄹ
    ("k", ("l", "g")),  # ㄺ
    ("m", ("l", "m")),  # ㄻ
    ("l", ("l", "b")),  # ㄼ
    ("l", ("l", "s")),  # ㄽ
    ("l", ("l", "t")),  # ㄾ
    ("p", ("l", "p")),  # ㄿ
    ("l", ("", "r")),  # ㅀ (ㅎ silent)
    ("m", ("", "m")),  # ㅁ
    ("p", ("", "b")),  # ㅂ
    ("p", ("p", "s")),  # ㅄ
    ("t", ("", "s")),  # ㅅ
    ("t", ("", "ss")),  # ㅆ
    ("ng", ("ng", "")),  # ㅇ (never carried over)
    ("t", ("", "j")),  # ㅈ
    ("t", ("", "ch")),  # ㅊ
    ("k", ("", "k")),  # ㅋ
    ("t", ("", "t")),  # ㅌ
    ("p", ("", "p")),  # ㅍ
    ("t", ("", "")),  # ㅎ (silent before a vowel)
]
_NASAL = {"k": "ng", "t": "n", "p": "m"}
_N, _M, _R, _SILENT = 2, 6, 5, 11  # initial indexes of ㄴ ㅁ ㄹ ㅇ


def _split(ch: str) -> tuple[int, int, int]:
    code = ord(ch) - _BASE
    return code // 588, (code % 588) // 28, code % 28


def _join(final: int, initial: int) -> tuple[str, str]:
    """Romanize a 받침 followed by the next syllable's initial (both inside one word)."""
    sound, (keep, carry) = _FINAL[final]
    if initial == _SILENT:
        return keep, carry
    if initial == _R:
        if sound in ("l", "n"):
            return "l", "l"
        return _NASAL.get(sound, sound), "n"
    if initial in (_N, _M):
        if sound == "l" and initial == _N:
            return "l", "l"
        return _NASAL.get(sound, sound), _INITIAL[initial]
    return sound, _INITIAL[initial]


def romanize(text: str) -> str:
    out: list[str] = []
    # NFC: macOS filenames arrive decomposed (NFD jamo), which would romanize to nothing
    chars = list(unicodedata.normalize("NFC", text))
    pending_initial: str | None = None  # initial decided by the previous syllable's 받침
    for i, ch in enumerate(chars):
        if not _BASE <= ord(ch) <= _LAST:
            out.append(ch)
            pending_initial = None
            continue
        ini, med, fin = _split(ch)
        initial = pending_initial if pending_initial is not None else _INITIAL[ini]
        nxt = chars[i + 1] if i + 1 < len(chars) else ""
        if fin and nxt and _BASE <= ord(nxt) <= _LAST:
            final, pending_initial = _join(fin, _split(nxt)[0])
        else:
            final, pending_initial = _FINAL[fin][0], None
        out.append(initial + _MEDIAL[med] + final)
    return "".join(out)


def slugify(text: str) -> str:
    """§5.3: romanize, lowercase, non-alnum → '-', collapse/trim hyphens ('' if nothing left)."""
    return re.sub(r"[^a-z0-9]+", "-", romanize(text).lower()).strip("-")
