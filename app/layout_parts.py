"""The board's parts read from the layout, to place components and current terminals without clicking.

Where the pads are, and whose they are, comes from the IPC-356 netlist the board was imported with (the same
coordinates as the Gerbers: the designator, pin number and pad centre of every pad, and whether it is a
top, bottom or through-hole pad). What the parts are, comes from the KiCad board (.kicad_pcb), when there is
one: the value ("22u", "1.1", "47k") and footprint of every part, and the pin names of its pads ("D", "S",
"G" of a MOSFET), which name the terminals. Without a .kicad_pcb the parts have no values and the pins are
named by their numbers.

propose() turns the parts into a placement:
  - a two-pad capacitor or resistor (designator C..., R...) whose pads are on two different nets becomes a
    component, its model a series R-L-C from the value (a capacitor 22u: C = 22 uF; edit the group to give it
    curves or a SPICE model);
  - an inductor, transistor or connector (L, Q, M, T, J, P, X, CN ...) gets a current terminal per net it
    touches: the pins on the same net together (the four drain pins of a MOSFET are one terminal Q1_D), the
    gate / base / control pins left out;
  - everything else (diodes, ICs, test points ...) is left off; the dialog can change any of it.
"""
from __future__ import annotations

import glob
import os
import re
from dataclasses import dataclass, field

COMPONENT_PREFIXES = ("C", "R")
TERMINAL_PREFIXES = ("L", "Q", "M", "T", "J", "P", "X", "CN", "CON", "K")
CONTROL_PINS = {"G", "GATE", "B", "BASE", "K", "KS", "SS", "SENSE", "NC", "N.C.", "DNC"}  # left out of terminals
# K: a Kelvin source pin; an ordinary diode's K (cathode) is not reached (diodes are not terminal parts)


@dataclass
class Pin:
    number: str
    name: str                 # the pin name ("D", "S", "1"), the number when the layout has none
    x: float
    y: float
    access: int               # IPC-356 access layer: 0 through-hole, 1 top, n bottom
    net: str = ""
    layer: str = None         # the copper layer of the pad found there (as a click would give it)


@dataclass
class Part:
    ref: str
    pins: list = field(default_factory=list)
    value: str = ""
    footprint: str = ""

    @property
    def prefix(self) -> str:
        m = re.match(r"[A-Za-z_]+", self.ref)
        return m.group(0).upper() if m else ""


def find_kicad_pcb(*folders) -> str:
    """The .kicad_pcb in the first of the folders that has exactly one ("" when none)."""
    for f in folders:
        if f and os.path.isdir(f):
            hits = [p for p in glob.glob(os.path.join(f, "*.kicad_pcb"))]
            if len(hits) == 1:
                return hits[0]
    return ""


