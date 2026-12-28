"""Symbols of the board model for LTspice (.asy) and for KiCad's simulator, which is ngspice (.kicad_sym), next
to the QSpice one (app.qsym). The board model's .lib is plain SPICE (R, L, K, E, F, V and B sources with V=
and I(V...)), which QSpice and ngspice read as it is; ngspice has no symbol format of its own, its schematic
front end on Windows being KiCad (Simulator), whose symbols carry the model in Sim.* fields.

LTspice gets a copy, <lib>_LTspice.sub, with Rser=0 on every inductor: LTspice puts 1 mOhm in series with an
inductor that has no Rser and no K coupling, as much as the board model's milliohm ladder resistors, so the
full model came out wrong and took minutes instead of seconds. ngspice refuses Rser on an inductor, hence the
copy. (Not a .lib, so that nothing which looks for the run's .lib files picks it up.)

Same layout as the .qsym: the circuit's terminals on the left grouped by net, the parts' pins on the right
grouped by bank, the two pins of a bank next to each other.

    write_for_lib(lib)  -> [paths]     <lib>_LTspice.sub, <lib>.asy, <lib>.kicad_sym beside the .lib (pins read
                                       from the .lib)
    asy(...), kicad_sym(...)           the file texts; lt_text(lib text) the LTspice copy
"""
from __future__ import annotations

import os
import re

from .qsym import _group_of, compress, layout, pins_from_lib

ASY_PITCH = 32          # LTspice: pins on the 16 grid, two grid steps apart
ASY_CHAR = 9            # width of a character of a size-2 pin name
KI_PITCH = 2.54         # KiCad: mm, pins on the 100 mil grid
KI_CHAR = 1.0           # width of a 1.27 mm character


def _notes(placed) -> dict:
    groups = {}
    for p, sd, _slot in placed:
        if sd == "R":
            groups.setdefault(_group_of(p), []).append(p)
    out = {}
    for g, members in groups.items():
        parts = list(dict.fromkeys(q.split(".")[0] for m in members for q in m["parts"]))
        out[g] = (f"{g}: {compress(parts)}" if g.startswith("BANK") else compress(parts), members)
    return out


