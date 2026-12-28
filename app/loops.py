"""Named loop inductances of a board model run: the commutation (hot) loop of every half bridge, the gate loop
of every switch with gate terminals, and the common-source inductance between the two.

A loop is a chain of copper segments closed through parts: in the hot loop of a half bridge the current leaves
the capacitor bank's + pin into the copper, enters the high-side switch at its drain, comes out of its source
into the switch-node copper, enters the low-side drain, comes out of its source and returns through the copper
to the bank's - pin. The parts themselves (the switches' and capacitors' own inductance) are not in it: the
figures are those of the board's copper, the ones the layout decides.

The board model's port matrix Z (Zc.mat) has one port per pin, from the pin to its net's reference pin. With
s = +1 at the pin where the loop current enters a segment and -1 where it leaves (0 at a reference pin), the
loop impedance is s^T Z s and the mutual impedance of two loops s1^T Z s2: the copper's energy for that current
pattern, so it holds for any choice of reference pin. L = Im(Z) / (2 pi f), at every frequency of the run.

Common-source inductance: the mutual inductance between a switch's commutation loop and its gate loop, both
taken in the conducting direction (drain to source; driver output to gate, source back to the driver return).
Positive when the two share the source copper; L_cs x di/dt is the voltage the power loop induces in the gate
loop against the drive when the current rises."""
import csv
import json
import math
import os
import re

import numpy as np

SWITCH_ROLES = ({"D", "S"}, {"C", "E"})          # MOSFET, IGBT
SOURCE_ROLE = {"D": "S", "C": "E"}
GATE_ROLES = ("G",)
KELVIN_ROLES = ("KS", "SS", "S2", "KE")
PASSIVE = re.compile(r"^(R|C|L|FB|D)\d", re.I)   # not a gate driver


class LoopError(Exception):
    pass


def _designator(x):
    """'C4.1' / 'C4-1' / 'Q2' -> 'Q2'-like designator, or None."""
    if not x:
        return None
    m = re.match(r"^([A-Za-z]+\d+)", str(x))
    return m.group(1) if m else None


def pins(case: dict) -> dict:
    """{pin label: {"net", "parts": set of designators, "role", "terminal": index}} of a board model case."""
    board = case["grid"].get("board") or {}
    info = board.get("pins") or {}
    out = {}
    for k, t in enumerate(case["terminals"]):
        lb = t.get("label") or t["name"]
        rec = info.get(lb, {})
        parts = {d for d in map(_designator, rec.get("parts") or []) if d}
        role = None
        if not parts:                                   # a drive terminal: its pads, else its name ("Q1_D")
            parts = {d for d in map(_designator, t.get("pad_refs") or []) if d}
            m = re.match(r"^([A-Za-z]+\d+)_(\w+)$", lb)
            if m:
                if not parts:
                    parts = {m.group(1)}
                if m.group(1) in parts:
                    role = m.group(2).upper()
        out[lb] = dict(net=t["net"], parts=parts, role=role, terminal=k)
    return out


def port_vector(case: dict, segments: list) -> np.ndarray:
    """s over the ports for a loop given as copper segments [(pin where the current enters, pin where it
    leaves)], both on one net."""
    T = case["terminals"]
    port_of = {T[a].get("label") or T[a]["name"]: k for k, (a, _b) in enumerate(case["ports"])}
    lab = {(t.get("label") or t["name"]): t["net"] for t in T}
    s = np.zeros(len(case["ports"]))
    for a, b in segments:
        if a not in lab or b not in lab:
            raise LoopError(f"pin {a if a not in lab else b} is not a pin of this board model")
        if lab[a] != lab[b]:
            raise LoopError(f"{a} and {b} are on different nets ({lab[a]}, {lab[b]}): a segment is copper of one net")
        if a in port_of:
            s[port_of[a]] += 1.0
        if b in port_of:
            s[port_of[b]] -= 1.0
    return s


