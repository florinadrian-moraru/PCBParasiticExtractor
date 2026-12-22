"""Combine FastHenry's frequency-swept impedance matrix (Zc.mat, R(f)+jwL(f))
and Elmer's static Maxwell capacitance matrix (cmatrix.txt) into one SPICE
subcircuit -- Stage 4 of this project's pipeline (Gerber -> geometry ->
FastHenry/Elmer -> SPICE).

Modeling choices, and why:

1. Self impedance (diagonal Z_kk(f)): fit each edge port's own R+jwL sweep to
   a multi-branch "Foster" R-L ladder: R0 and Linf in series with N_POLES
   parallel (Rk || Lk) branches. Each branch contributes ~0 at DC (its
   inductor shorts it) and its full Rk at high frequency (its inductor
   opens) -- the standard passive-network shape for skin-effect resistance
   rise. Pole time constants tau_k = Lk/Rk are FIXED (log-spaced a bit wider
   than the measured band) rather than optimized, which turns the fit into
   a LINEAR least-squares problem in the branch resistances -- solved with
   non-negative least squares (scipy.optimize.nnls) so every R/L in this
   self-impedance ladder is a real, passive, non-negative value. Fit
   quality is verified numerically (see `verify_fit`), not assumed.

2. Mutual coupling (off-diagonal Z_ij, i != j): a first version of this
   generator dropped mutual resistance entirely and kept only a single
   fitted mutual inductance, reasoning it was a secondary effect --
   checking against this project's own real board data showed mutual R
   reaching ~36% of one port's self-R at the top of the FastHenry sweep,
   too large to treat as negligible. Both mutual R(f) and L(f) are realized
   instead, using the standard "replica ladder driven by the other port's
   mirrored current" technique: for each ordered pair (i -> j), a small
   helper ladder carries a current source (an F-element) that mirrors port
   i's own current (sensed via a 0V source in port i's branch), and its
   terminal voltage is injected in series into port j's branch via a
   voltage source (an E-element). Since the helper is a real linear R-L
   network carrying the mirrored current, Ohm's law in the Laplace domain
   makes its terminal voltage exactly Z_ij(s)*I_i(s), with no behavioral/
   Laplace syntax needed -- just R, L, E, F, V elements that exist in every
   SPICE dialect (deliberately portable, matching this project's
   tool-agnostic goal). The helper loop's return end is tied to node 0 so it
   has a DC reference (a floating current-source loop is a singular matrix
   in a real simulator). The same fit is used for both directions.

   The mutual data (e.g. Z13 = -13 ohm of inductive coupling: anti-parallel
   go/return currents give a NEGATIVE mutual inductance) is fit as
   sign * Z with NNLS, where `sign` is the sign of the dominant (imaginary)
   coupling, and that sign is carried by the E-source gain (+1/-1) -- so the
   helper's R and L values are ALL positive. An earlier version fit the
   mutual terms with unconstrained least squares instead; it matched the
   data no better (identical error) but produced large alternating-sign R/L
   values that partly cancel (ill-conditioned) and a spurious ~-175 uOhm DC
   mutual resistance where FastHenry reports ~1e-8. If a mutual term's
   real and imaginary parts have opposite signs so that sign-normalization
   fits poorly, `fit_mutual_impedance` falls back to the unconstrained fit
   and the caller is told (negative components, non-passive helper).

3. Capacitance: Elmer's cmatrix.txt off-diagonal terms become a fixed
   capacitor directly between two ports' external pins. The diagonal terms
   come back numerically ~0 for this Solver setup (no explicit ground/
   enclosure body was meshed), matching the convention already validated
   earlier in this project against a hand calculation, and are not used. A
   net's "representative pin" for capacitor attachment is the near-side (A)
   terminal of its first edge port; a net with zero or more than one edge
   port is flagged rather than guessed at.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
from scipy.optimize import nnls

N_POLES_DEFAULT = 5     # used when only a few frequency points are available
N_POLES_MAX = 16
POLES_PER_DECADE = 3.3


def auto_n_poles(n_freq: int, span_decades: float = 3.0) -> int:
    """Foster branches per fit: about 3.3 per decade of the swept band, at least 5, at most one per
    frequency point and 16. Measured on gate_ex_1 (worst per-point R/L error): 3-decade sweep, 13
    points: 5 poles 3%, 8 poles 0.9%, 10 poles 0.2%; 5-decade sweep, 16 points: 10 poles 2.9%,
    14 poles 1.2%, 16 poles 1.0% (self R and L; mutuals stay below 0.3%)."""
    want = max(N_POLES_DEFAULT, int(math.ceil(POLES_PER_DECADE * span_decades)))
    return max(1, min(N_POLES_MAX, n_freq, want))


DEFAULT_PRUNE_BELOW = 0.01   # drop a port pair whose coupling stays below 1% at every frequency


class SpiceGenError(Exception):
    pass


@dataclass
class SpiceWarning:
    message: str


# ---------------------------------------------------------------------------
# Parsing FastHenry's Zc.mat and Elmer's cmatrix.txt / mesh.names
# ---------------------------------------------------------------------------

_COMPLEX_RE = re.compile(
    r"([+-]?\d+\.?\d*(?:[eE][+-]?\d+)?)\s*([+-]\s*\d+\.?\d*(?:[eE][+-]?\d+)?)j"
)


def _parse_complex_pair(tok_re, imag_j):
    pass


def parse_zc_mat(path: str):
    """Parse FastHenry's Zc.mat. Returns (freqs: list[float], mats: list[np.ndarray]),
    mats[k] is the complex NxN impedance matrix at freqs[k]."""
    with open(path, "r") as fh:
        text = fh.read()

    freqs = []
    mats = []
    blocks = re.split(r"Impedance matrix for frequency\s*=\s*", text)[1:]
    for block in blocks:
        header, _, rest = block.partition("\n")
        m = re.match(r"\s*([0-9.eE+-]+)\s+(\d+)\s*x\s*(\d+)", header)
        if not m:
            raise SpiceGenError(f"Could not parse Zc.mat frequency header: {header!r}")
        freq = float(m.group(1))
        n = int(m.group(2))
        rows = []
        lines = [ln for ln in rest.splitlines() if ln.strip()]
        for line in lines[:n]:
            nums = re.findall(r"[+-]?\d+\.?\d*(?:[eE][+-]?\d+)?", line)
            js = re.findall(r"j", line)
            # numbers come in (real, imag) pairs -- every complex entry contributes
            # exactly 2 numeric tokens (its real part, then its imaginary part).
            if len(nums) != 2 * n:
                raise SpiceGenError(
                    f"Zc.mat row for freq {freq}: expected {2*n} numbers, got {len(nums)}: {line!r}")
            row = [complex(float(nums[2 * k]), float(nums[2 * k + 1])) for k in range(n)]
            rows.append(row)
        if len(rows) != n:
            raise SpiceGenError(f"Zc.mat: expected {n} rows for freq {freq}, got {len(rows)}")
        freqs.append(freq)
        mats.append(np.array(rows, dtype=complex))
    if not freqs:
        raise SpiceGenError(f"No 'Impedance matrix for frequency' blocks found in {path}")
    return freqs, mats


def parse_mesh_names(mesh_names_path: str) -> dict:
    """Parse Elmer's mesh.names -- returns {net_name: boundary_index} from the
    '----- names for boundaries -----' section (skips the bodies section)."""
    net_to_idx = {}
    in_boundaries = False
    with open(mesh_names_path, "r") as fh:
        for line in fh:
            if "names for boundaries" in line:
                in_boundaries = True
                continue
            if "names for bodies" in line:
                in_boundaries = False
                continue
            if not in_boundaries:
                continue
            m = re.match(r"\s*\$\s*(.+?)\s*=\s*(\d+)\s*$", line)
            if m:
                net_to_idx[m.group(1)] = int(m.group(2))
    if not net_to_idx:
        raise SpiceGenError(f"No boundary names found in {mesh_names_path}")
    return net_to_idx


def _read_cmatrix(cmatrix_path: str):
    """The raw N x N matrix of Elmer's cmatrix.txt (farads). Blank lines and lines starting
    with '#', '!' or '*' are ignored, so the file can be annotated by hand."""
    rows = []
    with open(cmatrix_path, "r") as fh:
        for line in fh:
            s = line.strip()
            if not s or s[0] in "#!*":
                continue
            rows.append([float(x) for x in s.split()])
    if not rows:
        raise SpiceGenError(f"No matrix found in {cmatrix_path}")
    return np.array(rows, dtype=float)


def _fmt_cap(c: float, tiny: float = 1e-18) -> str:
    if abs(c) < tiny:
        return "~0"
    pf = c * 1e12
    return f"{pf:.4g} pF" + (f"  ({pf * 1e3:.4g} fF)" if abs(pf) < 0.1 else "")


def write_labeled_cmatrix(cmatrix_path: str, mesh_names_path: str, out_path: Optional[str] = None) -> str:
    """Write a human-readable companion of Elmer's cmatrix.txt: which net each row/column is, the
    capacitance of every net pair in pF/fF, and the matrix with labels. The raw cmatrix.txt is
    left untouched (Elmer rewrites it on every run and spice_gen reads it). Returns the path."""
    import os
    mat = _read_cmatrix(cmatrix_path)
    n = mat.shape[0]
    names = {v: k for k, v in parse_mesh_names(mesh_names_path).items()}
    nets = [names.get(i + 1, f"conductor {i + 1}") for i in range(n)]
    if out_path is None:
        out_path = os.path.join(os.path.dirname(os.path.abspath(cmatrix_path)), "cmatrix_labeled.txt")
    w = max(len(x) for x in nets)
    off = [(i, j) for i in range(n) for j in range(i + 1, n)]
    asym = max((abs(mat[i, j] - mat[j, i]) for i, j in off), default=0.0)
    peak = max((abs(mat[i, j]) for i, j in off), default=0.0) or 1.0

    L = ["Elmer capacitance matrix -- labeled copy (generated; the raw file is cmatrix.txt)",
         f"raw matrix : {os.path.abspath(cmatrix_path)}",
         f"net names  : {os.path.abspath(mesh_names_path)}", "",
         "Conductors (row/column number = net; each net is ONE equipotential conductor made of all",
         "its traces, pads, vias and pours -- nets without a point port are not in the model):"]
    L += [f"  {i + 1}  {nets[i]}" for i in range(n)]
    L += ["", "Mutual capacitance between net pairs (this is what the SPICE subcircuit uses):"]
    L += [f"  C({nets[i]}, {nets[j]}){' ' * max(1, 2 * w + 6 - len(nets[i]) - len(nets[j]))}= {_fmt_cap(mat[i, j])}"
          for i, j in off]
    L += ["", "Matrix in pF (rows and columns in the order above):"]
    head = " " * (w + 2) + "".join(f"{f'[{j + 1}]':>14s}" for j in range(n))
    L.append(head)
    for i in range(n):
        L.append(f"[{i + 1}] {nets[i]:<{w}s}" + "".join(
            f"{('~0' if abs(mat[i, j]) < 1e-18 else f'{mat[i, j] * 1e12:.5g}'):>14s}" for j in range(n)))
    L += ["",
          f"Checks: symmetry |Cij - Cji| <= {100 * asym / peak:.3g}% of the largest coupling.",
          "The diagonal is ~0 (numerical noise) and the off-diagonals are positive: the file holds pairwise",
          "coupling capacitances only. Capacitance from a net to anything that was not a conductor in the",
          "run (other nets, ground, infinity) is not in it and therefore not in the SPICE model.", ""]
    with open(out_path, "w", encoding="utf8") as fh:
        fh.write("\n".join(L))
    return out_path


def parse_cmatrix(cmatrix_path: str, mesh_names_path: str):
    """Returns {net_name: {net_name: C_farads}} -- symmetric off-diagonal
    mutual capacitances keyed both ways for convenient lookup."""
    net_to_idx = parse_mesh_names(mesh_names_path)
    idx_to_net = {v: k for k, v in net_to_idx.items()}

    mat = _read_cmatrix(cmatrix_path)
    n = mat.shape[0]

    cap = {}
    for i in range(n):
        for j in range(n):
            if i == j:
                continue
            neti = idx_to_net.get(i + 1)
            netj = idx_to_net.get(j + 1)
            if neti is None or netj is None:
                continue
            cap.setdefault(neti, {})[netj] = mat[i, j]
    return cap


# ---------------------------------------------------------------------------
# Fixed-pole Foster-ladder fitting
# ---------------------------------------------------------------------------

@dataclass
class FosterFit:
    r0: float
    linf: float
    branches: list  # [(Rk, Lk), ...]
    taus: list
    max_rel_error: float = 0.0


def _fixed_pole_taus(freqs, n_poles: int):
    fmin, fmax = min(freqs), max(freqs)
    # Span a bit wider than the measured band so the two end frequencies
    # aren't sitting right at the edge of the fitted pole range.
    tau_max = 1.0 / (2 * math.pi * fmin / 3.0)
    tau_min = 1.0 / (2 * math.pi * fmax * 3.0)
    if n_poles == 1:
        return [math.sqrt(tau_min * tau_max)]
    log_taus = np.linspace(math.log10(tau_min), math.log10(tau_max), n_poles)
    return list(10 ** log_taus)


def _design_matrix(freqs, taus):
    """Real-valued design matrix for unknowns [R0, Linf, x1..xK] stacked as
    [real-part equations; imag-part equations], per the derivation in the
    module docstring: branch k contributes
      Re: xk * (w*tau_k)^2 / (1 + (w*tau_k)^2)
      Im: xk * (w*tau_k)   / (1 + (w*tau_k)^2)
    """
    freqs = np.asarray(freqs, dtype=float)
    w = 2 * math.pi * freqs
    n_f = len(freqs)
    n_k = len(taus)
    A_re = np.zeros((n_f, 2 + n_k))
    A_im = np.zeros((n_f, 2 + n_k))
    A_re[:, 0] = 1.0          # R0
    A_im[:, 1] = w            # Linf
    for k, tau in enumerate(taus):
        wt = w * tau
        denom = 1.0 + wt ** 2
        A_re[:, 2 + k] = (wt ** 2) / denom
        A_im[:, 2 + k] = wt / denom
    return np.vstack([A_re, A_im]), w


def _foster_impedance(freqs, r0, linf, branches):
    w = 2 * math.pi * np.asarray(freqs, dtype=float)
    z = np.full(len(freqs), complex(r0, 0.0))
    z = z + 1j * w * linf
    for (rk, lk) in branches:
        if rk == 0 and lk == 0:
            continue
        zk = (rk * 1j * w * lk) / (rk + 1j * w * lk + 1e-300)
        z = z + zk
    return z


def fit_impedance(freqs, z_values, n_poles: int = N_POLES_DEFAULT, nonneg: bool = True) -> FosterFit:
    """Fit Z(f) = R0 + jwLinf + sum_k Rk*(jwLk)/(Rk+jwLk), Lk = xk*tau_k, to
    the complex sweep z_values at the given freqs. `nonneg=True` (self
    impedance) enforces every fitted value >= 0 via NNLS for passivity;
    `nonneg=False` (mutual/helper-network fit) allows negative values, valid
    here since these components only exist inside a synthesis-only helper
    circuit, never as fabricated hardware."""
    taus = _fixed_pole_taus(freqs, n_poles)
    A, w = _design_matrix(freqs, taus)
    z_values = np.asarray(z_values, dtype=complex)
    b = np.concatenate([z_values.real, z_values.imag])

    if nonneg:
        x, _ = nnls(A, b)
    else:
        x, *_ = np.linalg.lstsq(A, b, rcond=None)

    r0 = float(x[0])
    linf = float(x[1])
    branches = [(float(x[2 + k]), float(x[2 + k] * taus[k])) for k in range(n_poles)]

    z_model = _foster_impedance(freqs, r0, linf, branches)
    denom = np.maximum(np.abs(z_values), 1e-30)
    max_rel_error = float(np.max(np.abs(z_model - z_values) / denom))

    return FosterFit(r0=r0, linf=linf, branches=branches, taus=taus, max_rel_error=max_rel_error)


MUTUAL_SIGN_FIT_TOL = 0.02   # sign-normalized NNLS accepted if error <= 2% of the entry's peak |Z|


def fit_mutual_impedance(freqs, z_values, n_poles: int = N_POLES_DEFAULT):
    """Returns (FosterFit, sign, err_vs_peak, used_fallback). See module
    docstring item 2: fits sign*Z with NNLS so all R/L are positive and the
    sign rides on the E-source gain; falls back to unconstrained least
    squares (signed components) only if that fits poorly."""
    z = np.asarray(z_values, dtype=complex)
    peak = float(np.max(np.abs(z))) or 1e-30
    sign = 1.0 if z[int(np.argmax(np.abs(z)))].imag >= 0 else -1.0
    fit = fit_impedance(freqs, sign * z, n_poles=n_poles, nonneg=True)
    model = _foster_impedance(freqs, fit.r0, fit.linf, fit.branches)
    err = float(np.max(np.abs(model - sign * z))) / peak
    if err <= MUTUAL_SIGN_FIT_TOL:
        return fit, sign, err, False
    fit = fit_impedance(freqs, z, n_poles=n_poles, nonneg=False)
    model = _foster_impedance(freqs, fit.r0, fit.linf, fit.branches)
    return fit, 1.0, float(np.max(np.abs(model - z))) / peak, True


# ---------------------------------------------------------------------------
# Subcircuit assembly
# ---------------------------------------------------------------------------

def _sanitize(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", name)


DEFAULT_SUBCKT_NAME = "PCB_PARASITICS"


def valid_subckt_name(name: str) -> bool:
    """A SPICE subcircuit name: letters, digits and underscores, not starting with a digit."""
    return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name or ""))


def suggest_subckt_name(path: str) -> str:
    """A unique-per-file default (e.g. 'gate_ex_1_v3.sub' -> 'GATE_EX_1_V3'): QSpice silently
    applies the LAST of two same-named .subckt definitions to every instance, so two extracted
    models in one schematic must not share a name."""
    import os
    base = _sanitize(os.path.splitext(os.path.basename(path))[0]).upper()
    if not base or base[0].isdigit():
        base = "PCB_" + base
    return base if valid_subckt_name(base) else DEFAULT_SUBCKT_NAME


def _ladder_lines(prefix: str, node_in: str, node_out: str, fit: FosterFit, comment: str):
    """Emit a series chain node_in -[R0]-[Linf]-[branch1]-...-[branchK]- node_out.
    Elements whose fitted value is exactly zero (NNLS switches unneeded poles
    off) are OMITTED and the chain simply skips them: a zero-valued R or L is
    rejected or singular in several SPICE engines, and an R=0 || L=0 branch
    is just a wire anyway."""
    blocks = []
    if fit.r0 != 0:
        blocks.append(("R", f"R{prefix}_0", fit.r0))
    if fit.linf != 0:
        blocks.append(("L", f"L{prefix}_inf", fit.linf))
    for k, (rk, lk) in enumerate(fit.branches, start=1):
        if rk != 0 and lk != 0:
            blocks.append(("RL", k, rk, lk))

    lines = [f"* {comment}"]
    if not blocks:
        lines.append(f"V{prefix}_short {node_in} {node_out} 0")
        return lines
    cur = node_in
    for idx, blk in enumerate(blocks):
        nxt = node_out if idx == len(blocks) - 1 else f"{prefix}_n{idx + 1}"
        if blk[0] in ("R", "L"):
            lines.append(f"{blk[1]} {cur} {nxt} {blk[2]:.9g}")
        else:
            _, k, rk, lk = blk
            lines.append(f"R{prefix}_b{k} {cur} {nxt} {rk:.9g}")
            lines.append(f"L{prefix}_b{k} {cur} {nxt} {lk:.9g}")
        cur = nxt
    return lines


def mutual_coupling_strength(mats, i: int, j: int) -> tuple[float, float]:
    """How strongly ports i and j couple, as the worst case over frequency of
       reactive+resistive  k  = max(|Z_ij|, |Z_ji|) / sqrt(|Z_ii| |Z_jj|)     (coupling coefficient)
       resistive           kr = max(|Re Z_ij|, |Re Z_ji|) / sqrt(Re Z_ii Re Z_jj)
    Returns (k, kr). The resistive ratio is kept separately because mutual RESISTANCE (shared
    current paths) can matter for damping even when the reactive coupling looks small."""
    k = kr = 0.0
    for m in mats:
        zii, zjj = abs(m[i, i]), abs(m[j, j])
        if zii > 0 and zjj > 0:
            k = max(k, max(abs(m[i, j]), abs(m[j, i])) / math.sqrt(zii * zjj))
        rii, rjj = m[i, i].real, m[j, j].real
        if rii > 0 and rjj > 0:
            kr = max(kr, max(abs(m[i, j].real), abs(m[j, i].real)) / math.sqrt(rii * rjj))
    return k, kr


def build_spice_subcircuit(
    port_defs,          # list of (port_name:str, net_name:str), FastHenry .external order
    freqs,               # from parse_zc_mat
    mats,                 # from parse_zc_mat, list of NxN complex matrices
    cap_by_net,          # from parse_cmatrix: {net: {net: C}}
    subckt_name: str = DEFAULT_SUBCKT_NAME,
    n_poles: Optional[int] = None,     # None: auto_n_poles(len(freqs))
    prune_below: float = DEFAULT_PRUNE_BELOW,   # 0 keeps every mutual coupling
    cap_slices: Optional[dict] = None,   # cap_alloc.CapAllocation.slices: distribute each net-pair C
    pin_names: Optional[list] = None,    # [(pin A, pin B)] per port; ports may share pins (board model: a star
                                         # of ports from each net's reference terminal). None: <net>_A/_B
):
    # port_defs entries are (name, net) or (name, net, points) where points is
    # the edge port's two click points [(xA, yA), (xB, yB)] in mm -- the
    # first is FastHenry's `.external` first node, i.e. the pin-A end.
    if not valid_subckt_name(subckt_name):
        raise SpiceGenError(f"'{subckt_name}' is not a valid subcircuit name (letters, digits and "
                            f"underscores; it must not start with a digit).")
    if n_poles is None:
        n_poles = auto_n_poles(len(freqs), math.log10(max(freqs) / max(min(freqs), 1e-30)) if len(freqs) > 1 else 1.0)
    port_pts = [pd[2] if len(pd) > 2 else None for pd in port_defs]
    port_defs = [(pd[0], pd[1]) for pd in port_defs]
    n = len(port_defs)
    if mats[0].shape != (n, n):
        raise SpiceGenError(
            f"Zc.mat is {mats[0].shape[0]}x{mats[0].shape[1]} but {n} edge ports were supplied -- "
            f"the FastHenry deck must have been regenerated with a different port set.")

    warnings: list[SpiceWarning] = []
    lines = []

    pins = []
    for (pname, net) in port_defs:
        s = _sanitize(net)
        pins.append((f"{s}_A", f"{s}_B"))
    if pin_names:
        if len(pin_names) != n:
            raise SpiceGenError(f"{len(pin_names)} pin pairs for {n} ports.")
        pins = [(_sanitize(a), _sanitize(b)) for a, b in pin_names]
    order = list(dict.fromkeys(p for ab in pins for p in ab))   # each pin once, in port order

    lines.append(f".SUBCKT {subckt_name} " + " ".join(order))
    lines.append(f"* Generated by PCBParasiticExtractor -- {n} port(s).")
    lines.append("* Each port is a 2-terminal series element: current flowing INTO pin A and out of")
    lines.append("* pin B is the positive direction (the same direction FastHenry's port was defined).")
    for i, (pname, net) in enumerate(port_defs):
        where = ""
        if port_pts[i] and len(port_pts[i]) >= 2:
            (xa, ya), (xb, yb) = port_pts[i][0], port_pts[i][1]
            where = f"  A=({xa:.3f},{ya:.3f}) mm -> B=({xb:.3f},{yb:.3f}) mm"
        lines.append(f"*   port {i+1}: {pname} on net '{net}': pin A={pins[i][0]}, pin B={pins[i][1]}{where}")
    lines.append("")

    self_fits = []
    fit_report = []
    for i, (pname, net) in enumerate(port_defs):
        z_ii = np.array([m[i, i] for m in mats])
        fit = fit_impedance(freqs, z_ii, n_poles=n_poles, nonneg=True)
        self_fits.append(fit)
        fit_report.append(
            f"Port {i+1} ({net}) self-impedance fit: max relative error "
            f"{fit.max_rel_error*100:.2f}% across {len(freqs)} frequencies "
            f"({min(freqs):.0f}-{max(freqs):.0f} Hz); R0={fit.r0*1e3:.4g} mOhm, "
            f"Linf={fit.linf*1e9:.4g} nH.")
        if fit.max_rel_error > 0.15:
            warnings.append(SpiceWarning(
                f"Port {i+1} ({net}) self-impedance Foster fit has {fit.max_rel_error*100:.1f}% "
                f"max relative error -- consider increasing n_poles."))

    # Coupling pruning: every kept ordered pair costs a helper ladder (and an F and an E source), so
    # the model grows as N^2 with the port count. A pair is dropped (both directions, keeping the
    # model reciprocal) when neither its reactive nor its resistive coupling reaches `prune_below`
    # at any frequency of the sweep.
    keep_pair = {}
    dropped = []
    for i in range(n):
        for j in range(i + 1, n):
            k, kr = mutual_coupling_strength(mats, i, j)
            keep_pair[(i, j)] = keep_pair[(j, i)] = prune_below <= 0 or max(k, kr) >= prune_below
            if not keep_pair[(i, j)]:
                dropped.append((i, j, k, kr))
    if prune_below > 0 and n > 1:
        total = n * (n - 1) // 2
        if dropped:
            worst = max(dropped, key=lambda d: max(d[2], d[3]))
            fit_report.append(
                f"Coupling pruning (< {prune_below * 100:g}%): dropped {len(dropped)} of {total} port pairs "
                f"({len(dropped) * 2} of {total * 2} helper ladders); the strongest dropped pair "
                f"{port_defs[worst[0]][0]}<->{port_defs[worst[1]][0]} couples {max(worst[2], worst[3]) * 100:.2g}% "
                f"at most. Dropped: " + ", ".join(f"{port_defs[a][0]}-{port_defs[b][0]}" for a, b, _k, _r in dropped) + ".")
        else:
            fit_report.append(f"Coupling pruning (< {prune_below * 100:g}%): all {total} port pairs couple more "
                              f"strongly than that, none dropped.")

    prefix_i = [f"P{i+1}" for i in range(n)]
    sense_names = [f"Vsense_{prefix_i[i]}" for i in range(n)]
    sense_nodes = [f"{prefix_i[i]}_sense" for i in range(n)]

    # Declared before the F elements that reference them.
    lines.append("* --- 0V current-sense sources (one per port; their current is the port current) ---")
    for i in range(n):
        lines.append(f"{sense_names[i]} {pins[i][0]} {sense_nodes[i]} 0")
    lines.append("")

    if prune_below > 0 and n > 1:
        if dropped:
            lines.append(f"* Coupling pruning: port pairs coupling < {prune_below * 100:g}% at every frequency were "
                         f"left out (error <= that coupling for the pair): " +
                         ", ".join(f"{port_defs[a][0]}-{port_defs[b][0]} ({max(k, kr) * 100:.2g}%)"
                                   for a, b, k, kr in dropped))
        else:
            lines.append(f"* Coupling pruning ({prune_below * 100:g}%): no port pair was weak enough to drop.")
    lines.append("* --- Mutual coupling helpers (replica ladders driven by the other port's mirrored")
    lines.append("* current -- realizes full mutual R(f)+jwL(f), not just a single mutual inductance).")
    lines.append("* Each helper loop returns to node 0 purely as a DC reference; its current closes")
    lines.append("* through the F source itself, so it adds no current to the external circuit. ---")
    mutual_helper: dict = {}  # (i, j): i drives, j receives -> (hplus, hminus, sign)
    for i in range(n):
        for j in range(n):
            if i == j or not keep_pair[(i, j)]:
                continue
            net_i, net_j = port_defs[i][1], port_defs[j][1]
            # Helper i -> j: port i's current produces a voltage in port j's branch, and
            # V_j = Z[j][i] * I_i (row = observing port, column = driving port).
            z_ji = np.array([m[j, i] for m in mats])
            fit, sign, err_vs_peak, fallback = fit_mutual_impedance(freqs, z_ji, n_poles=n_poles)
            self_hf_r_j = abs(self_fits[j].r0 + sum(r for r, l in self_fits[j].branches))
            if self_hf_r_j > 0:
                r_ratio = abs(fit.r0 + sum(r for r, l in fit.branches)) / self_hf_r_j
                if r_ratio > 0.05:
                    fit_report.append(
                        f"Mutual {port_defs[i][0]}->{port_defs[j][0]} ({net_i} <-> {net_j}): "
                        f"high-frequency mutual resistance is {r_ratio*100:.1f}% of port "
                        f"{j+1}'s own self-resistance -- realized via helper ladder, not dropped.")
            if fallback:
                warnings.append(SpiceWarning(
                    f"Mutual {port_defs[i][0]}->{port_defs[j][0]}: real and imaginary coupling have "
                    f"opposite signs, so the helper ladder needed NEGATIVE R/L values (simulation-only "
                    f"synthesis values, accepted by most SPICE engines but not passive)."))
            if err_vs_peak > 0.05:
                warnings.append(SpiceWarning(
                    f"Mutual {port_defs[i][0]}->{port_defs[j][0]} fit error is "
                    f"{err_vs_peak*100:.1f}% of its peak |Z| -- consider more poles."))

            hp = f"H{prefix_i[i]}{prefix_i[j]}"
            hplus, hminus = f"{hp}_p", "0"
            # SPICE3 convention (confirmed by running this netlist in QSpice, not assumed): a
            # controlled current source `F N+ N-` pushes current from N+ THROUGH the source to N-.
            # To drive the mirrored current into hplus and on through the ladder to hminus (the
            # node_in -> node_out direction of _ladder_lines), N+ must be hminus and N- hplus.
            # A first version had these swapped: it agreed with a hand-written MNA checker that
            # used the opposite F convention, but QSpice showed every mutual term with inverted
            # sign (self-impedance was unaffected).
            lines.append(f"F{hp}_mirror {hminus} {hplus} {sense_names[i]} 1")
            lines.extend(_ladder_lines(
                hp, hplus, hminus, fit,
                f"Helper: Z({port_defs[i][0]}->{port_defs[j][0]}) driven by I({prefix_i[i]}), "
                f"injected into port {j+1}'s chain (gain {sign:+.0f})"))
            lines.append("")
            mutual_helper[(i, j)] = (hplus, hminus, sign)

    lines.append("* --- Self impedance ladders (one per port), each chain continuing in")
    lines.append("* series through every mutual-coupling injection landing on that port ---")
    for j, (pname, net) in enumerate(port_defs):
        b_pin = pins[j][1]
        others = [i for i in range(n) if i != j and (i, j) in mutual_helper]
        self_end_node = b_pin if not others else f"{prefix_i[j]}_selfend"
        lines.extend(_ladder_lines(
            prefix_i[j], sense_nodes[j], self_end_node, self_fits[j],
            f"Port {j+1} ({net}) self R(f)+jwL(f), {n_poles}-pole Foster fit"))

        chain_node = self_end_node
        for k, i in enumerate(others):
            hplus, hminus, sign = mutual_helper[(i, j)]
            next_node = b_pin if k == len(others) - 1 else f"{prefix_i[j]}_mut{i}"
            lines.append(f"E{prefix_i[j]}_mut{i} {chain_node} {next_node} {hplus} {hminus} {int(sign)}")
            chain_node = next_node
        lines.append("")

    # --- Capacitors between net pins (Elmer mutual capacitance), wired
    # directly between this subcircuit's own external pins.
    lines.append("* --- Coupling capacitance (Elmer) ---")
    seen = set()
    net_to_pin: dict = {}
    port_count_by_net: dict = {}
    for i, (_pname, net) in enumerate(port_defs):
        net_to_pin.setdefault(net, pins[i][0])
        port_count_by_net[net] = port_count_by_net.get(net, 0) + 1
    for net, partners in cap_by_net.items():
        for other, c in partners.items():
            key = tuple(sorted((net, other)))
            if key in seen:
                continue
            seen.add(key)
            if cap_slices and key in cap_slices:
                # distributed: one capacitor per (terminal of net a, terminal of net b) pair, each
                # sized by the share of the coupling area nearest to that pair of ports
                sl = cap_slices[key]
                for k, (ta, tb, frac) in enumerate(sl, 1):
                    lines.append(f"C_{_sanitize(key[0])}_{_sanitize(key[1])}_{k} {pins[ta[0]][ta[1]]} "
                                 f"{pins[tb[0]][tb[1]]} {c * frac:.9g}")
                fit_report.append(
                    f"Capacitance {key[0]} <-> {key[1]} ({c * 1e12:.4g} pF) distributed over {len(sl)} "
                    f"slice(s) by nearest-terminal area: " + ", ".join(
                        f"{port_defs[ta[0]][0]}.{'AB'[ta[1]]}-{port_defs[tb[0]][0]}.{'AB'[tb[1]]} {frac * 100:.0f}%"
                        for ta, tb, frac in sl))
                continue
            if net not in net_to_pin or other not in net_to_pin:
                warnings.append(SpiceWarning(
                    f"Capacitance {net} <-> {other} ({c*1e12:.4g} pF) has no matching edge "
                    f"port pin -- omitted from the subcircuit; add it manually if needed."))
                continue
            if port_count_by_net[net] != 1 or port_count_by_net[other] != 1:
                warnings.append(SpiceWarning(
                    f"Net '{net}' or '{other}' has more than one edge port -- capacitor "
                    f"{c*1e12:.4g} pF attached to the first one found; verify placement."))
            lines.append(f"C_{_sanitize(net)}_{_sanitize(other)} {net_to_pin[net]} "
                         f"{net_to_pin[other]} {c:.9g}")
    lines.append("")

    lines.append(".ENDS " + subckt_name)

    return "\n".join(lines), warnings, fit_report