def asy(subckt: str, pins: list, lib_path: str, description: str = "") -> str:
    """LTspice symbol: ModelFile names the model file (the LTspice copy), so placing it is all it needs."""
    placed, n_slots = layout(pins)
    notes = _notes(placed)
    w_left = max((len(p["name"]) for p, sd, _s in placed if sd == "L"), default=4)
    w_right = max((len(p["name"]) for p, sd, _s in placed if sd == "R"), default=4)
    w_note = max((len(t) for t, _m in notes.values()), default=0)
    half_w = ((w_left + w_right) * ASY_CHAR + int(w_note * ASY_CHAR * 0.7) + 96) // 2
    half_w = -(-half_w // 16) * 16
    top = -((n_slots - 1) * ASY_PITCH // 2 + 32)             # LTspice: y grows downwards; on the 16 grid
    y_of = {p["name"]: top + 32 + slot * ASY_PITCH for p, _sd, slot in placed}
    bottom = top + 32 + (n_slots - 1) * ASY_PITCH + 32
    L = ["Version 4", "SymbolType BLOCK", f"RECTANGLE Normal {-half_w} {top} {half_w} {bottom}",
         f"WINDOW 0 0 {top - 8} Bottom 2", f"WINDOW 3 0 {bottom + 8} Top 2",
         "SYMATTR Prefix X", f"SYMATTR Value {subckt}",          # (Value and SpiceModel: LTspice names it twice)
         f"SYMATTR ModelFile {lib_path}",
         f"SYMATTR Description {description or f'Board model {subckt} (PCB Parasitic Extractor)'}"]
    x_note = half_w - 16 - w_right * ASY_CHAR - 16
    for _g, (text, members) in notes.items():
        y = (y_of[members[0]["name"]] + y_of[members[-1]["name"]]) // 2
        L.append(f"TEXT {x_note} {y} Right 1 {text}")
    for k, p in enumerate(pins, 1):
        sd = next(s for q, s, _sl in placed if q is p)
        x = -half_w if sd == "L" else half_w
        L += [f"PIN {x} {y_of[p['name']]} {'LEFT' if sd == 'L' else 'RIGHT'} 8", f"PINATTR PinName {p['name']}",
              f"PINATTR SpiceOrder {k}"]
    return "\n".join(L) + "\n"


def _q(s: str) -> str:
    return '"' + str(s).replace("\\", "/").replace('"', "'") + '"'


def kicad_sym(subckt: str, pins: list, lib_path: str, description: str = "") -> str:
    """KiCad symbol library with one symbol whose Sim.* fields name the .lib and map the pins to the
    subcircuit's nodes: KiCad's simulator (ngspice) then uses the board model as it is."""
    placed, n_slots = layout(pins)
    notes = _notes(placed)
    w_left = max((len(p["name"]) for p, sd, _s in placed if sd == "L"), default=4)
    w_right = max((len(p["name"]) for p, sd, _s in placed if sd == "R"), default=4)
    w_note = max((len(t) for t, _m in notes.values()), default=0)
    half_w = ((w_left + w_right) * KI_CHAR + w_note * KI_CHAR * 0.8 + 6) / 2
    half_w = round(-(-half_w // KI_PITCH) * KI_PITCH, 2)
    top = round(((n_slots - 1) / 2) * KI_PITCH + KI_PITCH, 2)
    y_of = {p["name"]: round(top - KI_PITCH - slot * KI_PITCH, 2) for p, _sd, slot in placed}
    bottom = round(top - 2 * KI_PITCH - (n_slots - 1) * KI_PITCH, 2)
    eff = "(effects (font (size 1.27 1.27)))"
    hid = "(effects (font (size 1.27 1.27)) (hide yes))"
    pin_map = " ".join(f"{k}={p['name']}" for k, p in enumerate(pins, 1))
    desc = description or f"Board model {subckt} (PCB Parasitic Extractor)"
    out = ['(kicad_symbol_lib (version 20231120) (generator "pcb_parasitic_extractor")',
           f'  (symbol {_q(subckt)} (pin_names (offset 0.508)) (exclude_from_sim no) (in_bom no) (on_board no)',
           f'    (property "Reference" "X" (at 0 {top + 1.27:.2f} 0) {eff})',
           f'    (property "Value" {_q(subckt)} (at 0 {bottom - 1.27:.2f} 0) {eff})',
           f'    (property "Footprint" "" (at 0 0 0) {hid})',
           f'    (property "Datasheet" "" (at 0 0 0) {hid})',
           f'    (property "Description" {_q(desc)} (at 0 0 0) {hid})',
           f'    (property "Sim.Library" {_q(os.path.abspath(lib_path))} (at 0 0 0) {hid})',
           f'    (property "Sim.Name" {_q(subckt)} (at 0 0 0) {hid})',
           f'    (property "Sim.Device" "SUBCKT" (at 0 0 0) {hid})',
           f'    (property "Sim.Pins" {_q(pin_map)} (at 0 0 0) {hid})',
           f'    (symbol {_q(subckt + "_0_1")}',
           f'      (rectangle (start {-half_w:.2f} {top:.2f}) (end {half_w:.2f} {bottom:.2f}) '
           '(stroke (width 0.254) (type default)) (fill (type background)))']
    x_note = half_w - 1.27 - w_right * KI_CHAR - 1.0
    for _g, (text, members) in notes.items():
        y = (y_of[members[0]["name"]] + y_of[members[-1]["name"]]) / 2
        out.append(f'      (text {_q(text)} (at {x_note:.2f} {y:.2f} 0) '
                   '(effects (font (size 1 1)) (justify right)))')
    out.append('    )')
    out.append(f'    (symbol {_q(subckt + "_1_1")}')
    for k, p in enumerate(pins, 1):
        sd = next(s for q, s, _sl in placed if q is p)
        x, ang = (-half_w - 2.54, 0) if sd == "L" else (half_w + 2.54, 180)
        out.append(f'      (pin passive line (at {x:.2f} {y_of[p["name"]]:.2f} {ang}) (length 2.54) '
                   f'(name {_q(p["name"])} {eff}) (number "{k}" {eff}))')
    out += ['    )', '  )', ')']
    return "\n".join(out) + "\n"


def lt_path(lib_path: str) -> str:
    return os.path.splitext(lib_path)[0] + "_LTspice.sub"


def lt_text(text: str, lib_name: str = "") -> str:
    """The board model for LTspice: Rser=0 on every inductor that has no Rser of its own."""
    out = [f"* LTspice copy of {lib_name or 'the board model'}: the same subcircuit with Rser=0 on every inductor "
           "(LTspice would put 1 mOhm in series with each one that has no K coupling)."]
    for ln in text.splitlines():
        if re.match(r"\s*L\S*\s+\S+\s+\S+\s+\S+", ln) and not re.search(r"\brser\s*=", ln, re.I) \
                and not ln.lstrip().startswith(("*", ";")):
            ln = ln.rstrip() + " Rser=0"
        out.append(ln)
    return "\n".join(out) + "\n"


def write(subckt: str, pins: list, lib_path: str, description: str = "") -> list:
    """<lib>_LTspice.sub, <lib>.asy and <lib>.kicad_sym beside the .lib; returns the paths written."""
    base = os.path.splitext(lib_path)[0]
    done = []
    model = {".asy": lt_path(lib_path), ".kicad_sym": lib_path}
    try:
        with open(lib_path, encoding="latin-1") as fh:
            text = fh.read()
        with open(lt_path(lib_path), "w", encoding="latin-1", newline="\n") as fh:
            fh.write(lt_text(text, os.path.basename(lib_path)))
        done.append(lt_path(lib_path))
    except OSError:
        model[".asy"] = lib_path
    for ext, fn in ((".asy", asy), (".kicad_sym", kicad_sym)):
        try:
            with open(base + ext, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(fn(subckt, pins, os.path.abspath(model[ext]), description))
            done.append(base + ext)
        except OSError:
            pass
    return done


def usage_lines(lib_path: str) -> list:
    """board_pins.txt lines on the LTspice and KiCad symbols beside the .lib (none if they are not there)."""
    base = os.path.splitext(lib_path)[0]
    out = []
    if os.path.isfile(base + ".asy"):
        out.append(f"LTspice symbol: {os.path.basename(base)}.asy  (it names {os.path.basename(base)}_LTspice.sub, "
                   "the model with Rser=0 on its inductors; copy the .asy to the schematic's folder or to a symbol "
                   "folder of LTspice, then place it. By hand in LTspice: .lib that .sub file, not the .lib)")
    if os.path.isfile(base + ".kicad_sym"):
        out.append(f"KiCad symbol library (KiCad's simulator is ngspice): {os.path.basename(base)}.kicad_sym  "
                   "(add it in the Symbol Libraries; its Sim fields name the .lib and the pin order)")
    return out + ([""] if out else [])


def write_for_lib(lib_path: str) -> list:
    """For a board model .lib written earlier (the pins and their parts are read from its header)."""
    name, pins = pins_from_lib(lib_path)
    desc = None
    with open(lib_path, encoding="latin-1") as fh:
        first = fh.readline()
    if re.match(r"\*\s*Compact board model", first):
        desc = f"Compact board model {name} (PCB Parasitic Extractor)"
    return write(name, pins, lib_path, desc or "")
