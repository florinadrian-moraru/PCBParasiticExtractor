"""Board-ready QSpice schematic: a copy of the circuit's schematic with the board model (app.board_model,
app.qsym) placed in it and every connection that the board's copper now carries going through the board's pins.

How it works
  1. The schematic's connectivity is read from its drawing (wires, pins, net labels, junctions) and checked
     against QSpice's own netlist of it (QUX -Netlist), so the edit starts from the nets QSpice sees.
  2. Every board pin is tied to the circuit pins it stands for:
       - a part pin of the board (C4.2) -> pin 2 of the schematic part with the same name;
       - a current terminal mapped to a simulated current I(X) with sign s (current into the board =
         s * I(X)) -> pin 1 of X for s < 0, pin 2 for s > 0, carried on through a series element on a node
         that joins only two pins (a 0 V current-sense source in series with a MOSFET ends at the MOSFET);
       - any other terminal (a 0 V reference, or no saved mapping) -> what the user chose, else a pin named
         like its suffix (Q2_D -> pin D of Q2).
  3. A schematic net that holds such pins is "carried": its wires, junctions and labels are removed and
     every pin on it gets a short stub with a net label: its board pin's name. The other pins on a carried
     net (a gate driver's reference, a voltage-sense source) go to the board pin of the part they belong
     with (found through the nets that are not carried, at most two parts away: a gate driver finds its
     MOSFET), else to the net's home pin: the one at an independent source, else at a connector terminal.
     The circuit's ground stays the ground: the ground net's home pin is labelled GND.
  4. The board symbol goes above the drawing with a stub and label at every pin.
  5. The result is netlisted again: with the board's pins of each net shorted together it must be the
     original circuit element by element, and each tied pin must sit on its board pin.

Nothing of the user's is overwritten: the result is a new file. The .qsch format: latin-1 container with
UTF-8 strings, items in guillemets (single bytes AB / BB)."""
import os
import re
import shutil
import subprocess
import tempfile

from . import qsym

QUX_DEFAULT = r"C:\Program Files\QSPICE\QUX.exe"
STUB = 200                       # stub length at a pin (QSpice grid units)
BUS_GAP = 1200                   # labels of one board pin this close on a line are joined by a wire
ROT = {0: lambda x, y: (x, y), 2: lambda x, y: (-y, x), 4: lambda x, y: (-x, -y), 6: lambda x, y: (y, -x)}
GROUND_NAMES = {"GND", "0"}
IMPLICIT_GROUND = {"gnd", "0"}


class SchematicError(Exception):
    pass


# ---------------------------------------------------------------- reading the drawing
def load(path: str) -> str:
    with open(path, "rb") as fh:
        return fh.read().decode("latin-1")


def save(path: str, s: str):
    with open(path, "wb") as fh:
        fh.write(s.encode("latin-1"))


def _u(t: str) -> str:
    """A UTF-8 string inside the latin-1 container -> text."""
    try:
        return t.encode("latin-1").decode("utf-8")
    except UnicodeError:
        return t


def parse(s: str) -> dict:
    """The top-level items: components (with absolute pin positions), wires, net labels and junctions,
    each with its (start, end) span in the text."""
    comps = []
    for m in re.finditer(r"\n  \xabcomponent \((-?\d+),(-?\d+)\) (\d+) (\d+)\n", s):
        st = m.start() + 1
        en = s.index("\n  \xbb\n", st) + 5
        blk = s[st:en]
        x, y, code = int(m.group(1)), int(m.group(2)), int(m.group(3))
        texts = re.findall(r'\xabtext \([^)]*\)[^"\n]*"([^"]*)"', blk)
        typ = re.search(r"\xabtype: ([^\xbb\n]*)", blk)
        pins = []
        for pm in re.finditer(r'\xabpin \((-?\d+),(-?\d+)\) \([^)]*\)[^"\n]*"([^"]*)"(?: "([^"]*)")?', blk):
            px, py = int(pm.group(1)), int(pm.group(2))
            rx, ry = ROT[code & 6](px, py)                # bits 1-2: rotation in 90 degree steps,
            if code & 8:                                  # bit 3: then mirrored left-right
                rx = -rx
            pins.append({"name": _u(pm.group(3)), "x": x + rx, "y": y + ry, "implicit": pm.group(4)})
        comps.append({"start": st, "end": en, "name": _u(texts[0]) if texts else "?", "x": x, "y": y,
                      "code": code, "type": (typ.group(1).strip() if typ else "?"), "pins": pins})
    wires = [{"start": m.start() + 1, "end": m.end(), "a": (int(m.group(1)), int(m.group(2))),
              "b": (int(m.group(3)), int(m.group(4)))}
             for m in re.finditer(r'\n  \xabwire \((-?\d+),(-?\d+)\) \((-?\d+),(-?\d+)\) "[^"]*"\xbb', s)]
    labels = [{"start": m.start() + 1, "end": m.end(), "p": (int(m.group(1)), int(m.group(2))), "name": _u(m.group(3))}
              for m in re.finditer(r'\n  \xabnet \((-?\d+),(-?\d+)\) [^"\n]*"([^"]*)"\xbb', s)]
    juncs = [{"start": m.start() + 1, "end": m.end(), "p": (int(m.group(1)), int(m.group(2)))}
             for m in re.finditer(r"\n  \xabjunction \((-?\d+),(-?\d+)\)\xbb", s)]
    return {"comps": comps, "wires": wires, "labels": labels, "juncs": juncs}


def _on_seg(p, a, b) -> bool:
    (x, y), (x1, y1), (x2, y2) = p, a, b
    if (x2 - x1) * (y - y1) != (y2 - y1) * (x - x1):
        return False
    return min(x1, x2) <= x <= max(x1, x2) and min(y1, y2) <= y <= max(y1, y2)


class _UF:
    def __init__(self):
        self.p = {}

    def find(self, a):
        self.p.setdefault(a, a)
        while self.p[a] != a:
            self.p[a] = self.p[self.p[a]]
            a = self.p[a]
        return a

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[ra] = rb


def _norm_name(n: str) -> str:
    return "0" if n.upper() in GROUND_NAMES or n.lower() in IMPLICIT_GROUND else n


