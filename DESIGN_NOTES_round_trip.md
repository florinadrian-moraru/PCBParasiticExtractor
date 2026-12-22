# Design notes: port model of the operating-point copper (item 11) and the QSpice round trip (item 8)

Status (2026-12-22): item 11 implemented as *SPICE > Board Model for QSpice* (app/board_model.py,
pypeec_gen.build_case(board=...)), with the user's choice of one port per bank (default) or per capacitor;
Foster + E/F mutual helpers (no state-space writer yet). Item 8 (netlist rewriting, automatic loop) still
design only; the user wires the subcircuit into the schematic by hand.

## What exists already

* **Ports mode** (`pypeec_gen.build_case(mode="ports")`): edge ports clicked by hand, one voltage excitation
  per port and frequency, `impedance_matrices()` -> `Zc.mat` -> `spice_gen.build_spice_subcircuit()`.
  That gives a Foster R-L ladder per port plus replica ladders (E/F sources) for every mutual term.
* **Operating-point mode**: terminals from pads (IC9, IC29, REF), the 24 capacitors as anisotropic blocks
  in the mesh, one current-driven solve per harmonic.

The two do not meet: the OP geometry (pads, part blocks, leads, the temperature map) cannot be exported
as a circuit, and the OP currents come from a QSpice run that did not see the board.

## Item 11: port model of the OP copper

**Ports.** One terminal per pad the OP uses: the drive terminals, the reference, and both pads of every
part block. The part blocks are taken OUT of the mesh, so the model is copper only and QSpice keeps its own
capacitor models (ESR, ESL, C(V)). On this board that is 3 + 2 × 24 = 51 terminals -> 50 ports.

**Solve cost.** Every port needs its own excitation per frequency. The full matrix is 50 solves per
frequency. With 12 frequencies (DC .. 6 MHz, log spaced) that is 600 solves. The settled OP run did
31 solves in 46 min on this grid, so the full matrix takes about 15 h. That is too long for routine use.

**Reduction options, best first:**
1. *Bank ports.* Tie the pads of a bank (12 caps on top, 12 at the bottom) to one node per side of the
   bank: 3 + 2 × 2 = 7 terminals -> 6 ports -> 72 solves, about 1.8 h. Loses the sharing between the
   capacitors of one bank, which is the thing the OP run is good at. Fine for the converter's dynamics
   (loop inductance, resonance with the bank); not for the per-capacitor loss.
2. *Per-capacitor ports, coarse grid.* 50 ports on a 0.66 mm grid (about 8× fewer unknowns, 4-5× faster
   per solve): about 3-4 h. The grid study showed the R error at 0.66 mm x1 through the thickness is
   tens of % at MHz, so this is a topology model, not a loss model.
3. *Symmetry.* None usable here: the two banks are not mirror images.

**Circuit.** 50 ports with all mutuals is 1225 replica ladders, too big for the E/F-source form. For more
than about 8 ports write a state-space model instead: vector fitting of Y(s) (common poles, 8-12 of
them), passivity checked on the fitted Y(jw) (eigenvalues of Re Y >= 0) and enforced by perturbing the
residues if needed, realized as a netlist of R, C and G (VCCS) elements. That is portable to every SPICE,
QSpice included, and scales as (ports × poles) nodes instead of ports².

**Temperature.** The port model can use the temp_map (resistivity per voxel) like the OP run, so the
exported R is the hot board's.

## Item 8: QSpice round trip

1. Export the port model of the OP copper (item 11) as `board_<run>.lib` with pin names equal to the
   OP terminal labels and pad names (`IC9`, `IC29`, `REF`, `C1_1`, `C1_2`, ...).
2. Write a copy of the user's QSpice netlist (`.net`/`.cir`, never the `.qsch`) where the nodes the board
   joins are split: every capacitor pin and the two drive points get their own node and the subcircuit
   is inserted between them. The mapping comes from the IPC-356 netlist (refdes -> app part, already done
   for the thermal: `C1` = `C1133`, ...) and from the user's QSpice designators, which must match the board
   designators or be mapped once in a table.
3. Run that copy (QSpice CLI, at most 16 at once). Read the `.qraw` (`app/qraw.py`) and take the
   currents at the drive pins and every capacitor (sign from the netlist, already done).
4. Feed them to a new OP run: the capacitor currents are no longer an assumption of the copper solve but
   its result, so the OP can be driven at the drive terminals only and the capacitors' current sharing
   is checked against the QSpice one: if they agree within a few %, the round trip has converged.

**Where it pays.** Only if the board changes the converter's waveforms: the loop inductance and the
resonances of the banks with it (a KC355 on its own has |Z| at a minimum near 2.75 MHz, its
self-resonance; the board's loop inductance adds to its ESL and moves that down). At 125 kHz switching with ~1.3 µF per capacitor, the board's nH change the
fundamental current by well under 1 %; the harmonics near the resonance can move by tens of %. In the settled run the harmonics from
1.5 MHz up carry about 3 % of the copper loss.

**Effort.** Item 11 with bank ports + Foster/E-F (existing code): about 1 day. Vector fitting +
state-space netlist for many ports: 2-3 days, plus tests against the Foster form on a small case.
Item 8 netlist rewriting + designator mapping + loop: 2 days, more if the QSpice schematic uses
hierarchical blocks for the capacitor banks.

**Decision needed:** bank ports (fast, dynamics only) or per-capacitor ports (slow, needs the
state-space writer)? And: does the QSpice schematic name its capacitors like the board (C1133 ...), or
does it use its own names (C1, C29, ... as the CSV did)?
