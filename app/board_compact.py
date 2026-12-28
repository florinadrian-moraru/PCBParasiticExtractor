"""Compact board model: the same ports and pins as the full board model (app.board_model), for fast converter
simulation.

The full model follows the extracted impedance matrix over the whole sweep with a Foster ladder per port and per
coupled port pair (thousands of R, L and controlled sources, time constants of nanoseconds): exact, but it makes
a converter simulation one to two orders slower. The compact model keeps, per port,
  - the resistance matrix at the lowest frequency (the DC resistance, with the mutual terms of shared copper as
    a behavioural voltage source per port: V = sum_j R_ij * I_j), and
  - the inductance matrix at the highest frequency (the inductance a switching edge sees: one inductor per
    port, K couplings between them).
It drops the change of R and L in between (skin and proximity effect): the AC copper loss is a little low and
the impedance between the two ends of the sweep is off by up to a few tens of percent, while the switching
behaviour, ripple and efficiency of a converter come out the same (checked on the buck converter of the
demonstration: 94.12 % both, inductor ripple, turn-on spike and skipped cycles alike, 22 times faster). Spikes
shorter than the period of the top frequency are beyond what either model was extracted for.

Same subcircuit name and pin order as the full model, so a symbol of one works with the other's .lib."""
import os
import re

import numpy as np

COUPLING_MIN = 1e-3          # K and mutual-R terms below this fraction are left out


class CompactError(Exception):
    pass


def compact_path(lib_path: str) -> str:
    """<run>.lib -> <run>_compact.lib (and a compact path stays as it is)."""
    stem, ext = os.path.splitext(lib_path)
    return lib_path if stem.endswith("_compact") else stem + "_compact" + ext


def full_path(lib_path: str) -> str:
    stem, ext = os.path.splitext(lib_path)
    return stem[:-len("_compact")] + ext if stem.endswith("_compact") else lib_path


def _ports_from_lib(text: str) -> list:
    """[(name, net, pin A, pin B)] from the '*   port k: ...' lines the full model writes, in port order."""
    ports = re.findall(r"^\*\s+port (\d+): (\S+) on net '([^']*)': pin A=(\S+), pin B=(\S+)", text, re.M)
    ports = sorted(ports, key=lambda p: int(p[0]))
    if not ports or [int(p[0]) for p in ports] != list(range(1, len(ports) + 1)):
        raise CompactError("the board model's .lib does not list its ports (made by an older version?)")
    return [(p[1], p[2], p[3], p[4]) for p in ports]


def _psd(m: np.ndarray, what: str, notes: list) -> np.ndarray:
    """Symmetric, and positive definite (smallest eigenvalues lifted when the extraction left them <= 0)."""
    m = (m + m.T) / 2
    w, v = np.linalg.eigh(m)
    if w.min() <= 0:
        floor = max(w.max() * 1e-6, 1e-15)
        notes.append(f"{what}: {int(np.sum(w <= 0))} eigenvalue(s) <= 0 lifted to {floor:.3g}")
        m = (v * np.clip(w, floor, None)) @ v.T
    return m


def matrices(freqs, mats, notes=None) -> tuple:
    """(R at the lowest frequency, L at the highest, f_R, f_L) from the impedance matrices."""
    notes = [] if notes is None else notes
    f = np.asarray(freqs, float)
    Z = np.asarray(mats, complex)
    lo, hi = int(np.argmin(f)), int(np.argmax(f))
    R = _psd(Z[lo].real, "R", notes)
    L = _psd(Z[hi].imag / (2 * np.pi * f[hi]), "L", notes)
    return R, L, f[lo], f[hi]


def fit_report(freqs, mats, R, L) -> list:
    """Per frequency: the worst error of a port's self impedance, and of any entry against the self terms."""
    out = []
    for f, Z in sorted(zip(freqs, mats), key=lambda fz: fz[0]):
        Z = np.asarray(Z, complex)
        Zm = R + 2j * np.pi * f * L
        s = np.abs(np.diag(Z))
        e_self = np.max(np.abs(np.diag(Zm) - np.diag(Z)) / s)
        e_all = np.max(np.abs(Zm - Z) / np.sqrt(np.outer(s, s)))
        out.append((f, e_self, e_all))
    return out


def build(name: str, pins: list, ports: list, R: np.ndarray, L: np.ndarray) -> list:
    """The subcircuit lines. ports: [(name, net, pin A, pin B)]; port current flows into A and out of B."""
    n = len(ports)
    lines = [f".SUBCKT {name} " + " ".join(pins)]
    for i, (_pn, _net, a, b) in enumerate(ports):
        k = i + 1
        lines.append(f"Vp{k} {a} s{k} 0")
        lines.append(f"Lp{k} s{k} m{k} {L[i, i]:.6e}")
        terms = [f"({R[i, j]:.6e})*I(Vp{j + 1})" for j in range(n)
                 if j == i or abs(R[i, j]) > COUPLING_MIN * R[i, i]]
        lines.append(f"Bp{k} m{k} {b} V=" + " + ".join(terms))
    for i in range(n):
        for j in range(i + 1, n):
            kk = L[i, j] / np.sqrt(L[i, i] * L[j, j])
            if abs(kk) > COUPLING_MIN:
                lines.append(f"Kp{i + 1}_{j + 1} Lp{i + 1} Lp{j + 1} {min(max(kk, -0.999999), 0.999999):.6f}")
    lines.append(f".ENDS {name}")
    return lines


