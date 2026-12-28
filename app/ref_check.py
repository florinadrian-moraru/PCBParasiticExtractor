"""What the 0 V reference terminals of an operating-point solve carry, and whether they sit where that current
really enters the copper.

A reference terminal is not a probe or a ground symbol: it is held at 0 V and takes the one current of its
network (the copper connected through the components) that no driven terminal gives. That current enters the
copper at the reference's pads, so they must be the pins of the part whose current is not driven (in a
converter usually a switch). On a capacitor's pad the current skips the copper between the part that really
carries it and that capacitor: in the switching (hot) loop that is the copper that matters most. When every
current of the network is driven the reference takes almost nothing and its place barely matters.

Pure functions on the case's plain data (case.terminals, case.components) and per-harmonic current phasors
(peak values; a DC entry counts with its full square)."""
import math

SMALL = 0.03        # reference current below this share of the largest driven terminal current: "barely matters"
HOT = 0.3           # AC share of the reference's rms above which it carries switching current


def _rms(seq) -> float:
    return math.sqrt(sum((1.0 if dc else 0.5) * abs(i) ** 2 for dc, i in seq))


def _ac(seq) -> float:
    return math.sqrt(sum(0.5 * abs(i) ** 2 for dc, i in seq if not dc))


def _dc(seq) -> float:
    return sum(i.real for dc, i in seq if dc)


def _part(pad_ref):
    """'Q2-3' (designator-pin, as model.ref_at_point gives it) -> 'Q2'; None -> None."""
    return str(pad_ref).rsplit("-", 1)[0] if pad_ref and "-" in str(pad_ref) else (str(pad_ref) if pad_ref else None)


def _label(t) -> str:
    return t.get("label") or t["name"]


def networks(terminals: list, components: list) -> dict:
    """{net: network id}: nets joined by a component are one network (the reference's current balances it)."""
    parent = {}

    def find(n):
        parent.setdefault(n, n)
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    for t in terminals:
        find(t["net"])
    for c in components:
        nets = list(c.get("nets") or [])
        for a, b in zip(nets, nets[1:]):
            parent[find(a)] = find(b)
    return {n: find(n) for n in list(parent)}


def estimated_currents(terminals: list, components: list, harmonics: list) -> dict:
    """Before the solve: {reference label: [(dc, phasor)]}, minus the sum of the driven terminals of its network
    per harmonic. A network with several references shares that current as the copper decides: its references
    are left out (the solved result has them). harmonics: [{"dc", "I": {label: [re, im]}}]."""
    net_of = networks(terminals, components)
    refs = [t for t in terminals if t.get("reference")]
    out = {}
    for r in refs:
        net = net_of[r["net"]]
        if sum(1 for t in refs if net_of[t["net"]] == net) != 1:
            continue
        driven = [_label(t) for t in terminals if not t.get("reference") and net_of[t["net"]] == net]
        out[_label(r)] = [(bool(h.get("dc")), -sum(complex(*h["I"][d]) for d in driven if d in h["I"]))
                          for h in harmonics]
    return out


def solved_currents(summary: dict) -> dict:
    """After the solve: {terminal label: [(dc, phasor)]} from op_summary.json's terminals."""
    dc_f = {round(h["f"], 6): bool(h.get("dc")) for h in summary.get("harmonics", [])}
    return {t["name"]: [(dc_f.get(round(p[0], 6), False), complex(p[3], p[4])) for p in t.get("per_harmonic", [])]
            for t in summary.get("terminals", [])}