def _kicad_info(path: str) -> dict:
    """{ref: (value, footprint, {pad number: pin name})} from a .kicad_pcb (KiCad 6 and newer; KiCad 5's
    fp_text reference/value are read too)."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    out = {}
    for blk in re.split(r"\n\s*\((?:footprint|module) ", text)[1:]:
        fp = re.match(r'"?([^"\s)]*)', blk).group(1)
        ref = re.search(r'\(property "Reference" "([^"]*)"', blk) or re.search(r'\(fp_text reference "?([^"\s)]*)', blk)
        val = re.search(r'\(property "Value" "([^"]*)"', blk) or re.search(r'\(fp_text value "?([^"\s)]*)', blk)
        if not ref:
            continue
        names = {}
        for pad in re.split(r"\(pad ", blk)[1:]:
            num = re.match(r'"?([^"\s)]*)', pad).group(1)
            pf = re.search(r'\(pinfunction "([^"]*)"\)', pad)
            if num and pf and pf.group(1):
                nm = pf.group(1)
                nm = re.sub(r"_" + re.escape(num) + r"$", "", nm) or nm   # KiCad's "D_1" for stacked names
                names.setdefault(num, nm)
        out[ref.group(1)] = (val.group(1) if val else "", fp, names)
    return out


def read_parts(ipc_path: str, kicad_pcb: str = "") -> list:
    """The parts of the IPC-356 netlist (with values and pin names from the .kicad_pcb when given)."""
    from .ipc_parts import _records
    parts = {}
    for ref, pin, x, y, _w, _h, acc in _records(ipc_path):
        p = parts.setdefault(ref, Part(ref))
        if not any(q.number == pin for q in p.pins):
            p.pins.append(Pin(pin, pin, x, y, acc))
    info = _kicad_info(kicad_pcb) if kicad_pcb and os.path.isfile(kicad_pcb) else {}
    for p in parts.values():
        val, fp, names = info.get(p.ref, ("", "", {}))
        p.value, p.footprint = val, fp
        for q in p.pins:
            q.name = names.get(q.number, q.number)
        p.pins.sort(key=lambda q: (len(q.number), q.number))
    return sorted(parts.values(), key=lambda p: (p.prefix, len(p.ref), p.ref))


def parse_value(text: str, kind: str):
    """A part value in SI form ("22u", "4u7", "0R1", "1.1", "47k", "2.2 µF", "39 uH") -> float, or None."""
    t = (text or "").strip().replace("µ", "u").replace("μ", "u").replace("Ω", "").replace(",", ".")
    t = re.sub(r"(?i)\s*(ohms?|f|h)\s*$", "", t.replace(" ", ""))
    m = re.fullmatch(r"(?i)(\d+)([pnumkr]|meg)(\d+)", t)                  # 4u7, 0R1, 2k2
    if m:
        t = f"{m.group(1)}.{m.group(3)}{'' if m.group(2).lower() == 'r' else m.group(2)}"
    m = re.fullmatch(r"(?i)(\d+(?:\.\d*)?|\.\d+)(?:e([-+]?\d+))?\s*(meg|[pnumkgr])?", t)
    if not m:
        return None
    v = float(m.group(1)) * (10 ** int(m.group(2)) if m.group(2) else 1)
    mult = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3, "meg": 1e6, "g": 1e9, "r": 1.0}
    suf = (m.group(3) or "").lower()
    if suf == "m" and kind == "R" and m.group(3) == "M":                 # 1M on a resistor: mega-ohm
        suf = "meg"
    return v * mult.get(suf, 1.0)


def default_model(part: Part) -> dict:
    """A series R-L-C from the part's value (an empty one when the value cannot be read)."""
    kind = part.prefix[:1]
    v = parse_value(part.value, kind)
    if kind == "C":
        return {"type": "rlc", "C": v or 0.0, "R": 0.0, "L": 0.0}
    if kind == "R":
        return {"type": "rlc", "R": v if v is not None else 0.0, "L": 0.0, "C": 0.0}
    return {"type": "rlc", "R": 0.0, "L": 0.0, "C": 0.0}


def model_ok(model: dict) -> bool:
    if model.get("type") != "rlc":
        return True
    return bool(model.get("C") or model.get("R") or model.get("L"))


def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]+", "_", s).strip("_")


@dataclass
class TerminalPlan:
    name: str
    ref: str
    net: str
    pins: list                 # [Pin]
    through: bool
    use: bool = True
    reference: bool = False


def default_action(part: Part) -> str:
    """'component', 'terminals' or 'skip'."""
    pre = part.prefix
    nets = {q.net for q in part.pins if q.net}
    if pre in COMPONENT_PREFIXES or pre[:1] in COMPONENT_PREFIXES and pre not in TERMINAL_PREFIXES:
        return "component" if len(part.pins) == 2 and len(nets) == 2 else "skip"
    if pre in TERMINAL_PREFIXES or pre[:1] in ("L", "Q", "J"):
        return "terminals" if nets else "skip"
    return "skip"


def _control(q: Pin) -> bool:
    n = q.name.upper()
    return n in CONTROL_PINS or re.sub(r"\d+$", "", n) in CONTROL_PINS


def power_nets(parts: list, focus=None) -> set:
    """The nets of the power path: those of the inductors' and transistors' pins (not their gates), widened
    over chains of two-pad passives whose middle net touches nothing else (an R-C snubber or damping branch
    across two power nets). Empty when the board has no inductor or transistor. With `focus` (designators),
    the nets of those parts' pins instead: one stage of a large board."""
    if focus:
        nets = {q.net for p in parts if p.ref in focus for q in p.pins if q.net and not _control(q)}
    else:
        nets = {q.net for p in parts if p.prefix[:1] in ("L", "Q", "M") or p.prefix == "T"
                for q in p.pins if q.net and not _control(q)}
    if not nets:
        return set()
    passive = [p for p in parts if p.prefix[:1] in COMPONENT_PREFIXES and len(p.pins) == 2]
    users = {}
    for p in parts:
        for q in p.pins:
            if q.net:
                users.setdefault(q.net, set()).add(p.ref)
    pas = {p.ref for p in passive}
    changed = True
    while changed:
        changed = False
        for net, refs in users.items():
            if net in nets or not refs <= pas or len(refs) < 2:
                continue
            others = {q.net for p in passive if p.ref in refs for q in p.pins if q.net != net}
            if others and others <= nets:
                nets.add(net)
                changed = True
    return nets


