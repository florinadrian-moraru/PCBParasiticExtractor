"""QSpice symbol (.qsym) for the board model subcircuit.

The board model (app.board_model) is a subcircuit with one pin per terminal and per part pad. This module draws
a block symbol for it: the circuit's terminals on the left, grouped by net, and the parts' pins on the right,
grouped by bank (or by part), the two pins of a bank next to each other so its capacitor sits right beside them.
The pins are listed in the subcircuit's order (QSpice netlists a symbol's pins in the order they are defined),
and the symbol names its .lib file, so placing it is all the schematic needs.

The .qsym format: the 4-byte header FF D8 FF DB, then text items in guillemets (single bytes AB / BB) whose
strings are UTF-8, as QSpice writes them."""
import os
import re

HEADER = b"\xff\xd8\xff\xdb"
PITCH = 200            # pin spacing (QSpice grid units; the standard parts are 400 long)
STUB = 200             # pin line outside the box
CHAR_W = 85            # width of one character of a size-1 label, for the box width
NOTE_SIZE = 0.85       # text size of the bank notes


def _is_part_pin(p: dict) -> bool:
    return bool(p.get("parts"))


def _group_of(p: dict) -> str:
    """The right-side group of a part pin: its bank (BANK3_...) or its part (C7_1 -> C7)."""
    m = re.match(r"(BANK\d+)_", p["name"])
    return m.group(1) if m else p["name"].rsplit("_", 1)[0]


def _ground_like(net: str) -> bool:
    return net.upper() in ("GND", "0", "AGND", "PGND", "GROUND") or net.upper().endswith("GND")


