"""Board model for the circuit simulator: the copper of the operating point as a multi-port subcircuit.

The extraction is a PyPEEC ports run (pypeec_gen.build_case(board=...)): terminals at the drive pads and at the
parts' pads, the parts left out. Every net is a star of ports from its reference terminal; the SPICE writer
(spice_gen.build_spice_subcircuit) turns the impedance matrix into Foster ladders with mutual helpers, one
pin per terminal. In the schematic, the parts (or one lumped capacitor per bank) are connected between the
subcircuit's pins and the circuit is wired to the drive pins, in place of the ideal connections."""
import os
import re

GROUP_TEXT = {"bank": "one port per bank (the parts across the same two nets share a pin per net)",
              "part": "one port per part pad (every part is its own capacitor in the schematic)"}


def subckt_name(run_name: str) -> str:
    from .spice_gen import _sanitize
    n = _sanitize(run_name).upper()
    return n if n.startswith("BOARD_") else "BOARD_" + n     # no BOARD_BOARD_ for runs named board_...


def write(case, freqs, mats, out_dir: str, run_name: str, prune_below: float = None) -> dict:
    """Writes <out_dir>/<run>.lib, <run>.qsym (the QSpice symbol), the compact version <run>_compact.lib/.qsym
    (app.board_compact) and board_pins.txt; returns {"lib", "qsym", "compact_lib", "pins_txt", "report",
    "warnings"}. A compact-only run (case.grid["board"]["compact_only"], two frequencies) writes the compact
    version alone: "lib" is then <run>_compact.lib."""
    from .spice_gen import DEFAULT_PRUNE_BELOW, _sanitize, build_spice_subcircuit
    info = case.grid["board"]
    t = case.terminals
    port_defs = [(t[a]["label"], t[a]["net"]) for a, _b in case.ports]
    pin_names = [(t[a]["label"], t[b]["label"]) for a, b in case.ports]
    name = subckt_name(run_name)
    only = bool(info.get("compact_only"))
    if only:
        text, warns, report = "", [], []
    else:
        text, warns, report = build_spice_subcircuit(
            port_defs, freqs, mats, {}, subckt_name=name,
            prune_below=DEFAULT_PRUNE_BELOW if prune_below is None else prune_below, pin_names=pin_names)
    pins = list(dict.fromkeys(p for ab in pin_names for p in ab))
    head = [f"* Board model {name}: {GROUP_TEXT[info['group']]}.",
            f"* From the PyPEEC run {run_name}: {len(case.ports)} port(s), {len(freqs)} frequencies "
            f"{min(freqs):.4g} .. {max(freqs):.4g} Hz, copper at "
            + (f"the board temperature of {case.temp_map.get('thermal', '')}" if getattr(case, 'temp_map', None)
               else f"{case.copper_temp_c:g} degC") + ".",
            "* Pins (net; what to connect):"]
    for p in pins:
        d = info["pins"].get(p, {})
        what = (", ".join(d["parts"]) if d.get("parts") else "the circuit (drive / reference terminal)")
        head.append(f"*   {p}  (net {d.get('net', '?')}): {what}")
    if info["group"] == "bank":
        head.append("* Banks (one lumped part between its two pins):")
        for b in info["banks"]:
            head.append(f"*   {b['name']}: between {b['name']}_{b['nets'][0]} and {b['name']}_{b['nets'][1]}: "
                        f"{len(b['parts'])} part(s) {', '.join(b['parts'])}")
    head.append("* Nets are not connected to each other inside: the parts and the circuit close the paths.")
    if only:
        return _write_compact_only(case, freqs, mats, out_dir, run_name, name, head, port_defs, pin_names, pins,
                                   _sanitize)
    lib = os.path.join(out_dir, run_name + ".lib")
    with open(lib, "w") as fh:
        fh.write("\n".join(head) + "\n" + text + "\n")
    qsym_path = os.path.join(out_dir, run_name + ".qsym")
    try:
        from .qsym import board_symbol
        sym_pins = [{"name": p, "net": info["pins"].get(p, {}).get("net", "?"),
                     "parts": list(info["pins"].get(p, {}).get("parts") or [])} for p in pins]
        with open(qsym_path, "wb") as fh:
            fh.write(board_symbol(name, sym_pins, os.path.abspath(lib)))
    except Exception:                                                    # noqa: BLE001 - the .lib is what counts
        qsym_path = None
    try:                                                                 # LTspice .asy, KiCad / ngspice .kicad_sym
        from .symbols import write as write_symbols
        write_symbols(name, sym_pins, lib)
    except Exception:                                                    # noqa: BLE001
        pass
    compact = None                                   # the fast version for converter simulation (app.board_compact)
    try:
        from .board_compact import write_from_lib
        if os.path.exists(os.path.splitext(lib)[0] + "_compact.lib"):
            os.remove(os.path.splitext(lib)[0] + "_compact.lib")      # this run's own, from an earlier attempt
        compact = write_from_lib(lib, freqs, mats)
    except Exception as exc:                                             # noqa: BLE001 - the full model is there
        warns_compact = f"compact model not written: {exc}"
    else:
        warns_compact = None
    lines = [f"Board model {name}  ({GROUP_TEXT[info['group']]})", ""]
    if compact:
        lines += [f"Two versions, same pins: {os.path.basename(lib)} follows the extracted impedance over the sweep; "
                  f"{os.path.basename(compact['lib'])} (with its own symbol) keeps the DC resistance and the "
                  "high-frequency inductance only and runs many times faster in a converter simulation.", ""]
    if qsym_path:
        lines += ["QSpice symbol: " + os.path.basename(qsym_path) + "  (place it in the schematic: it names the .lib, "
                  "so no .lib line is needed; the circuit's terminals are on its left, grouped by net, the parts' pins "
                  "on its right). Or by hand:", ""]
    from .symbols import usage_lines
    lines += usage_lines(lib)
    lines += ["Use in QSpice: add  .lib <this folder>\\" + os.path.basename(lib) + "  and an X element "
              "(LTspice: the same; ngspice: .include)",
              f"  X1 {' '.join(pins)} {name}",
              "with the pins in this order, then connect:", ""]
    for p in pins:
        d = info["pins"].get(p, {})
        lines.append(f"  {p:24s} net {d.get('net', '?'):14s} "
                     + (", ".join(d["parts"]) if d.get("parts") else "drive / reference terminal of the circuit"))
    if info["group"] == "bank":
        lines += ["", "Banks: put the bank's lumped capacitor (all its parts in parallel) between its two pins:"]
        for b in info["banks"]:
            bp = [p for p in pins if p.startswith(b["name"] + "_")] or [f"{b['name']}_{n}" for n in b["nets"]]
            lines.append(f"  {b['name']}: {' -- '.join(bp)}   ({len(b['parts'])} parts: {', '.join(b['parts'])})")
    else:
        lines += ["", "Every part: its own capacitor between its two pins <part>_1 and <part>_2. Give the parts in the "
                      "schematic the board's designators so the currents map back without a table."]
    lines += ["", "Fit report:"] + [f"  {r}" for r in report] + (["", "Warnings:"] + [f"  {w.message}" for w in warns]
                                                                 if warns else [])
    txt = os.path.join(out_dir, "board_pins.txt")
    with open(txt, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    return {"lib": lib, "qsym": qsym_path, "pins_txt": txt, "report": report,
            "warnings": [w.message for w in warns] + ([warns_compact] if warns_compact else []), "pins": pins,
            "subckt": name, "compact_lib": compact["lib"] if compact else None}


def _write_compact_only(case, freqs, mats, out_dir, run_name, name, head, port_defs, pin_names, pins, sanitize):
    """The compact model alone (a two-frequency run): <run>_compact.lib, its .qsym and board_pins.txt."""
    from .board_compact import write_compact
    info = case.grid["board"]
    ports = [(pn, net, sanitize(a), sanitize(b)) for (pn, net), (a, b) in zip(port_defs, pin_names)]
    pin_list = [{"name": sanitize(p), "net": info["pins"].get(p, {}).get("net", "?"),
                 "parts": list(info["pins"].get(p, {}).get("parts") or [])} for p in pins]
    lib = os.path.join(out_dir, run_name + "_compact.lib")
    for old in [os.path.splitext(lib)[0] + e for e in (".lib", ".qsym", ".asy", ".kicad_sym")]:
        if os.path.exists(old):
            os.remove(old)                                               # this run's own, from an earlier attempt
    c = write_compact(lib, name, pin_list, ports, freqs, mats,
                      [ln for ln in head if re.match(r"^\*\s+(Banks|BANK\d+:)", ln)],
                      f"* {head[1][2:]} Compact model only (two frequencies): no full model.")
    lines = [f"Board model {name}  ({GROUP_TEXT[info['group']]}), compact version only", "",
             f"{os.path.basename(lib)} keeps the DC resistance ({min(freqs):.4g} Hz) and the inductance at "
             f"{max(freqs):.4g} Hz: for converter simulation. No full model (the run solved these two frequencies "
             "only): for impedance or loss studies over frequency, run the board model again without "
             "'Compact model only'.", ""]
    if c["qsym"]:
        lines += ["QSpice symbol: " + os.path.basename(c["qsym"]) + "  (place it in the schematic: it names the .lib, "
                  "so no .lib line is needed; the circuit's terminals are on its left, grouped by net, the parts' pins "
                  "on its right). Or by hand:", ""]
    from .symbols import usage_lines
    lines += usage_lines(lib)
    lines += ["Use in QSpice: add  .lib <this folder>\\" + os.path.basename(lib) + "  and an X element "
              "(LTspice: the same; ngspice: .include)",
              f"  X1 {' '.join(p['name'] for p in pin_list)} {name}",
              "with the pins in this order, then connect:", ""]
    for p in pin_list:
        lines.append(f"  {p['name']:24s} net {p['net']:14s} "
                     + (", ".join(p["parts"]) if p["parts"] else "drive / reference terminal of the circuit"))
    if info["group"] == "bank":
        lines += ["", "Banks: put the bank's lumped capacitor (all its parts in parallel) between its two pins:"]
        for b in info["banks"]:
            bp = [p for p in pins if p.startswith(b["name"] + "_")] or [f"{b['name']}_{n}" for n in b["nets"]]
            lines.append(f"  {b['name']}: {' -- '.join(bp)}   ({len(b['parts'])} parts: {', '.join(b['parts'])})")
    rep = [f"{f:.4g} Hz: self impedance within {100 * e1:.1f} %, any entry {100 * e2:.1f} % of the self terms"
           for f, e1, e2 in c["report"]]
    lines += ["", "Fit (both ends of the sweep, by construction):"] + [f"  {r}" for r in rep]
    if c["notes"]:
        lines += ["", "Notes:"] + [f"  {n}" for n in c["notes"]]
    txt = os.path.join(out_dir, "board_pins.txt")
    with open(txt, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    return {"lib": lib, "qsym": c["qsym"], "pins_txt": txt, "report": rep, "warnings": list(c["notes"]),
            "pins": [p["name"] for p in pin_list], "subckt": name, "compact_lib": lib}