def connectivity(d: dict) -> dict:
    """{(comp index, pin index): net id}, and per net id its label names. Pins, wire ends, labels and
    junctions join a wire they lie on; labels of the same name join; GND / implicit gnd are node 0."""
    uf = _UF()
    pts = {}                                              # point -> [keys]
    for ci, c in enumerate(d["comps"]):
        for pi, p in enumerate(c["pins"]):
            k = ("P", ci, pi)
            uf.find(k)
            if p["implicit"]:
                uf.union(k, ("N", _norm_name(p["implicit"])))
            else:
                pts.setdefault((p["x"], p["y"]), []).append(k)
    for li, lb in enumerate(d["labels"]):
        k = ("L", li)
        uf.union(k, ("N", _norm_name(lb["name"])))
        pts.setdefault(lb["p"], []).append(k)
    for ji, j in enumerate(d["juncs"]):
        pts.setdefault(j["p"], []).append(("J", ji))
    for wi, w in enumerate(d["wires"]):
        pts.setdefault(w["a"], []).append(("W", wi))
        pts.setdefault(w["b"], []).append(("W", wi))
    for keys in pts.values():                             # everything at one point is one node
        for k in keys[1:]:
            uf.union(keys[0], k)
    for wi, w in enumerate(d["wires"]):                   # and everything lying on a wire
        for p, keys in pts.items():
            if _on_seg(p, w["a"], w["b"]):
                uf.union(("W", wi), keys[0])
    net = {}
    for ci, c in enumerate(d["comps"]):
        for pi in range(len(c["pins"])):
            net[(ci, pi)] = uf.find(("P", ci, pi))
    names = {}
    for k in list(uf.p):
        if k[0] == "N":
            names.setdefault(uf.find(k), set()).add(k[1])
    return {"net": net, "names": names, "uf": uf}


# ---------------------------------------------------------------- QSpice's netlist
def qux_path() -> str:
    for p in (os.environ.get("QSPICE_QUX", ""), QUX_DEFAULT,
              os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "QSPICE", "QUX.exe")):
        if p and os.path.isfile(p):
            return p
    raise SchematicError("QSpice's QUX.exe was not found (C:\\Program Files\\QSPICE). Install QSpice, or set the "
                         "QSPICE_QUX environment variable to QUX.exe.")