def layout(pins: list) -> tuple:
    """[(pin, side, slot)] with side 'L' / 'R' and the slot from the top (gaps between groups), and the slot
    count. pins: [{"name", "net", "parts"}] in the subcircuit's order."""
    left_groups, right_groups = {}, {}
    for p in pins:
        if _is_part_pin(p):
            right_groups.setdefault(_group_of(p), []).append(p)
        else:
            left_groups.setdefault(p["net"], []).append(p)
    placed = []
    nat = lambda k: [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", k)]
    right_groups = dict(sorted(right_groups.items(), key=lambda kv: nat(kv[0])))   # BANK1, BANK2, ... BANK10
    for side, groups in (("L", left_groups), ("R", right_groups)):
        slot = 0
        for gi, (_k, members) in enumerate(groups.items()):
            if side == "R":                                   # the bank's other net on top, its ground below
                members = sorted(members, key=lambda q: _ground_like(q["net"]))
            if gi:
                slot += 1                                     # one empty slot between groups
            for p in members:
                placed.append((p, side, slot))
                slot += 1
    n_slots = max((s for _p, _sd, s in placed), default=0) + 1
    return placed, n_slots


def compress(names: list) -> str:
    """'C8, C9, C10, C11' -> 'C8-C11' (runs of consecutive numbers with the same prefix)."""
    out, run = [], []

    def flush():
        if run:
            out.append(run[0][2] if len(run) == 1 else f"{run[0][2]}-{run[-1][2]}")
            run.clear()
    for n in names:
        m = re.match(r"(.*?)(\d+)$", n)
        if m and run and run[-1][0] == m.group(1) and run[-1][1] + 1 == int(m.group(2)):
            run.append((m.group(1), int(m.group(2)), n))
            continue
        flush()
        if m:
            run.append((m.group(1), int(m.group(2)), n))
        else:
            out.append(n)
    flush()
    return ", ".join(out)


def _s(text: str) -> bytes:
    return text.encode("utf-8")


def board_symbol(subckt: str, pins: list, lib_path: str, description: str = "") -> bytes:
    """The .qsym bytes of a block symbol for the board subcircuit (pins in the subcircuit's order)."""
    placed, n_slots = layout(pins)
    groups = {}
    for p, sd, _slot in placed:
        if sd == "R":
            groups.setdefault(_group_of(p), []).append(p)
    notes = {}
    for g, members in groups.items():                            # which parts go across the bank's two pins
        parts = list(dict.fromkeys(q.split(".")[0] for m in members for q in m["parts"]))
        notes[g] = "; " + (f"{g}: {compress(parts)}" if g.startswith("BANK") else compress(parts))
    w_left = max((len(p["name"]) for p, sd, _s2 in placed if sd == "L"), default=4)
    w_right = max((len(p["name"]) for p, sd, _s2 in placed if sd == "R"), default=4)
    w_note = max((len(t) for t in notes.values()), default=0)
    half_w = ((w_left + w_right) * CHAR_W + int(w_note * CHAR_W * NOTE_SIZE) + 800) // 2
    half_w = -(-half_w // 100) * 100                             # on the 100 grid
    top = (n_slots - 1) * PITCH // 2 + 300
    top = -(-top // 100) * 100
    bottom = top - (n_slots - 1) * PITCH - 600
    y_of = {}
    for p, sd, slot in placed:
        y_of[p["name"]] = top - 300 - slot * PITCH
    L = []
    L.append(b"\xabsymbol " + _s(subckt))
    L.append(b"  \xabtype: X\xbb")
    L.append(b"  \xabdescription: " + _s(description or f"Board model {subckt} (PCB Parasitic Extractor)") + b"\xbb")
    L.append(b"  \xablibrary file: " + _s(lib_path) + b"\xbb")
    L.append(b"  \xabshorted pins: false\xbb")
    L.append(b"  \xabrect " + _s(f"({-half_w},{top}) ({half_w},{bottom}) 0 0 0 0x1000000 0x4000000 -1 0 -1") + b"\xbb")
    for p, sd, _slot in placed:                                  # the pin lines outside the box
        y = y_of[p["name"]]
        x0, x1 = (-half_w - STUB, -half_w) if sd == "L" else (half_w, half_w + STUB)
        L.append(b"  \xabline " + _s(f"({x0},{y}) ({x1},{y}) 0 0 0x1000000 -1 -1") + b"\xbb")
    L.append(b"  \xabtext " + _s(f"(0,{top + 100}) 1 14 0 0x1000000 -1 -1 \"X1\"") + b"\xbb")
    L.append(b"  \xabtext " + _s(f"(0,{bottom - 100}) 1 13 0 0x1000000 -1 -1 \"{subckt}\"") + b"\xbb")
    # the notes, left-aligned in a column before the right pin names; their ';' makes them a comment on the
    # netlist line (QSpice appends every text of a symbol to its X line)
    x_note = half_w - 50 - w_right * CHAR_W - 200 - int(w_note * CHAR_W * NOTE_SIZE)
    for g, members in groups.items():
        y = (y_of[members[0]["name"]] + y_of[members[-1]["name"]]) // 2
        L.append(b"  \xabtext " + _s(f"({x_note},{y}) {NOTE_SIZE} 7 0 0x1000000 -1 -1 \"{notes[g]}\"") + b"\xbb")
    for p in pins:                                               # the pins, in the subcircuit's order
        sd = next(s for q, s, _sl in placed if q is p)
        y = y_of[p["name"]]
        if sd == "L":
            L.append(b"  \xabpin " + _s(f"({-half_w - STUB},{y}) ({STUB + 50},0) 1 7 0 0x1000000 -1 \"{p['name']}\"")
                     + b"\xbb")
        else:
            L.append(b"  \xabpin " + _s(f"({half_w + STUB},{y}) ({-STUB - 50},0) 1 11 0 0x1000000 -1 \"{p['name']}\"")
                     + b"\xbb")
    L.append(b"\xbb")
    return HEADER + b"\n".join(L) + b"\n"


def pins_from_lib(lib_path: str) -> tuple:
    """(subckt name, pins) read back from a board model .lib written by app.board_model (its header lists every
    pin with its net and parts), for runs made before the symbol was written."""
    pins, name, order = {}, None, None
    with open(lib_path, encoding="latin-1") as fh:
        for line in fh:
            m = re.match(r"\*\s{3}(\S+)\s+\(net (.*?)\): (.*)$", line.rstrip("\n"))
            if m:
                what = m.group(3)
                parts = [] if what.startswith("the circuit") else [s.strip() for s in what.split(",") if s.strip()]
                pins[m.group(1)] = {"name": m.group(1), "net": m.group(2), "parts": parts}
            m = re.match(r"\.subckt\s+(\S+)\s+(.*)$", line.strip(), re.I)
            if m:
                name, order = m.group(1), m.group(2).split()
                break
    if name is None:
        raise ValueError(f"no .subckt line in {lib_path}")
    return name, [pins.get(p, {"name": p, "net": "?", "parts": []}) for p in order]


def write_for_lib(lib_path: str, out_path: str = None) -> str:
    """Writes <lib>.qsym next to the .lib (or at out_path); returns its path."""
    name, pins = pins_from_lib(lib_path)
    out_path = out_path or os.path.splitext(lib_path)[0] + ".qsym"
    with open(out_path, "wb") as fh:
        fh.write(board_symbol(name, pins, os.path.abspath(lib_path)))
    return out_path