def _switches(P: dict) -> dict:
    """{designator: {role: pin}} of the parts with drain/source (or collector/emitter) pins."""
    by_part = {}
    for lb, p in P.items():
        if p["role"] and len(p["parts"]) == 1:
            by_part.setdefault(next(iter(p["parts"])), {})[p["role"]] = lb
    return {q: r for q, r in by_part.items() if any(need <= set(r) for need in SWITCH_ROLES)}


def _cap_groups(P: dict, net_a: str, net_b: str) -> list:
    """[(name, pin on net_a, pin on net_b, [capacitors])]: capacitor banks (or single capacitors) across two nets."""
    groups = {}
    for lb, p in P.items():
        if p["role"] is None and p["parts"] and all(d.upper().startswith("C") for d in p["parts"]) \
                and p["net"] in (net_a, net_b):
            groups.setdefault(frozenset(p["parts"]), {})[p["net"]] = lb
    out = []
    for parts, by_net in groups.items():
        if net_a in by_net and net_b in by_net:
            pa = by_net[net_a]
            name = re.match(r"^(BANK\d+)_", pa)
            out.append((name.group(1) if name else "+".join(sorted(parts)), pa, by_net[net_b],
                        sorted(parts, key=lambda d: (len(d), d))))
    return sorted(out, key=lambda g: g[0])


def _drive_path(P: dict, q: str, gate: str, ret_net: str, depth: int = 3):
    """Segments from the driver's output to the gate pin, and the driver's return pin on ret_net:
    ([(enter, leave), ...] in current order, return pin, [parts on the way]) or None. The driver is a part that
    is not a passive (a connector, an IC); a resistor from the gate to the return net is a pull-down, skipped."""
    by_net = {}
    for lb, p in P.items():
        by_net.setdefault(p["net"], []).append(lb)

    def search(pin, depth, seen):
        """Paths that end at `pin` (the current leaves the copper there)."""
        net = P[pin]["net"]
        found = []
        for x in by_net.get(net, []):
            if x == pin or (P[x]["parts"] & seen):
                continue
            for part in P[x]["parts"]:
                mates = [y for y in P if y != x and part in P[y]["parts"] and P[y]["net"] != net]
                if PASSIVE.match(part):
                    if any(P[y]["net"] == ret_net for y in mates):
                        continue                          # gate-source resistor: a pull-down
                    if depth > 1:
                        for y in mates:                   # a series part (gate resistor, bead): go on behind it
                            for segs, ret, via in search(y, depth - 1, seen | {part}):
                                found.append((segs + [(x, pin)], ret, via + [part]))
                else:
                    for y in mates:
                        if P[y]["net"] == ret_net:        # the driver: output x on this net, return y
                            found.append(([(x, pin)], y, [part]))
        return found

    paths = search(gate, depth, {q})
    return min(paths, key=lambda p: len(p[0])) if paths else None


def suggest(case: dict) -> list:
    """The named loops this board model can give: [{"name", "kind", "segments", "switch", "parts", "about"}]."""
    P = pins(case)
    Q = _switches(P)
    loops = []
    for qh, rh in Q.items():                              # half bridges: the high side's source is the low side's drain
        dh = next(r for r in ("D", "C") if r in rh)
        sh = SOURCE_ROLE[dh]
        for ql, rl in Q.items():
            if ql == qh:
                continue
            dl = next(r for r in ("D", "C") if r in rl)
            sl = SOURCE_ROLE[dl]
            if P[rh[sh]]["net"] != P[rl[dl]]["net"]:
                continue
            for name, cp, cm, caps in _cap_groups(P, P[rh[dh]]["net"], P[rl[sl]]["net"]):
                loops.append(dict(
                    name=f"Commutation loop {qh}/{ql} via {name}", kind="commutation", switch=[qh, ql], parts=caps,
                    segments=[(cp, rh[dh]), (rh[sh], rl[dl]), (rl[sl], cm)],
                    about=f"{name} ({', '.join(caps)}) + -> {qh} {dh} | {qh} {sh} -> {ql} {dl} | {ql} {sl} -> {name} -"))
    for q, r in Q.items():                                # gate loops
        g = next((r[x] for x in GATE_ROLES if x in r), None)
        if not g:
            continue
        s = next((r[x] for x in KELVIN_ROLES if x in r), None) or r[SOURCE_ROLE[next(x for x in ("D", "C") if x in r)]]
        path = _drive_path(P, q, g, P[s]["net"])
        if not path:
            continue
        segs, ret, via = path
        loops.append(dict(name=f"Gate loop {q}", kind="gate", switch=[q], parts=via, segments=segs + [(s, ret)],
                          about=f"{segs[0][0]} -> {' -> '.join(via[1:] + [q])} gate | {q} {P[s]['role']} -> {ret}"))
    return loops