def write_from_lib(lib_path: str, freqs=None, mats=None, out_path: str = None) -> dict:
    """Writes <run>_compact.lib (and its .qsym) beside a full board model .lib, from the matrices given or from
    the run's Zc.mat. Returns {"lib", "qsym", "report", "notes"}. An existing file is not overwritten."""
    from . import qsym
    from .spice_gen import parse_zc_mat
    lib_path = full_path(lib_path)
    out_path = out_path or compact_path(lib_path)
    if os.path.exists(out_path):
        raise CompactError(f"{out_path} exists already")
    with open(lib_path, encoding="latin-1") as fh:
        text = fh.read()
    ports = _ports_from_lib(text)
    if freqs is None:
        zc = os.path.join(os.path.dirname(lib_path), "Zc.mat")
        if not os.path.isfile(zc):
            raise CompactError(f"no Zc.mat beside {lib_path}: the compact model is made from it")
        freqs, mats = parse_zc_mat(zc)
        rows = re.findall(r"^Row (\d+):\s+(\S+)_A\s+to", open(zc, encoding="latin-1").read(), re.M)
        order = [nm for _k, nm in sorted(rows, key=lambda r: int(r[0]))]
        if order and order != [p[0] for p in ports]:
            raise CompactError("the rows of Zc.mat are not the ports of the .lib in the same order")
    if np.asarray(mats).shape[1] != len(ports):
        raise CompactError(f"Zc.mat has {np.asarray(mats).shape[1]} ports, the .lib {len(ports)}")
    name, pin_list = qsym.pins_from_lib(lib_path)
    banks = [ln for ln in text.splitlines() if re.match(r"^\*\s+(Banks|BANK\d+:)", ln)]
    return write_compact(out_path, name, pin_list, ports, freqs, mats, banks,
                         f"* The full model {os.path.basename(lib_path)} follows the extracted impedance over the sweep; "
                         "this one is many times faster in a transient run.")


def write_compact(out_path: str, name: str, pin_list: list, ports: list, freqs, mats, bank_lines=(),
                  about: str = "") -> dict:
    """Writes the compact model (and its .qsym) to out_path. pin_list: [{"name", "net", "parts"}] in the
    subcircuit's pin order; ports: [(name, net, pin A, pin B)]; bank_lines: header lines naming the banks."""
    from . import qsym
    notes = []
    R, L, f_r, f_l = matrices(freqs, mats, notes)
    rep = fit_report(freqs, mats, R, L)
    head = [f"* Compact board model {name} (for converter simulation): per port the DC resistance matrix "
            f"({f_r:.4g} Hz) and the inductance matrix at {f_l:.4g} Hz."] + ([about] if about else []) + [
            "* Worst error against the extraction (self impedance / any entry, of the self terms): "
            + ", ".join(f"{rep[k][0]:.3g} Hz {100 * rep[k][1]:.0f}/{100 * rep[k][2]:.0f} %"
                        for k in sorted(set(range(0, len(rep), 2)) | {len(rep) - 1})),
            "* Pins (net; what to connect):"]
    for p in pin_list:
        what = ", ".join(p["parts"]) if p["parts"] else "the circuit (drive / reference terminal)"
        head.append(f"*   {p['name']}  (net {p['net']}): {what}")
    head += list(bank_lines)
    head.append("* Ports (current into pin A, out of pin B):")
    head += [f"*   port {i + 1}: {pn} on net '{net}': pin A={a}, pin B={b}" for i, (pn, net, a, b) in enumerate(ports)]
    head += [f"* Note: {nt}" for nt in notes]
    with open(out_path, "w") as fh:
        fh.write("\n".join(head + build(name, [p["name"] for p in pin_list], ports, R, L)) + "\n")
    sym = os.path.splitext(out_path)[0] + ".qsym"
    try:
        with open(sym, "wb") as fh:
            fh.write(qsym.board_symbol(name, pin_list, os.path.abspath(out_path),
                                       f"Compact board model {name} (PCB Parasitic Extractor)"))
    except OSError:
        sym = None
    try:                                                                 # LTspice .asy, KiCad / ngspice .kicad_sym
        from .symbols import write as write_symbols
        write_symbols(name, pin_list, out_path, f"Compact board model {name} (PCB Parasitic Extractor)")
    except Exception:                                                    # noqa: BLE001 - the .lib is what counts
        pass
    return {"lib": out_path, "qsym": sym, "report": rep, "notes": notes}
