"""Operating-point results: combine the per-harmonic PyPEEC solves of an operating-point case into the
total copper loss, rms / peak current density and voltage maps, per-component currents and losses.

Each harmonic was ONE solve with all terminal currents applied at once, so nothing is superposed
afterwards and PyPEEC's own per-voxel loss P_c is exact for that harmonic. Harmonics of a periodic
waveform are orthogonal over the period, hence
    loss            = sum_h P_h                       (exact)
    J_rms(x)^2      = sum_h |J_h(x)|^2 / 2  (+ J_dc^2)
    V_rms(x)^2      = sum_h |V_h(x)|^2 / 2  (+ V_dc^2)
and peaks come from rebuilding one period, x(t) = X_dc + sum_h Re(X_h exp(j k w0 t)).
Phasors are PEAK amplitudes (PyPEEC's convention, loss = 1/2 Re(V I*)); a DC entry (solved at 1 Hz) is
counted with the full square. Potentials are relative to the 0 V reference terminal(s).

Whole-record ("envelope") cases (waveforms.envelope_harmonics; waveform["envelope"] present): every harmonic
was solved at its rms amplitude over the record, so loss, J_rms, V_rms and the rms currents above are the
AVERAGE over the record (the loss the temperature needs). The crest period is rebuilt by scaling each solved
harmonic by its "crest" factor: peaks, the animation and the waveform chart show the crest period, and
J_rms_crest / loss_crest the rms and loss in it. The loss of every switching period is
sum_h P_h g_h(n) -> envelope_loss.csv / envelope_loss.png and summary["envelope"].

Files (out_dir):
  combined.vtu        J_rms_A_per_mm2, J_peak_A_per_mm2, loss_W_per_mm3, loss_mW, V_rms_mV, V_peak_mV,
                      Vdrop_rms_mV, Vdrop_peak_mV (potential inside each net from that net's first terminal:
                      the copper voltage drop, without the voltage across capacitors), ...
  harmonics.pvd       one .vtu per solved frequency (time slider = frequency): |J| and J vector (peak), V, loss
  period.pvd          (if frames > 0) one period in time: J vector and |J|, V (time slider = time in us)
  op_summary.json, op_report.txt, components.csv, open_in_paraview.py, nets.txt
  envelope_loss.csv/.png  (whole-record cases) the loss of every switching period over the record
  loss_by_layer.csv, loss_map_layers.png/.csv, loss_profile.png/.csv   (see loss_maps.py)
"""
from __future__ import annotations

import json
import math
import os
from xml.sax.saxutils import escape

import numpy as np

from .components import impedance, part_freq
from .peec_fields import RHO_CU, base_grid


def _pvd(path, items):
    with open(path, "w") as fh:
        fh.write('<?xml version="1.0"?>\n<VTKFile type="Collection" version="0.1">\n<Collection>\n')
        for tstep, fname in items:
            fh.write(f'  <DataSet timestep="{tstep:.9g}" part="0" file="{escape(fname)}"/>\n')
        fh.write("</Collection>\n</VTKFile>\n")


def write_waveform_files(out_dir: str, harm: list, term_I: dict, f0: float, frame_times_s: list,
                         waveform: dict = None) -> list:
    """For the chart beside the animation: waveform_curves.csv (one period: every terminal current as
    rebuilt from the SOLVED harmonics, and the input waveform from the CSV where known) and one tiny
    .vtp per animation frame holding the values at that instant (waveform_dot.pvd, same time steps as
    period.pvd), so ParaView draws a dot that moves along the curves. Returns the curve column names."""
    import pyvista as pv
    T = 1.0 / f0
    tt = np.linspace(0.0, T, 401)
    dcs = [bool(h.get("dc")) for h in harm]

    def rebuild(phs, times):
        x = np.zeros(len(times))
        for h, p, dc in zip(harm, phs, dcs):
            x += p.real if dc else (p * np.exp(1j * 2 * np.pi * h["f"] * times)).real
        return x

    cols = {"t_us": tt * 1e6}
    names = []
    for lb, phs in term_I.items():
        cols[f"{lb} solved (A)"] = rebuild(phs, tt)
        names.append(f"{lb} solved (A)")
    for lb, ys in ((waveform or {}).get("terminals") or {}).items():
        tin = np.asarray(waveform["t_us"], float)
        cols[f"{lb} input (A)"] = np.interp(tt * 1e6, tin, np.asarray(ys, float))
        names.append(f"{lb} input (A)")
    with open(os.path.join(out_dir, "waveform_curves.csv"), "w") as fh:
        keys = list(cols)
        fh.write(",".join(f'"{k}"' for k in keys) + "\n")
        for i in range(len(tt)):
            fh.write(",".join(f"{cols[k][i]:.6g}" for k in keys) + "\n")
    items = []
    for fi, ts in enumerate(frame_times_s):
        # two identical points: ParaView's chart draws every series as a line, even with the line style
        # off, and a one-point series floods the log with "Attempted to paint a line with <2 points"
        p = pv.PolyData(np.array([[ts * 1e6, 0.0, 0.0]] * 2))
        p.point_data["t_us"] = np.array([ts * 1e6] * 2)
        for lb, phs in term_I.items():
            p.point_data[lb] = np.array([rebuild(phs, np.array([ts]))[0]] * 2)
        fname = f"dot_{fi:03d}.vtp"
        p.save(os.path.join(out_dir, fname), binary=True)
        items.append((ts * 1e6, fname))
    _pvd(os.path.join(out_dir, "waveform_dot.pvd"), items)
    return names


