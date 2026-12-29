# PCB Parasitic Extractor

Turn the copper of a real PCB into a SPICE model of its parasitic **resistance, inductance and capacitance**,
and see how current flows in it, so that a circuit simulator (QSpice or any SPICE) can predict how the layout
itself changes ringing, losses, current sharing and conducted emissions (e.g. CISPR 25).

Input is what every CAD tool can write: **Gerber + Excellon drill + IPC-356 netlist** (KiCad, Altium,
Xpedition, OrCAD, Eagle, ...). No CAD plug-in, no proprietary format.

## What it does

```
 Gerber + drill + IPC-356                         (from any CAD tool)
        |
        v
 Import -> copper model: traces, pads, pours, vias, nets  (GUI: stackup, nets, ports, components)
        |
        +-> R, L     PyPEEC (automatic) or FastHenry deck       -> Zc.mat (+ current-density maps)
        +-> C        Gmsh mesh + Elmer                          -> capacitance matrix
        +-> SPICE    passive R-L ladders + couplings + C        -> one .sub file for QSpice
        |
        +-> Operating point: real current waveforms (CSV or built-in sine / triangle / trapezoid /
            sawtooth) -> FFT -> field solve with capacitors, resistors and inductors on the board
            -> copper loss, current density, voltage drop, current of every component and connector pin,
               ParaView maps and an animation over one period
```

* **R and L with skin effect**, mutual coupling between ports, extracted with
  [PyPEEC](https://github.com/otvam/pypeec) (runs unattended) or FastHenry2 (cross-check).
* **Capacitance** between nets with [Elmer FEM](https://www.elmerfem.org/).
* **SPICE subcircuit**: frequency-dependent R and L as passive Foster ladders (non-negative fit, verified),
  mutual R and L, capacitances; plain R/L/C/E/F/V elements that run in every SPICE.
* **Operating point** from current waveforms: losses per net and per layer, current through every
  capacitor and every parallel connector pin, voltage drop maps, spectrum viewer to choose the harmonics.
* **ParaView** views prepared automatically (per-layer maps, animation with the waveform beside it).

## Videos

* [Demo on a real board](https://youtu.be/go32lScRe7c) (13 min): a 12 V to 5 V, 2 A buck converter laid out in KiCad
  and simulated in QSpice. Import, ports and capacitors, R/L/C extraction, copper losses at the operating point,
  ParaView maps, the PDF report, and the converter simulated on the SPICE model of its board.
* [What's new in 1.0.12](https://youtu.be/af19C5kO-yI) (6 min): parts placed from the netlist, loop inductances,
  copper capacitance, the board-ready QSpice schematic, the CISPR 25 conducted-emission test (51 dB of margin in
  the schematic, 3 dB on its board), Compare and parameter sweeps, LTspice and KiCad/ngspice, boards with blind
  and buried vias.

## Install

Windows is the development platform (Python 3.12 or newer; developed on 3.14).

```
git clone https://github.com/<your-account>/PCBParasiticExtractor.git
cd PCBParasiticExtractor
pip install -r requirements.txt
python main.py
```

External programs, all free; only the ones for the features you use are needed:

| Program | For | Needed? |
|---|---|---|
| PyPEEC (installed by `requirements.txt`) | R, L, operating point | yes |
| Elmer FEM 9.0 | capacitance | only for C |
| Gmsh (Python package included) | mesh for Elmer | the `.exe` only to look at the mesh |
| FastHenry2 (FastFieldSolvers) | R, L cross-check | optional |
| ParaView 5.10+ | current-density and voltage maps | optional |
| QSpice | simulating the model | to use the result |

## Documentation

[USER_GUIDE.md](USER_GUIDE.md): from first import to a working QSpice model, every setting explained, recipes
(gate-drive loop, capacitor bank on a plane, trace over a plane), how to check the numbers, troubleshooting
and what the model does not include.

## Status

Research tool, in active development. R/L/C extraction to SPICE is validated end to end on a two-layer board
(analytic references, FastHenry/PyPEEC cross-checks); R/L and the operating point also on a four-layer
capacitor-bank board, against an independent FEM model. Large multi-layer exports import correctly but have
seen less extraction testing. See section 10 of the
user guide for the limits of the model.

## License

[MIT](LICENSE)
