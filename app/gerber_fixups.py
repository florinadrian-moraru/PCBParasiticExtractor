"""Work around real-world Gerber files that are valid RS-274X but trip up gerbonara 1.6.3.

Xpedition/Mentor Graphics writes interpolation G-codes WITHOUT the leading zero (``G1``, ``G2``,
``G3``) instead of the ``G01``/``G02``/``G03`` most other tools use. The spec allows either form
(and gerbonara's own tokenizer regex, ``G0?[123]``, accepts both), but gerbonara's
``GerberParser._parse_coord`` (gerbonara/rs274x.py) then compares the matched text against the
literal strings ``'G01'``/``'G02'``/``'G03'`` to update the interpolation mode -- an unpadded
``G2``/``G3`` matches none of them, so the mode silently stays LINEAR. The file parses fine until
the first arc (``I``/``J``) after it, which then fails with::

    SyntaxError: i/j coordinates given for linear D01 operation (which doesn't take i/j)

Confirmed against a real Xpedition export (every one of its 12 Gerber files used exclusively
unpadded G1/G2/G3, tens of thousands of times each) and against gerbonara 1.6.3's source; not
something wrong with the file. Reported upstream; this module is the workaround until a gerbonara
release fixes it, applied only to files that actually need it.
"""
from __future__ import annotations

import re
from pathlib import Path

# An unpadded interpolation code: 'G' + one of 1/2/3, NOT followed by another digit (so G10, G12,
# G36, G37, G74, G75, G90, G91 ... are never touched) and not already part of a longer token like a
# letter/digit run (so a version string such as "V1.2G3ABC" embedded in an attribute is left alone).
_GCODE_RE = re.compile(r"(?<![A-Za-z0-9])G([123])(?!\d)")
# Extended commands (%...%) and comments (G04/G4) are metadata/text, never coordinate statements;
# leave them untouched even if they happen to contain a 'G1'/'G2'/'G3'-shaped substring.
_SKIP_LINE_RE = re.compile(r"^\s*(%|G0?4)")


def _pad_line(line: str) -> str:
    return line if _SKIP_LINE_RE.match(line) else _GCODE_RE.sub(r"G0\1", line)


def needs_gcode_padding(text: str) -> bool:
    """True if `text` has at least one unpadded interpolation G-code outside a comment/extended
    command -- a cheap pre-check so files that are already fine (the common case) are left alone."""
    return any(_GCODE_RE.search(line) for line in text.splitlines() if not _SKIP_LINE_RE.match(line))


def pad_gcodes(text: str) -> str:
    """Zero-pad every standalone G1/G2/G3 to G01/G02/G03, line by line. Idempotent: running it
    again is a no-op (an already-padded 'G01' has '0', not '1'/'2'/'3', right after the 'G')."""
    return "\n".join(_pad_line(line) for line in text.splitlines())


def normalize_if_needed(path: Path, tmp_dir: Path) -> Path:
    """`path` unchanged, or a copy in `tmp_dir` (same file name) with G-codes padded, whichever the
    file needs. Only Gerber (RS-274X) files should be passed in: Excellon drill files use their own
    G-code dialect and are not affected by this bug."""
    text = path.read_text(errors="replace")
    if not needs_gcode_padding(text):
        return path
    out = tmp_dir / path.name
    out.write_text(pad_gcodes(text))
    return out