def unknown_refs(parts: list, focus) -> list:
    have = {p.ref.upper() for p in parts}
    return [r for r in focus if r.upper() not in have]


def parse_focus(text: str, parts: list) -> set:
    """'Q1, Q2 L1' -> {'Q1', 'Q2', 'L1'} (the parts' own spelling; unknown names are dropped)."""
    by = {p.ref.upper(): p.ref for p in parts}
    return {by[t.upper()] for t in re.split(r"[\s,;]+", text or "") if t and t.upper() in by}


def propose(parts: list, focus=None) -> dict:
    """{ref: 'component' | 'terminals' | 'skip'}: default_action, limited to the power path when the board has
    one: a passive needs both nets on it, a connector all its pins (a gate-drive header stays off).
    With `focus` (designators of one stage's parts, e.g. its switches and inductor) the power path is that of
    those parts only: they get their terminals, the passives between their nets become components, and other
    terminal parts (an input connector) only when all their pins are on those nets."""
    pw = power_nets(parts, focus)
    out = {}
    for p in parts:
        act = default_action(p)
        nets = {q.net for q in p.pins if q.net}
        if focus and p.ref in focus:
            if act == "skip" and nets:
                act = "terminals"
        elif focus:
            if act == "component" and not (pw and nets <= pw):
                act = "skip"
            elif act == "terminals" and not (pw and nets <= pw):
                act = "skip"
        elif pw and act == "component" and not nets <= pw:
            act = "skip"
        elif pw and act == "terminals" and p.prefix[:1] not in ("L", "Q", "M") and p.prefix != "T" \
                and not nets <= pw:
            act = "skip"
        out[p.ref] = act
    return out


def _named_net(net: str) -> str:
    """A net name fit for a terminal name ('GND', 'VIN'), '' for generated ones ('Net-(J1-Pin_2)', 'N$3')."""
    if not net or re.match(r"(?i)^(net[-_(]|n\$|unconnected|/?net\d)", net) or len(net) > 12:
        return ""
    return _safe(net.lstrip("/"))


def terminals_of(part: Part) -> list:
    """One terminal per net the part touches; its pins on that net together. Named <ref>_<pin name> (the
    common name of the pins, else the first pin's), unique within the part."""
    by_net = {}
    for q in part.pins:
        if q.net:
            by_net.setdefault(q.net, []).append(q)
    out, used = [], set()
    for net, pins in by_net.items():
        names = {re.sub(r"\d+$", "", q.name) or q.name for q in pins}
        base = (names.pop() if len(names) == 1 else pins[0].name)
        base = re.sub(r"^(?i:pin)_?", "", base) or pins[0].number
        if re.fullmatch(r"\d+", base) and _named_net(net):          # J1 pin 1 on GND: J1_GND
            base = _named_net(net)
        nm = f"{part.ref}_{_safe(base) or pins[0].number}"
        if nm in used:
            nm = f"{part.ref}_{_safe(pins[0].name)}_{pins[0].number}"
        used.add(nm)
        control = all(_control(q) for q in pins)
        out.append(TerminalPlan(nm, part.ref, net, pins, through=all(q.access == 0 for q in pins),
                                use=not control))
    return out


def side_of(part: Part, n_cu: int) -> str:
    acc = {q.access for q in part.pins}
    if acc == {n_cu} and n_cu > 1:
        return "bottom"
    return "top"


def assign_nets(model, parts: list) -> None:
    """Each pin's net from the board itself (the imported copper), as clicking would find it."""
    from .pypeec_gen import _copper_index
    keys = sorted(set(model.layers()), key=lambda k: _copper_index(k, max(1, len(
        [L for L in model.stackup if L.kind == "copper"]))))
    from .fasthenry_gen import pad_at_point
    for p in parts:
        for q in p.pins:
            layer = keys[-1] if (q.access > 1 and keys) else (keys[0] if keys else None)
            hit = pad_at_point(model, q.x, q.y, layer) if layer else None
            net = hit[2] if hit and hit[2] else model.net_at_point(q.x, q.y)
            q.layer = hit[1] if hit else None
            q.net = net if net and net != "N/C" else ""