def check(terminals: list, components: list, currents: dict, solved: bool = False) -> list:
    """[(level, text)] per reference terminal; level "warning", "check" or "info". currents: {label: [(dc,
    phasor)]} for the references (and the driven terminals, for the scale; without them the scale comes from
    the reference currents themselves)."""
    comp_names = {c["name"] for c in components}
    driven = [_label(t) for t in terminals if not t.get("reference")]
    scale = max([_rms(currents[d]) for d in driven if d in currents] or [0.0])
    out = []
    for t in terminals:
        if not t.get("reference"):
            continue
        lb = _label(t)
        pads = [p for p in (t.get("pad_refs") or []) if p]
        parts = list(dict.fromkeys(p for p in map(_part, pads) if p))
        on_comp = [p for p in parts if p in comp_names]
        where = (f"pad{'s' if len(pads) > 1 else ''} {', '.join(pads)}" if pads else
                 "pads that no part designator names (none in the Gerbers or the netlist)")
        seq = currents.get(lb)
        how = "takes" if solved else "will take"
        if seq is None:
            amount = ("shares its network's balance current with the other reference(s) there (the copper decides "
                      "the split; the report after the run gives each one's share)")
            rms = ac = None
        else:
            rms, ac, dc = _rms(seq), _ac(seq), _dc(seq)
            if scale > 0 and rms < SMALL * scale:
                out.append(("info", f"{lb} (0 V reference, {where}) {how} {rms:.3g} A rms, {100 * rms / scale:.1f} % "
                                    f"of the largest driven current: every current of its network is given at a "
                                    f"driven terminal, so where the reference sits barely changes the result."))
                continue
            amount = (f"{how} {rms:.4g} A rms ({dc:.4g} A DC, {ac:.4g} A rms AC), the current of its network that no "
                      f"driven terminal gives")
        hot = rms is not None and rms > 0 and ac > HOT * rms
        hot_txt = (" It carries switching current, so it sits in the hot loop: where it enters decides which copper "
                   "the hot-loop current crosses." if hot else "")
        if on_comp:
            out.append(("warning",
                        f"{lb} (0 V reference) is on {where}, of {', '.join(on_comp)}, which the solve models as a "
                        f"component. It {amount}. That current then enters the copper at the component's pad, as if it "
                        f"came from there, and skips the copper between the part that really carries it and "
                        f"{on_comp[0]}." + hot_txt + " Put the reference on the pins of the part whose current is not "
                        f"driven (in a converter usually a switch, e.g. the low-side MOSFET), or drive that part's "
                        f"current too: the reference then takes almost nothing."))
        elif not parts:
            out.append(("check" if (rms is None or hot or rms >= SMALL * max(scale, 1e-30)) else "info",
                        f"{lb} (0 V reference) is on {where}. It {amount}: make sure that current really enters the "
                        f"copper there." + hot_txt))
        else:
            whose = "that part's" if len(parts) == 1 else "those parts'"
            hot_txt = (f" It carries switching current (it is in the hot loop): on {', '.join(parts)}'s own pins it "
                       f"enters the copper where it really does." if hot else "")
            out.append(("info",
                        f"{lb} (0 V reference, {where}) {amount}: it stands for the current of {', '.join(parts)}. "
                        f"That is right if {whose} current is not given at a driven terminal." + hot_txt))
    return out


def fill_pad_refs(terminals: list, netlist_path: str, tol: float = 0.6) -> None:
    """Names the unnamed pads of the terminals (a run made before pads were named, or from Gerbers without part
    attributes) from the IPC-356 netlist: 'designator-pin' of the nearest pad within tol mm."""
    import os
    if not netlist_path or not os.path.isfile(netlist_path):
        return
    try:
        from .ipc_parts import _records
        recs = _records(netlist_path)
    except Exception:                                       # noqa: BLE001 - a netlist the reader cannot take
        return
    for t in terminals:
        pts = t.get("points") or [[t.get("x"), t.get("y")]]
        refs = list(t.get("pad_refs") or [None] * len(pts))
        for k, (x, y) in enumerate(pts):
            if k < len(refs) and refs[k] is None and x is not None:
                best, best_d = None, tol
                for ref, pin, px, py, _w, _h, _acc in recs:
                    d = math.hypot(px - x, py - y)
                    if d < best_d:
                        best, best_d = ref + (f"-{pin}" if pin else ""), d
                refs[k] = best
        t["pad_refs"] = refs


def lines(items: list, indent: str = "  ") -> list:
    """Review text of check(): one line per item, warnings first."""
    order = {"warning": 0, "check": 1, "info": 2}
    tag = {"warning": "WARNING: ", "check": "CHECK: ", "info": ""}
    return [f"{indent}{tag[lv]}{tx}" for lv, tx in sorted(items, key=lambda it: order[it[0]])]