def compute(case: dict, freqs, mats, loops: list) -> dict:
    """{"freqs", "loops": [{..., "R": [ohm per f], "L": [H per f]}], "common_source": [{"switch", "gate",
    "power", "M": [H per f]}], "parallel": [...]} for the loops given (suggest() or the user's)."""
    Z = [np.asarray(m, complex) for m in mats]
    w = [2 * math.pi * f for f in freqs]
    res = []
    for lp in loops:
        s = port_vector(case, lp["segments"])
        z = [s @ m @ s for m in Z]
        res.append(dict(lp, s=s, R=[v.real for v in z], L=[v.imag / wi for v, wi in zip(z, w)]))
    cs = []
    for g in (x for x in res if x["kind"] == "gate"):
        q = g["switch"][0]
        for p in (x for x in res if x["kind"] == "commutation" and q in x["switch"]):
            m = [g["s"] @ zm @ p["s"] for zm in Z]
            cs.append(dict(switch=q, gate=g["name"], power=p["name"], M=[v.imag / wi for v, wi in zip(m, w)],
                           Rm=[v.real for v in m]))
    # capacitors of one half bridge each on its own pin ("part" grouping): the copper of all of them in parallel,
    # as ideal shorts (the current splits as the copper decides): Z = 1 / (1^T Zb^-1 1), Zb the loops' matrix
    par = []
    groups = {}
    for x in res:
        if x["kind"] == "commutation":
            groups.setdefault(tuple(x["switch"]), []).append(x)
    for sw, xs in groups.items():
        if len(xs) < 2:
            continue
        zs = []
        for m in Z:
            zb = np.array([[a["s"] @ m @ b["s"] for b in xs] for a in xs])
            one = np.ones(len(xs))
            zs.append(1.0 / (one @ np.linalg.solve(zb, one)))
        par.append(dict(name=f"Commutation loop {sw[0]}/{sw[1]}, all {len(xs)} capacitor groups in parallel",
                        switch=list(sw), R=[v.real for v in zs], L=[v.imag / wi for v, wi in zip(zs, w)]))
    for x in res:
        x.pop("s")
    return dict(freqs=list(freqs), loops=res, common_source=cs, parallel=par)


def _at(v, freqs, f):
    k = min(range(len(freqs)), key=lambda i: abs(math.log10(freqs[i] / f)))
    return v[k]


def report_lines(r: dict, case: dict = None) -> list:
    """Text of compute()'s result: L at the highest and lowest frequency, R at the lowest."""
    f = r["freqs"]
    fh, fl = max(f), min(f)
    out = [f"Loop inductances of the board copper (the parts' own inductance, e.g. a capacitor's ESL or a switch "
           f"package, is not in them); L at {fh:.3g} Hz (what a switching edge sees) and at {fl:.3g} Hz:"]
    rows = r["loops"] + r["parallel"]
    if not rows:
        out.append("  none found. " + missing_text(case or {}))
        return out
    w = max(len(x["name"]) for x in rows)
    for x in rows:
        out.append(f"  {x['name']:{w}s}  {_at(x['L'], f, fh) * 1e9:7.3f} nH  ({_at(x['L'], f, fl) * 1e9:.3f} nH, "
                   f"R {_at(x['R'], f, fl) * 1e3:.3f} mOhm at {fl:.3g} Hz)")
        if x.get("about"):
            out.append(f"  {'':{w}s}  {x['about']}")
    for c in r["common_source"]:
        out.append(f"  Common-source inductance {c['switch']} ({c['power'].split(' via ')[-1]}): "
                   f"{_at(c['M'], f, fh) * 1e9:.3f} nH  ({_at(c['M'], f, fl) * 1e9:.3f} nH at {fl:.3g} Hz)")
    if case is not None and not any(x["kind"] == "gate" for x in r["loops"]):
        out.append("  " + missing_text(case))
    return out