def netlist_of(qsch_path: str, text: str = None) -> dict:
    """{element name: [nodes]} from QUX -Netlist of a copy of the schematic in a scratch folder (QUX writes the
    .cir next to the file it netlists, and the user's folder stays untouched)."""
    tmp = tempfile.mkdtemp(prefix="ppe_qsch_")
    try:
        cp = os.path.join(tmp, "n.qsch")
        if text is None:
            shutil.copyfile(qsch_path, cp)
        else:
            save(cp, text)
        subprocess.run([qux_path(), "-Netlist", cp], capture_output=True, timeout=60,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        cir = os.path.join(tmp, "n.cir")
        if not os.path.isfile(cir):
            raise SchematicError("QSpice did not write a netlist of the schematic.")
        return parse_netlist(open(cir, encoding="latin-1").read())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


NODE_COUNT = {"V": 2, "I": 2, "L": 2, "C": 2, "R": 2, "B": 2, "D": 2, "E": 4, "G": 4, "F": 2, "H": 2, "M": 4,
              "Q": 3, "J": 3, "S": 4, "W": 2, "T": 4, "K": 0}


def parse_netlist(text: str) -> dict:
    """{element: (nodes, rest)}: the nodes are counted for the SPICE element letters; X (and the digital or
    behavioural blocks QSpice writes with other first characters) take every token up to the last one that
    looks like a model name - for those only the element's presence is compared."""
    out = {}
    for line in text.splitlines():
        t = line.split()
        if not t or t[0][0] in "*.+":
            continue
        name = t[0]
        n = NODE_COUNT.get(name[0].upper())
        if name[0].upper() == "X":
            n = len(t) - 2
            while n > 0 and "=" in t[1 + n - 1]:
                n -= 1
        if n is None:
            out[name] = (None, " ".join(t[1:]))
            continue
        out[name] = (t[1:1 + n], " ".join(t[1 + n:]))
    return out


def element_of(comp_name: str, elements: dict):
    """The netlist element of a schematic part: its own name, or QSpice's type letter + a separator + it
    (M\xb4Q1 for the MOSFET Q1)."""
    if comp_name in elements:
        return comp_name
    enc = comp_name.encode("utf-8").decode("latin-1")
    for e in elements:
        if e[1:] == enc or e[2:] == enc:
            return e
    return None


def check_against_netlist(d: dict, conn: dict, elements: dict) -> list:
    """Problems where the drawing's nets disagree with QSpice's netlist (empty = the reading is right)."""
    probs, fwd, rev = [], {}, {}
    for ci, c in enumerate(d["comps"]):
        e = element_of(c["name"], elements)
        if e is None or elements[e][0] is None:
            continue
        nodes = elements[e][0]
        if len(nodes) != len(c["pins"]):
            continue
        for pi, node in enumerate(nodes):
            my = conn["net"][(ci, pi)]
            if fwd.setdefault(my, node) != node:
                probs.append(f"{c['name']} pin {c['pins'][pi]['name']}: one drawn net, nodes {fwd[my]} and {node}")
            if rev.setdefault(node, my) != my:
                probs.append(f"{c['name']} pin {c['pins'][pi]['name']}: node {node} drawn as two nets")
    return probs


# ---------------------------------------------------------------- which circuit pin goes to which board pin
def board_pins(lib_path: str) -> tuple:
    """(subckt, [{"name", "net", "parts": ["C4.1", ...]}]) from the board model's .lib header."""
    return qsym.pins_from_lib(lib_path)


def _comp_index(d: dict) -> dict:
    out = {}
    for ci, c in enumerate(d["comps"]):
        out.setdefault(c["name"].upper(), ci)
    return out


def _through(c: dict, pi: int):
    """The pin a series current leaves by when it enters c at pin pi (None: not a series element)."""
    n = len(c["pins"])
    if n == 2:
        return 1 - pi
    names = [p["name"].upper() for p in c["pins"]]
    pairs = (("D", "S"), ("C", "E"))
    for a, b in pairs:
        if a in names and b in names:
            ia, ib = names.index(a), names.index(b)
            if pi == ia:
                return ib
            if pi == ib:
                return ia
    return None


def _members(conn: dict) -> dict:
    m = {}
    for k, n in conn["net"].items():
        m.setdefault(n, []).append(k)
    return m


def follow_series(d: dict, conn: dict, ci: int, pi: int) -> tuple:
    """From pin pi of part ci, outward through nodes that join only two pins (a 0 V sense source in series
    with a switch): the pin where the series string meets the rest of the circuit."""
    mem = _members(conn)
    seen = set()
    for _ in range(12):
        n = conn["net"][(ci, pi)]
        pins = mem.get(n, [])
        if len(pins) != 2 or conn["names"].get(n):
            return ci, pi
        (c2, p2), = [k for k in pins if k != (ci, pi)]
        t = _through(d["comps"][c2], p2)
        if t is None or (c2, t) in seen:
            return ci, pi
        seen.add((c2, t))
        ci, pi = c2, t
    return ci, pi


def _pin_by_name(c: dict, name: str):
    for pi, p in enumerate(c["pins"]):
        if p["name"].upper() == name.upper():
            return pi
    return None


def parse_pin_ref(d: dict, ref: str):
    """'Q1.D' / 'C4.2' -> (comp index, pin index) or None. A number is the pin's position (1 = first) unless
    the part has a pin of that name."""
    if not ref or "." not in ref:
        return None
    cn, pn = ref.rsplit(".", 1)
    ci = _comp_index(d).get(cn.upper())
    if ci is None:
        return None
    c = d["comps"][ci]
    pi = _pin_by_name(c, pn)
    if pi is None and pn.isdigit() and 1 <= int(pn) <= len(c["pins"]):
        pi = int(pn) - 1
    return None if pi is None else (ci, pi)


def pin_ref(d: dict, ci: int, pi: int) -> str:
    c = d["comps"][ci]
    return f"{c['name']}.{c['pins'][pi]['name']}"


def pin_choices(d: dict) -> list:
    """'Part.pin' for every drawn pin, for the user's choice."""
    return [pin_ref(d, ci, pi) for ci, c in enumerate(d["comps"]) for pi, p in enumerate(c["pins"])
            if not p["implicit"] and c["name"] != "?"]


def suggest(d: dict, conn: dict, pins: list, mapping: dict) -> dict:
    """{board pin name: 'Part.pin' or ''} for the board's terminal pins: from the simulated current each one
    was given (mapping {terminal: (column 'I(X)', sign)}), else by name (Q2_D -> Q2.D, L1_IN -> L1.1)."""
    idx = _comp_index(d)
    out = {}
    for p in pins:
        if p["parts"]:
            continue
        name, ref = p["name"], ""
        col, sign = (mapping or {}).get(name, (None, 0))
        m = re.fullmatch(r"\s*I\((.+)\)\s*", col or "", re.I)
        if m and m.group(1).upper() in idx and sign:
            ci = idx[m.group(1).upper()]
            c = d["comps"][ci]
            if len(c["pins"]) == 2:
                ci2, pi2 = follow_series(d, conn, ci, 0 if sign < 0 else 1)
                ref = pin_ref(d, ci2, pi2)
        if not ref and "_" in name:
            des, suf = name.rsplit("_", 1)
            ci = idx.get(des.upper())
            if ci is not None:
                c = d["comps"][ci]
                pi = _pin_by_name(c, suf)
                if pi is None and len(c["pins"]) == 2:
                    if suf.upper() in ("IN", "P", "A", "1", "PLUS", "POS", "VIN"):
                        pi = 0
                    elif suf.upper() in ("OUT", "N", "K", "2", "MINUS", "NEG"):
                        pi = 1
                if pi is not None:                    # a 0 V sense source in series leads on outward
                    ref = pin_ref(d, *follow_series(d, conn, ci, pi))
        out[name] = ref
    # a two-pin part with one end chosen by name: its other terminal of the same part takes the other end
    for p in pins:
        if p["parts"] or out.get(p["name"]):
            continue
        des = p["name"].rsplit("_", 1)[0] if "_" in p["name"] else None
        ci = idx.get((des or "").upper())
        if ci is None or len(d["comps"][ci]["pins"]) != 2:
            continue
        sib = [q["name"] for q in pins if not q["parts"] and q["name"] != p["name"]
               and q["name"].rsplit("_", 1)[0].upper() == des.upper() and out.get(q["name"])]
        if len(sib) == 1:
            r = parse_pin_ref(d, out[sib[0]])
            if r and r[0] == ci:
                out[p["name"]] = pin_ref(d, ci, 1 - r[1])
    return out


def _is_source(c: dict) -> bool:
    return c["type"].upper() in ("V", "I") or c["name"][:1].upper() in ("V", "I") and len(c["pins"]) == 2


def _partners(c: dict, pi: int) -> list:
    """The pins on the other side of pi's port: a controlled source's output pair / control pair, else every
    other pin."""
    n = len(c["pins"])
    if c["type"].upper() in ("E", "G") or (c["name"][:1].upper() in ("E", "G") and n == 4):
        return [pi ^ 1]
    return [k for k in range(n) if k != pi]


def assign(d: dict, conn: dict, pins: list, terminal_refs: dict) -> dict:
    """Every pin on a carried net -> the label it gets; the problems and notes found on the way.
    terminal_refs: {board terminal pin: 'Part.pin'} (the user's choice or suggest())."""
    probs, notes = [], []
    tied = {}                                         # (ci, pi) -> board pin
    idx = _comp_index(d)
    for p in pins:
        if p["parts"]:
            for ref in p["parts"]:
                part, _, pad = ref.partition(".")
                ci = idx.get(part.upper())
                if ci is None:
                    probs.append(f"{p['name']}: the board part {part} is not in the schematic")
                    continue
                c = d["comps"][ci]
                if not pad.isdigit() or not 1 <= int(pad) <= len(c["pins"]):
                    probs.append(f"{p['name']}: {part} has no pin {pad}")
                    continue
                tied[(ci, int(pad) - 1)] = p["name"]
        else:
            r = parse_pin_ref(d, terminal_refs.get(p["name"], ""))
            if r is None:
                probs.append(f"{p['name']}: not connected to a schematic pin (choose one)")
                continue
            if r in tied and tied[r] != p["name"]:
                probs.append(f"{pin_ref(d, *r)} is chosen for both {tied[r]} and {p['name']}")
            tied[r] = p["name"]
    # the board pins of one board net must sit on one schematic net, and different board nets on different ones
    bnet = {p["name"]: p["net"] for p in pins}
    by_bnet = {}
    for k, bp in tied.items():
        by_bnet.setdefault(bnet[bp], set()).add(conn["net"][k])
    for bn, ss in by_bnet.items():
        if len(ss) > 1:
            groups = []
            for sn in ss:
                ks = [k for k, bp in tied.items() if bnet[bp] == bn and conn["net"][k] == sn]
                groups.append(", ".join(f"{tied[k]}={pin_ref(d, *k)}" for k in ks[:4]) + (" ..." if len(ks) > 4 else ""))
            probs.append(f"board net {bn}: its pins are tied to {len(ss)} different nets of the schematic, "
                         f"which the board would join: " + " | ".join(groups)
                         + ". Check the terminal choices (a series sense source belongs on the board side).")
    rev = {}
    for bn, ss in by_bnet.items():
        for s in ss:
            if s in rev and rev[s] != bn:
                notes.append(f"board nets {rev[s]} and {bn} are one net in the schematic: the schematic joins them")
            rev.setdefault(s, bn)
    carried = {conn["net"][k] for k in tied}
    mem = _members(conn)
    ground = conn["uf"].find(("N", "0")) if ("N", "0") in conn["uf"].p else None
    label = dict(tied)
    homes = {}
    for n in carried:
        on = [k for k in mem.get(n, []) if k in tied]
        cands = list(dict.fromkeys(tied[k] for k in on))
        src = [tied[k] for k in on if _is_source(d["comps"][k[0]])]
        refs = [bp for bp in cands if not any(q["parts"] for q in pins if q["name"] == bp)]
        conn_t = [bp for bp in refs if re.match(r"(J|P|CN|X|CON)\d", bp, re.I)]
        homes[n] = (src or conn_t or refs or cands)[0]
    for n in carried:                                  # pins of a tied part on the same net go with it
        for k in mem.get(n, []):
            if k in label:
                continue
            same = [label[(k[0], q)] for q in range(len(d["comps"][k[0]]["pins"]))
                    if (k[0], q) in tied and conn["net"][(k[0], q)] == n]
            if same:
                label[k] = same[0]
    tied_parts = {}
    for (ci, pi), bp in tied.items():
        tied_parts.setdefault(ci, []).append((pi, bp))
    for n in carried:                                  # the other pins: the part they belong with, else home
        for k in mem.get(n, []):
            if k in label:
                continue
            ci, pi = k
            c = d["comps"][ci]
            found, frontier, seen_c = set(), [conn["net"][(ci, q)] for q in _partners(c, pi)], {ci}
            frontier = [f for f in frontier if f not in carried]
            for _depth in range(2):
                nxt = []
                for f in frontier:
                    for (c2, p2) in mem.get(f, []):
                        if c2 in seen_c:
                            continue
                        seen_c.add(c2)
                        for (q, bp) in tied_parts.get(c2, []):
                            if conn["net"][(c2, q)] == n:
                                found.add(bp)
                        nxt += [conn["net"][(c2, q)] for q in range(len(d["comps"][c2]["pins"]))
                                if conn["net"][(c2, q)] not in carried]
                if found:
                    break
                frontier = nxt
            if len(found) == 1:
                label[k] = found.pop()
                notes.append(f"{pin_ref(d, ci, pi)} -> {label[k]} (it belongs with the part there)")
            else:
                label[k] = homes[n]
                if not d["comps"][ci]["pins"][pi]["implicit"]:
                    notes.append(f"{pin_ref(d, ci, pi)} -> {homes[n]}")
    names = {bp: bp for bp in {p["name"] for p in pins}}
    gnd_pin = homes.get(ground) if ground is not None else None
    if gnd_pin:
        names[gnd_pin] = "GND"
        notes.insert(0, f"{gnd_pin} is the circuit's ground (labelled GND)")
    for k in label:
        if d["comps"][k[0]]["pins"][k[1]]["implicit"]:
            want = _norm_name(d["comps"][k[0]]["pins"][k[1]]["implicit"])
            if _norm_name(names[label[k]]) != want:
                probs.append(f"{pin_ref(d, *k)} is a hidden pin on '{want}': it cannot move to {label[k]}")
    return {"tied": tied, "label": label, "names": names, "carried": carried, "problems": probs,
            "notes": notes, "ground_pin": gnd_pin}


# ---------------------------------------------------------------- writing the new drawing
def _dir_of(c: dict, p: dict) -> tuple:
    vis = [q for q in c["pins"] if not q["implicit"]]
    cx = sum(q["x"] for q in vis) / len(vis)
    cy = sum(q["y"] for q in vis) / len(vis)
    if len(vis) == 1:
        cx, cy = c["x"], c["y"]
    dx, dy = p["x"] - cx, p["y"] - cy
    if dx == 0 and dy == 0:
        return (-1, 0)
    return ((1 if dx > 0 else -1), 0) if abs(dx) >= abs(dy) else (0, (1 if dy > 0 else -1))


def _free_between(p0, p1, pts, segs) -> bool:
    """A straight wire p0-p1 would touch nothing but its two ends (no point on it, no wire end on it, no
    wire crossing it)."""
    for q in pts:
        if q != p0 and q != p1 and _on_seg(q, p0, p1):
            return False
    for a2, b2 in segs:
        for q in (a2, b2):
            if q != p0 and q != p1 and _on_seg(q, p0, p1):
                return False
        if _on_seg(p0, a2, b2) and p0 not in (a2, b2) or _on_seg(p1, a2, b2) and p1 not in (a2, b2):
            return False
        if _crosses(p0, p1, a2, b2):
            return False
    return True


def _crosses(p0, p1, a2, b2) -> bool:
    """Two orthogonal segments cross at an inner point of both."""
    h1, h2 = p0[1] == p1[1], a2[1] == b2[1]
    if h1 == h2:
        return False
    (h0, h1p), (v0, v1) = ((p0, p1), (a2, b2)) if h1 else ((a2, b2), (p0, p1))
    x, y = v0[0], h0[1]
    return (min(h0[0], h1p[0]) < x < max(h0[0], h1p[0])) and (min(v0[1], v1[1]) < y < max(v0[1], v1[1]))


JUST = {(-1, 0): 11, (1, 0): 7, (0, 1): 14, (0, -1): 13}


def build(s: str, d: dict, conn: dict, a: dict, subckt: str, sym_bytes: bytes) -> tuple:
    """The new schematic text, the X element's name and the problems.

    The wiring of a carried net is kept where it joins pins that go to the same board pin, and cut where two
    board pins meet: every point of the net's wiring goes to the nearest pin along the wires (a cut half way),
    and a wire piece between points of different board pins is removed. Each kept piece gets one label: at the
    place of an old label of the net, else at a cut end, else on a short stub at one of its pins."""
    carried, uf = a["carried"], conn["uf"]
    lab_of = lambda bp: a["names"][bp]
    drop, problems = [], []
    cw = [wi for wi in range(len(d["wires"])) if uf.find(("W", wi)) in carried]
    old_labels = [li for li in range(len(d["labels"])) if uf.find(("L", li)) in carried]
    for wi in cw:
        drop.append((d["wires"][wi]["start"], d["wires"][wi]["end"]))
    for li in old_labels:
        drop.append((d["labels"][li]["start"], d["labels"][li]["end"]))
    for ji, j in enumerate(d["juncs"]):
        if uf.find(("J", ji)) in carried:
            drop.append((j["start"], j["end"]))
    # the label each point of a carried net must carry: from the pins there
    src = {}
    for (ci, pi), bp in a["label"].items():
        p = d["comps"][ci]["pins"][pi]
        if p["implicit"]:
            continue
        pt = (p["x"], p["y"])
        if pt in src and src[pt] != lab_of(bp):
            problems.append(f"{pin_ref(d, ci, pi)} touches a pin that goes to another board pin: move one of them "
                            f"apart in the schematic")
        src[pt] = lab_of(bp)
    # the wiring of the carried nets as a graph of elementary pieces between points of interest
    poi = set(src)
    for wi in cw:
        poi |= {d["wires"][wi]["a"], d["wires"][wi]["b"]}
    poi |= {d["labels"][li]["p"] for li in old_labels}
    poi |= {j["p"] for ji, j in enumerate(d["juncs"]) if uf.find(("J", ji)) in carried}
    adj = {}
    for wi in cw:
        w = d["wires"][wi]
        on = sorted((q for q in poi if _on_seg(q, w["a"], w["b"])),
                    key=lambda q: abs(q[0] - w["a"][0]) + abs(q[1] - w["a"][1]))
        for u, v in zip(on[:-1], on[1:]):
            if u != v:
                ln = abs(u[0] - v[0]) + abs(u[1] - v[1])
                adj.setdefault(u, {})[v] = ln
                adj.setdefault(v, {})[u] = ln
    # nearest pin along the wires (multi-source Dijkstra); equal distance from two labels: nobody's
    import heapq
    owner, dist, heap = {}, {}, []
    for pt, lb in src.items():
        owner[pt], dist[pt] = lb, 0
        heapq.heappush(heap, (0, pt))
    while heap:
        dd, u = heapq.heappop(heap)
        if dd > dist[u]:
            continue
        for v, ln in adj.get(u, {}).items():
            nd = dd + ln
            if v not in dist or nd < dist[v]:
                dist[v], owner[v] = nd, owner[u]
                heapq.heappush(heap, (nd, v))
            elif nd == dist[v] and owner.get(v) != owner[u] and v not in src:
                owner[v] = None
    kept = {(u, v) for u in adj for v in adj[u] if u < v and owner.get(u) is not None and owner.get(u) == owner.get(v)}
    kadj = {}
    for u, v in kept:
        kadj.setdefault(u, set()).add(v)
        kadj.setdefault(v, set()).add(u)
    # pieces: connected kept wiring plus the pins on it
    seen, pieces = set(), []
    for start in list(src) + list(kadj):
        if start in seen:
            continue
        comp, stack = [], [start]
        seen.add(start)
        while stack:
            u = stack.pop()
            comp.append(u)
            for v in kadj.get(u, ()):
                if v not in seen:
                    seen.add(v)
                    stack.append(v)
        if any(q in src for q in comp):
            pieces.append(comp)
    new_items, new_segs = [], []
    for u, v in sorted(kept):
        new_items.append(f'  \xabwire ({u[0]},{u[1]}) ({v[0]},{v[1]}) ""\xbb')
        new_segs.append((u, v))
    for u, nb in kadj.items():
        if len(nb) >= 3:
            new_items.append(f"  \xabjunction ({u[0]},{u[1]})\xbb")
    # what stays of the rest: points and segments a new stub must not touch
    keep_segs = [(w["a"], w["b"]) for wi, w in enumerate(d["wires"]) if uf.find(("W", wi)) not in carried]
    keep_pts = set()
    for a2, b2 in keep_segs:
        keep_pts |= {a2, b2}
    for li, lb in enumerate(d["labels"]):
        if uf.find(("L", li)) not in carried:
            keep_pts.add(lb["p"])
    for c in d["comps"]:
        keep_pts |= {(p["x"], p["y"]) for p in c["pins"] if not p["implicit"]}
    keep_pts |= {q for sg in new_segs for q in sg}

    def clear(p0, p1):
        for q in keep_pts:
            if q != p0 and _on_seg(q, p0, p1):
                return False
        for a2, b2 in keep_segs + new_segs:
            if _on_seg(p1, a2, b2) or (_on_seg(a2, p0, p1) and a2 != p0) or (_on_seg(b2, p0, p1) and b2 != p0):
                return False
        return True

    old_at = {d["labels"][li]["p"]: d["labels"][li] for li in old_labels}
    old_just = {}
    for li in old_labels:
        m = re.search(r'\xabnet \(-?\d+,-?\d+\) \S+ (\d+)', s[d["labels"][li]["start"]:d["labels"][li]["end"]])
        old_just[d["labels"][li]["p"]] = int(m.group(1)) if m else 7
    places = []
    for comp in pieces:
        lb = owner.get(comp[0]) if comp[0] in owner else src.get(comp[0])
        lb = next((src[q] for q in comp if q in src), lb)
        spot = next((q for q in comp if q in old_at), None)
        if spot is not None:
            places.append([lb, spot, old_just[spot]])
            continue
        cut = None
        for q in comp:                                  # a cut end: a piece of wire left there
            gone = [v for v in adj.get(q, {}) if (min(q, v), max(q, v)) not in kept]
            if gone and q not in src:
                cut = (q, gone[0])
                break
        if cut is None:
            for q in comp:
                gone = [v for v in adj.get(q, {}) if (min(q, v), max(q, v)) not in kept]
                if gone:
                    cut = (q, gone[0])
                    break
        if cut is not None:
            q, v = cut
            t = ((v[0] > q[0]) - (v[0] < q[0]), (v[1] > q[1]) - (v[1] < q[1]))
            places.append([lb, q, JUST.get(t, 7)])
            continue
        done = False                                    # a lone pin: a short stub with the label
        for q in comp:
            if q not in src:
                continue
            ci, pi = next(k for k in a["label"] if (d["comps"][k[0]]["pins"][k[1]]["x"],
                                                     d["comps"][k[0]]["pins"][k[1]]["y"]) == q)
            c = d["comps"][ci]
            d0 = _dir_of(c, c["pins"][pi])
            tries = [d0] + [t for t in ((-1, 0), (1, 0), (0, 1), (0, -1)) if t != d0]
            for length in (STUB, 300, 400, 100, 600):
                for t in tries:
                    e = (q[0] + t[0] * length, q[1] + t[1] * length)
                    if clear(q, e):
                        new_items.append(f'  \xabwire ({q[0]},{q[1]}) ({e[0]},{e[1]}) ""\xbb')
                        places.append([lb, e, JUST[t]])
                        new_segs.append((q, e))
                        keep_pts.add(e)
                        done = True
                        break
                if done:
                    break
            if done:
                break
        if not done:
            problems.append(f"no free place for the label {lb} near {comp[0]}")
    # labels of the same name on one line with nothing between them: one bus wire and one label
    keep_pts |= {pl[1] for pl in places}
    rows, placed = {}, []
    for pl in places:
        rows.setdefault((pl[0], pl[1][1]), []).append(pl)
    for (lb, y), row in rows.items():
        row.sort(key=lambda pl: pl[1][0])
        groups = [[row[0]]]
        for prev, cur in zip(row[:-1], row[1:]):
            if (lb != "GND" and cur[1][0] - prev[1][0] <= BUS_GAP      # the circuit's own grounds stay as drawn
                    and _free_between(prev[1], cur[1], keep_pts, keep_segs + new_segs)):
                new_items.append(f'  \xabwire ({prev[1][0]},{y}) ({cur[1][0]},{y}) ""\xbb')
                new_segs.append((prev[1], cur[1]))
                groups[-1].append(cur)
            else:
                groups.append([cur])
        for g in groups:
            if len(g) > 2:                              # inner points of a bus join three wires
                for pl in g[1:-1]:
                    new_items.append(f"  \xabjunction ({pl[1][0]},{y})\xbb")
            pl = g[(len(g) - 1) // 2]
            placed.append([lb, (pl[1][0], y), pl[2] if len(g) == 1 else 13])
    # the labels are long (the board pins' names): move the ones that land on a part's text, another label,
    # a part or a wire (another side of the point, else a short stub to a free place)
    tidy_wires, tidy_juncs = tidy_labels(s, drop, new_items, placed, keep_segs + new_segs, keep_pts)
    new_items += tidy_wires + tidy_juncs
    for lb, q, j in placed:
        new_items.append(f'  \xabnet ({q[0]},{q[1]}) 1 {j} 0 "{lb}"\xbb')
        keep_pts.add(q)
    # the board symbol, above everything drawn
    xs = [q[0] for q in keep_pts] or [0]
    ys = [q[1] for q in keep_pts] or [0]
    for t in re.finditer(r'\n  \xabtext \((-?\d+),(-?\d+)\)', s):
        ys.append(int(t.group(2)))
    sym = sym_bytes[4:].decode("latin-1").strip("\n")
    taken = {c["name"].upper() for c in d["comps"]}
    k = 1
    while f"X{k}" in taken:
        k += 1
    xname = f"X{k}"
    sym = sym.replace('"X1"', f'"{xname}"', 1)
    rect = re.search(r"\xabrect \((-?\d+),(-?\d+)\) \((-?\d+),(-?\d+)\)", sym)
    bot = min(int(rect.group(2)), int(rect.group(4)))
    xc = int(round((min(xs) + max(xs)) / 2 / 100.0)) * 100
    yc = (max(ys) + 1200 - bot) // 100 * 100 + 100
    comp = (f"  \xabcomponent ({xc},{yc}) 0 0\n" + "\n".join("    " + ln for ln in sym.split("\n")) + "\n  \xbb")
    for pm in re.finditer(r'\xabpin \((-?\d+),(-?\d+)\) \([^)]*\)[^"\n]*"([^"]*)"', sym):
        px, py, name = int(pm.group(1)) + xc, int(pm.group(2)) + yc, _u(pm.group(3))
        lab = a["names"].get(name, name)
        sx = px - 300 if px < xc else px + 300
        new_items.append(f'  \xabwire ({px},{py}) ({sx},{py}) ""\xbb')
        new_items.append(f'  \xabnet ({sx},{py}) 1 {13 if lab == "GND" else (11 if px < xc else 7)} 0 "{lab}"\xbb')
    t = s
    for st, en in sorted(drop, reverse=True):
        t = t[:st] + t[en:]
    i = t.index("\n  \xab") + 1
    t = t[:i] + comp + "\n" + "\n".join(new_items) + "\n" + t[i:]
    return t, xname, problems


# ---------------------------------------------------------------- label placement
CHAR_W = 90                      # text size 1: width per character and height (QSpice units, measured on
TEXT_H = 140                     # QSpice's drawing of long upper-case net labels)
_PRIM = re.compile(r"\xab(?:line|rect|coil|ellipse|arc|triangle|polygon|polyline|zigzag|arrow) ([^\xbb\n]*)")
_PT = re.compile(r"\((-?\d+),(-?\d+)\)")
_TEXT = re.compile(r'\xabtext \((-?\d+),(-?\d+)\) (\S+) (\d+) (\d+)[^"\n]*"([^"\n]*)"')


def text_box(x, y, size, just, n, rot=0):
    """(x0, y0, x1, y1) of a text: anchored at (x, y); the justification's bits name the side the text grows
    to (bit 3 clear: +x, bit 2 clear: -x, bit 1 clear: -y, bit 0 clear: +y; both set: centred). In the drawing's
    frame (+y up) for part texts as well: QSpice keeps the justification of a rotated part's texts as shown."""
    w, h = CHAR_W * size * max(n, 1), TEXT_H * size
    if rot in (2, 6):
        w, h = h, w
    j = just & 15
    x0, x1 = (x, x + w) if not j & 8 else (x - w, x) if not j & 4 else (x - w / 2, x + w / 2)
    y0, y1 = (y - h, y) if not j & 2 else (y, y + h) if not j & 1 else (y - h / 2, y + h / 2)
    return (x0, y0, x1, y1)


def label_box(p, n: int, wires, size: float = 1.0):
    """The box of a net label's text. QSpice ignores the label's justification and places the text by the
    wires at its point (seen in QSpice 2025): one wire -> on the far side of it (a wire from the left: text to
    the right, centred on the wire; a wire from below: text above, centred); a wire going down or up without
    its opposite decides first (a corner down + right: above); left + right: above; up + down: to the right;
    no wire (a label on a pin): above, centred."""
    x, y = p
    dirs = set()
    for a, b in wires:
        for e, o in ((a, b), (b, a)):
            if e == p:
                dirs.add(((o[0] > x) - (o[0] < x), (o[1] > y) - (o[1] < y)))
        if p not in (a, b) and _on_seg(p, a, b):
            dirs |= {((a[0] > x) - (a[0] < x), (a[1] > y) - (a[1] < y)), ((b[0] > x) - (b[0] < x), (b[1] > y) - (b[1] < y))}
    w, h, g = CHAR_W * size * max(n, 1), TEXT_H * size, 20
    up, dn, lf, rt = (0, 1) in dirs, (0, -1) in dirs, (-1, 0) in dirs, (1, 0) in dirs
    if dn != up:
        return (x - w / 2, y + g, x + w / 2, y + g + h) if dn else (x - w / 2, y - g - h, x + w / 2, y - g)
    if lf != rt:
        return (x + g, y - h / 2, x + g + w, y + h / 2) if lf else (x - g - w, y - h / 2, x - g, y + h / 2)
    if up and dn:
        return (x + g, y - h / 2, x + g + w, y + h / 2)
    return (x - w / 2, y + g, x + w / 2, y + g + h)


def drawing_boxes(s: str, skip=()) -> dict:
    """What a new label must not cover: the parts' texts and bodies, the free texts and the net labels of a
    schematic text (spans in skip are left out), as boxes; the wires as segments."""
    cut = sorted(skip)

    def gone(i):
        return any(a <= i < b for a, b in cut)
    texts, bodies, labels, wires = [], [], [], []
    for m in re.finditer(r"\n  \xabcomponent \((-?\d+),(-?\d+)\) (\d+) (\d+)\n", s):
        st = m.start() + 1
        if gone(st):
            continue
        blk = s[st:s.index("\n  \xbb\n", st)]
        x, y, code = int(m.group(1)), int(m.group(2)), int(m.group(3))

        def tf(px, py):
            rx, ry = ROT[code & 6](px, py)
            return (x - rx if code & 8 else x + rx), y + ry
        for t in _TEXT.finditer(blk):
            if _u(t.group(6)).strip():
                tx, ty = tf(int(t.group(1)), int(t.group(2)))
                texts.append(text_box(tx, ty, float(t.group(3)), int(t.group(4)), len(_u(t.group(6))),
                                      int(t.group(5))))
        pts = [tf(int(a), int(b)) for pm in _PRIM.finditer(blk) for a, b in _PT.findall(pm.group(1))[:3]]
        if pts:
            bodies.append((min(q[0] for q in pts), min(q[1] for q in pts),
                           max(q[0] for q in pts), max(q[1] for q in pts)))
    for t in re.finditer(r'\n  \xabtext \((-?\d+),(-?\d+)\) (\S+) (\d+) (\d+)[^"\n]*"([^"\n]*)"', s):
        if not gone(t.start() + 1):
            texts.append(text_box(int(t.group(1)), int(t.group(2)), float(t.group(3)), int(t.group(4)),
                                  len(_u(t.group(6)).lstrip("\ufeff")), int(t.group(5))))
    for m in re.finditer(r'\n  \xabwire \((-?\d+),(-?\d+)\) \((-?\d+),(-?\d+)\)', s):
        if not gone(m.start() + 1):
            wires.append(((int(m.group(1)), int(m.group(2))), (int(m.group(3)), int(m.group(4)))))
    for m in re.finditer(r'\n  \xabnet \((-?\d+),(-?\d+)\) (\S+) \d+ \d+[^"\n]*"([^"]*)"\xbb', s):
        if not gone(m.start() + 1):
            labels.append(((int(m.group(1)), int(m.group(2))), len(_u(m.group(4))), float(m.group(3))))
    return {"texts": texts, "bodies": bodies, "labels": labels, "wires": wires}


def _overlap(a, b, m=12) -> float:
    """Area two boxes share once a is shrunk by m on every side (touching does not count)."""
    w = min(a[2] - m, b[2]) - max(a[0] + m, b[0])
    h = min(a[3] - m, b[3]) - max(a[1] + m, b[1])
    return w * h if w > 0 and h > 0 else 0.0


def _seg_box(p, q, half=30):
    """A wire as a box: thickened across, not past its ends (a label at a wire's end does not cover it)."""
    hx, hy = (0, half) if p[1] == q[1] else (half, 0) if p[0] == q[0] else (half, half)
    return (min(p[0], q[0]) - hx, min(p[1], q[1]) - hy, max(p[0], q[0]) + hx, max(p[1], q[1]) + hy)


def crowded_labels(s: str) -> list:
    """[(name, point)] of the net labels whose text lands on a part's text or body, another label or a wire
    (as QSpice draws it): the check the label placement works to."""
    o = drawing_boxes(s)
    names = [_u(m.group(1)) for m in re.finditer(r'\n  \xabnet \([^)]*\) [^"\n]*"([^"]*)"\xbb', s)]
    boxes = [label_box(q, n, o["wires"], sz) for q, n, sz in o["labels"]]
    out = []
    for i, (q, _n, _sz) in enumerate(o["labels"]):
        c = sum(_overlap(boxes[i], b) for b in o["texts"] + o["bodies"] + boxes[:i] + boxes[i + 1:])
        c += sum(_overlap(boxes[i], _seg_box(a2, b2)) for a2, b2 in o["wires"])
        if c > 0:
            out.append((names[i], q))
    return out


CLEAR = 20                       # free space kept around a label's text
STUB_REACH = 1600                # how far a label may move on its stub


def tidy_labels(s, drop, new_items, placed, segs, pts) -> tuple:
    """Moves the labels in placed ([name, (x, y), justification], changed in place) whose text lands on a part's
    text or body, another label or a wire. QSpice puts a label's text by the wires at its point, so a label moves
    to the end of a stub from its point and its text continues the way the stub's last piece points: a straight
    stub, else one with a bend; the shortest that leaves the text free (else the one that covers least).
    Returns the stub wires and the junctions they need, as schematic items."""
    obst = drawing_boxes(s, drop)
    for it in new_items:                                  # the wires written so far take part
        m = re.match(r'  \xabwire \((-?\d+),(-?\d+)\) \((-?\d+),(-?\d+)\)', it)
        if m:
            obst["wires"].append(((int(m.group(1)), int(m.group(2))), (int(m.group(3)), int(m.group(4)))))
    wires = obst["wires"]
    static = obst["texts"] + obst["bodies"] + [label_box(q, n, wires, sz) for q, n, sz in obst["labels"]]
    segs = list(segs)
    pts = set(pts) | {pl[1] for pl in placed}
    pins = {(p["x"], p["y"]) for c in parse(s)["comps"] for p in c["pins"] if not p["implicit"]}
    wires_out, juncs = [], []

    def seg_ok(p0, p1, extra=()):
        if p0 == p1:
            return False
        for q in pts:
            if q != p0 and _on_seg(q, p0, p1):
                return False
        for a2, b2 in list(segs) + list(extra):
            if (_on_seg(p1, a2, b2) or (_on_seg(a2, p0, p1) and a2 != p0) or (_on_seg(b2, p0, p1) and b2 != p0)
                    or _crosses(p0, p1, a2, b2)):
                return False
        return True

    def text_cost(box, at, others):
        c = sum(_overlap(box, o, -CLEAR) for o in static + others)
        return c + sum(_overlap(box, _seg_box(a2, b2), -CLEAR) for a2, b2 in wires
                       if not (at in (a2, b2) or _on_seg(at, a2, b2)))

    def path_cost(path, others):
        return sum(_overlap(_seg_box(u, v, 20), o, 0) for u, v in path for o in static + others)
    for i, (lb, q, j) in [(i, pl) for _pass in range(2) for i, pl in enumerate(placed)]:  # twice: a label a
        lb, q = placed[i][0], placed[i][1]                 # later stub runs over moves again
        bx = [label_box(q2, len(l2), wires) for l2, q2, _j in placed]
        others = bx[:i] + bx[i + 1:]
        here = text_cost(bx[i], q, others)
        if here == 0:
            continue
        best = (here, 0, None)
        cands = []
        # anywhere on the label's own wiring: the label right there, or on a straight stub from there
        for o, d0 in _wiring_points(q, segs, STUB_REACH):
            if o != q:
                cands.append((d0, [], o))
            for t in ((-1, 0), (1, 0), (0, 1), (0, -1)):
                for ln in range(100, STUB_REACH + 1, 100):
                    cands.append((d0 + ln, [(o, (o[0] + t[0] * ln, o[1] + t[1] * ln))], None))
        for dx in range(-STUB_REACH, STUB_REACH + 1, 100):
            for dy in range(-STUB_REACH, STUB_REACH + 1, 100):
                if dx == 0 and dy == 0:
                    continue
                e = (q[0] + dx, q[1] + dy)
                if dx != 0 and dy != 0:                    # one bend, either way round (from the label's point)
                    cands.append((abs(dx) + abs(dy) + 50, [(q, (e[0], q[1])), ((e[0], q[1]), e)], None))
                    cands.append((abs(dx) + abs(dy) + 50, [(q, (q[0], e[1])), ((q[0], e[1]), e)], None))
        cands.sort(key=lambda c: c[0])
        for ln, path, at in cands:
            if best[0] < 1 and ln >= best[1]:
                break                                      # a free place found; the rest are longer
            e = path[-1][1] if path else at
            c = text_cost(label_box(e, len(lb), [path[-1]] if path else wires), e, others)
            if c >= best[0] and not (c < 1 and best[0] < 1 and ln < best[1]):
                continue
            c += path_cost(path, others)
            if c >= best[0]:
                continue
            if path and (not seg_ok(*path[0]) or (len(path) > 1 and not seg_ok(*path[1], extra=[path[0]]))):
                continue
            best = (c, ln, (path, e))
        if best[2] is None:
            continue
        path, e = best[2]
        if path:
            p0 = path[0][0]
            n = sum(1 for a2, b2 in segs if p0 in (a2, b2)) + 2 * sum(
                1 for a2, b2 in segs if _on_seg(p0, a2, b2) and p0 not in (a2, b2)) + (p0 in pins) + 1
            if n >= 3:
                juncs.append(f"  \xabjunction ({p0[0]},{p0[1]})\xbb")
            for u, v in path:
                wires_out.append(f'  \xabwire ({u[0]},{u[1]}) ({v[0]},{v[1]}) ""\xbb')
                segs.append((u, v))
                wires.append((u, v))
                pts.add(v)
            u, v = path[-1]
            placed[i][2] = JUST[((v[0] > u[0]) - (v[0] < u[0]), (v[1] > u[1]) - (v[1] < u[1]))]
        pts.add(e)
        placed[i][1] = e
    return wires_out, juncs


def _wiring_points(q, segs, reach: int) -> list:
    """[(point, distance along the wires)]: the grid points (100 apart) of the wiring joined to q, up to reach."""
    import heapq
    near = [(a2, b2) for a2, b2 in segs if abs(a2[0] - q[0]) + abs(a2[1] - q[1]) <= 2 * reach + 2000
            or abs(b2[0] - q[0]) + abs(b2[1] - q[1]) <= 2 * reach + 2000]
    dist, heap = {q: 0}, [(0, q)]
    while heap:
        d, u = heapq.heappop(heap)
        if d > dist[u] or d >= reach:
            continue
        for a2, b2 in near:
            if not _on_seg(u, a2, b2) or a2 == b2:
                continue
            for end in (a2, b2):                           # step 100 toward each end of a wire through u
                sx, sy = (end[0] > u[0]) - (end[0] < u[0]), (end[1] > u[1]) - (end[1] < u[1])
                if (sx, sy) == (0, 0):
                    continue
                v = (u[0] + 100 * sx, u[1] + 100 * sy)
                if _on_seg(v, a2, b2) and d + 100 < dist.get(v, 1e18):
                    dist[v] = d + 100
                    heapq.heappush(heap, (d + 100, v))
    return sorted(dist.items(), key=lambda kv: kv[1])


# ---------------------------------------------------------------- checking the result
def verify(orig_elems: dict, new_elems: dict, xname: str, subckt: str, pins: list, d: dict, a: dict) -> list:
    """Problems (empty = right): with the board's pins of each net shorted, the new circuit must be the old
    one up to node names; every tied pin must be on its board pin; no two board pins may share a node."""
    probs = []
    xe = next((e for e in new_elems if e.upper() == xname.upper()), None)
    if xe is None:
        return [f"the board element {xname} is missing from the new netlist"]
    xnodes = new_elems[xe][0] if new_elems[xe][0] else new_elems[xe][1].split()[:len(pins)]
    if len(xnodes) < len(pins):
        return [f"{xname} has {len(xnodes)} nodes, the board {len(pins)} pins"]
    xnodes = xnodes[:len(pins)]
    if len(set(xnodes)) != len(xnodes):
        dup = sorted({n for n in xnodes if xnodes.count(n) > 1})
        probs.append(f"board pins share a node (the copper between them is shorted): {', '.join(dup)}")
    node_of = {p["name"]: n for p, n in zip(pins, xnodes)}
    uf = _UF()
    by_net = {}
    for p in pins:
        by_net.setdefault(p["net"], []).append(node_of[p["name"]])
    for ns in by_net.values():
        for n in ns[1:]:
            uf.union(ns[0], n)
    fwd, rev = {}, {}
    for e in sorted(set(orig_elems) | set(new_elems)):
        if e == xe:
            continue
        if e not in orig_elems or e not in new_elems:
            probs.append(f"element {e} is only in the {'old' if e in orig_elems else 'new'} netlist")
            continue
        (on, ov), (nn, nv) = orig_elems[e], new_elems[e]
        if on is None or nn is None:
            on, nn = ov.split(), nv.split()
            ov = nv = ""
        if ov != nv or len(on) != len(nn):
            probs.append(f"{e}: changed ({ov!r} -> {nv!r})")
            continue
        for x, y in zip(on, nn):
            y = uf.find(y)
            if fwd.setdefault(x, y) != y:
                probs.append(f"{e}: node {x} became two nodes")
            if rev.setdefault(y, x) != x:
                probs.append(f"{e}: nodes {rev[y]} and {x} were joined")
    for (ci, pi), bp in a["tied"].items():
        e = element_of(d["comps"][ci]["name"], new_elems)
        if e is None or new_elems[e][0] is None or pi >= len(new_elems[e][0]):
            continue
        if new_elems[e][0][pi] != node_of[bp]:
            probs.append(f"{pin_ref(d, ci, pi)} is not on board pin {bp}")
    return list(dict.fromkeys(probs))


# ---------------------------------------------------------------- one call
def prepare(qsch_path: str, lib_path: str) -> dict:
    """Reads the schematic and the board model; checks the reading against QSpice's netlist."""
    s = load(qsch_path)
    d = parse(s)
    conn = connectivity(d)
    elems = netlist_of(qsch_path)
    probs = check_against_netlist(d, conn, elems)
    if probs:
        raise SchematicError("The schematic's drawing could not be read the way QSpice reads it:\n  "
                             + "\n  ".join(probs[:12]))
    subckt, pins = board_pins(lib_path)
    return {"s": s, "d": d, "conn": conn, "elems": elems, "subckt": subckt, "pins": pins,
            "qsch": qsch_path, "lib": lib_path}


def write(prep: dict, terminal_refs: dict, out_path: str) -> dict:
    """Builds, checks and (when the check passes) writes the board-ready schematic. Returns
    {"ok", "path", "problems", "notes", "ground_pin"}; nothing is written when there are problems."""
    d, conn, pins = prep["d"], prep["conn"], prep["pins"]
    a = assign(d, conn, pins, terminal_refs)
    if a["problems"]:
        return {"ok": False, "path": None, "problems": a["problems"], "notes": a["notes"], "ground_pin": None}
    sym_path = os.path.splitext(prep["lib"])[0] + ".qsym"
    if os.path.isfile(sym_path):
        sym = open(sym_path, "rb").read()
    else:
        sym = qsym.board_symbol(prep["subckt"], pins, os.path.abspath(prep["lib"]))
    text, xname, probs = build(prep["s"], d, conn, a, prep["subckt"], sym)
    if not probs:
        new_elems = netlist_of(None, text)
        probs = verify(prep["elems"], new_elems, xname, prep["subckt"], pins, d, a)
    if probs:
        return {"ok": False, "path": None, "problems": probs, "notes": a["notes"], "ground_pin": a["ground_pin"]}
    if os.path.exists(out_path):
        raise SchematicError(f"{out_path} exists already: it is not overwritten.")
    save(out_path, text)
    notes = list(a["notes"])
    left = crowded_labels(text)
    if left:
        notes.append("no free place for the text of " + ", ".join(f"{n} at {q}" for n, q in left[:8])
                     + ": move it in QSpice")
    return {"ok": True, "path": out_path, "problems": [], "notes": notes, "ground_pin": a["ground_pin"],
            "x": xname}


def free_name(path: str) -> str:
    """path, or path with _2, _3 ... before the extension when it exists."""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    k = 2
    while os.path.exists(f"{stem}_{k}{ext}"):
        k += 1
    return f"{stem}_{k}{ext}"