def _face_plan(n, idx_vc):
    """Bookkeeping to rebuild PyPEEC's face currents from its cell densities. PyPEEC's J_c of a voxel is
    (I_face_in + I_face_out) / 2 / A along each axis (extract_solution.get_vector_density), and a line of
    conductor voxels has no face before its first voxel, so along every line
        I_out(i) = 2 A J(i) - I_out(i-1),  I_out(-1) = 0
    gives the face currents exactly (up to the solver tolerance). Per axis: positions in idx_vc sorted
    along the lines, run bookkeeping and the alternating signs."""
    n = np.asarray(n, dtype=np.int64)
    idx_vc = np.asarray(idx_vc, dtype=np.int64)
    co = (idx_vc % n[0], (idx_vc // n[0]) % n[1], idx_vc // (n[0] * n[1]))
    step = (1, int(n[0]), int(n[0] * n[1]))
    plan = []
    for a in range(3):
        o = [co[k] for k in range(3) if k != a]
        order = np.lexsort((co[a], o[0], o[1]))          # lines contiguous, ascending along axis a
        v = idx_vc[order]
        ca = co[a][order]
        linked = np.zeros(len(v), bool)                  # voxel i has a face to its predecessor
        linked[1:] = (v[1:] - v[:-1] == step[a]) & (ca[1:] == ca[:-1] + 1)
        start = np.flatnonzero(~linked)
        run = np.cumsum(~linked) - 1
        pos = np.arange(len(v)) - start[run]
        sgn = np.where(pos % 2 == 0, 1.0, -1.0)
        has_next = np.zeros(len(v), bool)
        has_next[:-1] = linked[1:]
        plan.append(dict(order=order, run=run, start=start, sgn=sgn, has_next=has_next))
    return plan


def _face_currents(plan, J, d):
    """Face currents for one solution: per axis (from_pos, to_pos, I) with I positive from -> to (+axis),
    positions into idx_vc; plus the worst residual at the ends of the lines (should be ~0)."""
    area = (d[1] * d[2], d[0] * d[2], d[0] * d[1])
    faces, worst, scale = [], 0.0, 1e-300
    for a, p in enumerate(plan):
        x = p["sgn"] * J[p["order"], a] * (2.0 * area[a])
        cs = np.cumsum(x)
        base = np.where(p["start"] > 0, cs[np.maximum(p["start"] - 1, 0)], 0.0)
        i_out = p["sgn"] * (cs - base[p["run"]])
        end = ~p["has_next"]
        scale = max(scale, float(np.abs(i_out).max(initial=0.0)))
        worst = max(worst, float(np.abs(i_out[end]).max(initial=0.0)))
        k = np.flatnonzero(p["has_next"])
        faces.append((p["order"][k], p["order"][k + 1], i_out[k]))
    return faces, worst / scale


def _pad_labels(case, domain_def, g0):
    """For every terminal with several pads: per voxel of idx_vc the pad index (-1 elsewhere)."""
    out = {}
    di_x = np.asarray(g0["base"].cell_centers().points)[:, :2]
    pos = g0["pos_in_vc"]
    for t in case.terminals:
        pts = t.get("points") or []
        if len(pts) < 2:
            continue
        rows = np.array([pos[int(v)] for v in np.asarray(domain_def.get(t["name"], []), dtype=np.int64)
                         if int(v) in pos], dtype=np.int64)
        if not len(rows):
            continue
        dist = np.linalg.norm(di_x[rows][:, None, :] - np.asarray(pts, float)[None, :, :], axis=2)
        lab = np.full(len(g0["idx_vc"]), -1, dtype=np.int32)
        lab[rows] = np.argmin(dist, axis=1)
        out[t["name"]] = lab
    return out


def _pad_currents(faces, lab, n_pads):
    """Current flowing out of each pad's voxels into the rest of the copper (= what that pad feeds in)."""
    I = np.zeros(n_pads, complex)
    for fr, to, i in faces:
        a, b = lab[fr], lab[to]
        diff = a != b
        for k in range(n_pads):
            I[k] += i[diff & (a == k)].sum() - i[diff & (b == k)].sum()
    return I


def op_results(case, domain_def: dict, solution: dict, out_dir: str, frames: int = 0,
               write_harmonics: bool = True, waveform: dict = None) -> dict:
    g0 = base_grid(case, domain_def, solution, out_dir)
    base, net_id, part, layer = g0["base"], g0["net_id"], g0["part"], g0["layer"]
    d, vol = g0["d"], g0["vol_m3"]
    k_cell = g0["k_cell"]
    kvec = g0["kvec"] if not np.allclose(k_cell, 1.0) else None
    nv = len(g0["idx_vc"])
    names = [t["name"] for t in case.terminals]
    labels = [t.get("label", t["name"]) for t in case.terminals]
    comps = list(case.components)
    harm = list(case.harmonics)
    env = (waveform or {}).get("envelope")
    # whole record: the solved currents are the rms over the envelope; x crest -> the crest period
    crest = [float(h.get("crest", 1.0)) if env else 1.0 for h in harm]

    loss = np.zeros(nv)                 # W/m3, time average
    loss_c = np.zeros(nv) if env else None
    j2c = np.zeros(nv) if env else None
    j2 = np.zeros(nv)
    v2 = np.zeros(nv)
    vd2 = np.zeros(nv)
    # "voltage drop": potential measured inside each net from that net's first current terminal (the
    # potential between nets -- e.g. a capacitor's ripple voltage -- and the arbitrary DC level of a net
    # joined to the reference only through capacitors drop out)
    net_index = {nm: k for k, nm in enumerate(g0["nets"], 1)}
    anchor = {}
    for ti, tt in enumerate(case.terminals):
        anchor.setdefault(net_index.get(tt["net"]), ti)
    keepVd = []
    keepJ, keepV, ks = [], [], []
    rows_h, comp_I = [], {c["name"]: [] for c in comps}
    term_V = {lb: [] for lb in labels}
    term_I = {lb: [] for lb in labels}
    hfiles = []
    # terminals made of several pads (parallel connector pins): the current of each pad
    pad_lab = _pad_labels(case, domain_def, g0)
    face_plan = _face_plan(g0["n"], g0["idx_vc"]) if pad_lab else None
    pad_I = {nm: [] for nm in pad_lab}
    pad_check = {nm: [] for nm in pad_lab}
    face_resid = 0.0
    f0 = None
    for h in harm:
        if h.get("k", 0) and not h.get("dc"):
            f0 = h["f"] / h["k"]
            break
    for hi, h in enumerate(harm):
        sw = solution["data_sweep"][f"h{hi:03d}"]
        fv = sw["field_values"]
        J = np.asarray(fv["J_c"]["var"]).astype(complex)
        V = np.asarray(fv["V_c"]["var"]).astype(complex)
        P = np.real(np.asarray(fv["P_c"]["var"]).astype(complex))
        dc = bool(h.get("dc"))
        wp = 2.0 if dc else 1.0                        # PyPEEC's 1/2 Re() -> full square for DC
        wr = 1.0 if dc else 0.5
        if dc:                                         # 1 Hz proxy: keep the in-phase (resistive) part
            J, V = J.real.astype(complex), V.real.astype(complex)
        loss += P * wp
        # J of the real copper (fast z grid: a copper cell k x as tall as the copper carries the in-plane
        # current over k x the area); the current integrals below (pads, parts) use the cell's J
        Jr = J * kvec if kvec is not None else J
        j2 += wr * (np.abs(Jr) ** 2).sum(1)
        if env:
            loss_c += P * wp * crest[hi] ** 2
            j2c += wr * crest[hi] ** 2 * (np.abs(Jr) ** 2).sum(1)
        v2 += wr * np.abs(V) ** 2
        sv0 = sw["source_values"]
        offs = np.zeros(len(g0["nets"]) + 1, complex)
        for k_net, ti in anchor.items():
            if k_net is not None:
                vref = complex(sv0[names[ti]]["V"])
                offs[k_net] = complex(vref.real) if dc else vref
        Vd = V - offs[net_id]
        Vd[part == 3] = 0.0
        vd2 += wr * np.abs(Vd) ** 2
        if f0:                                         # for peaks / frames: the crest period (envelope)
            keepJ.append((Jr * crest[hi]).astype(np.complex64))
            keepV.append((V * crest[hi]).astype(np.complex64))
            keepVd.append((Vd * crest[hi]).astype(np.complex64))
            ks.append(0 if dc else int(round(h["f"] / f0)))
        # components: current of the full slices (median), loss from the part's own impedance
        p_comp = 0.0
        for c in comps:
            rows, al = g0["comp_rows"][c["name"]], g0["along"][c["name"]]
            ax = c["axis"]
            area = (d[1] if ax == 0 else d[0]) * d[2]
            sl = np.array([J[rows][al == a, ax].sum() * area for a in np.unique(al)])
            i_c = complex(np.median(sl.real), np.median(sl.imag))
            if (c["pads"][1][ax] - c["pads"][0][ax]) < 0:   # positive = from pad 1 to pad 2
                i_c = -i_c
            comp_I[c["name"]].append(i_c)
            z = impedance(c["model"], part_freq(h))
            p_comp += (z.real * abs(i_c) ** 2) * (1.0 if dc else 0.5)
        sv = sw["source_values"]
        s_in = 0.0
        for nm, lb in zip(names, labels):
            vt, it = complex(sv[nm]["V"]), complex(sv[nm]["I"])
            if dc:
                vt, it = complex(vt.real), complex(it.real)
            term_V[lb].append(vt)
            term_I[lb].append(it)
            s_in += (vt * it.conjugate()).real * (1.0 if dc else 0.5)
        if face_plan is not None:
            faces, resid = _face_currents(face_plan, J, d)
            face_resid = max(face_resid, resid)
            for t in case.terminals:
                if t["name"] in pad_lab:
                    ip = _pad_currents(faces, pad_lab[t["name"]], len(t["points"]))
                    it = complex(sv[t["name"]]["I"])
                    if dc:
                        it = complex(it.real)
                    pad_I[t["name"]].append(ip)
                    pad_check[t["name"]].append((complex(ip.sum()), it))
        cu_mask = part != 3
        p_cu = float((P[cu_mask] * wp).sum() * vol)
        # what the component blocks dissipate in the solve. The balance checks the solve against this (power
        # fed in = everything dissipated); p_comp (each part's ESR x its current) is the loss reported for the
        # parts. The two differ where current circulates inside a wide block across its axis (eddy loops
        # through the capacitive block at a few MHz: up to 2.3 x the ESR loss at 6.75 MHz on 32_AC_PROT).
        p_blk = float((P[~cu_mask] * wp).sum() * vol)
        # PyPEEC's solution_ok = solver converged AND matrix condition below its tolerance. A capacitor at the
        # 1 Hz "DC" solve is nearly open, which alone can push the condition estimate past 1e15 although the
        # iterative solve converged (residual checked on the full system) and the power balances: report
        # that as a condition warning, not as non-convergence.
        converged = bool(sw.get("solver_status", {}).get("status", sw.get("solution_ok", True)))
        cond_warn = converged and not bool(sw.get("solution_ok", True))
        rows_h.append(dict(f=h["f"], k=h.get("k"), dc=dc, ok=converged, cond_warn=cond_warn,
                           copper_W=p_cu, components_W=p_comp, components_block_W=p_blk, input_W=s_in,
                           balance=(s_in - p_cu - p_blk) / s_in if abs(s_in) > 1e-30 else 0.0,
                           balance_esr=(s_in - p_cu - p_comp) / s_in if abs(s_in) > 1e-30 else 0.0,
                           n_sys_eval=int(sw["solver_status"].get("n_sys_eval", 0))))
        if write_harmonics:
            g = base.copy()
            g.cell_data["J_A_per_mm2"] = (np.sqrt((np.abs(Jr) ** 2).sum(1)) * 1e-6).astype(np.float32)
            g.cell_data["J_re"] = (Jr.real * 1e-6).astype(np.float32)
            g.cell_data["J_im"] = (Jr.imag * 1e-6).astype(np.float32)
            g.cell_data["V_mV"] = (np.abs(V) * 1e3).astype(np.float32)
            g.cell_data["Vdrop_mV"] = (np.abs(Vd) * 1e3).astype(np.float32)
            g.cell_data["V_re_mV"] = (V.real * 1e3).astype(np.float32)
            g.cell_data["V_im_mV"] = (V.imag * 1e3).astype(np.float32)
            g.cell_data["loss_W_per_mm3"] = (P * wp * k_cell * 1e-9).astype(np.float32)
            fname = f"harm_{hi:03d}.vtu"
            g.field_data["frequency_Hz"] = np.array([h["f"]])
            g.save(os.path.join(out_dir, fname), binary=True)
            hfiles.append((0.0 if dc else h["f"], fname))

    # peaks over one period (needs harmonic numbers)
    j_peak = v_peak = None
    t_frames = []
    if f0 and keepJ:
        kmax = max(ks)
        nt = max(64, 8 * kmax)
        t = np.arange(nt) / (nt * f0)
        rot = np.exp(1j * 2 * np.pi * np.outer(ks, t) * f0).astype(np.complex64)    # (H, nt)
        j_peak = np.zeros(nv, np.float32)
        v_peak = np.zeros(nv, np.float32)
        vd_peak = np.zeros(nv, np.float32)
        Js = np.stack(keepJ)                           # (H, nv, 3)
        Vs = np.stack(keepV)                           # (H, nv)
        Vds = np.stack(keepVd)
        for a in range(0, nv, 20000):
            b = min(nv, a + 20000)
            jt = np.einsum("hvc,ht->vct", Js[:, a:b], rot).real          # (v, 3, nt)
            j_peak[a:b] = np.sqrt((jt ** 2).sum(1)).max(1)
            vt = np.einsum("hv,ht->vt", Vs[:, a:b], rot).real
            v_peak[a:b] = np.abs(vt).max(1)
            vdt = np.einsum("hv,ht->vt", Vds[:, a:b], rot).real
            vd_peak[a:b] = np.abs(vdt).max(1)
        if frames > 0:
            tf = np.arange(frames) / (frames * f0)
            rotf = np.exp(1j * 2 * np.pi * np.outer(ks, tf) * f0).astype(np.complex64)
            for fi in range(frames):
                jt = np.einsum("hvc,h->vc", Js, rotf[:, fi]).real
                vt = np.einsum("hv,h->v", Vs, rotf[:, fi]).real
                vdt = np.einsum("hv,h->v", Vds, rotf[:, fi]).real
                g = base.copy()
                g.cell_data["J_A_per_mm2"] = (jt * 1e-6).astype(np.float32)
                g.cell_data["J_mag_A_per_mm2"] = (np.sqrt((jt ** 2).sum(1)) * 1e-6).astype(np.float32)
                g.cell_data["V_mV"] = (vt * 1e3).astype(np.float32)
                g.cell_data["Vdrop_mV"] = (vdt * 1e3).astype(np.float32)
                fname = f"period_{fi:03d}.vtu"
                g.save(os.path.join(out_dir, fname), binary=True)
                t_frames.append((tf[fi] * 1e6, fname))
        del Js, Vs, Vds

    # Via columns are solid with a scaled resistivity (the DC resistance of the real plated barrel): their
    # current is right, but spread over the whole column. In the real barrel the same current flows in the
    # plating only: J_barrel = J_column x (column area / barrel area) = J_column x the rho scale factor.
    to_real = np.where(part == 1, g0["rho"] / float(getattr(case, "rho_cu", RHO_CU)), 1.0)
    g = base.copy()
    g.cell_data["J_rms_A_per_mm2"] = (np.sqrt(j2) * 1e-6).astype(np.float32)
    g.cell_data["J_rms_real_A_per_mm2"] = (np.sqrt(j2) * to_real * 1e-6).astype(np.float32)
    g.cell_data["loss_W_per_mm3"] = (loss * k_cell * 1e-9).astype(np.float32)   # per mm3 of real copper
    g.cell_data["loss_mW"] = (loss * vol * 1e3).astype(np.float32)
    g.cell_data["V_rms_mV"] = (np.sqrt(v2) * 1e3).astype(np.float32)
    g.cell_data["Vdrop_rms_mV"] = (np.sqrt(vd2) * 1e3).astype(np.float32)
    if env:
        g.cell_data["J_rms_crest_A_per_mm2"] = (np.sqrt(j2c) * 1e-6).astype(np.float32)
        g.cell_data["loss_crest_W_per_mm3"] = (loss_c * k_cell * 1e-9).astype(np.float32)
    if j_peak is not None:
        g.cell_data["J_peak_A_per_mm2"] = (j_peak * 1e-6).astype(np.float32)
        g.cell_data["J_peak_real_A_per_mm2"] = (j_peak * to_real * 1e-6).astype(np.float32)
        g.cell_data["V_peak_mV"] = (v_peak * 1e3).astype(np.float32)
        g.cell_data["Vdrop_peak_mV"] = (vd_peak * 1e3).astype(np.float32)
    if getattr(case, "temp_map", None):                  # electro-thermal: the temperature each voxel was solved at
        from .temp_map import voxel_temperature
        di = solution["data_init"]
        try:
            g.cell_data["T_op_C"] = voxel_temperature(case, di["n"], di["d"], di["c"], g0["idx_vc"]).astype(np.float32)
        except (OSError, KeyError, ValueError) as exc:
            print(f"PEEC-RUN : no per-voxel temperature in combined.vtu: {exc}", flush=True)
    g.save(os.path.join(out_dir, "combined.vtu"), binary=True)
    if hfiles:
        _pvd(os.path.join(out_dir, "harmonics.pvd"), hfiles)
    if t_frames:
        _pvd(os.path.join(out_dir, "period.pvd"), t_frames)
        write_waveform_files(out_dir, harm, {lb: [p * c for p, c in zip(phs, crest)] for lb, phs in term_I.items()},
                             f0, [ts * 1e-6 for ts, _ in t_frames], waveform)

    # ---- summary
    def rms_of(phs, dcs):
        return math.sqrt(sum(abs(p) ** 2 * (1.0 if dc else 0.5) for p, dc in zip(phs, dcs)))

    dcs = [bool(h.get("dc")) for h in harm]

    def peak_of(phs):
        """Peak over one period (whole record: of the crest period)."""
        if not f0:
            return None
        tt = np.arange(256) / (256 * f0)
        wave = sum((c * i.real if dc else (c * i * np.exp(1j * 2 * np.pi * h["f"] * tt)).real)
                   for h, i, dc, c in zip(harm, phs, dcs, crest))
        return float(np.max(np.abs(wave)))

    comp_rows_out = []
    for c in comps:
        I = comp_I[c["name"]]
        p = sum(impedance(c["model"], part_freq(h)).real * abs(i) ** 2 * (1.0 if dc else 0.5)
                for h, i, dc in zip(harm, I, dcs))
        pk = peak_of(I)
        comp_rows_out.append(dict(name=c["name"], rms_A=rms_of(I, dcs), peak_A=pk, loss_W=p,
                                  per_harmonic=[[h["f"], i.real, i.imag] for h, i in zip(harm, I)]))
    mean_rms = np.mean([r["rms_A"] for r in comp_rows_out]) if comp_rows_out else 0.0
    for r in comp_rows_out:
        r["share_of_mean"] = r["rms_A"] / mean_rms if mean_rms else 0.0

    terms = []
    pin_mismatch = 0.0
    for t, lb in zip(case.terminals, labels):
        Vh, Ih = term_V[lb], term_I[lb]
        row = dict(name=lb, reference=bool(t.get("reference")), V_rms=rms_of(Vh, dcs), I_rms=rms_of(Ih, dcs), I_peak=peak_of(Ih),
                   per_harmonic=[[h["f"], v.real, v.imag, i.real, i.imag] for h, v, i in zip(harm, Vh, Ih)])
        if t["name"] in pad_I:
            refs = t.get("pad_refs") or [None] * len(t["points"])
            pins = []
            for k, (px, py) in enumerate(t["points"]):
                ph = [complex(v[k]) for v in pad_I[t["name"]]]
                pins.append(dict(pad=refs[k] or f"pad {k + 1}", x=px, y=py, rms_A=rms_of(ph, dcs),
                                 peak_A=peak_of(ph),
                                 share=rms_of(ph, dcs) / row["I_rms"] if row["I_rms"] else 0.0,
                                 per_harmonic=[[h["f"], i.real, i.imag] for h, i in zip(harm, ph)]))
            row["pins"] = pins
            for s_pads, it in pad_check[t["name"]]:
                scale = max(abs(it), 1e-9 * max(1.0, row["I_rms"]))
                pin_mismatch = max(pin_mismatch, abs(s_pads - it) / scale if abs(it) > 1e-6 else 0.0)
        terms.append(row)
    cu = part != 3
    by_net = {g0["nets"][k - 1]: float(loss[cu & (net_id == k)].sum() * vol) for k in range(1, len(g0["nets"]) + 1)}
    by_layer = {int(L): float(loss[cu & (layer == L)].sum() * vol) for L in np.unique(layer[cu])}
    jr = np.sqrt(j2) * 1e-6
    # board copper only: not via columns, and not the terminals (source cell + lead = pad under the solder /
    # the pin; 1 % resistivity, so their J is that of the lead, not of the board)
    plane = cu & (part == 0)
    if not plane.any():
        plane = cu & (part != 1) & ~g0["spot"]
    imax = int(np.argmax(np.where(plane, jr, 0)))
    cen = base.cell_centers().points[imax]
    barrel = part == 1
    jb = jr * to_real
    ib = int(np.argmax(np.where(barrel, jb, 0))) if barrel.any() else None
    cen_b = base.cell_centers().points[ib] if ib is not None else None
    summary = dict(
        f0=f0, harmonics=rows_h,
        copper_loss_W=float(loss[cu].sum() * vol), component_loss_W=float(sum(r["loss_W"] for r in comp_rows_out)),
        component_block_loss_W=float(sum(r["components_block_W"] for r in rows_h)),
        input_power_W=float(sum(r["input_W"] for r in rows_h)),
        loss_by_net_W=by_net, loss_by_layer_W=by_layer,
        J_rms_max_A_per_mm2=float(jr[imax]), J_rms_max_at_mm=[float(v) for v in cen],
        J_peak_max_A_per_mm2=float(j_peak[plane].max() * 1e-6) if j_peak is not None else None,
        J_rms_max_barrel_A_per_mm2=float(jb[ib]) if ib is not None else None,
        J_rms_max_barrel_at_mm=[float(v) for v in cen_b] if cen_b is not None else None,
        V_peak_max_mV=float(v_peak[cu].max() * 1e3) if v_peak is not None else None,
        Vdrop_rms_max_mV=float(np.sqrt(vd2[cu]).max() * 1e3),
        Vdrop_peak_max_mV=float(vd_peak[cu].max() * 1e3) if v_peak is not None else None,
        Vdrop_anchor={g0["nets"][k - 1]: labels[ti] for k, ti in anchor.items() if k},
        components=comp_rows_out, terminals=terms, notes=list(case.notes),
        copper_temp_c=float(getattr(case, "copper_temp_c", 20.0)), rho_cu=float(getattr(case, "rho_cu", RHO_CU)),
        temp_map=case.grid.get("temp_map") if getattr(case, "temp_map", None) else None,
        pin_check=dict(sum_vs_terminal=pin_mismatch, line_end_residual=face_resid) if pad_I else None)
    if env:
        summary["envelope"] = envelope_results(out_dir, env, harm, rows_h, summary, jc_max=float(
            (np.sqrt(j2c) * 1e-6)[plane].max()))
    om = omitted_estimate(harm, rows_h, (waveform or {}).get("omitted"))
    if om:
        summary["omitted_harmonics"] = om
    from .ref_check import check as reference_check, solved_currents
    summary["reference_check"] = [list(it) for it in reference_check(case.terminals, case.components,
                                                                      solved_currents(summary), solved=True)]
    if any(c["model"].get("type") == "curves" for c in comps):
        from .cap_curves import model_tables
        summary["component_curves"] = model_tables(comps, [part_freq(h) for h in harm])   # DC: the slow current
    with open(os.path.join(out_dir, "op_summary.json"), "w") as fh:
        json.dump(summary, fh, indent=1)
    with open(os.path.join(out_dir, "components.csv"), "w") as fh:
        fh.write("component,rms_A,peak_A,share_of_mean,loss_mW\n")
        for r in comp_rows_out:
            pk = "" if r["peak_A"] is None else f"{r['peak_A']:.6g}"
            fh.write(f"{r['name']},{r['rms_A']:.6g},{pk},{r['share_of_mean']:.4f},{r['loss_W'] * 1e3:.6g}\n")
    with open(os.path.join(out_dir, "terminals.csv"), "w") as fh:
        fh.write("terminal,pad,x_mm,y_mm,rms_A,peak_A,share_of_terminal\n")
        for t in terms:
            pk = "" if t["I_peak"] is None else f"{t['I_peak']:.6g}"
            fh.write(f"{t['name']},(all),,,{t['I_rms']:.6g},{pk},1\n")
            for p in t.get("pins", []):
                pk = "" if p["peak_A"] is None else f"{p['peak_A']:.6g}"
                fh.write(f"{t['name']},{p['pad']},{p['x']:.3f},{p['y']:.3f},{p['rms_A']:.6g},{pk},{p['share']:.4f}\n")
    try:                                               # loss maps per layer and along the current path
        from .loss_maps import write_loss_maps
        n_cu = sum(1 for l in case.grid["layers"] if l[0].startswith("cu"))
        summary["loss_maps"] = write_loss_maps(case, out_dir, base.cell_centers().points, layer, part, loss, d, n_cu)
    except Exception as exc:                           # the maps are extras: never lose the solve over them
        summary["loss_maps"] = dict(error=f"{type(exc).__name__}: {exc}")
    with open(os.path.join(out_dir, "op_summary.json"), "w") as fh:
        json.dump(summary, fh, indent=1)
    with open(os.path.join(out_dir, "op_report.txt"), "w") as fh:
        fh.write(report_text(summary))
    write_op_paraview_script(out_dir, bool(hfiles), bool(t_frames),
                             sum(1 for l in case.grid["layers"] if l[0].startswith("cu")),
                             j_max=summary["J_peak_max_A_per_mm2"] or 100.0,
                             v_max=summary["Vdrop_peak_max_mV"] or 100.0,
                             arrow_mm=10 * float(d[0]) * 1e3, terms=labels,
                             inputs=list(((waveform or {}).get("terminals") or {}).keys()),
                             t_period_us=1e6 / f0 if f0 else 1.0)
    return summary


def omitted_estimate(harm: list, rows_h: list, omitted) -> dict:
    """Loss of the harmonics that were not solved, from the loss per unit current the solved ones show:
    p(f) = P_k / sum_t |I_k,t|^2 over the solved AC harmonics. Between the solved harmonics: p interpolated
    log-log in f. Above the highest: the median p of the solved harmonics in its top octave, x sqrt(f / f_max)
    for the copper (skin effect), flat for the parts (rough: resonances of the board and parts are not known
    there). An estimate: it assumes the left-out harmonics share the current pattern of the solved ones."""
    if not omitted:
        return None
    pts = []
    for h, r in zip(harm, rows_h):
        if h.get("dc"):
            continue
        i2 = sum(a * a + b * b for a, b in h["I"].values())
        if i2 > 0:
            pts.append((float(h["f"]), r.get("copper_W", 0.0) / i2, r.get("components_W", 0.0) / i2))
    if not pts:
        return None
    pts.sort()
    lf = np.log([p[0] for p in pts])
    fmax = pts[-1][0]
    top = [p for p in pts if p[0] >= fmax / 2]
    hi = {j: float(np.median([p[j] for p in top])) for j in (1, 2)}
    out = dict(n=len(omitted), f_min=min(f for f, _ in omitted), f_max=max(f for f, _ in omitted), f_solved_max=fmax,
               n_above=sum(1 for f, _ in omitted if f > fmax))
    for key, j in (("copper", 1), ("components", 2)):
        y = np.log(np.array([max(p[j], 1e-30) for p in pts]))
        inside = sum(float(np.exp(np.interp(math.log(f), lf, y))) * i2 for f, i2 in omitted if f <= fmax)
        above = sum(hi[j] * (math.sqrt(f / fmax) if j == 1 else 1.0) * i2 for f, i2 in omitted if f > fmax)
        out[f"{key}_inside_W"], out[f"{key}_above_W"] = inside, above
        out[f"{key}_W"] = inside + above
    return out


def envelope_results(out_dir: str, env: dict, harm: list, rows_h: list, summary: dict, jc_max: float) -> dict:
    """Loss of every switching period of a whole-record case: P(n) = sum_h P_h g_h(n) (copper and components
    separately), envelope_loss.csv and envelope_loss.png; returns summary["envelope"]."""
    N = int(env["n"])
    t_ms = np.asarray(env["t_ms"], float)
    cu = np.zeros(N)
    comp = np.zeros(N)
    for h, r in zip(harm, rows_h):
        g = np.asarray(env["g"].get(str(int(h.get("k", 0))), np.ones(N)), float)
        cu += r["copper_W"] * g
        comp += r["components_W"] * g
    ic = int(np.argmax(cu))
    terms = list(env.get("rms_in") or {})
    with open(os.path.join(out_dir, "envelope_loss.csv"), "w") as fh:
        fh.write("period,t_ms,copper_loss_W,component_loss_W" + "".join(f",{t} input A rms" for t in terms) + "\n")
        for n in range(N):
            fh.write(f"{n + 1},{t_ms[n]:.6g},{cu[n]:.6g},{comp[n]:.6g}"
                     + "".join(f",{env['rms_in'][t][n]:.5g}" for t in terms) + "\n")
    out = dict(n_periods=N, record_ms=N * env["T_s"] * 1e3, t_start_ms=env["t_start_s"] * 1e3,
               crest_index=int(env["crest"]), crest_t_ms=env["crest_t_s"] * 1e3,
               copper_loss_avg_W=float(cu.mean()), copper_loss_max_W=float(cu[ic]), copper_loss_max_t_ms=float(t_ms[ic]),
               copper_loss_crest_period_W=float(cu[int(env["crest"])]),
               component_loss_avg_W=float(comp.mean()), component_loss_max_W=float(comp.max()),
               crest_to_avg=float(cu[ic] / cu.mean()) if cu.mean() > 0 else 1.0,
               J_rms_crest_max_A_per_mm2=jc_max, coherence_min=float(env.get("coherence_min", 1.0)),
               coherence_worst_k=env.get("coherence_worst_k"), f_drift_hz=env.get("f_drift_hz", 0.0),
               end_mismatch=env.get("end_mismatch", 0.0), csv="envelope_loss.csv")
    # loss left out by solving each harmonic along its dominant terminal pattern: the coherent part carries the
    # share coherence of the harmonic's current power, so the rest ~ P_k (1 - c_k) / c_k (estimate)
    left, tot = 0.0, 0.0
    for r, h in zip(rows_h, harm):
        pk = float(r.get("copper_W", 0.0)) + float(r.get("components_W", 0.0))
        c = float(h.get("coherence", 1.0))
        tot += pk
        if 0 < c < 1:
            left += pk * (1 - c) / c
    out.update(incoherent_loss_W=left, incoherent_share=left / tot if tot > 0 else 0.0)
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        fig, (a1, a2) = plt.subplots(2, 1, figsize=(9, 5), sharex=True, facecolor="#fcfcfb",
                                     gridspec_kw=dict(height_ratios=[1.4, 1]))
        a1.plot(t_ms, cu * 1e3, color="#2a78b5", lw=2, label="copper loss of each switching period")
        if comp.max() > 0:
            a1.plot(t_ms, comp * 1e3, color="#c0573e", lw=2, label="component loss")
        a1.axhline(cu.mean() * 1e3, color="#555", lw=1, ls="--")
        a1.annotate(f"average {cu.mean() * 1e3:.4g} mW", (t_ms[0], cu.mean() * 1e3), xytext=(2, 4),
                    textcoords="offset points", fontsize=8, color="#333")
        a1.plot([t_ms[ic]], [cu[ic] * 1e3], "o", color="#2a78b5")
        a1.annotate(f"crest {cu[ic] * 1e3:.4g} mW ({cu[ic] / max(cu.mean(), 1e-300):.3g} x average)",
                    (t_ms[ic], cu[ic] * 1e3), xytext=(8, 5), textcoords="offset points", fontsize=8, color="#333")
        a1.set_ylabel("loss (mW)")
        a1.set_ylim(0, max(cu.max(), comp.max()) * 1e3 * 1.2 or 1.0)
        a1.legend(frameon=False, fontsize=8, loc="lower center")
        for i, t in enumerate(terms):
            a2.plot(t_ms, env["rms_in"][t], lw=1.5, color=("#555", "#2f9e72", "#8a5cc2", "#d08a1d")[i % 4],
                    label=f"{t}: input current, rms of each period")
        a2.set_ylabel("A rms")
        a2.set_xlabel("time in the record (ms)")
        a2.set_ylim(bottom=0)
        a2.legend(frameon=False, fontsize=8, loc="upper right")
        for a in (a1, a2):
            a.grid(True, alpha=0.3)
            a.spines[["top", "right"]].set_visible(False)
        a1.set_title("Loss over the envelope (from the per-harmonic solves, scaled period by period)", loc="left",
                     fontsize=10)
        fig.tight_layout()
        fig.savefig(os.path.join(out_dir, "envelope_loss.png"), dpi=150)
        plt.close(fig)
        out["png"] = "envelope_loss.png"
    except Exception as exc:                           # a figure is an extra: never lose the result over it
        out["png_error"] = f"{type(exc).__name__}: {exc}"
    return out


def report_text(s: dict) -> str:
    L = []
    f0txt = f", fundamental {s['f0']:g} Hz" if s["f0"] else ""
    L.append("Operating point" + f0txt)
    if s.get("temp_map"):
        tm = s["temp_map"]
        L.append(f"Copper at the board temperature (electro-thermal): resistivity per voxel, {tm['t_min_c']:.1f} .. "
                 f"{tm['t_max_c']:.1f} degC, from {tm.get('source', '')}")
    elif s.get("rho_cu"):
        L.append(f"Copper at {s.get('copper_temp_c', 20.0):g} degC (resistivity {s['rho_cu']:.4g} ohm*m)")
    e = s.get("envelope")
    if e:
        L.append(f"Whole record: {e['n_periods']} switching periods, {e['record_ms']:.4g} ms; the losses, rms values "
                 f"and J rms below are the AVERAGE over the record, the peaks those of the crest period "
                 f"(t = {e['crest_t_ms']:.4g} ms)")
    L.append(f"Copper loss       {s['copper_loss_W'] * 1e3:10.3f} mW" + ("  (average over the record)" if e else ""))
    if e:
        L.append(f"Copper loss crest {e['copper_loss_max_W'] * 1e3:10.3f} mW  (period at t = {e['copper_loss_max_t_ms']:.4g} ms: "
                 f"{e['crest_to_avg']:.3g} x the average; every period in envelope_loss.csv)")
        L.append(f"Max J rms, crest period {e['J_rms_crest_max_A_per_mm2']:8.3f} A/mm2")
        if e.get("coherence_min", 1.0) < 0.99:
            sh = e.get("incoherent_share")
            if sh is None:
                L.append(f"WARNING: the terminal currents change their ratio over the envelope (coherence "
                         f"{e['coherence_min']:.3f} at harmonic {e['coherence_worst_k']}): the loss is approximate.")
            else:
                L.append(("WARNING: " if sh > 0.02 else "Note: ")
                         + f"the terminal currents change their ratio over the envelope (lowest coherence "
                         f"{e['coherence_min']:.3f} at harmonic {e['coherence_worst_k']}). Weighted by the loss of each "
                         f"harmonic, the part left out is about {e['incoherent_loss_W'] * 1e3:.3g} mW "
                         f"({100 * sh:.2g} % of the loss)" + (": the loss is approximate." if sh > 0.02 else ": negligible."))
    L.append(f"Component loss    {s['component_loss_W'] * 1e3:10.3f} mW"
             + (f"  (each part's ESR x its current; the component blocks dissipate "
                f"{s['component_block_loss_W'] * 1e3:.3f} mW in the solve)"
                if s.get("component_block_loss_W") and abs(s["component_block_loss_W"] - s["component_loss_W"])
                > 0.01 * s["component_loss_W"] else ""))
    L.append(f"Power fed in      {s['input_power_W'] * 1e3:10.3f} mW   (check: = copper + components)")
    om = s.get("omitted_harmonics")
    if om:
        tot = s["copper_loss_W"] + s["component_loss_W"]
        ins = om.get("copper_inside_W", om["copper_W"]) + om.get("components_inside_W", om["components_W"])
        abv = om.get("copper_above_W", 0.0) + om.get("components_above_W", 0.0)
        L.append(f"Harmonics not solved: {om['n']} ({om['f_min'] / 1e3:.4g} kHz .. {om['f_max'] / 1e6:.4g} MHz), not in "
                 f"the losses above. Estimated from the loss per A^2 of the solved harmonics: "
                 f"{ins * 1e3:.3g} mW between the solved ones"
                 + (f" + {abv * 1e3:.3g} mW above the highest solved ({om['f_solved_max'] / 1e6:.4g} MHz; rough)"
                    if om.get("n_above") else "")
                 + f" = {100 * (ins + abv) / tot if tot > 0 else 0:.2g} % of the loss.")
    L.append(f"Max J rms         {s['J_rms_max_A_per_mm2']:10.3f} A/mm2 at ({s['J_rms_max_at_mm'][0]:.2f}, "
             f"{s['J_rms_max_at_mm'][1]:.2f}) mm  (board copper: not in via barrels or terminal pads / pins)")
    if s.get("J_peak_max_A_per_mm2") is not None:
        L.append(f"Max J peak        {s['J_peak_max_A_per_mm2']:10.3f} A/mm2")
        L.append(f"Max |V| (peak)    {s['V_peak_max_mV']:10.3f} mV  (copper, relative to the 0 V reference: includes "
                 f"the voltage across capacitors)")
        L.append(f"Max copper drop   {s['Vdrop_peak_max_mV']:10.3f} mV peak, {s['Vdrop_rms_max_mV']:.3f} mV rms  "
                 f"(inside each net, from its terminal: " +
                 ", ".join(f"{k} from {v}" for k, v in s["Vdrop_anchor"].items()) + ")")
    if s.get("J_rms_max_barrel_A_per_mm2") is not None:
        L.append(f"Max J rms in a via barrel {s['J_rms_max_barrel_A_per_mm2']:8.3f} A/mm2 at "
                 f"({s['J_rms_max_barrel_at_mm'][0]:.2f}, {s['J_rms_max_barrel_at_mm'][1]:.2f}) mm  (in the plating; "
                 f"ParaView field J_rms_real_A_per_mm2)")
    L.append("")
    blk = all("components_block_W" in r for r in s["harmonics"])
    L.append("Per harmonic:      f (Hz)   copper mW  components mW" + ("  (in the blocks)" if blk else "")
             + "   fed in mW  balance  solver passes")
    for r in s["harmonics"]:
        L.append(f"  {'DC' if r['dc'] else r['k'] or '':>4} {r['f']:14.6g} {r['copper_W'] * 1e3:11.4f} {r['components_W'] * 1e3:14.4f}"
                 + (f" {r['components_block_W'] * 1e3:16.4f}" if blk else "")
                 + f" {r['input_W'] * 1e3:11.4f} {100 * r['balance']:7.3f} % {r['n_sys_eval']:6d}{'' if r['ok'] else '  NOT CONVERGED'}"
                 f"{'  (ill-conditioned matrix; converged - trust it if the balance is ~0 %)' if r.get('cond_warn') else ''}")
    L.append("")
    L.append("Copper loss by net:   " + ", ".join(f"{k}: {v * 1e3:.3f} mW" for k, v in s["loss_by_net_W"].items()))
    L.append("Copper loss by layer: " + ", ".join(f"L{k}: {v * 1e3:.3f} mW" for k, v in s["loss_by_layer_W"].items()
                                                 if k > 0)
             + "".join(f", via columns between layers: {v * 1e3:.3f} mW" for k, v in s["loss_by_layer_W"].items()
                       if k == 0))
    lm = s.get("loss_maps") or {}
    if "error" in lm:
        L.append(f"Loss maps not written: {lm['error']}")
    elif lm:
        L.append("Loss maps: loss_map_layers.png (per layer, mW/mm2), loss_profile.png (mW per mm along the "
                 "current path); numbers in loss_by_layer.csv, loss_map_layers.csv, loss_profile.csv")
    if s["components"]:
        L.append("")
        L.append("Component     I rms (A)   I peak (A)  % of mean   loss (mW)")
        for r in s["components"]:
            pk = "" if r["peak_A"] is None else f"{r['peak_A']:10.4f}"
            L.append(f"  {r['name']:10s} {r['rms_A']:10.4f} {pk:>12s} {100 * r['share_of_mean']:9.1f} {r['loss_W'] * 1e3:11.4f}")
    for t in s.get("component_curves") or []:
        L.append("")
        L.append(f"Capacitor curves {t['part']}: {', '.join(t['names'])}; DC bias {t['dc_bias']:g} V, {t['temp_c']:g} degC"
                 + (f"; self-resonance {t['srf'] / 1e6:.4g} MHz" if t["srf"] else ""))
        L.append("        f (Hz)  ESR (mOhm)      C (nF)    ESL (nH)    X (mOhm)  |Z| (mOhm)")
        for f, r, c, l, x, z in t["rows"]:
            L.append(f"{f:14.6g} {r * 1e3:11.4f} {c * 1e9:11.2f} {l * 1e9:11.3f} {x * 1e3:11.3f} {z * 1e3:11.3f}")
        if t.get("esl_from"):
            L.append(f"  ESL is resolved from the data above {t['esl_from'] / 1e3:.4g} kHz and held below; R and X are the data's "
                     f"at every frequency.")
        L += [f"  - {n}" for n in t["notes"]]
    L.append("")
    L.append("Terminals:    V rms (mV)   I rms (A)   I peak (A)")
    for t in s["terminals"]:
        pk = "" if t.get("I_peak") is None else f"{t['I_peak']:12.4f}"
        L.append(f"  {t['name']:10s} {t['V_rms'] * 1e3:10.3f} {t['I_rms']:11.4f} {pk}")
        for p in t.get("pins", []):
            pk = "" if p["peak_A"] is None else f"{p['peak_A']:12.4f}"
            L.append(f"    pad {p['pad']:<8s} at ({p['x']:.2f}, {p['y']:.2f}) mm: {p['rms_A']:9.4f} A rms {pk} A peak, "
                     f"{100 * p['share']:.1f} % of the terminal")
    if s.get("pin_check"):
        c = s["pin_check"]
        L.append(f"  (per-pad currents from PyPEEC's face currents; pads sum to the terminal current within "
                 f"{100 * c['sum_vs_terminal']:.2g} %)")
        if any(t.get("pins") and t.get("reference") for t in s["terminals"]):
            L.append("  Pads of a REFERENCE terminal are all held at 0 V: how they share the current is solved "
                     "by the copper.")
        if any(t.get("pins") and not t.get("reference") for t in s["terminals"]):
            L.append("  Pads of a DRIVEN terminal are NOT tied together: its current is injected into the pads in "
                     "proportion to their source spot area (about equal per pad), so that split is imposed, not "
                     "solved. To solve the split, make the multi-pad terminal the reference and drive the other end.")
    if s.get("reference_check"):
        from .ref_check import lines as ref_lines
        L.append("")
        L.append("0 V references (where the current no driven terminal gives enters the copper):")
        L += ref_lines(s["reference_check"])
    if s.get("notes"):
        L.append("")
        L += [f"- {n}" for n in s["notes"]]
    return "\n".join(L) + "\n"


OP_TEMPLATE = """# Generated by PCBParasiticExtractor (operating point). Open with: paraview --script=open_in_paraview.py
# combined: rms current density over the whole waveform (and loss, rms/peak voltage, peak J);
# per copper layer below it (L1 = top). harmonics: one entry per solved frequency (time slider =
# frequency). The animation over one period has its own script: open_animation.py.
from paraview.simple import *
import os
here = @DIR@
N_CU = @NCU@
view = GetActiveViewOrCreate("RenderView")
comb = XMLUnstructuredGridReader(registrationName="combined (rms)", FileName=[os.path.join(here, "combined.vtu")])
d = Show(comb, view)
ColorBy(d, ("CELLS", "J_rms_A_per_mm2"))
for k in range(1, N_CU + 1):
    tag = " (top)" if k == 1 else (" (bottom)" if k == N_CU else "")
    th = Threshold(registrationName=f"combined L{k}{tag}", Input=comb)
    th.Scalars = ["CELLS", "layer"]
    th.LowerThreshold = k
    th.UpperThreshold = k
    th.ThresholdMethod = "Between"
    dd = Show(th, view)
    ColorBy(dd, ("CELLS", "J_rms_A_per_mm2"))
    Hide(th, view)
if @HARM@:
    hs = PVDReader(registrationName="harmonics (time = frequency)", FileName=os.path.join(here, "harmonics.pvd"))
    Hide(hs, view)
lut = GetColorTransferFunction("J_rms_A_per_mm2")
lut.ApplyPreset("Turbo", True)
rng = comb.CellData["J_rms_A_per_mm2"].GetRange()
lut.AutomaticRescaleRangeMode = "Never"
lut.RescaleTransferFunction(max(rng[1] * 1e-4, 1e-9), max(rng[1], 1e-6))
lut.MapControlPointsToLogSpace()
lut.UseLogScale = 1
d.SetScalarBarVisibility(view, True)
GetScalarBar(lut, view).Title = "J rms (A/mm2)"
GetScalarBar(lut, view).ComponentTitle = ""
view.CameraPosition = [0, 0, 1]
view.CameraFocalPoint = [0, 0, 0]
view.CameraViewUp = [0, 1, 0]
view.ResetCamera()
SetActiveSource(comb)
Render()
"""


ANIM_TEMPLATE = """# Generated by PCBParasiticExtractor: one period of the operating point, animated.
# Open with:  paraview --script=open_animation.py     then press Play (green triangle, toolbar).
# Time slider = time in microseconds. Colour = instantaneous |J| (A/mm2), the same scale in every frame.
# Pipeline browser: 'period' = whole board (from above you see the top layer); 'period L1 ... Ln' = one
# copper layer each (click the eye to switch); 'arrows' = current direction on the top layer.
# Other quantity: choose Vdrop_mV (copper voltage drop inside each net) in the colour list.
# Right: the terminal currents over the same period (solid = as solved from the kept harmonics, dashed =
# the input CSV); the dots and the vertical line follow the frame shown on the left.
# A video of both panels: File > Save Animation (.avi / .ogv, or .png frames).
from paraview.simple import *
import os
here = @DIR@
N_CU = @NCU@
J_MAX = @JMAX@
view = GetActiveViewOrCreate("RenderView")
per = PVDReader(registrationName="period", FileName=os.path.join(here, "period.pvd"))
d = Show(per, view)
ColorBy(d, ("CELLS", "J_mag_A_per_mm2"))
layers = []
for k in range(1, N_CU + 1):
    tag = " (top)" if k == 1 else (" (bottom)" if k == N_CU else "")
    th = Threshold(registrationName=f"period L{k}{tag}", Input=per)
    th.Scalars = ["CELLS", "layer"]
    th.LowerThreshold = k
    th.UpperThreshold = k
    th.ThresholdMethod = "Between"
    dd = Show(th, view)
    ColorBy(dd, ("CELLS", "J_mag_A_per_mm2"))
    Hide(th, view)
    layers.append(th)
cc = CellCenters(registrationName="cell centres (top layer)", Input=layers[0])
gl = Glyph(registrationName="arrows", Input=cc, GlyphType="Arrow")
gl.OrientationArray = ["POINTS", "J_A_per_mm2"]
gl.ScaleArray = ["POINTS", "No scale array"]
gl.GlyphMode = "Every Nth Point"
gl.Stride = 40
gl.ScaleFactor = @ARROW@
ga = Show(gl, view)
ColorBy(ga, None)
ga.AmbientColor = [0.0, 0.0, 0.0]
ga.DiffuseColor = [0.0, 0.0, 0.0]
Hide(gl, view)
Hide(cc, view)
lut = GetColorTransferFunction("J_mag_A_per_mm2")
lut.ApplyPreset("Turbo", True)
lut.AutomaticRescaleRangeMode = "Never"
lut.RescaleTransferFunction(J_MAX * 1e-3, J_MAX)
lut.MapControlPointsToLogSpace()
lut.UseLogScale = 1
d.SetScalarBarVisibility(view, True)
GetScalarBar(lut, view).Title = "|J| (A/mm2)"
GetScalarBar(lut, view).ComponentTitle = ""
vlut = GetColorTransferFunction("Vdrop_mV")
vlut.ApplyPreset("Cool to Warm", True)
vlut.AutomaticRescaleRangeMode = "Never"
vlut.RescaleTransferFunction(-@VMAX@, @VMAX@)
label = AnnotateTimeFilter(registrationName="time", Input=per)
label.Format = "t = {time:.3f} us"
Show(label, view)
scene = GetAnimationScene()
scene.UpdateAnimationUsingDataTimeSteps()
scene.PlayMode = "Snap To TimeSteps"
scene.Loop = 1
# ---- waveform chart beside the board, with a dot at the current frame
TERMS = @TERMS@
INPUTS = @INPUTS@
PALETTE = [(0.89, 0.10, 0.11), (0.22, 0.49, 0.72), (0.30, 0.69, 0.29), (0.60, 0.31, 0.64), (1.0, 0.50, 0.0),
           (0.65, 0.34, 0.16), (0.97, 0.51, 0.75), (0.4, 0.4, 0.4)]
if os.path.isfile(os.path.join(here, "waveform_curves.csv")):
    layout = GetLayout(view)
    layout.SplitHorizontal(0, 0.6)
    chart = CreateView("XYChartView")
    AssignViewToLayout(view=chart, layout=layout, hint=2)
    curves = CSVReader(registrationName="waveforms", FileName=[os.path.join(here, "waveform_curves.csv")])
    cd = Show(curves, chart)
    cd.UseIndexForXAxis = 0
    cd.XArrayName = "t_us"
    vis, col, sty, thk, lab = [], [], [], [], []
    for i, nm in enumerate(TERMS):
        c = PALETTE[i % len(PALETTE)]
        for kind, style, width, text in (("solved", "1", "2", nm), ("input", "2", "1", nm + " CSV")):
            if kind == "input" and nm not in INPUTS:
                continue
            s = f"{nm} {kind} (A)"
            vis.append(s)
            col += [s, str(c[0]), str(c[1]), str(c[2])]
            sty += [s, style]
            thk += [s, width]
            lab += [s, text]
    cd.SeriesVisibility = vis
    cd.SeriesColor = col
    cd.SeriesLineStyle = sty
    cd.SeriesLineThickness = thk
    cd.SeriesLabel = lab
    dot = PVDReader(registrationName="now", FileName=os.path.join(here, "waveform_dot.pvd"))
    dd = Show(dot, chart)
    dd.UseIndexForXAxis = 0
    dd.XArrayName = "t_us"
    dd.SeriesVisibility = list(TERMS)
    dcol, dsty, dmark, dsize, dlab = [], [], [], [], []
    for i, nm in enumerate(TERMS):
        c = PALETTE[i % len(PALETTE)]
        dcol += [nm, str(c[0]), str(c[1]), str(c[2])]
        dsty += [nm, "0"]
        dmark += [nm, "4"]
        dsize += [nm, "14"]
        dlab += [nm, "now"]
    dd.SeriesColor = dcol
    dd.SeriesLineStyle = dsty
    dd.SeriesMarkerStyle = dmark
    dd.SeriesMarkerSize = dsize
    dd.SeriesLabel = dlab
    chart.HideTimeMarker = 0
    chart.ChartTitle = "Terminal currents (into the board)"
    chart.LeftAxisTitle = "I (A)"
    chart.BottomAxisTitle = "t (us)"
    chart.LegendLocation = "TopRight"
    chart.LegendFontSize = 10
    chart.BottomAxisUseCustomRange = 1               # room on the right for the legend, off the curves
    chart.BottomAxisRangeMinimum = 0.0
    chart.BottomAxisRangeMaximum = 1.4 * @TUS@
    SetActiveView(view)

view.CameraPosition = [0, 0, 1]
view.CameraFocalPoint = [0, 0, 0]
view.CameraViewUp = [0, 1, 0]
view.ResetCamera()
SetActiveSource(per)
Render()
"""


def write_op_paraview_script(out_dir: str, harm: bool, period: bool, n_cu: int, j_max: float = 100.0,
                             v_max: float = 100.0, arrow_mm: float = 0.5, terms: list = None,
                             inputs: list = None, t_period_us: float = 1.0) -> str:
    here = repr(os.path.abspath(out_dir).replace("\\", "/"))
    s = OP_TEMPLATE.replace("@DIR@", here).replace("@NCU@", str(n_cu)).replace("@HARM@", str(bool(harm)))
    p = os.path.join(out_dir, "open_in_paraview.py")
    with open(p, "w") as fh:
        fh.write(s)
    if period:
        a = ANIM_TEMPLATE.replace("@DIR@", here).replace("@NCU@", str(n_cu)) \
            .replace("@JMAX@", f"{max(j_max, 1e-6):.6g}").replace("@VMAX@", f"{max(v_max, 1e-6):.6g}") \
            .replace("@ARROW@", f"{arrow_mm:.4g}").replace("@TERMS@", repr(list(terms or []))) \
            .replace("@INPUTS@", repr(list(inputs or []))).replace("@TUS@", f"{t_period_us:.6g}")
        with open(os.path.join(out_dir, "open_animation.py"), "w") as fh:
            fh.write(a)
    return p