def missing_text(case: dict) -> str:
    """Why there are no gate loops (or no loops at all)."""
    P = pins(case) if case.get("terminals") else {}
    Q = _switches(P) if P else {}
    if not Q:
        return ("No switch with drain and source pins (terminals named like Q1_D, Q1_S, as Place Parts and "
                "Terminals names them) is in this board model.")
    if not any("G" in r for r in Q.values()):
        return (f"No gate loop: the switches ({', '.join(Q)}) have no gate terminal in this board model. Include "
                f"their gate pins and the gate driver's pins (output and return) in Place Parts and Terminals and "
                f"run the board model again ('Compact model only' is enough for the loop inductances).")
    return ("No gate loop: no gate driver (a connector or IC with a pin on the gate net, through a gate resistor or "
            "not, and one on the source net) was found among the board model's pins.")


def write(run_dir: str, case: dict, freqs, mats) -> dict:
    """loops.txt, loops.csv (L and R of every loop per frequency) and loops.json in the run folder."""
    r = compute(case, freqs, mats, suggest(case))
    with open(os.path.join(run_dir, "loops.txt"), "w") as fh:
        fh.write("\n".join(report_lines(r, case)) + "\n")
    rows = r["loops"] + r["parallel"]
    with open(os.path.join(run_dir, "loops.csv"), "w", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow(["f_Hz"] + [f"{x['name']} L_nH" for x in rows] + [f"{x['name']} R_mOhm" for x in rows]
                    + [f"Common-source {c['switch']} ({c['power'].split(' via ')[-1]}) M_nH" for c in r["common_source"]])
        for k, f in enumerate(r["freqs"]):
            wr.writerow([f"{f:.6g}"] + [f"{x['L'][k] * 1e9:.5g}" for x in rows] + [f"{x['R'][k] * 1e3:.5g}" for x in rows]
                        + [f"{c['M'][k] * 1e9:.5g}" for c in r["common_source"]])
    with open(os.path.join(run_dir, "loops.json"), "w") as fh:
        json.dump(r, fh, indent=1)
    return r


def from_run(run_dir: str) -> tuple:
    """(case, freqs, mats) of a finished board model run folder."""
    from .spice_gen import parse_zc_mat
    cp, zp = os.path.join(run_dir, "case.json"), os.path.join(run_dir, "Zc.mat")
    if not (os.path.isfile(cp) and os.path.isfile(zp)):
        raise LoopError(f"{run_dir}: not a finished board model run (case.json and Zc.mat are needed)")
    case = json.load(open(cp))["case"]
    if not case["grid"].get("board"):
        raise LoopError(f"{run_dir}: not a board model run")
    freqs, mats = parse_zc_mat(zp)
    return case, freqs, mats


def newest_board_run(project_root: str) -> str:
    """The newest finished board model run folder of a project ('' if none)."""
    from . import layout
    if not project_root:
        return ""
    base = os.path.join(project_root, layout.FOLDERS["spice"])
    for r in layout.list_runs(project_root, "spice"):
        d = os.path.join(base, r)
        if all(os.path.isfile(os.path.join(d, f)) for f in ("case.json", "Zc.mat", "board_pins.txt")):
            return d
    return ""
