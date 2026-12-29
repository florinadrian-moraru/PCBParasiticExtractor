# PCB Parasitic Extractor — User Guide

Turn the copper of a real PCB into a SPICE model of its parasitic **resistance, inductance and capacitance**,
so that a circuit simulator (QSpice) can predict how the layout itself changes ringing, losses and conducted
emissions (e.g. CISPR 25).

This guide assumes you have never used a field solver. Read section 1–3 once, then use the rest as a reference.

---

## Contents

1. [What the program does](#1-what-the-program-does)
2. [Installing and the four external tools](#2-installing-and-the-four-external-tools)
3. [Quick start: from Gerbers to a SPICE file](#3-quick-start-from-gerbers-to-a-spice-file)
   - 3a The project folder: where every result goes
4. [Ideas you need (plain-language)](#4-ideas-you-need-plain-language)
5. [The window](#5-the-window)
   - 5.1 The menus
6. [Step by step, with every setting explained](#6-step-by-step-with-every-setting-explained)
   - 6.1 Import the fabrication files (and the layer-mapping dialog)
   - 6.2 Net names: netlist and pours
   - 6.3 Board stackup
   - 6.4 Ports — the most important decision
   - 6.5 Extract R and L with PyPEEC (automatic, default): every setting
   - 6.5a Current density and voltage drop in ParaView
   - 6.5b PyPEEC or FastHenry? When to use which
   - 6.5d Operating point: losses, current density and voltage drop from current waveforms
   - 6.5e Board temperature from the losses (Elmer); part bodies; electro-thermal loop
   - 6.5f Run queue: several runs one after the other
   - 6.5c Extract R and L with FastHenry (manual cross-check): every setting
   - 6.6 Run FastHenry
   - 6.7 Extract C (Elmer)
   - 6.8 Generate the SPICE subcircuit: every setting
   - 6.9 Use the subcircuit in QSpice
   - 6.10 Board model for QSpice: the operating point's copper as a subcircuit
   - 6.10a Loop inductances: hot loop, gate loops, common-source inductance
   - 6.10b Copper capacitance: the board model up to about 200 MHz
   - 6.11 Board-ready QSpice schematic: the circuit on the board model, written for you
   - 6.12 Conducted emissions (CISPR 25): LISN, EMI receiver and limits
   - 6.13 Compare two runs
   - 6.14 Parameter sweeps: copper, dielectric, parts left out, copper temperature
   - 6.15 LTspice and ngspice: waveform files and board model symbols
   - 6.16 Boards with more than two layers: blind and buried vias
7. [Recipes](#7-recipes)
8. [Checking that the numbers make sense](#8-checking-that-the-numbers-make-sense)
9. [Troubleshooting](#9-troubleshooting)
10. [What the model does not include](#10-what-the-model-does-not-include)
11. [Files, tools and where things are saved](#11-files-tools-and-where-things-are-saved)
12. [Glossary](#12-glossary)

---

## 1. What the program does

```
 Gerber + drill + IPC-356 netlist          (from any CAD tool)
            |
            v
   Import  ->  a model of the copper: traces, pads, pours, vias, nets
            |
            +--> Extract R, L  ->  PyPEEC (runs by itself)                    ->  Zc.mat  (+ maps for ParaView)
            |                     or FastHenry deck (.inp) -> you run FastHenry ->  Zc.mat
            |                     (frequency-dependent resistance and inductance, with skin effect)
            |
            +--> Extract C     ->  Gmsh mesh + Elmer case  -> Run Elmer       ->  cmatrix.txt
            |                     (capacitance between nets)
            v
   SPICE > Generate SPICE subcircuit  ->  one .sub file  ->  .include it in your QSpice schematic
```

What you get is a **subcircuit with two pins per port**. Each port is a piece of copper (a trace, a stretch of
plane). The subcircuit behaves like that copper: it has resistance that rises with frequency (skin effect),
inductance, magnetic coupling to the other ports and capacitance between the nets.

**Why not just estimate it by hand?** For a single straight trace over a plane a formula is fine (see §7.3).
Real layouts have planes with cut-outs, vias, several nets running side by side and return currents that
choose their own path. The field solvers find the current distribution; the program packages the result.

---

## 2. Installing and the four external tools

**With the installer (Windows):** install 64-bit Python 3.11 or newer (python.org), Elmer and ParaView, then
run `PCBParasiticExtractor-<version>-Setup.exe` from the GitHub releases page. No administrator rights are
needed: it installs in `%LOCALAPPDATA%\Programs\PCBParasiticExtractor`, makes a private Python environment
(`.venv`, a few minutes, needs the internet) and puts an icon on the desktop and in the Start menu. It
warns when Elmer or ParaView is missing; the rest of the application works without them.
*Help > Check for Updates* compares this copy with the latest GitHub release and offers to download
and run the new installer (projects and results are not touched). To repair the Python environment, run
`installer\setup_env.ps1` in the install folder again.

To make a release: raise `__version__` in `app/version.py`, write the PDF of this guide again
(`python tools/guide_pdf.py`, needs `pypdf`), commit, tag `v<version>` and push the tag; the GitHub workflow
`.github/workflows/release.yml` builds the installer and attaches it and `USER_GUIDE.pdf` to the release.
*Help > User Guide* opens the PDF (this guide laid out for reading and printing, with bookmarks and a contents
page with links).

**From the source:** Python 3.12+ (developed on 3.14) and these packages (`requirements.txt`):

```
pip install -r requirements.txt     # gerbonara shapely PySide6 gmsh numpy scipy pypeec psutil
python main.py            # starts the application
```

External programs (Windows paths as used during development):

| Tool | Used for | Needed? | Where the app looks |
|---|---|---|---|
| **PyPEEC** (Python package, installed by `requirements.txt`) | R and L (default) | Yes, for R/L | nothing to set |
| **FastHenry2** (FastFieldSolvers GUI edition, free) | R and L (cross-check, high-frequency resistance) | Optional | *Extract > FastHenry > Set FastHenry Executable Path…* |
| **Elmer FEM 9.0** (ElmerGrid + ElmerSolver) | capacitance | Only for C | *Extract > Set Elmer Bin Directory…* (the folder containing `ElmerGrid.exe`) |
| **Gmsh** | meshing for Elmer | Included as a Python package. The `.exe` is only for looking at the mesh | *Extract > Set Gmsh Executable Path…* |
| **QSpice** | simulating the result | Yes, to use the model | — |
| **ParaView** (5.10 or newer; developed with 6.0, free) | looking at current density and voltage maps | Optional | found under `C:\Program Files\ParaView*` by itself, or *Extract > Set ParaView Executable Path…* |

The paths are remembered between sessions.

> FastHenry2 has **no batch mode**: it opens a window and you press *Run* yourself (§6.6). This is a
> limitation of that program, not of this application. PyPEEC has no such step: it runs unattended.

---

## 3. Quick start: from Gerbers to a SPICE file

The minimum for a first result (a few minutes of work, ~5 minutes of computing):

1. **File > Import Fab Outputs Folder…** — pick the folder with the Gerber, drill and (optionally) IPC-356 files.
   If the program cannot tell which file is which layer it opens the layer-mapping dialog (§6.1).
   Then **File > New Project…** — the folder where every result of this board will go (§3a). Next time,
   **File > Open Project…** brings back the board and everything you set up.
2. **File > Import / Reload IPC-356 Netlist…** if your Gerbers carry no net names (Altium, Xpedition and most
   non-KiCad tools do not write them).
3. **Edit > Board Stackup…** — enter the copper and dielectric thicknesses (§6.3). *Do this before extracting.*
4. Click pours on the canvas and give them a net (§6.2).
5. Choose **Define edge port** (left panel) and click **two points** on the *same net* for every piece of
   copper you want a model of. Name each port. (§6.4)
6. **Extract > Extract R, L with PyPEEC (automatic)…** — keep the suggested settings, read the review text,
   press *Run extraction*, give the run a name. A progress window follows the solver; at the end `Zc.mat` is
   in `RL_PyPEEC\<run>` and a table of R and L is shown. (§6.5)
7. *(Optional, when high-frequency resistance matters — §6.5b)* **Extract > FastHenry (manual cross-check)** —
   generate the deck and run FastHenry, which writes another `Zc.mat` next to the deck. (§6.5c, §6.6)
8. *(Optional, for capacitance)* Choose **Define point port** and click one pad on each net that matters;
   **Extract > Generate Elmer Case (C)…**, then **Extract > Run Elmer (Convert + Solve)**.
9. **SPICE > Generate SPICE Subcircuit (R+L+C)…** — select `Zc.mat`, the Elmer case folder (`C_Elmer\<run>`),
   the output file (offered in the project's `SPICE` folder), a subcircuit name; accept the defaults for the
   two questions.
10. In QSpice: `.include` the file and wire each port as a series element (§6.9).

### 3a. The project folder: where every result goes

All results of a board live in **one project folder** with a fixed folder per kind of analysis. Create it
with *File > New Project…* (after importing the Gerbers, or before your first analysis: the program asks
when a project is needed), open it later with *File > Open Project…*, save with *File > Save Project*
(Ctrl+S; it is also saved at every new run). *File > Show Project Folder* opens it in Explorer.

```
<board>\
  project.json        the board: Gerber folder, layer mapping, netlist, stackup, ports, pour nets,
                      components, current terminals (the geometry is read again from the Gerbers)
  README.txt          this layout, for anyone who opens the folder
  RL_PyPEEC\<run>\     R, L with PyPEEC: case.json, result.json, Zc.mat, fields\ (ParaView)
  RL_FastHenry\<run>\  FastHenry deck <run>.inp and its Zc.mat
  C_Elmer\<run>\       capacitance: board.msh, case.sif, cmatrix.txt, cmatrix_labeled.txt
  Losses\<run>\        operating point: case.json, solution.pkl.gz, waveform, run.log,
                      Results\ (op_report.txt, loss maps, combined.vtu, animation)
  Thermal\<loss run>__<case>\   board temperature: config.json, run.log, Elmer\ (solver files),
                      Results\ (thermal_report.txt, maps, thermal_grid.vtr, open_in_paraview.py)
  SPICE\               subcircuits (.sub)
  EMI\<run>\           conducted emissions: testbench.cir (the circuit with the LISNs), testbench.qraw,
                      emi.txt, emi_spectrum.png / .csv, emi_limits.json, config.json, run.log
  Compare\<A>_vs_<B>\  comparison of two runs: compare.txt, compare.csv, compare.png, compare.json
  Sweeps\<name>\      parameter sweep: sweep.json (its runs, in Losses\ or SPICE\), sweep.txt, .csv, .png
  Reports\             PDF reports: <run>.pdf and the files they are made of (<run>_files\)
```

Every analysis asks only for a **run name** (a sensible one is suggested, e.g. `TC_to_TR_55C` for an
operating point of net TC_to_TR with copper at 55 °C). A name already used is refused: **runs are never
overwritten**. A thermal case is named after the loss run it was computed from (`TC_to_TR_55C__still_air`),
and its `config.json` records that run, so the report of a loss run finds all its thermal cases.

Results made before projects existed (an operating-point folder with `op\` and `thermal_<case>\` inside)
are still read everywhere: reports, thermal runs, ParaView, *Remake animation*. A thermal case computed from
such a run is written inside it, as before.

---

## 4. Ideas you need (plain-language)

**Net.** All copper that is electrically the same node (a trace, its pads, the vias on it, the pour it joins).

**Parasitic R, L, C.** Every piece of copper has resistance (R), and a current loop has inductance (L).
Two conductors near each other have capacitance (C). None of them is on your schematic, all of them matter
when currents change fast.

**Partial inductance and ports.** The inductance of a *loop* is what you measure, but a loop is made of a go
path and a return path. The program models each stretch of copper as a **port**: a two-terminal series
element with its own resistance and *partial* inductance, plus **mutual** inductance to every other port.
When you connect the ports the way the copper is connected (go trace in series with return plane), the
mutual terms reproduce the loop. This is why the *return path must be a port too* (§6.4).

**Frequency dependence.** At DC current uses the whole copper cross-section. As frequency rises current
crowds into a thin skin (depth δ ≈ 66 µm/√f[MHz] in copper: 6.6 µm at 100 MHz) and toward the nearest return
conductor. Resistance goes **up** and inductance goes **down** with frequency. The program computes this over
a frequency sweep; the SPICE model reproduces it.

**Filaments (nhinc, nwinc).** FastHenry cuts each conductor into thin parallel filaments so that current can
crowd toward the surface. More filaments = better at high frequency, slower.

**Mesh cell.** A plane is a grid of nodes joined by small resistor-inductor pieces. The *cell* is the node
spacing. Finer cells resolve where current flows, cost roughly the square of the cell count in time.

**Contact patch.** A via or pad is a *patch* of nodes tied together, not a single point. A single point
contact has a resistance that keeps growing as the mesh is refined (a mathematical artefact); a patch converges.

**Foster ladder / fit.** The SPICE model cannot store a table of R(f), L(f). The program fits it with a
ladder `R0 + L∞ + Σ(Rk‖Lk)` — passive and valid in any SPICE. It reports the fit error.

---

## 5. The window

![Main window with the buck example loaded; the switch-node net is selected in the net list and highlighted on the board](docs/images/main_window.png)

*The buck example (12 V to 5 V, 2 A, 100 kHz, two-layer board from KiCad) right after import: Gerbers, drill
files and the IPC-356 netlist. The switch node `Net-(J3-Pin_2)` is selected in the net list, so it is
highlighted on the board.*

* **Mode**:
  * *Select / inspect*: click a feature to see its net and uid on the right.
  * *Define point port*: one click makes a point port (for capacitance).
  * *Define edge port*: two clicks make an edge port (for R and L).
  * *Place component*: click its two pads; capacitor, resistor or inductor ([§6.5d](#65d-operating-point-losses-current-density-and-voltage-drop-from-current-waveforms)).
  * *Place current terminal*: click a pad where a current enters or leaves the board ([§6.5d](#65d-operating-point-losses-current-density-and-voltage-drop-from-current-waveforms)).
* **Layers**: tick to show or hide a layer; selecting a row brings that layer to the front.
* **Nets**: click a net to highlight it.
* **Nets from copper connectivity**: for boards without a netlist ([§6.2](#62-net-names-netlist-and-pours)).
* **Assign net to selection**: give the selected pour (or any feature) a net ([§6.2](#62-net-names-netlist-and-pours)).
* **Tabs on the right**:
  * *Selection*: what you clicked.
  * *Ports*: every port with its net, kind and coordinates, and *Remove selected port*.
  * *Operating point*: the placed parts and current terminals.
* **Status bar, bottom right**: the cursor position in board coordinates (mm, as in the Gerber files) and
  what is under the cursor: pad, track with its width, zone, or via with its drill, plus the layer and the
  net. The number of decimals follows the zoom (one screen pixel). While placing a component or an edge port,
  after the first click it also shows the distance from the first point (dX, dY, d).

### 5.1 The menus

![File menu](docs/images/menu_file.png)

**File**: the project folder that holds every result of a board ([§3a](#3a-the-project-folder-where-every-result-goes)), the import of the fabrication files and the layer mapping ([§6.1](#61-import-the-fabrication-files)), the IPC-356 netlist ([§6.2](#62-net-names-netlist-and-pours)), and annotations (stackup, ports, pour nets, parts and terminals) saved to or loaded from a `.json`.

![Edit menu](docs/images/menu_edit.png)

**Edit**: the board stackup ([§6.3](#63-board-stackup)). *Name Components by Their Board Designators* renames placed parts to the designators in the IPC-356 netlist (C1 → the board's C1133), so the schematic can use the same names. *Place Parts and Terminals from the Layout* places the power path's capacitors and resistors and the terminals of its inductors, transistors and connectors in one go, with the values from the KiCad board ([§6.5d](#65d-operating-point-losses-current-density-and-voltage-drop-from-current-waveforms)).

![Extract menu with the FastHenry submenu](docs/images/menu_extract_fasthenry.png)

**Extract**, top to bottom:
- R and L with PyPEEC ([§6.5](#65-extract-r-and-l-with-pypeec-automatic-default-every-setting)), and the current density in ParaView ([§6.5a](#65a-current-density-and-voltage-drop-in-paraview));
- the operating point from current waveforms: losses, current density and voltage drop ([§6.5d](#65d-operating-point-losses-current-density-and-voltage-drop-from-current-waveforms)), with *Resume an Interrupted Extraction*, the animation and the PDF report;
- the board temperature from the losses (Elmer) and the electro-thermal loop ([§6.5e](#65e-board-temperature-from-the-losses-elmer));
- the run queue ([§6.5f](#65f-run-queue-several-runs-one-after-the-other));
- *Parameter Sweep* and its summary: an operating point or a board model once per value of one parameter ([§6.14](#614-parameter-sweeps-copper-dielectric-parts-left-out-copper-temperature));
- *Compare Two Runs*: two runs of the same kind side by side ([§6.13](#613-compare-two-runs));
- FastHenry, the manual cross-check ([§6.5c](#65c-extract-r-and-l-with-fasthenry-manual-cross-check-every-setting), [§6.6](#66-run-fasthenry));
- capacitance with Elmer ([§6.7](#67-extract-c-elmer)).

![SPICE menu](docs/images/menu_spice.png)

**SPICE**: the R+L+C subcircuit between your ports ([§6.8](#68-generate-the-spice-subcircuit-every-setting), [§6.9](#69-use-the-subcircuit-in-qspice)), and the board model with pins at the parts and terminals of the operating point ([§6.10](#610-board-model-for-qspice-the-operating-points-copper-as-a-subcircuit)) with its loop inductances: hot loop, gate loops, common-source inductance ([§6.10a](#610a-loop-inductances-hot-loop-gate-loops-common-source-inductance)) and the copper's capacitance between its pins ([§6.10b](#610b-copper-capacitance-the-board-model-up-to-about-200-mhz)), and the board-ready copy of the circuit's QSpice schematic with that model in it ([§6.11](#611-board-ready-qspice-schematic-the-circuit-on-the-board-model-written-for-you)). The CISPR 25 conducted emission test of a QSpice circuit: LISNs, the transient run and an EMI receiver against the limits ([§6.12](#612-conducted-emissions-cispr-25-lisn-emi-receiver-and-limits)).

![Help menu](docs/images/menu_help.png)

**Help**: this guide, *Check for Updates* (new releases on GitHub, [§2](#2-installing-and-the-four-external-tools)) and the version.

---

## 6. Step by step, with every setting explained

### 6.1 Import the fabrication files

**File > Import Fab Outputs Folder (Gerbers + Excellon)…**

The program needs only three kinds of file: the **copper layers**, the **drill files** (they give the vias),
and, if you have it, the **IPC-D-356 netlist** (it gives the net names). Silkscreen, solder mask, paste and
outline are recognised and ignored.

**How each file is identified** (strongest evidence first):

1. The Gerber X2 attribute inside the file (`%TF.FileFunction,Copper,L2,Inr*%`) — modern KiCad, Altium,
   Xpedition and most tools write it.
2. The naming convention of the CAD tool, for these families: **Altium/Protel** (`.GTL .GBL .G1 .GP1 .GKO .GM1`),
   **KiCad**, **Siemens/Mentor Xpedition** (`…Top.gdo`, `…Bottom.gdo`, `…L2.gdo`, `….ncd` drills; `…l1t`,
   `…l2` … `…l6b`: the layer number, with `t` and `b` on the two outer layers), **Eagle**
   (`.cmp .sol`), **OrCAD** (`.top .bot`), **gEDA, DipTrace, Target**, **Allegro** (`.art`), **PADS** (`.pho`),
   **Zuken**.
3. Words in the file name (top, bottom, L3, inner2, drill, PTH…).
4. The **content** decides Gerber / drill / netlist, never the extension (Altium calls its drill file `.TXT`).

If a file is still undecided the **layer-mapping dialog** opens:

| Column | Meaning |
|---|---|
| File | file name |
| Content | Gerber / Excellon drill / IPC-356 netlist / other (from the file itself) |
| Why | the evidence used |
| Use as | your choice: top copper, bottom copper, inner copper 1…12, drill plated / non-plated / unknown, netlist, ignore |
| Holes join | drill files only: the copper layers its holes connect (L1 = top). *As the file says* (the default), *all layers (through)*, or a layer pair such as *L1 - L2* for blind and buried vias ([§6.16](#616-boards-with-more-than-two-layers-blind-and-buried-vias)) |

*Import* is enabled only when every file has a role and there is at least one copper layer.
**File > Check / Edit Layer Mapping of the Imported Folder…** reopens it at any time.

**Inner layers** are numbered from the top down: *inner copper 1* is the layer below the top copper. When the
order was only guessed from names (Altium `G1`, `GP1`…) **check it**: the program cannot know how your CAD tool
interleaves signal and plane layers.

The IPC-356 file found in the folder is applied automatically. Hidden sub-folders (`.git`, `.history`…)
are skipped.

What the import also handles (reported as info rows in the layer-mapping view):

* **Clear polarity.** Altium (and other tools) cut the clearances out of a pour with *clear* shapes
  (`%LPC*%`): a clear shape removes the copper drawn **before** it on that layer. The import applies them
  in file order ("clear (%LPC) shapes subtracted …"). Without this an Altium inner layer looks like one
  solid plane.
* **Plated slots and routed holes** (connector pins, press-fit) become a chain of overlapping plated holes
  of the slot width along the slot ("N plated slot(s) …"). Rout paths without the plated flag (the board
  outline rout) are ignored.

### 6.2 Net names: netlist and pours

* **Pads, traces and vias get their net** from the Gerber X2 attribute (KiCad) or from the IPC-356 netlist.
* **Pours (filled zones) never carry a net in a Gerber file.** The program tries to match a pour to the
  netlist records inside it; if it is ambiguous the pour stays unnamed. Click it in *Select* mode, type or
  choose the net in *Assign net to selection*, press the button.
* **A pour split into many pieces.** Some CAD tools (confirmed on a real Xpedition/Mentor export) write one
  copper pour as dozens or hundreds of separate Gerber pieces instead of one shape with holes — you'll see
  this as a plane that looks made of thin stripes. Each piece only gets a net directly if a netlist point
  falls inside it, so a fair number can come up blank; the import then spreads an already-found net to every
  piece **on the same layer** that physically touches it (reported in the status message, e.g. "gave 95 pour
  piece(s) with no matched net the net of a touching piece"). It deliberately leaves a group alone if it
  touches more than one already-known net — real data can have a lot of near-touching different nets, and a
  wrong guess there would be worse than an unnamed pour — so some pieces can still need a manual
  *Assign net to selection* afterward.
* **Pads with no net ("N/C").** KiCad writes the reserved Gerber name `N/C` for pads of footprints whose
  pads were given no net (on the C-par board: the capacitor pads, which sit on islands joined to the inner
  planes only by vias in the pad). Copper is copper: a piece with no net or `N/C` takes the net of the
  plated vias inside it or of the copper it touches on the same layer (reported as "gave N copper
  piece(s) without a net (or 'N/C') the net of ..."). If it touches more than one net it is left alone.
* **File > Save Annotations…** stores the stackup, ports and your pour-net assignments in a `.json`;
  **Load Annotations…** re-applies them after re-importing the same folder (matched by internal feature id).

#### No netlist: nets from copper connectivity (fallback)

When the folder has no IPC-356 netlist and the Gerbers carry no net names (Altium, Xpedition), nothing can
be analysed: ports, components and current terminals all need a net. Tick **Nets from copper
connectivity (no netlist)** under the net list. A warning explains the limits; *Derive nets* then:

* joins copper that touches on a layer (gap below 0.01 mm), and copper on every layer that reaches the wall
  of a plated hole (an inner-layer clearance around the hole keeps that layer apart, as on the board);
* names each connected group **AUTO_0001, AUTO_0002 …**, largest copper area first. Copper that already
  has a net keeps it and passes it on to the unnamed copper it touches; a group joining two named nets is
  reported and left alone.

Limits — nothing in the Gerbers lets the program check them: a short in the layout merges two nets; a
missing or wrong drill file splits or joins nets; a blind or buried via joins only the layers its drill file
names ([§6.16](#616-boards-with-more-than-two-layers-blind-and-buried-vias)), and a drill file that names none is
taken as through holes; back-drilling is unknown; there are no reference designators (pins show without
`J1-2`-type labels).

Working with it, e.g. to analyse a few traces of a large board:

1. Click the copper of interest: the info panel shows its net and the net is highlighted. **Check the
   highlight on every layer** before you trust it.
2. **Rename net…** gives it a real name (only derived nets can be renamed; the name must be new).
3. Place ports / components / current terminals on it as usual. Every solver takes only the copper of the
   nets that ports, components and terminals sit on, and the grid covers only that copper, so a small part
   of a large board solves quickly.

The option is re-applied on every import while ticked, and after an IPC-356 import (the netlist names
first, connectivity fills what it leaves). Unticking removes the derived names. Saved annotations
remember the option and your renames; the AUTO numbers stay the same as long as the Gerber and drill
files are the same. Measured: 270 × 215 mm six-layer board, 56 000 copper pieces, 3925 holes →
3082 nets in about 4 s; on the C-par board (nets known from Gerber X2) the derived nets matched the real
ones exactly.

### 6.3 Board stackup

**Edit > Board Stackup…** — list the layers **top to bottom**.

| Field | What it does | Used by |
|---|---|---|
| Name | your label | — |
| Kind | `copper` or `dielectric` | everything |
| Thickness (mm) | copper: 0.035 = 1 oz, 0.070 = 2 oz. Dielectric: the gap between copper layers | FastHenry (conductor thickness and vertical position), Elmer (geometry), suggestions |
| Material | text only | — |
| Dk | relative permittivity of the dielectric (FR-4 ≈ 4.2–4.6) | **Elmer** (capacitance) |
| Df | loss tangent | *stored, not used by any solver yet* |

Rules: the number of **copper** rows must match the copper layers you imported (2 for top+bottom, 4 with two
inner layers…). The copper conductivity is fixed at 5.8·10⁷ S/m (pure copper).
A wrong dielectric thickness changes the loop inductance directly — take the numbers from your fab house.

### 6.4 Ports — the most important decision

A port marks a piece of copper whose R, L (and coupling) you want in the model.

**Edge port (for R and L).** Mode *Define edge port*; click the **start** and then the **end** of the piece of
copper, both on the same net; type a name.

* Click on a **pad or via** where possible: the program snaps to the pad centre. The first click is pin **A**,
  the second is pin **B**. Current flowing into A and out of B is positive.
* Both clicks must be on the **same net**. If they resolve to different nets the status bar warns.
* A port is a **series element** of the circuit, not a connection between two nets.
  *Wrong:* a port from a trace to ground (that is a capacitor). *Right:* a port from one end of a trace to the
  other.

**The return path is a port too.** To get the loop inductance of "gate driver → trace → gate → source →
return plane → driver", define the go trace as one port and the return plane, from the source pad to the
driver return pad, as another. Their mutual inductance is negative (opposite currents) and the pair
reproduces the loop; a loop with only the go port would leave out the return path.

**Ports on a plane with several terminals** (a capacitor bank, diode, load): use a **star**. Pick a reference
point on the plane (say the diode cathode). Make one edge port from the reference to each capacitor pad.
Every port then describes the plane from the reference out to one terminal, with all couplings between them.
In the schematic the reference pins (all the A pins) are tied together. Do the same on the return plane.
See §7.2.

**Point port (for capacitance).** Mode *Define point port*; click one pad or via of each net that should be
in the capacitance matrix. One point port per net (a second on the same net is ignored).

Edit ports in the *Ports* tab. Ports are saved in the annotations file.

### 6.5 Extract R and L with PyPEEC (automatic, default): every setting

**Extract > Extract R, L with PyPEEC (automatic)…** builds a PyPEEC problem from the board, shows a settings
dialog with a live review, then runs the solver in the background and writes `Zc.mat` (the same format
FastHenry writes, so the SPICE step does not care which solver made it).

**How PyPEEC sees the board.** PyPEEC (FFT-accelerated PEEC) cuts the copper into small boxes ("voxels") on
one uniform grid and solves the resistance, self- and mutual inductance between every pair of voxels. The
copper of every net that has a port is used with its true shape: traces with round ends, pads, pours with
all their holes. Vias are columns of voxels whose resistivity is scaled so that their DC resistance equals
the real plated barrel. Copper not connected to any port terminal is left out (it would be floating).

**Terminals.** Each end of an edge port is the pad under the click, held at one potential (as a soldered
lead would). For every net one terminal is the reference; each other terminal is set to 1 V in turn and all
currents are recorded; the port impedance matrix follows from those (all other ports open). The result does
not depend on which terminal is the reference (checked to 4e-5 on a three-port plane test).

#### Settings

| Setting | Default | Meaning | Choose |
|---|---|---|---|
| Lowest frequency (MHz) | 0.001 | first point; the SPICE model takes its DC resistance from here | ≤ 0.01 MHz |
| Highest frequency (MHz) | 120 | last point | at least your highest frequency of interest |
| Points per decade | 3 | frequencies per factor 10 | 2–3. Run time ∝ points × (number of terminals − nets) |
| Cell in the board plane (mm) | suggested | voxel size in x and y | **5 voxels across the narrowest trace** that carries current: with 2–3 voxels a 0.25 mm trace came out 27 % too resistive, with 5 voxels within 0.5 %. Never larger than the smallest clearance between two nets of the model (the program stops with an error if two nets touch on the grid) |
| Voxels through the copper | 1 | voxels across the copper thickness; dielectric layers become a whole number of the same size | **1 for inductance and for resistance up to ~1 MHz.** More resolves the skin effect through the thickness: on the test board the drive-loop resistance at 100 MHz went from 83 mΩ (1 voxel) to 153 mΩ (3 voxels) and 179 mΩ (5 voxels, 0.1 mm cell); FastHenry 215 mΩ. Each step multiplies the grid height, the run time and the memory (0.05 mm with 3 voxels: 2.2 million cells, 13 GB) |
| Fast z grid (taller cells, scaled copper resistivity) | off (on for the operating point, §6.5d) | only with 1 voxel through the copper. Each copper layer is one cell as tall as the in-plane cell at most, instead of the copper thickness; its resistivity is scaled (× k in the board plane, ÷ k across it, k = cell height / copper thickness), so the layer keeps the real sheet resistance and through-copper resistance, and the copper-to-copper spacings are kept within 1 % (3 % at worst; if no cell height fits, the uniform grid is used and the review says so). Current densities in the results are those of the real copper | **leave it off for R, L and board models above ~0.5 MHz.** On the demo buck board (0.16 mm cell, 35 µm copper, 1.5 mm core) it takes the grid from 47 to 13 cell layers: a 16-port board model ran 3.9× faster per sweep. Median port error: R +0.0 % / L −2 % at 1 kHz (against the default 1-voxel grid); R +2 % / L −4.5 % at 1 MHz and R +16 % / L −7 % at 10 MHz (against 3 voxels through the copper, where the default 1-voxel grid is within 1.2 % in R and 0.2 % in L). A taller trace has a little less inductance, and above the frequency where the skin depth is half the cell the current through the thickness is wrong; the review notes that frequency |
| Via barrel plating (µm) | 25 | copper on the hole wall (not in the fab files) | ask the fab house |
| Copper temperature (°C) | 20 | resistivity of copper and vias, +0.393 %/K from 20 °C | the operating temperature for losses; 20 °C for comparison with a room-temperature measurement |
| Stop above this memory (GB) | 12 | the run is stopped if it needs more | about half your RAM |
| Sweeps solved in parallel | automatic | how many (frequency × terminal) solves run at once; automatic = half the cores, fewer if memory would pass the limit | leave automatic. One solve uses about one core, so this is the speed-up (12 parallel: 5.6× faster) |

The review text shows the grid (cells in x, y, z), how each stack layer lands on the grid (a 200 µm core
becomes 6 × 35 µm = 210 µm with one voxel through 35 µm copper: loop inductance scales with that gap), the
number of solves, a rough time and memory estimate, and notes: up to which frequency the grid resolves the
skin depth through the copper and across the board, and anything that was left out.

**Cost** (measured on the 2-layer test board, 24-thread laptop): 0.19 million grid cells (0.1 mm cell)
— 12 solves in about 1 minute; 0.75 million (0.05 mm) — about 5 minutes; 0.54 million (0.1 mm, 3 voxels through
the copper) — 6 high-frequency solves in 4.5 minutes. Memory is about 1 GB per million cells per parallel
solve. The time per solve grows with frequency (about 20 solver passes at 100 kHz, up to about 100 at 100 MHz).

**The grid is cropped to the copper that carries current.** The nets you select may have copper that no
terminal reaches (islands, pours of the same net elsewhere on the board). That copper is left out of the
solve, and the grid is then shrunk in x and y to the copper that is kept. PyPEEC's FFT works on the whole
grid, empty cells included, so before this change the left-out copper still cost time. The result does not
change (tested: identical to 13 digits); on a test with half the grid empty the solve took 403 s instead of
659 s. The run log says `Grid cropped ... -> ... cells`. The estimate in the review is made before meshing,
so it still shows the uncropped grid; with *automatic* parallel solves the run starts more of them when the
cropped grid leaves room in memory.

**The run window** shows progress (solves done of total), PyPEEC's log, and *Cancel*. At the end a table of
R and L at the lowest and highest frequency appears, with the largest mismatch between Z[i][j] and Z[j][i]
(a quality check; it should be far below 1 %). The folder also holds `case.json` (the problem) and
`result.json` (status, timing, grid, notes). The same run can be started without the window:
`python -m app.pypeec_run <folder> --max-gb 12` (from the application folder).

**Resuming an interrupted run.** A run keeps what it has done in `<folder>\checkpoint\`. After meshing it keeps the
mesh, and after each frequency it keeps that frequency's solution. A run stopped by *Cancel*, the memory limit,
a crash or a reboot can then go on where it stopped: *Extract > Resume an Interrupted Extraction...*, choose the
run's folder. The box says how many frequencies are kept, asks for the memory limit, and solves only the rest.
The result is the same as an uninterrupted run (tested: identical loss to all digits). The checkpoint belongs to
the `case.json` it was made with: if the case changed, it is thrown away and the run starts over. It is deleted
when the run finishes. From the command line the same happens by starting `python -m app.pypeec_run <folder>`
again; `--fresh` ignores the checkpoint.

### 6.5a Current density and voltage drop in ParaView

With **Write current-density and voltage maps for ParaView** checked in the PyPEEC settings (default), the
run also writes, for every port and every frequency, the current density, the potential and the loss of
every copper voxel. No extra solving is needed: the maps come from the same solves as `Zc.mat`. The review
text shows the disk space it will take (about 110 bytes per copper voxel per port per frequency; the
demonstration board: 17 000 voxels, 3 ports × 6 frequencies, 31 MB; the 4-layer C-par board, 37 × 33 mm, 0.175 mm cell: 1.8 million grid cells, 192 000 copper voxels, 2 ports + 1 loop × 6 frequencies, 345 MB, written in 16 s after a 5-minute solve at 8.9 GB).

**Open them** with the button *Open maps in ParaView* in the box at the end of the run, or later with
**Extract > View Current Density in ParaView…** (choose the extraction folder or its `fields` folder).
ParaView starts with a prepared view:

- **Pipeline browser** (left): one entry per port, and under it one entry per copper layer (`L1 (top)` …
  `Ln (bottom)`). The eye icon shows or hides an entry. Seen from above the top layer hides the layers
  below it: hide the port and show a single layer to see a plane underneath.
- **Time slider = frequency.** The toolbar's *next frame* / *previous frame* buttons step through the
  frequencies of the sweep; the label at the top left shows the frequency.
- **Color** is |J| on a fixed logarithmic scale, the same for every port and frequency (from the largest
  value of the run down to 1/10 000 of it), so maps can be compared. Choose another quantity in the
  toolbar's color list.

**What each map shows.** One port at a time is driven with **1 A rms into its pin A and out of its pin B,
all other ports open**. This is the state that defines one column of the impedance matrix. For another
current, multiply: J and V scale with the current, losses with its square.

**Loops: several ports at once (Extra maps).** A port is copper of one net, so a single-port map never
shows a return current. In the settings, *Extra maps (port currents)* adds maps in which several ports carry
current at the same time, for example

    LOOP: PORT_1=1, PORT_3=1

(A rms; `0.5@-90` = 0.5 A at −90°; several maps separated by `;`). With the ports of a loop drawn in the
direction of the current (pin A where the current enters) and all set to 1, the map is the loop: forward
current on one net, return current on the other, and the potential drop around it. These maps open first in
ParaView. Their R and L in `summary.csv` are Σ V·I* over the ports divided by the largest port current
squared, which is the loop R and L when the ports are in series with the same current (checked: identical
to Z11 + Z33 + Z13 + Z31 from `Zc.mat` on the demonstration board). On a net with a driven port the
potential is measured from pin B of the first driven port on that net. The circuit's real currents can be
used in the same way: take each port's current (magnitude and phase) from the SPICE simulation at one
frequency.

| Quantity | Unit | Meaning |
|---|---|---|
| `J_rms_A_per_mm2` | A/mm² | current density magnitude per 1 A rms port current |
| `J_re`, `J_im` | A/mm² | the current density vector (in phase / in quadrature with the port current). Arrows: *Filters > Glyph*, Orientation = `J_re` |
| `J_rel_lowest_f` | — | \|J(f)\| / \|J(lowest frequency)\|: above 1 where current crowds as frequency rises (edges, under the trace in the return plane), below 1 where it leaves |
| `V_rms_mV`, `V_re_mV`, `V_im_mV`, `V_phase_deg` | mV | potential of the copper. On the driven net it is measured from pin B, so pin A shows the port voltage \|Z\| × 1 A, and along a trace you read the **voltage drop**, resistive and inductive. On the other nets it is measured from that net's reference pad (the first port terminal on that net) |
| `loss_W_per_mm3`, `loss_mW` | | ρ\|J\|² per volume and per voxel (see the note below) |
| `net_id`, `layer`, `part` | | net number (`nets.txt`), copper layer 1 = top (0 = a via column inside the dielectric), 0 copper / 1 via column / 2 port terminal pad |

`fields/summary.csv` lists, per port and frequency, R, L, the total of the loss map, the largest |J| and the
largest voltage on the driven net.

**How to read it, and its limits.**
- The maps are exact superpositions of the solved states. The voltage at pin A matches Z in `Zc.mat`
  (checked to within 0.05 %).
- **Loss map:** computed from the voxel-average J, so it misses how J varies inside a voxel. Its total is a
  little below R × (1 A)², and the gap grows with frequency: on the demonstration board (0.125 mm cell, 1 voxel
  through the copper) it was 1–6 % low at 1 kHz and 7–28 % low at 100 MHz. `summary.csv` (`map_loss_over_R`)
  gives the ratio. Use the map to see *where* the loss is; take the total from R.
- **The grid limits the maps as it limits R:** a current-crowding layer thinner than a voxel is spread over
  that voxel (§6.5, §6.5b). For pictures of edge crowding use a cell of 1/5 or less of the trace width.
- **Via columns** carry the via current in a column of voxels whose resistivity is scaled to match the real
  barrels. J inside a via column is therefore lower than in the real barrel wall (the column is wider). Their
  `loss_mW` is right, because it uses the scaled resistivity.
- **Only the copper of nets with ports** is in the model. Copper not connected to a port terminal is left
  out. Components (capacitors, MOSFETs) are not in the field solve: a port is only copper, and a map
  is for the port currents you give it. Port currents set by the circuit (for example how 20 parallel
  capacitors share the current) must come from the SPICE simulation; enter them as an *Extra map*.
  The same port currents are applied at every frequency of the sweep, so read such a map at the
  frequency the currents came from.

### 6.5d Operating point: losses, current density and voltage drop from current waveforms

The extraction (§6.5) answers "what are R and L of this copper". The operating point answers "with
these currents flowing, how much does the copper heat, where is the current density highest, how much
voltage is lost in the copper, and how do parallel capacitors share the current". Its inputs are the
real parts (capacitors, resistors) placed on their pads and the current waveforms at the board's
terminals (a CSV from QSpice, from a scope, or from anything else).

**All at once from the layout.** *Edit > Place Parts and Terminals from the Layout* places the components
and the current terminals of steps 1 and 2 in one go, from the board's IPC-356 netlist (load it first, File
menu: where every pad is and whose it is) and, when the import folder or the netlist's folder holds one, the
KiCad board (`.kicad_pcb`: the values, footprints and pin names; any other folder with *Browse*). The
dialog proposes:
- **components**: the capacitors and resistors (designators C..., R...) on the power path, i.e. on the nets
  of the inductors' and transistors' pins, plus a series R-C branch between two of them (a snubber or a
  damping branch). Gate resistors and the like stay off. One model per value and footprint: from the value
  (22u: C = 22 µF with ESR 5 mΩ and ESL 0.5 nH; 1.1: R = 1.1 Ω); *Set...* gives the group measured curves or
  a SPICE model with the usual dialog (below), once for all its parts;
- **current terminals**: one per net of each inductor, transistor and power connector (L, Q, M, T, J, P, X,
  CN), the part's pins on one net together (the four drain pins of a TSOP-6 MOSFET are one terminal), named
  `<part>_<pin name>` (`Q1_D`, `Q1_S`, `L1_1`, a connector pin on a named net `J1_GND`). Gate pins are
  unticked; a connector with a pin off the power path (a gate-drive header) stays off. Through-hole pins
  become *pin through the hole* terminals.

**One stage of a large board.** A loss run takes every placed component and terminal, and meshes all the
copper of their nets (every other net is left out, and the grid is cropped to what is kept). A terminal left at
0 A still brings its net in. So on a board with several converters, place only the stage you study: name its
parts in **Focus on the parts** (its switches and inductor, e.g. `Q1, Q2, L1`; add the input connector or an
output part to take their nets in) and *Propose*. Those parts get their terminals, the capacitors and
resistors between their nets become components, other connectors and inductors only when all their pins are
on those nets; everything else is proposed off. On the demonstration board `Q1, Q2` gives the hot loop: C4-C6,
C7 with R1, and the terminals Q1_D, Q1_S, Q2_D, Q2_S; `Q1, Q2, L1, L2` the whole converter. A net shared with
the rest of the board (a ground plane) is still meshed whole: the return current spreads in it as it really
does.

Change any row (*Place as*: component, current terminals or off), rename the terminals, tick the **0 V
reference** of each network, then *Place*. Parts already placed keep their place (by name) unless *Replace the
components and terminals placed before* is ticked. Without a KiCad board the parts have no values (set every
group's model) and the pins keep their numbers. On the buck converter of the demonstration the proposal is the
hand placement of the video: the same 16 components (C1-C15, R1) and 12 terminals on the same pads; only the
terminal names differ (`L1_1` for `L1_IN`, `J1_2` for `J1_VIN`).

**1. Place the components.** Mode *Place component*: click the two pads of a part. The dialog asks
for the name, the side (top / bottom) and the impedance. With the board's IPC-356 netlist loaded, the
name proposed is the part's designator in the layout (C1133 ...); *Edit > Name Components by Their Board
Designators* renames components placed earlier. Give the parts the same names in the QSpice schematic:
the simulated currents then map to the parts without a translation table. Every part has its own model,
so different capacitor types (each with its own CSV files) can sit on one board; select several rows
of the component table to give them one model at once. The report shows each type's curves.
- **Series C - ESR - ESL** (C = 0 gives a resistor or an R-L), or
- **SPICE model**: an R/L/C-only subcircuit, such as the Murata, TDK or KEMET capacitor models
  (`.lib`). The dialog shows |Z| at 100 kHz, 1 MHz and 10 MHz as a check.
- **Measured curves (.csv)**: the manufacturer's ESR and |Z| over frequency. ESR, C and ESL are then taken
  from the curves at every simulated frequency (see *Capacitor curves from CSV files* below).
- **Short circuit**: an ideal link between the two pads (1 µΩ, no inductance: the block's own
  inductance is always subtracted). Use it to **close a current loop where a part is not modelled**, e.g.
  across the two pins of a transformer winding: the current then returns through the board (the return
  net), and the loss and the inductance include the return path. Put the driven terminal at the start
  of the forward net and the 0 V reference at the end of the return net; both nets are then meshed.
  The link's own loss (1 µΩ × I²) is listed with the components, not with the copper. Its
  current flows in a block just above (or below) the board between the two pads, so its magnetic field
  is in the model like a short strap's.

The dialog remembers the last model, so a row of identical capacitors is two clicks and Enter each.
Placed parts appear on the board in orange (dashed = bottom side) and in the *Operating point* tab
(right), where they can be removed or edited: double-click a row (or *Edit selected...*) to change its
name, side or value; with several rows selected the value is applied to all of them. The first part
placed starts from 1000 nF / 5 mOhm / 0.5 nH, so check its value.

#### Capacitor curves from CSV files

One fixed ESR is right at one frequency only: the ESR of the Murata KC355WD7LP225MV01 is 5.8 mΩ at 125 kHz,
7.5 mΩ at 1 MHz and 10.7 mΩ at 2 MHz. With *Measured curves* the solver uses the data at each harmonic.

| Curve | Needed? | Used for |
|---|---|---|
| ESR (resistance) over frequency | yes | loss in the part at every harmonic |
| \|Z\| over frequency (or reactance, C, L) | yes | reactance, C and ESL at every harmonic |
| C over DC bias | optional | moves C from the bias of the files to your bias |
| C over temperature | optional | moves C from the temperature of the files to yours |

*Add .csv files...* takes several files at once. Each recognised curve is listed with its range and condition; the
plots show the result at your **DC bias** and **temperature** (move the mouse over them to read values).
*In the run, use its copper temperature* (on by default) takes the temperature set in the operating-point window.

* **Murata SimSurfing**: set your DC bias and temperature, plot |Z| and R, and use the CSV download of the graph.
  **This is the best data: export at the working bias and temperature.** The same curves at two or three
  temperatures (or bias voltages) can be loaded together; the program interpolates between them.
* **TDK Product Center**: *Download data as CSV* at the Impedance, ESR, DC bias and temperature graphs. TDK gives
  |Z| and ESR without bias only, so load the DC bias file too. The temperature file holds two curves, without and
  with bias; both are read.
* **Which bias?** The DC voltage across the part in the application. In a half-bridge leg connected from phase to
  neutral each capacitor sees half the line voltage, so the bias follows the line cycle: enter the value at the
  instant of the waveform (230 V rms, at the crest: 230 × √2 / 2 = 163 V).
* **Own table**: a header line with names and units, e.g. `Frequency [MHz], |Z| [mOhm], ESR [mOhm]`; comma, semicolon
  or tab, decimal point or comma. Write the condition in the file name (`part_360V_65C.csv`), else 0 V / 25 °C is
  assumed and said so.

How it works, and its limits:
- The reactance is √(|Z|² − ESR²), capacitive below the self-resonance and inductive above. **R + jX equals the
  file's data at every frequency.**
- **ESL** is what remains after C is taken out. Far below the resonance it cannot be read: at 125 kHz an error of
  0.1 % in C is already 2 nH. There (dashed line) ESL is held at its first readable value and C takes the rest;
  the total impedance is still exactly the data's.
- **Bias and temperature do not simply multiply.** From 25 to 105 °C this Murata part loses 20 % of its capacitance at
  0 V but only 1 % at 360 V. A C-over-temperature curve measured at 0 V is therefore *not* applied to a strongly
  biased part; the dialog and the report say so. Curves measured under bias are used.
- **ESR** has no bias or temperature curve of its own: outside the conditions of the files the nearest file is used,
  with a note.
- **DC bias from a simulation.** *From a simulation...* beside *DC bias* reads a QSpice `.qraw`, an LTspice or ngspice `.raw` (§6.15) or a CSV. Pick
  the voltage at the part's node, minus the voltage at its other node (or ground), and the part's current. The
  bias is |v(t)| weighted by the part's loss i(t)², which is the voltage at which the part actually
  dissipates. The box also gives the range of |v| over the record. Example: in the half-bridge capacitor leg
  the voltage swings around half the line voltage, and the bias follows the crest, where most of the loss is.
- The curves are saved inside the project and the run, so the CSV files are not needed later. The report lists
  ESR, C, ESL, X and |Z| at every harmonic, with the files used. The *DC* row of a whole-record run is the
  parts' slow (line-frequency) current, at the frequency fitted to it (e.g. 44 Hz). With the electro-thermal
  loop, the parts are each at their own temperature: the report shows the coolest and the hottest, and lists
  all of them.
- The curves are small-signal data (Murata: 10 mV for |Z| and ESR, 1 V rms for C over bias), and the part's own
  **self-heating** is not checked: compare its rms current with the manufacturer's temperature-rise curve.

**2. Place the current terminals.** Mode *Place current terminal*: click a pad where current enters or
leaves (a connector pin, a MOSFET drain). Several pads can form one terminal (choose an existing
terminal in the dialog; all of a connector's pins, for example). Mark **one terminal per network as the
0 V reference**: it takes whatever current balances the network, so its column in the CSV is not
needed. Pads are blue, the reference dark. *File > Save Annotations* keeps components and terminals.

* **Which pad.** A click anywhere on a pad means that pad. Where pads of several layers overlap, the pad
  on the **front layer** wins (select the layer's row in *Layers* first; e.g. a pad on the bottom). The
  terminal table shows the layer after the coordinates, and the terminal is that pad on that layer.
* **Pin through the hole.** A click inside a plated hole or slot means the hole (a slot: its centre). The
  dialog then offers *Pin through the hole* (on by default): the terminal is the hole's pad on every copper
  layer plus the hole between them, all at one potential — a pin soldered in the hole, current leaving the
  barrel on every layer. Off: the pad on the first layer only, and the current reaches the other layers
  through the barrel (right for a pin that only touches the top pad, pessimistic for a soldered pin).
* **Holes in the model** get the DC resistance of their real plated barrel, separately for each hole size
  and for slots (barrel = the slot's perimeter × plating), so a few large connector holes no longer distort
  the small vias of the same net.
* **How a terminal is modelled.** The current enters through a small **source spot** at the click point (a
  disc of about one cell, at least 0.2 mm radius, inside the pad); at the reference terminal it leaves through
  the single cell nearest to each clicked point. The rest of the
  pad, and for a pin the hole and its pads on all layers, is a **lead**: copper with 1 % of copper's
  resistivity, like the solder and the component lead on top of the pad, so the pad is almost
  equipotential and the current spreads into the trace from the whole pad edge. A source spread over a
  whole large pad would form loops inside the pad at high frequency and absorb power that is not there (up to
  17 % of the loss on a 6 × 9 mm pad at 125 kHz). Likewise a 0 V reference tied to several cells drives
  circulating currents between them at AC (5 % on the same board). With these spots the power fed in equals
  the copper loss to better than 0.01 %. Losses inside the spot and the lead are counted in the copper
  loss (`part` = 2 in ParaView); with 1 % resistivity they are small. The source cells themselves carry the
  whole terminal current, so the highest-J figures in the report leave them out.
  How much this matters depends on the board: on XR800 (large pads, long trace) the loss changed by 1.4 %
  between a lead of 10 % and 1 % of copper's resistivity, and by 0.2 % from 1 % to 0.3 %. On C-par at DC
  (small connector pads, 20 A) it was 90 mW at 10 %, 63 mW at 1 %, and 253 mW without a lead (all the
  current through one cell). A pad's spreading resistance is part of the answer, so say what
  the terminal really is: a pin soldered through the hole (*Pin through the hole*) or a lead on the pad.
* **Results in their own folder.** Choose a new, empty folder for the run, not the Gerber folder: results in
  the fab folder are re-read by the next import (the import now skips them, but the folder gets cluttered).

DC needs a copper path from where it enters to the reference. If the only way from a driven net to
the reference is through capacitors (e.g. one terminal on the + net, the reference on the − net), feed
that terminal a waveform **without DC** (the ripple only); otherwise put a reference terminal on that
net too, e.g. the load pins. The review text warns when DC goes into a net with no reference.
Two setups for a capacitor bank:

| Setup | Terminals | CSV | What it gives |
|---|---|---|---|
| Ripple only | `Iin` = all + pins, `Iout` = all − pins (0 V) | ripple current (no DC) | capacitor sharing, AC copper loss, Zin |
| Converter + load | converter +, load +, converter − driven; load − = 0 V | each pin's current incl. DC | the above plus DC load current loss and the drop between converter and load pins |

**3. Extract > Operating Point from Current Waveforms…**

| Setting | Meaning |
|---|---|
| CSV file / Built-in waveform | where the currents come from (choose at the top) |
| CSV | first column time in seconds, then one column per current in amperes. Separator `,` `;` or tab, header lines are skipped. A QSpice export (*File > Export data*) works as is. |
| QSpice .qraw | the simulation's own waveform file, read directly with no export. Every saved current is offered, and so is the current of every resistor, which QSpice stores as a formula of two node voltages (`.alias`): a 1 mΩ sense resistor in series with a part therefore gives that part's current even when the part's own current was not saved. If the netlist (`.net`/`.cir` with the same name) is beside it, each current is shown with its direction, `I(C29) [UHB -> O]`: the current enters the part at the first node. Give scale −1 to a current that flows *out of* the board's terminal. Stepped runs: the first step. AC files are refused. |
| LTspice / ngspice .raw | read like the `.qraw`, same format (§6.15): LTspice's `.raw` as it is; ngspice's with `.options savecurrents` in the netlist, or it holds only the currents of the voltage sources and inductors |
| Built-in waveform | one column `I(gen)`, map it to the driven terminal(s) like a CSV column (scale −1 where it flows out). It swings between offset − amplitude and offset + amplitude (amplitude = half of peak-to-peak). **Sine**: frequency, amplitude, offset. **Triangle**: + rise time (low → high; half the period = symmetric). **Trapezoid / rectangular**: + rise time, on-time (pulse width at the 50 % level), fall time (rise = fall = 0: rectangular; edges shorter than period/4096 are one sample). **Sawtooth**: + fall time (0 = ideal edge). **Piecewise linear (PWL)**: any shape over one period, typed or pasted as points, one per line: time in µs, current in A (`4.2, -15`; comma, semicolon, tab or space between them, so two columns copied from Excel paste as they are). The times lie within one period (0 … 1/frequency) and must not decrease; the same time twice is a vertical step. The waveform is linear between the points and runs from the last point back to the first one across the period boundary. *Period = last point* sets the frequency so the period ends at the last point. The currents are used as given (no amplitude); the offset adds to them; *AC only* and the envelope work as for the other shapes. **AC only** removes the mean (the offset is then ignored): use it for a current that cannot carry DC, e.g. into a capacitor bank. **Envelope**: *Half-sine envelope over … ms* multiplies the waveform by \|sin(π t / record)\| over a record of that length (10 ms = a rectified 50 Hz line); amplitude and offset are then the crest values, and the record is analysed as a whole (see *Modulated currents* below). The fundamental follows the frequency; without an envelope one period is analysed. The generated waveform is saved with the results (`generated_waveform.csv`) and the settings in `case.json` (`op_generator`) |
| Show waveform… | opens a window that follows the settings live, for any source (CSV or built-in). Top: the whole record of every mapped column (× its scale; all columns while none is mapped), with the part that is analysed shaded: the last periods (steady-state window) or the whole record with the crest period in red. Bottom: one period of what is analysed (the first period of the window, or the crest period), the input and, dashed, the current the field solve uses (the sum of the solved harmonics; whole record: scaled to the crest period), with both rms values below. A long record (a 10 ms QSpice export) is drawn as its minimum and maximum per screen column, so no peak is lost; zooming with the toolbar redraws the visible range at full detail. Use it to check that the right part of the record is analysed and that the solved harmonics follow the waveform |
| Section sizes | the dialog's sections (waveforms, terminal table, grid, messages) are separated by drag bars: pull them to give the terminal table more rows or the messages more room. The dialog's size and the bars are remembered |
| Show spectrum (FFT)… | opens a window that follows the settings live. Top: the harmonics of each mapped current as bars over frequency (harmonic number on the top axis), **solid = solved, faded = left out**, DC hatched; rms, peak or dB re. the fundamental; linear or logarithmic axes (log amplitude by default, since harmonics fall as 1/k to 1/k²; log frequency for wide spectra). Bottom: the share of the loss-weighted spectrum covered by the N strongest harmonics, with the "cover this share" target (dotted) and the number actually solved (dashed): where the curve flattens, more harmonics add little loss but a full solve each. The toolbar zooms and saves the plot |
| Fundamental | the switching frequency. *Detect* (run when a CSV is read) finds the period where the mapped currents repeat themselves (autocorrelation of all of them together), which works from about 1.25 periods in the record and is not misled by strong harmonics; with 8 or more periods it is refined on the spectrum. It measures the record: a simulated period that jitters by a time step (edges on a 4 ns grid) gives e.g. 125.06 kHz for a nominal 125 kHz. Type the nominal value if you prefer |
| Analysis | **Steady-state window**: the current repeats from period to period; the last periods are analysed. **Whole record, averaged over the envelope**: the current is modulated by a slow envelope (PFC, single-stage charger, anything following the line); every switching period of the record is used. See *Modulated currents* below. In the window mode the review says when the periods of the record differ by more than 15 % in loss-weighted current |
| Periods analysed | (steady-state window) whole periods at the **end** of the record, at most as many as the record holds (shown in the box: a 20 µs export of a 125 kHz converter holds 2; export a longer time span for more). Your choice is kept when the fundamental or the file changes, as far as the record allows. A warning appears if the window's start and end differ (not a whole period, or not settled) |
| Mapping | which column feeds which terminal. Current **into** the board is positive: use −1 if the column measures the current out of the board, or any factor (probe ratio) |
| Cover this share / at most N harmonics | harmonics are added strongest first, weighted by √f above the skin-effect onset (as their copper loss), until this share is covered. A triangular inductor ripple needs 2–3; a pulsed current needs more |
| Cell, voxels through the copper | as in §6.5 (the suggestion considers the component pads too) |
| Fast z grid | **on by default here** (with 1 voxel through the copper; see §6.5). On the demo buck board (harmonics up to 300 kHz) the copper loss came out −0.02 % against the uniform 35 µm grid, the component loss +0.16 %, peak J_rms within 0.01 % at the same place, component rms currents within 0.4 %: 3.5× faster in all (5.5× in the solver), half the memory (2.65 instead of 4.92 GB). A harmonic above ~1 MHz gets a few % too much resistance (+2 % at 1 MHz, +16 % at 10 MHz); those usually carry a few % of the loss. Untick it for the uniform grid |
| Subtract the blocks' own inductance | on by default: the part's ESL already contains its own current path (see below) |
| Copper temperature (°C) | sets the resistivity of the copper, the vias and the terminal leads: +0.393 % per K from 20 °C (100 °C = 1.314 ×). The report states it. The temperature is the same everywhere; the loss rises less than the resistivity where the current distribution is set by resistance (it spreads out more): on XR800 TC_to_TR, 20 → 100 °C gave +21.8 % loss for +31.4 % resistivity. Also in the R, L extraction settings (§6.5) |
| Animation frames | time steps of one period written for ParaView (0 = none). Each frame is one map of the board on disk (C-par: ~15 MB). Change it later without solving: *Extract > Remake Operating-Point Animation…* (or `python -m app.pypeec_run <folder> --post-only --frames N`) |

**Which way does the current flow?** A column at scale +1 is current INTO the board at its terminal; the 0 V
reference takes whatever is left. A capacitive half-bridge leg is the classic trap: with the capacitors drawn
`C1 U MID` and `C29 MID N`, I(C1) flows into the midpoint but I(C29) flows out of it, so the lower terminal needs
scale **−1**. With +1 on both, the 125 kHz current never reaches the midpoint copper and its loss is missing. The
review states the rms current of the reference and warns when the driven currents cancel at the fundamental.

**Where the 0 V reference goes.** A reference is not a ground symbol or a probe: it is where the one current of
its network (the copper joined through the components) that no driven terminal gives enters the copper. So it
belongs on the pins of the part whose current is not driven, in a converter usually a switch. On the demo buck
every current is driven except the low-side MOSFET's, so the references sit on Q2's pins and take exactly Q2's
current (1.50 A rms, 1.0 A rms of it AC). On a capacitor's pad the same current would enter at the capacitor
and skip the copper between Q2 and that capacitor, which is the hot loop you want to see. The review (before the
run) and the report's *Accuracy checks* (after it) list each reference: the current it takes (DC and AC), the
pads it sits on and the part they belong to (from the Gerbers' part attributes or the IPC-356 netlist), and
whether it carries switching current. They warn when a reference is on the pad of a part modelled as a
component, and ask you to check one on pads that no part owns. When every current of a network is driven,
the reference takes almost nothing and the review says that its place barely matters. If you'd rather not
depend on the reference at all, drive that part's current too (Q2: I(L2) − I(V7) on the buck).

**Modulated currents (whole record).** A converter whose current follows the line (a PFC, a single-stage
charger's transformer current) has a different switching period at every point of the line cycle. The loss
that heats the board is the **average over the line cycle**, not the loss at the crest: under a half-sine
envelope the average is half the crest loss, so analysing a few crest periods doubles the loss and the
temperature rise. With *Whole record, averaged over the envelope*:

* Every whole switching period of the record is cut out (from its start; a part period at the end is left
  out) and FFT'd on its own: I_k(n), harmonic k in period n.
* Each harmonic is solved **once**, at its rms over the record, √(mean_n |I_k(n)|²). The loss of a
  harmonic is R_k |I|²/2, so this gives the **exact time-averaged loss** (R taken at k·f0: the envelope
  only adds sidebands a few hundred Hz from each line). The number of solves is the same as for one
  period.
* The **DC entry** holds the mean of every switching period. On a capacitor that is not DC but its slow
  (line-frequency) current. The app fits a sine to the period means and evaluates the **parts** at that
  frequency (the review and report state it, e.g. "about 44 Hz, explains 83 %"); the copper still takes it
  at the 1 Hz DC proxy. Before this, a capacitor from measured curves got its ESR at 1 Hz, where a constant
  loss tangent makes it ~50× its 50 Hz value: a 10 ms half-bridge record showed 3.8 W of capacitor "DC" loss
  instead of ~0.08 W.
* The loss of **every period** follows from the same solves: P(n) = Σ_k P_k |I_k(n)|² / mean|I_k|².
  `envelope_loss.csv` and `envelope_loss.png` show it over the record, with the average and the crest.
* The phases are those of the **crest period** (the one with the most loss), so peaks, the animation and
  the waveform chart show the crest period. Loss, rms currents, `J_rms` and the loss maps are averages
  (they feed the thermal analysis); `J_rms_crest_A_per_mm2` and `loss_crest_W_per_mm3` in
  `combined.vtu` are the crest period's.
* **Record what you analyse**: a whole number of envelope periods (e.g. 10 ms or 20 ms at 50 Hz) of a
  fixed switching frequency. The review warns when the record starts and ends at different envelope
  levels, and when the phase of the fundamental drifts from period to period (the fundamental is set wrong,
  or the frequency varies: a variable-frequency converter is not modelled).
* **Several driven terminals**: each harmonic is solved along the terminals' dominant current pattern over
  the record. Exact when their ratio is the same in every period; otherwise the review gives the coherence
  (1 = same ratio) and how much is left out.
* The spectrum window shows the rms of each harmonic over the record and, below, the rms current of every
  period with the crest marked.

**Report (PDF).** *Extract > Operating-Point Report (PDF)…* writes a report of a finished result folder:
tick the sections to include (summary, setup with terminals and stackup, excitation waveform and
spectrum, loss per harmonic, loss by layer, loss map, loss along the path, current density, voltages,
components, loop inductances (6.10a), comparison, accuracy checks, limitations, files), add a title and notes, and optionally
other result folders to compare with (a table of total, per harmonic and per layer loss, effective R,
highest J and resistive drop, one column per run: e.g. two copper temperatures or two grids). Every
number is read from the result files. Edge or Chrome prints the HTML to PDF (headless); without either
the HTML is kept. The same from the command line:
`python -m app.op_report_pdf <folder> [--sections summary,layers,...] [--compare <folder> ...] [--out report.pdf]`.

The review lists the solved harmonics, rms of every terminal current (total and solved), the DC
balance, the grid and the cost. **One solve per harmonic, all currents at once.** On C-par (1.97 million
cells, 20 capacitors) one solve took 2–4 minutes; components make the solver iterate more than bare copper.

**Results** (folder `Results` in `Losses\<run>`; `op` in runs made before projects; the box at the end shows the report and offers
*Open maps in ParaView*):

| File | Content |
|---|---|
| `op_report.txt`, `op_summary.json` | total copper loss, component loss (each part's ESR × its current), power fed in, and the power balance per harmonic: fed in against everything dissipated in the solve, the component blocks included (about 0 %; more than ~0.5 % means something is wrong). The component blocks' own dissipation is listed beside the ESR loss: at a few MHz current circulates across a wide block (eddy loops through the capacitive block), so the block dissipates more than ESR × I² (on a 24-capacitor run: +1.5 % in total, up to 2.3 × at 6.75 MHz, where the loss is small). Runs post-processed before this change compared with the ESR loss and could show tens of % at high harmonics with components; post-process them again, loss by net and by copper layer, highest rms and peak current density and where, highest copper voltage drop, every component's rms / peak current, share of the mean and loss, every terminal's rms voltage, rms and peak current, and per pad for multi-pad terminals, a table per harmonic |
| `components.csv` | the component table |
| `terminals.csv` | every terminal's rms / peak current and, for a terminal made of several pads (parallel connector pins), the current of **each pad** and its share. The per-pad currents come from PyPEEC's face currents, exact to the solver tolerance (the report states that the pads add up to the terminal current). **Only for the reference terminal is the split solved**: its pads are all held at 0 V (as the mating connector would), so the copper decides how they share. A **driven** terminal of several pads injects its current into the pads in proportion to the source spot area (about equal per pad): that split is imposed, not solved. To find how parallel pins share a current, make them the reference terminal and drive the other end of the path. Contact or cable resistance per pin is not in the model |
| `loss_by_layer.csv` | copper loss of every layer (mW and % of the total) and of the via columns between layers |
| `loss_map_layers.png`, `loss_map_layers.csv` | **loss map per layer**: top view of every copper layer, loss per board area (mW/mm², summed over the layer thickness), all panels on one colour scale (clipped at the 99.5th percentile so one hot spot does not wash out the rest); the CSV has x, y, layer, mW/mm² for every non-zero cell |
| `loss_profile.png`, `loss_profile.csv` | **loss along the current path**: mW per mm of length, one line per layer plus the total, in 0.5 mm bins (or one cell if larger). The axis is the straight line from the first driven terminal (s = 0) to the reference terminal; every cell is projected onto it, so for a bent trace read s as the distance along the main direction. A board map on the left of the figure shows where each s lies: dashed lines of equal s, the terminals, and the peak bin shaded on both sides. The CSV adds the cumulative loss |
| `combined.vtu` | the whole waveform: `J_rms_A_per_mm2`, `J_peak_A_per_mm2`, `loss_W_per_mm3`, `loss_mW`, `Vdrop_rms_mV`, `Vdrop_peak_mV`, `V_rms_mV`, `V_peak_mV`; whole-record runs also `J_rms_crest_A_per_mm2`, `loss_crest_W_per_mm3` (the crest period) |
| `envelope_loss.csv`, `envelope_loss.png` | (whole-record runs) the copper and component loss of every switching period and the rms input current of every period over the record, with the average and the crest |
| `harmonics.pvd` | one map per solved frequency (time slider = frequency): \|J\| and J vector (peak), V, loss |
| `period.pvd`, `open_animation.py`, `waveform_curves.csv`, `waveform_dot.pvd` | one period in time. Open with *Open animation* (box at the end of the run) or `paraview --script=open_animation.py`, then press Play. Left: the board, coloured by the instantaneous current density on a fixed scale (one entry per copper layer; `arrows` = current direction on the top layer, direction only). Right: the terminal currents over the same period (solid = rebuilt from the solved harmonics, dashed = the CSV); a dot on each curve marks the instant shown on the left. Choose `Vdrop_mV` in the colour list for the copper voltage drop. *File > Save Animation* writes a video of both panels (MP4 is the best choice: small, plays everywhere including PowerPoint; also AVI / OGV, or a PNG series; tick *Save All Views* to include the chart). For a GIF: save as PNG, then `python tools/frames_to_gif.py <folder> --fps 8 --width 1200` |
| `solution.pkl.gz` | the solution, so `python -m app.pypeec_run <folder> --post-only` redoes the maps (e.g. with other animation frames) without solving again |

**Two kinds of voltage.** `V_…` is the potential against the 0 V reference: on the other net it
includes the voltage across the capacitors (the ripple voltage). `Vdrop_…` is measured **inside each
net from that net's first terminal**: this is the voltage lost in the copper. The report names the
terminal each net is measured from.

**How exact.** Each harmonic is one solve with all currents applied, so PyPEEC's per-voxel loss is exact
for it and the harmonics add (they are orthogonal over a period). The voxel-average limitation of §6.5a
does not apply here. What does apply: the grid's skin-effect limit (§6.5: 1 voxel through 35 µm resolves
up to ~3.5 MHz, enough for most converter ripple), copper at 25 °C (hot copper is 20–30 % more resistive),
and component models at their own conditions (MLCC models are usually at 0 V DC bias: use the value at
your operating voltage). DC is solved at 1 Hz.

**Which cell for which frequency.** Measured on a 2-D cross-section of a 70 µm copper layer with its
return 0.4 mm away (the XR800 stackup), against an 11 µm reference. Resistance error of the cell:

| In-plane cell × voxels through 70 µm | 0.5 MHz | 1 MHz | 2 MHz | 5 MHz |
|---|---|---|---|---|
| 0.33 mm × 1 | −2 % | −7 % | −17 % | −42 % |
| 0.33 mm × 2 | −1 % | −4 % | −9 % | −17 % |
| 0.33 mm × 3 | −1 % | −3 % | −7 % | −11 % |
| 0.165 mm × 3 | −0.5 % | −2 % | −4 % | −9 % |

The voxels through the copper matter most; a finer in-plane cell gains little. Weighted by a real
spectrum (125 kHz fundamental, 89 % of the copper loss below 1.25 MHz) the total copper loss came out
5.5 % low with 0.33 mm × 1, 2.6 % with 0.33 mm × 2 and 1.1 % with 0.165 mm × 3 (about 6 × the cells).
So for converter losses: **2 voxels through the copper, and an in-plane cell set by the narrowest
trace and the clearances** (§6.5), not by the skin depth. The review's note on in-plane crowding
states this. Harmonics above ~3 MHz usually carry a few % of the loss: *At most this many harmonics*
(strongest first) trims the slow high-frequency solves at a small, reported cost.

**How a component is modelled.** A block of voxels one cell above the board between the two pads, joined
to them by solder two cells high, with air beneath. Along the part its resistivity gives exactly the
part's Z(f); across it, it conducts like copper (like the part's end terminations). The block itself has a
partial inductance (0.76 nH for a 2220 capacitor on C-par), which is subtracted by default because the
part's ESL already contains its own current path. Parts must be aligned with x or y (others are
approximated, with a note). Checked on C-par against the earlier PCB-FEM model with the same Murata parts,
1 A at 125 kHz: Zin −130.9 mΩ reactance (PCB-FEM −130.6), current per capacitor 99.7–100.2 % of the
mean (PCB-FEM 99.7–100.1 %); the copper resistance part came out 17 % lower (2.89 vs 3.49 mΩ, different
terminal modelling at the connector and grid).

### 6.5e Board temperature from the losses (Elmer)

*Extract > Board Temperature from the Losses (Elmer)...* takes a finished operating-point run (§6.5d) and
computes the steady-state temperature of the board caused by that loss, first for a board in still air
and, if you tick *Heatsink*, with a thermal resistance from part of the board surface to a heatsink.
Elmer's HeatSolver does the solve (one run at a time; it needs a few GB of memory and a few minutes to
tens of minutes). While it runs, a progress bar shows the whole run (model 0–4 %, Elmer files 4–6 %, ElmerSolver
6–96 %, maps and report 96–100 %). Under it: the temperature iteration (*n of ~N*; N is estimated from how fast
the change between iterations falls towards 10⁻⁶, about 5 for a board in still air), the linear solver's
residual on its way to 10⁻¹⁰, the time so far and an estimate of the time left (it settles after the first
iteration). *Stop* ends ElmerSolver too.

**CPU cores (Elmer).** With more than 1 core, ElmerGrid splits the mesh into that many parts (about 30 s for
3.7 million nodes; `Elmer\mesh\partitioning.<n>`), and `mpiexec` runs `ElmerSolver_mpi` on them. This needs
Microsoft MPI (`mpiexec.exe`) and the `ElmerSolver_mpi.exe` that comes with Elmer. If either is missing, the
run falls back to one core and says so in the log. The result is the same; on the test board it agreed with
the serial solve to 2·10⁻⁷ K. The linear solver needs about 15 % more steps, because each part has its own
ILU preconditioner, but every step is faster. The solve is limited by memory bandwidth, not by core count.
On a laptop with two memory channels (i7-13700HX), 3.7 million nodes took 1347 s on 1 core, 599 s on 8 and
593 s on 16, so about 8 cores is the limit there. A workstation with many memory channels gains up to more
cores; try 32–64 for meshes of several million nodes. Memory hardly grows with the number of parts.

**What is modelled.**
- **The whole board** inside its outline (the rout path in the drill files, or an outline Gerber), not
  only the net. The grid is fine (*Fine cell*) around the net that carries the loss and grows towards the
  board edge (up to *Largest cell*). Every copper layer is one cell thick.
- **The copper of all nets** on every layer, because planes spread heat. Each cell gets its copper
  fraction from the fab files and the conductivity f·k_Cu + (1 − f)·k_dielectric.
- **Plated holes** of all nets: the barrel copper raises the through-thickness conductivity.
- **The heat** is the operating point's loss per voxel (all harmonics), summed into the thermal cells, so
  the total is exact. With *Scale the loss with the local copper temperature* each cell's loss follows
  ρ(T): q·(1 + 0.00393 (T − 20)) / (1 + 0.00393 (T_op − 20)), where T_op is the copper temperature of the
  operating point.
- **Parts placed in the operating point** (§6.5d component blocks, e.g. capacitors with their ESR) sit in
  layers above and below the board, which are not part of the thermal model's grid. Their own loss (block plus
  leads) is handled by *Parts placed in the operating point*:
  - **Bodies with their own temperature** (default). Each part is a box on its pads. Its own loss heats the box.
    Heat flows to the pads through the body and leads, and from the box to the air through its top and its
    exposed sides. The program finds each part's temperature together with the board's: a part on a hot board
    can even take heat *from* the board and cool its pads. The report lists every part's body temperature, its
    pads' temperature, where its heat goes, and its margin to its limit (below).
  - **Into the board under the leads**: the whole loss enters the outer copper where the part is soldered,
    and the body does not cool itself. This is somewhat pessimistic for the board and says nothing about the
    part itself.
  - **Left out**: only the board copper's loss.

  Thermal cases computed before these settings existed put the parts' loss as point sources into FR-4 above
  and below the board (far too hot): the report leaves them out and says so; run them again.

  **The body model.** Body → pads: G = 1 / (L / (12 k W H) + R_lead / 2), the conduction of a uniformly heated
  bar of length L (along the pads), width W and height H: the heat P_b that the body sends to its pads
  sets its mean temperature T_body = T_pads + P_b / G; the bar's centre is 1.5 × that rise above the pads. Body → air: top area plus
  the four sides. A side facing a neighbour closer than the part's height counts in proportion to the gap, so the
  inner capacitors of a row cool less than the outer ones. Convection uses the board's correlations and the
  board's own size, because the body sits in the board's boundary layer. Radiation uses the body emissivity.
  The board under a body is not cooled by the air. Settings:
  - *Body sizes*: `C*=5.7x5.0x2.5; R12=3.2x1.6x0.6` (L × W × H in mm, patterns with `*` and `?`, first match
    wins). A part without an entry gets L and W from the outer edges of its pads (usually larger than the real
    body, so slightly optimistic for its cooling) and the *Default height*.
  - *Body k*: the body's conductivity along its length (W/m·K). MLCC: about 5 (ceramic with inner electrodes);
    film capacitor: 0.3; resistor on alumina: 20.
  - *Each lead*: the thermal resistance of one lead or termination (K/W); 0 for SMD chip parts soldered flat.
  - *Body emissivity*: 0.9 for most bodies.
  - *Limits*: `C*=125; R*=155` (°C). The report flags every part above its limit, with its margin.
- **Other heat sources** (switches, magnetics, anything whose loss is not in the operating point): *Power (W)*
  `Q1=5.2; Q2=5.2; TR15*=0.8`, by reference designator, where a pattern gives every matching part that power.
  Each one is placed on its own pads, with positions, pad sizes and side taken from the board's IPC-356 netlist.
  By default that is the project's netlist; otherwise give it under *Netlist*. With part bodies it is a body like
  the parts above: *Body sizes* and *Limits* apply by designator, so give `Q1=10x15x4.5` for a TO-247 lying flat
  or similar. Otherwise its heat goes into its pads. A designator whose pads are those of a part already placed
  in the operating point is skipped, because that part's loss comes from the solve. The report marks these
  sources with *.
- **Designators and KiTherm.** The report names every part also by its reference designator, found from its
  pads in the netlist (e.g. C1 = C1133). Each case writes `part_powers.csv` (designator, power, body temperature,
  limit) and `kitherm_sources.txt`. The latter holds the commands that put the same part powers into a
  [KiTherm](https://github.com/samerps/KiTherm) project of the board (`python -m kitherm sources BOARD.thermal.json
  add C1133 --power 0.103` ..., and `run ... --limit "C*=125"`), so you can cross-check the parts with KiTherm's
  3D bodies from the `.kicad_pcb`. KiTherm takes lumped part powers only: the copper's own loss along the traces
  is not in those commands, so KiTherm will show the parts cooler than this case. KiTherm is in early
  development, and the commands use only its documented command line.
- **The surfaces** lose heat by natural convection and radiation to ambient. Convection uses the
  board-level correlations for a horizontal plate (top 0.54 Ra^¼ / 0.15 Ra^⅓, bottom 0.52 Ra^0.2) or a
  vertical plate (Churchill–Chu), evaluated at the local surface temperature. Radiation uses the emissivity
  you set (solder mask ≈ 0.9).
- **Forced air** (*Forced air*, m/s, and the direction it flows in; 0 = still air): a uniform stream along the
  board over the cooled sides, for example from a fan or in a duct. The coefficient is that of a flat plate. It
  is laminar, h_x = 0.332 k/x Re_x^½ Pr^⅓, and turbulent above Re_x = 5·10⁵, so it is highest at the board's
  leading edge and falls with the distance x from it. The top and bottom are cut into 16 strips along the flow,
  finer near the leading edge, and each strip has its own mean h. The edges get the mean over the whole length.
  Forced and natural convection are combined as (h_n³ + h_f³)^⅓, so a slow stream changes little. Part bodies
  get the h at their own position. Examples, mean over a 100 mm board: 0.5 m/s ≈ 8 W/m²K, 1 m/s ≈ 12, 2 m/s ≈ 17,
  5 m/s ≈ 27 (still air, 50 K rise: ≈ 8 W/m²K on top). Parts upstream, an enclosure or a fan's swirl change the
  real flow; treat the result as the board in a clean stream.
- **The heatsink**, if enabled, is a contact on the top or bottom: a region x0, y0, x1, y1 in mm (empty =
  the whole side). Give its resistance either per area (K·cm²/W; for example a 1 mm gap pad of 3 W/m·K is
  3.3 K·cm²/W) or as a total in K/W for the whole region. The heatsink stays at a fixed temperature.

**What is not modelled:** other heat sources (other parts, other nets), an enclosure, the disturbance of the air
flow by tall parts. The result is the temperature rise from **this operating point's loss alone**.

| Setting | Meaning |
|---|---|
| Operating-point result | folder of the §6.5d run (`case.json`, `op\combined.vtu`) |
| Fab-output folder | the board's Gerbers and drill files (copper of every net, holes, outline) |
| Case name | the case goes to `Thermal\<loss run>__<name>` in the project (`<result folder>\thermal_<name>` for a run outside a project); a name already used is refused |
| Ambient temperature | air and radiation surroundings |
| Board orientation | horizontal or vertical (vertical: the board's y axis points up) |
| Emissivity | 0.9 for solder mask, ~0.05 for bare copper |
| Cooled by air | top / bottom / edges; untick a side that is covered |
| Forced air | air speed (m/s; 0 = still air) and the direction it flows in (+x: it enters at the smallest x) |
| Heatsink: side, region, resistance, temperature | see above |
| Copper k, dielectric k in-plane / through | 390 W/m·K (copper at ~100 °C); FR-4 about 0.8 / 0.3 W/m·K |
| Via plating | barrel wall thickness (µm) |
| Fine cell, Largest cell | grid near the net and towards the edges |
| Parts placed in the operating point | bodies with their own temperature (default), into the board under the leads, or left out; no effect without parts |
| Body sizes, Default height, Body k, Each lead, Body emissivity, Limits | the body model (above) |
| CPU cores (Elmer) | 1 = serial ElmerSolver; more = the mesh split into parts, solved in parallel (MPI); default 8 |

**Results** (in `Thermal\<loss run>__<name>\`: `Results\` holds the files below, `Elmer\` the solver's; for a run outside a project all in `thermal_<name>\`):

| File | Content |
|---|---|
| `thermal_report.txt`, `thermal_summary.json` | hottest point (°C, position, layer); hottest and loss-weighted mean temperature of the net's copper, also per layer; board mean; heat generated against heat leaving through top, bottom, edges, part bodies and heatsink (the balance should be within a few %); with bodies: every part's loss, pad and body temperature, heat to the board / to the air, size, body resistance, limit and margin |
| `T_stack.npz` | temperature of every stack layer on the thermal grid (for the electro-thermal step) |
| `temperature_layers.png` | temperature of every copper layer around the net; the copper edge is drawn as a contour |
| `temperature_board.png` | the whole board, hottest layer |
| `thermal_grid.vtr` | ParaView: cell temperature `T_C`, heat `heat_W_per_mm3`, conductivities `k_xy`, `k_z`, `on_board`, copper `layer` (1 = top, 0 = dielectric) |
| `open_in_paraview.py` | the prepared ParaView view (below) |
| `elmer\` | mesh, `case.sif`, `elmer.log` |
| `config.json`, `thermal_settings.json`, `run.log` | the settings and the log of the run |

**Seeing the results.** When the run ends, a box shows the report with two buttons: *Open the temperature
maps* (the two PNG files) and *Open in ParaView*. To come back to a result later use *Extract > Open a
Board-Temperature Result (maps, ParaView)...*: it lists the thermal cases of the open project and you pick
one (without a project, choose a case folder, or an operating-point run holding `thermal_<case>` folders
from before projects). The ParaView button runs `open_in_paraview.py`
(also by hand: `paraview --script=open_in_paraview.py` in that folder). In the pipeline browser (left),
click the eye icons:
- **board (z x10)**: the whole board in 3D, thickness exaggerated ten times, coloured by `T_C` from ambient
  to the hottest point (shown at start; the title gives the case and the hottest point);
- **L1 (top) … Ln (bottom)**: one copper layer each, seen from above; show one at a time (hide the board)
  for the temperature map of that layer, including the copper of all other nets around it;
- **isotherms**: surfaces at 25, 50, 75 and 90 % of the temperature rise; set the board's *Opacity* to ~0.15
  to see them inside it.

Choose `heat_W_per_mm3` in the colour list to see where the loss is put. Elmer's own result (node
temperatures in kelvin) is `elmer\mesh\thermal_t0001.vtu`.

**Electro-thermal: the losses at the board temperature.** The losses were solved at one copper temperature
(§6.5d, *Copper temperature*). The thermal case already corrects each cell's loss for its own temperature with
ρ(T), but it keeps the currents as they were solved. On a board whose hot spot is 60 K above the solve
temperature, that is a 25 % change of resistivity in exactly the copper that matters. *Extract > Electro-thermal:
Losses Again at the Board Temperature...* closes the loop:

1. Choose a finished thermal case (it names its operating point), the number of steps (default 2) and the
   memory limit.
2. Each step solves the operating point again with **every copper and via voxel at its own temperature**, taken
   from the last thermal result (PyPEEC's per-voxel resistivity). Parts with measured curves (§6.5d) that take
   *the copper temperature* are set to their own temperature: their body temperature from a case with part
   bodies, otherwise the temperature of the outer copper under them. Then it runs the thermal case again with the
   same settings.
3. It stops early when the hottest point moved less than 1 K and the copper loss less than 1 % in the last step.

The new runs go to new folders next to the start: `Losses\<run>_ET1`, `Thermal\<run>_ET1__<case>`, then `_ET2` and
so on. The start folders are only read. A step costs one loss run plus one thermal run. In each new thermal
folder, `electrothermal.txt` lists the steps so far: copper and parts loss, hottest point, mean copper
temperature and the hottest part. The loss report of an `_ET` run says which thermal result its copper
temperature came from, and its range. `combined.vtu` has the temperature each voxel was solved at
(`T_op_C`), and the thermal case after it uses that per-voxel temperature for its ρ(T) correction.
If the loop is stopped or a run fails, start it again from the same thermal case. It goes on in the folders it
made (a loss run resumes from its checkpoint; a finished thermal step is kept).
Command line: `python -m app.electrothermal <thermal case folder> --steps 2 --max-gb 16`.

**Command line:** `python -m app.thermal <config.json>`, with
`{"op_dir": ..., "fab_dir": ..., "name": ..., "settings": {...}}` (the settings keys are the fields of
`ThermalSettings` in `app/thermal.py`).

### 6.5f Run queue: several runs one after the other

Loss runs, thermal cases and electro-thermal loops take from minutes to hours, and two at once only fight for
memory. When you start one of them in a project, a box asks *Run now* or *Add to the queue*. A queued run is
prepared (folder, `case.json` or `config.json`) but not started. *Extract > Run Queue...* lists the jobs:
- **Start the queue** runs them one after the other in a separate process, so it goes on if you close the
  application (log: `queue.log` in the project folder). Before each job it waits until the job's memory is
  free (70 % of a loss run's memory limit, 6 GB for a thermal case), for at most an hour.
- A job that fails is marked *failed* and the queue goes on. A job interrupted by a stopped queue runs again
  on the next start; a loss run resumes from its checkpoint.
- Jobs added while the queue runs are taken too.
- At the end, `Reports\queue_<date>.txt` and `.csv` hold the main numbers of every job: copper and parts loss,
  hottest point, hottest part, memory, time. *Open the last summary* shows it.

Command line: `python -m app.run_queue <project>\queue.json`.

### 6.5b PyPEEC or FastHenry? When to use which

Both write the same `Zc.mat`; the SPICE step accepts either. Measured on the demonstration board (§7.1):

| | PyPEEC | FastHenry |
|---|---|---|
| Runs unattended | **yes** | no (its window needs *Run* pressed) |
| DC resistance (vs. Elmer reference 49.45 / 2.58 / 3.12 mΩ) | 49.1–51.6 / 2.1–2.3 / 3.3–4.3 mΩ with a fine enough cell | 48.9 / 2.38 / 3.11 mΩ |
| Drive loop (trace + return plane) at 100 kHz: R / L | 54.1 mΩ / 15.3 nH (0.05 mm, 1 voxel) | 53.2 mΩ / 14.9 nH |
| Drive loop at 100 MHz: L | 10.28 nH (0.05 mm, 3 voxels); 10.8 nH (1 voxel) | 10.26 nH |
| Drive loop at 100 MHz: R | 83 mΩ (1 voxel), 153 mΩ (0.05 mm, 3 voxels), 179 mΩ (0.1 mm, 5 voxels) | 215 mΩ |
| Cost of the 100 MHz point (3 solves) | 0.05 mm, 3 voxels: 21 min, 13 GB | seconds (whole 16-point sweep: ~10 min) |
| Copper shape | exact (pads, pours, holes) | pours meshed to a cell; traces as straight bars; pads as equipotential nodes |
| Large boards | expensive: one uniform grid over everything | cheap: coarse plane mesh, fine filaments only inside conductors |
| Hard limit | uniform voxels cannot follow a 7 µm skin depth across a 0.25 mm trace width | — |

Compare **loops**, not single ports: how a loop is split into "partial" self and mutual inductances depends on
how each solver models the terminals, so one port's L can differ by ~10 % between the two while the loop agrees
(here to 0.2 %). The SPICE model reproduces the loop either way.

**Use PyPEEC** (default) for: every first extraction; inductance and coupling at any frequency; resistance up
to about 1 MHz; small boards or a cropped area (a power stage, a gate loop); copper shapes FastHenry
approximates poorly; anything you want to repeat without sitting next to the computer.

**Use FastHenry** (cross-check) when: the **high-frequency resistance** sets your result — damping of
resonances and the height of conducted-emission peaks above a few MHz (CISPR 25 up to 108 MHz) — because its
graded filaments resolve the skin effect at the conductor edges and PyPEEC's uniform grid cannot afford to;
and for **large boards** where a uniform grid would need too many voxels.

A practical sequence: PyPEEC for everything, then FastHenry once for the final model of the loops whose
damping matters, and compare the two `Zc.mat` at low frequency (they should agree within a few percent).

### 6.5c Extract R and L with FastHenry (manual cross-check): every setting

The menu items are under **Extract > FastHenry (manual cross-check)**.

**Extract > FastHenry (manual cross-check) > Generate FastHenry Deck (R, L)…** opens the settings dialog. Every value starts at a
**suggestion** computed for your board and your highest frequency. A field turns orange when you change it;
**Reset** returns one field to the suggestion, **Reset all to suggested** returns everything.
If you edit a field it is kept when you later change the frequency range; untouched fields follow the new suggestion.
The text panel at the bottom is live: it reports the skin depth, node counts, smallest filaments and *warnings*.

#### Frequency sweep

| Setting | Default | Meaning | Choose |
|---|---|---|---|
| Lowest frequency (MHz) | 0.01 | first point. The SPICE model takes its **DC resistance** from here | 0.001–0.01 MHz. Not higher than 0.01 if DC resistance matters (at 0.1 MHz the loop is already inductive: current has moved) |
| Highest frequency (MHz) | 200 | last point; **also sets the skin depth used for every suggestion** | at least your highest frequency of interest (CISPR 25 reaches 108 MHz). Higher = more filaments = slower |
| Points per decade | 2 | how many frequencies per factor 10 | 2–4. The solve time is **proportional to the number of points**; 3/decade is enough for a good fit |

The dialog shows the resulting number of points. Above 25 points it warns.

#### Routed traces (FastHenry "E" segments)

| Setting | Meaning | Suggestion / advice |
|---|---|---|
| Filaments across thickness (`nhinc`) | slices of the copper thickness | smallest filament ≤ 0.6 × skin depth at the highest frequency. 5 for 35 µm copper at 100 MHz |
| Filaments across width (`nwinc`) | slices of the trace width | same rule; capped at 11. Wide traces at high frequency need many (a 1 mm trace would need ~15) and the review warns when the cap is not enough |
| Thickness ratio `rh` | how much larger each filament is toward the middle | 2 (FastHenry default): filaments smallest at the surface where the current is |
| Width ratio `rw` | same across the width | 2 |

Not enough filaments → the resistance at high frequency is **underestimated** (the review tells you up to
which frequency the layout is trustworthy). On the demonstration board the trace resistance at 100 MHz is
about 4× the DC value; with too few filaments you would see almost no rise.

#### Copper pours / planes (FastHenry "G" planes)

| Setting | Meaning | Suggestion / advice |
|---|---|---|
| Filaments across thickness (`nhinc`) | slices of the plane thickness (skin effect in the plane) | 5–6 for 35 µm at 100 MHz. **1 means uniform current: no skin effect** |
| Thickness ratio `rh` | as above | 2 |
| Mesh cell (mm) | node spacing of the plane grid | the smaller of (smallest port pad ÷ 3) and the distance to the nearest copper layer, then enlarged until (nodes × nhinc) ≤ 45 000 (about 8 minutes). Finer = more accurate current spreading, much slower |
| Contact patches | tie every plane node under a pad or via together (recommended) | on. Off = each contact is a single node: R and L then depend on the cell size |
| Follow the true pour shape | mesh the real outline (notches, cut-outs, holes); off = bounding rectangle | on. Removes nodes outside the copper with `hole rect` directives |
| Start traces at the pad edge | a trace starts at its pad's edge, the pad being one node; off = from the pad centre | on. Off overestimates short traces (a 2 mm trace was 64 % too resistive) |

#### Vias (plated holes)

| Setting | Meaning | Advice |
|---|---|---|
| Model each via as a plated barrel | a via becomes a hollow copper tube between the layers it connects, with its own resistance and inductance (four wall segments with the copper area of the real barrel). Off = ideal short between layers | on. A 1.6 mm board has about 1.05 mΩ and 0.65 nH per via (0.3 mm hole, 25 µm plating); a 0.2 mm core about 0.08 mΩ and 0.04 nH. Many vias in parallel divide both |
| Barrel plating thickness (µm) | copper on the wall of the drilled hole. **It is not in the fab files** | 20–25 µm is typical; ask your fab house. Barrel resistance is inversely proportional to it |
| Filaments across the plating (`nhinc`) | skin effect inside the barrel wall | 1 is enough below a few MHz; 5 for 25 µm at 100 MHz (suggested from the skin depth) |

Unplated holes are never modelled as conductors. The barrel runs between the layers on which the via actually
touches copper in the model; a stub beyond the last connected layer carries no current and is ignored.

**Why the cell size matters.** A return current under a trace is only a few times the dielectric thickness
wide. If the cell is larger than about 1.5× the distance to the nearest copper layer, the review warns:
inductance comes out slightly high and the high-frequency resistance far too low (measured: 4.3 mΩ with a
0.5 mm cell against 7.2 mΩ with 0.175 mm on a 0.2 mm-gap board). If a port pad is only 1–2 nodes wide the
review says how far off R and L can be (about 17 % and 10 %).

**Cost.** Roughly: time grows with the square of (nodes × nhinc) and with the number of ports and frequency
points; memory is about 23 KB per node at `nhinc` 1. 45 000 (nodes × nhinc) ran in about 8 minutes on the
development machine; 80 000 nodes at `nhinc` 1 did not finish in 30 minutes.

**What the generator does automatically (nothing to set):**

* If the trace width filaments and the plane filaments are both above 1, FastHenry 3.0 stops with
  *"Huh? filament not expected length"*. The program then writes each trace's width filaments as separate
  parallel segments. The result is identical (verified to 0.3 %); the review says when it does this.
* A copper island around a contact that is narrower than a cell (thermal-relief pad) is joined to the pour by a
  one-node bridge; copper regions without any via/port are left out; the review reports both.
* Reference points are placed exactly on plane nodes (a point between nodes makes FastHenry merge
  neighbouring nodes — the "coincident with another node" warning).

Press **Generate deck**, read the warnings dialog, save the `.inp`.

### 6.6 Run FastHenry

**Extract > FastHenry (manual cross-check) > Run FastHenry** starts FastHenry2 (working folder = the deck's folder). In its *Run Menu*:

1. The *Input file name* box may be empty even though a deck was passed — click it and paste or browse to the
   `.inp` (the path is also in the app's status bar).
2. Leave every option at its default (iterative solver, multipole, preconditioner) and press **Run**.
3. Wait. The window prints "Frequency = …" for each point. **Do not close FastHenry until the last frequency
   is printed**; `Zc.mat` is created empty at the start and grows one block per frequency.

Warnings you can ignore: *"Filaments meeting at a point, case n"* (corners), *"Trying to equiv nodes that are
already equiv'ed"* (documented as expected).
Warnings to act on: *"Multiple boundaries found around one hole region"* (a hole isolates copper: use a finer
cell) and any red **Huh?…** error (see §9).

The result is `Zc.mat` **in the deck's folder**: one impedance matrix (ports × ports) per frequency.
It is overwritten by the next run — copy it if you want to keep it.

### 6.7 Extract C (Elmer)

Capacitance is a separate, static (frequency-independent) calculation.

1. Choose **Define point port** and click one pad of every net whose capacitance you need (the trace, the
   plane above/below it, a neighbouring trace…). **Nets without a point port are not in the model** — their
   coupling is missing, not zero-by-design.
2. **Extract > Generate Elmer Case (C)…** — pick an empty output folder. It builds the 3-D board (dielectric
   layers from the stackup, air 1–10 mm above and below, 5 mm margin around the board), meshes it and writes
   `board.msh` and `case.sif`. The mesh is that of 6.10b: each net's surface from its own copper (a trace over a
   plane keeps its own surface), quadratic elements of 0.2 mm next to the copper growing to 1.5 mm, and an
   iterative solver. Up to version 1.0.6 the nets' surfaces were found by their bounding boxes, which tagged a
   net inside another's box (a trace over a plane) to both, and linear elements overestimated the capacitance:
   repeat capacitance runs made with those versions. Optionally **Open Mesh in Gmsh** to look at it.
3. **Extract > Run Elmer (Convert + Solve)** runs ElmerGrid and ElmerSolver (a minute or two; the window
   waits). The result is `cmatrix.txt` and, next to it, a readable **`cmatrix_labeled.txt`** with the net of
   every row, each pair's capacitance in pF/fF and the matrix in pF.
4. **Extract > Write Labeled Capacitance Matrix…** does the same for any existing `cmatrix.txt`.

For the capacitance of the whole board between the pins of a board model, use 6.10b instead.

`cmatrix.txt` holds pairwise coupling capacitances (the diagonal is ~0; it does not contain capacitance to
anything that was not a conductor of the run). The dielectric permittivity comes from the stackup's Dk.

### 6.8 Generate the SPICE subcircuit: every setting

**SPICE > Generate SPICE Subcircuit (R+L+C)…** asks, in order:

1. **`Zc.mat`** from PyPEEC (offered by default after an extraction) or from FastHenry.
2. **The Elmer case folder** (containing `cmatrix.txt` and the ElmerGrid mesh folder with `mesh.names`).
3. **The output file** (`.sub` or `.cir`).
4. **Subcircuit name** — default is the file name in capitals. Use a **different name for every model you
   place in one schematic**: QSpice silently gives *all* instances the *last* definition of a repeated
   `.SUBCKT` name (tested). Letters, digits, underscore; not starting with a digit.
5. **Coupling pruning (%)** (asked when there are 3 or more ports). Every pair of ports costs two helper
   ladders, so the model grows with the *square* of the port count. A pair whose coupling stays below this
   percentage at every frequency is dropped in both directions. **The dropped coupling is the error you
   accept for that pair.** Default 1 %; 0 keeps everything. The header of the file lists what was dropped.
6. **Distribute coupling capacitance?** — *Yes* (default): each net-pair capacitance is split over the ports'
   pins in proportion to the overlapping copper nearest to each pin, so a plane with several terminals gets
   its capacitance spread along it. *No*: one lumped capacitor between the first ports of the two nets.

The model is built from your frequency points with about 3.3 Foster branches per decade of the sweep
(5–16). The result dialog prints, per port, the fit error (typically < 1 %), the DC resistance `R0` and the
high-frequency inductance `L∞`, notes about mutual resistance, the pruning summary and how each capacitance
was distributed. If a warning says a fit error is large, add frequency points (or more filaments) and re-run.

**What is inside the file:** one `.SUBCKT NAME` with pins `<net>_A <net>_B` for each port (in port order), a
0 V current-sensing source per port, the self-impedance ladder of each port, one helper ladder per kept
port pair (a current-controlled current source `F` mirroring the other port's current, driving an R-L ladder,
whose voltage is injected by a voltage source `E`), and the coupling capacitors. Only R, L, C, E, F, V
elements are used, so it runs in any SPICE.

### 6.9 Use the subcircuit in QSpice

1. Add the file with `.include gate_ex_1_v4.sub` (or embed the text in a symbol).
2. Instantiate it with **one node per pin, in the order of the `.SUBCKT` line** (the header comments list
   every port and its A/B coordinates):
   `X1 <port1 A> <port1 B> <port2 A> <port2 B> … NAME`
3. Wire each port **in series with the copper it represents**: pin A on the side where you clicked first.
   Example — a gate loop: driver → *port 1 (drive trace)* → Rgate → *port 2 (gate trace)* → MOSFET gate;
   MOSFET source → *port 3 (return plane)* → driver return.
4. For a **star** on a plane, tie all the reference-side pins together and connect each capacitor (with its
   own ESR/ESL/C model) between its plane pin and its return pin.
5. Do not put the same net twice: a port replaces the piece of copper, so remove the ideal wire it
   represents from the schematic.

---

### 6.10 Board model for QSpice: the operating point's copper as a subcircuit

The operating point (6.5d) feeds simulated currents into the board. The board model goes the other way: it
puts the board into the simulation, so the simulated waveforms include the board's resistance and loop
inductance. *SPICE > Board Model for QSpice* uses the same set-up as the operating point (parts placed on
their pads, current terminals, reference) and asks how to cut it into ports:

- **One port per capacitor bank** (default). The parts across the same two nets form a bank; the bank's pads
  on each net are tied to one pin. In the schematic, one lumped capacitor per bank (its parts in parallel)
  goes between the bank's two pins. Few ports, so the extraction is short (XR800 board: 4 ports, 64 solves
  for 16 frequencies, about 1.5 h at 0.33 mm). The current sharing between the parts of a bank is not in it:
  the operating-point run shows that.
- **One port per capacitor.** Every pad is a pin and every part its own capacitor in the schematic (with the
  board's designator). The simulation then shares the current between the parts itself, at the price of
  many ports (XR800: 48 ports, 768 solves, about 12 times longer) and a subcircuit that grows with the square
  of the ports (pairs coupling less than 1 % are dropped).

The settings start from the last loss run: the same grid, the same copper temperature, and its temperature
map when the run is an electro-thermal step (the copper then has the hot board's resistance). The lowest
frequency sets the subcircuit's DC resistance; 100 Hz to 10 MHz at 3 points per decade is the default.

Each net becomes a star of ports from its reference terminal (the drive terminal on that net, REF on the
reference net) to each of its other pins. The parts are left out of the copper: the circuit's own models go
between the pins. The run folder (in `SPICE\`) holds:
- `<run>.lib`: the subcircuit `BOARD_<RUN>`, a pin list and the banks in its header;
- `<run>.qsym`: a QSpice symbol for it: the circuit's terminals on the left, grouped by net, the parts' pins
  on the right, the two pins of each bank next to each other with the bank's parts noted beside them;
- `<run>_compact.lib` and `<run>_compact.qsym`: the compact version of the same subcircuit (same name, same
  pins, see below);
- `<run>.asy` with `<run>_LTspice.sub`, and `<run>.kicad_sym` (and the same for the compact version): the
  symbol for LTspice with its copy of the model, and the symbol for KiCad, whose simulator is ngspice (§6.15);
- `board_pins.txt`: the pins in order, what to connect to each, and the fit report;
- `Zc.mat`: the impedance matrix it was fitted to.

**Full or compact.** The full model follows the extracted impedance over the whole sweep: a ten-rung ladder per
port and per coupled pair of ports, thousands of elements with nanosecond time constants. That is exact, but a
converter's transient runs one to two orders of magnitude slower than without the board. The compact model
keeps, per port, the DC resistance matrix (the shared copper's mutual resistance as a behavioural source) and the
inductance matrix at the highest frequency (one inductor per port, `K` couplings): about 170 lines instead of
5000. It leaves out how skin and proximity effect change R and L in between, so its impedance in the middle of the
sweep is off by up to 30 % (the header lists the error per frequency), and the AC copper loss is a little low.
On the buck converter of the demonstration (6 ms transient) both gave 94.12 % efficiency, the same inductor
ripple (1.51 A), turn-on spike (3.9 A) and skipped cycles, in 3 minutes instead of 68. Only the output's
switching-edge spikes of about 10 ns, beyond the 10 MHz the board was extracted to, came out larger (60 mV
peak-to-peak against 27 mV; the ripple itself was 27 mV in both). Use the compact model to simulate the converter,
the full one for impedance and loss studies over frequency. The two symbols are interchangeable. A board model
made before this version gets its compact one when *Board-Ready QSpice Schematic* (6.11) uses it first, from the
run's `Zc.mat`.

**Compact model only.** The compact model needs two frequencies of the extraction: the lowest (its DC
resistance) and the highest (its inductance). Tick *Compact model only* in the board model's settings and the
run solves just those two instead of the whole sweep (the demonstration buck: 32 sweeps instead of 256, its 16
ports at 2 frequencies instead of 16) and writes `<run>_compact.lib` and its symbol only; *Points per decade*
is then not used. The compact model comes out the same as from a full run (checked on the demonstration buck:
the subcircuit is identical line for line). There is no full model from such a run: for impedance or loss
studies over frequency, leave the option off (the default). *Board-Ready QSpice Schematic* (6.11) takes a
compact-only run as *Compact* and says so when *Full* is chosen.

In QSpice: place `<run>.qsym` in a copy of the schematic (it names the `.lib`, so QSpice adds the `.lib` line
itself), wire the circuit's drive points to the pins on its left and the bank capacitors between the pins on its
right. Net labels named like the pins keep the drawing readable: break each connection between two parts that
the board now carries, and give each part's pin the label of its board pin. Without the symbol: `.lib
<folder>\<run>.lib` and an `X` element with the pins in the listed order. Nets are not connected to each other
inside the model: the capacitors and the circuit close every path. For a board model made before the symbol
existed, `python -c "from app.qsym import write_for_lib; write_for_lib(r'<folder>\<run>.lib')"` in the program
folder writes it from the `.lib`. *SPICE > Board-Ready QSpice Schematic* (6.11) does the schematic edit for you.

Checked on the XR800 board (bank model, coarse 0.66 mm grid): QSpice's AC impedances of the subcircuit
match the extracted matrix within 0.5 % for the self and the strong mutual terms from 1 kHz to 10 MHz
(worst 4.7 % of the self-impedance on a weak cross-net coupling), and a 200 µs transient with 10 A at 125 kHz
stays stable although a few mutual helper ladders need negative values.

### 6.10a Loop inductances: hot loop, gate loops, common-source inductance

Every board model run also gives the inductances a converter layout is judged by, by name:

- **Commutation (hot) loop** of each half bridge, through each capacitor bank across it: bank + pin → high-side
  drain, high-side source → low-side drain, low-side source → bank − pin. With one port per capacitor (6.10),
  each capacitor gives its own loop, and a line for all of them in parallel.
- **Gate loop** of each switch: the driver's output → the gate resistor (and any other part in series) → the
  gate, then from the source (the Kelvin source when the part has one) back to the driver's return.
- **Common-source inductance** of each switch: the mutual inductance between its commutation loop and its gate
  loop, both taken in the conducting direction. It is positive when the gate loop returns through the power
  loop's source copper; the voltage L_cs × di/dt it induces works against the gate drive while the current
  rises, so it slows the switching edge.

**No extra solve.** The figures come from the board model's impedance matrix (`Zc.mat`). The loop current
enters the copper at one pin and leaves it at the next, so the loop impedance is the copper's impedance for
that pattern of pin currents. The result does not depend on which pins are the references. L is given at the
highest frequency of the run (what a switching edge sees) and at the lowest one, with R at the lowest. The
figures cover the board's copper only: a capacitor's ESL and the switch package's inductance are not in them.

**What the board model needs.** The loops are found from the pins of the board model (6.10), that is, from
the parts and current terminals of the operating point's set-up (*Place Parts and Terminals*, 6.5d):
- a switch is a part with drain and source terminals (`Q1_D`, `Q1_S`) or collector and emitter terminals
  (`_C`, `_E`). Two switches form a half bridge when the high side's source is on the low side's drain net,
  and a capacitor bank across the high side's drain net and the low side's source net closes the hot loop;
- for a gate loop, the switch also needs its gate terminal (`Q1_G`, and `_KS` for a Kelvin source), and the
  driver must be on the board: a terminal on its output pad and one on its return pad (a gate-driver IC's OUT
  and GND, or the pins of the connector that brings the drive in). A gate resistor between them goes in as a
  component. A resistor from the gate to the source net is taken as a pull-down and left out of the loop.

A run without gate terminals gives the hot loop and says what is missing. For the loops alone, *Compact model
only* (6.10) is enough: it solves just the two frequencies that are reported.

**Where they appear.**
- In the run folder: `loops.txt` (the list below), `loops.csv` (L and R of every loop at every frequency of
  the run) and `loops.json`. The same list is added to `board_pins.txt` and to the message at the end of the run.
- *SPICE > Loop Inductances of a Board Model (hot loop, gate loops)…* shows them for any finished board model
  run (the newest is offered). For a run made before this version, it writes the three files into the run
  folder; files that are already there are not overwritten.
- The PDF report (6.5d) has a section *Loop inductances*, taken from the project's newest board model run.

**Example: the demonstration buck.** A compact-only bank model was run (cell 0.16 mm, 1 kHz and 10 MHz, 25 °C).
The switches' gate pins and the drive connector's pins were terminals (`Q1_G`, `Q2_G`, `J3_1`, `J3_2`, `J3_3`,
`J3_GND`), and R2, R4, R6 and R7 were components. That is 26 ports, 52 solves, about 1 h 20 min:

| Loop | L at 10 MHz | L at 1 kHz | R at 1 kHz | Path |
|---|---|---|---|---|
| Commutation loop Q1/Q2 via BANK2 (C4–C6) | 0.748 nH | 1.416 nH | 1.53 mΩ | BANK2 + → Q1 D, Q1 S → Q2 D, Q2 S → BANK2 − |
| Gate loop Q1 | 11.95 nH | 14.31 nH | 57.7 mΩ | J3_1 → R2 → Q1 G, Q1 S → J3_2 |
| Gate loop Q2 | 18.27 nH | 24.77 nH | 75.1 mΩ | J3_3 → R4 → Q2 G, Q2 S → J3_GND |
| Common-source inductance Q1 | 0.202 nH | 0.321 nH | | |
| Common-source inductance Q2 | 0.287 nH | 0.450 nH | | |

The hot loop agrees with a run of the same board without gate terminals (0.750 nH): more pins do not change it.
The gate loops are long because the drive comes in through the connector J3 at the board's edge. A driver IC
next to the switches would shorten them. R6 (Q1) and R7 (Q2), from the gate to the source net, were correctly
left out as pull-downs.

### 6.10b Copper capacitance: the board model up to about 200 MHz

The board model (6.10) has the copper's resistance and inductance between its pins. *SPICE > Copper
Capacitance for a Board Model (Elmer)…* adds the capacitance between the nets' copper: the switch node to
ground, the input plane to the output plane, a gate trace to the drain copper. With it the model also covers
switching edges, ringing and conducted EMI up to the frequencies where the board itself starts to resonate. The
parts' own capacitance is not in it: a MOSFET's Coss, a diode's junction and the capacitors belong to the
circuit's models, as before.

**What it does.**
1. The board open in the application is meshed in 3-D: the dielectric layers of the stackup, air above and
   below, and the copper of **every net** of the board cut out of them. Each net's surface comes from its own
   copper, so a ground pour around everything keeps only its own surfaces. The elements are quadratic
   tetrahedra, about the chosen cell size next to the copper (0.2 mm by default), growing slowly to 1.5 mm
   3 mm away.
2. Elmer (StatElecSolve) gives the capacitance between every pair of nets. Nets with no pin in the board model
   (a diode's anode net, a signal trace) are floating copper: they are eliminated from the matrix (no charge on
   them) and their coupling goes to the nets around them.
3. Each net pair's capacitance is split over the two nets' pins: the region where the two nets' copper comes
   within one dielectric thickness of each other is sampled, and every sample goes to its nearest pin of each
   net. A plane with pins along its edge gets its capacitance spread along that edge, not lumped at one pin.
4. The board model is written again with these capacitors between its pins: `<run>_C.lib` and
   `<run>_compact_C.lib` (whichever versions the run has), each with its `.qsym`, `.asy` (and `_LTspice.sub`) and `.kicad_sym`. They have the same pins as the
   board model, and the subcircuit is `<NAME>_C`. The run's own files are not changed. `board_cap.txt` in the
   run folder lists the capacitance of every net pair and every capacitor; a window shows it at the end of the
   run (it scrolls; *Open the folder* opens the run folder). The Elmer case goes to
   `C_Elmer\<run>_cap` (a new folder each time; about 330 MB for the demonstration board, mostly the mesh: it
   can be deleted afterwards, the figures are in `board_cap.txt`).

**Settings.**
- *Board model run*: the newest board model run of the project is proposed. The board must be the one open in
  the application, because its copper is meshed.
- *Mesh cell next to the copper* (0.2 mm): finite elements overestimate capacitance, and a finer mesh lowers the
  figures towards the true value. Half the cell costs four to five times the memory and time.
- *Check the mesh* (on): a first solve at twice the cell size. `board_cap.txt` then says how much the figures
  changed between the two (about a third more time).

Elmer is found in the folder set with *Extract > Set Elmer Bin Directory*, or in
`C:\Program Files\Elmer 9.0-Release`. The run happens in a separate process, with a Stop button.

**In the simulation.** *Board-Ready QSpice Schematic* (6.11) has the option *With the copper capacitance*
whenever the run has the `_C` versions. Or place `<run>_C.qsym` (or the compact one) instead of the board
model's symbol: the pins are the same.

**Up to which frequency.** The model is lumped: per net an inductance between its pins and the capacitance at
the pins. That holds while the copper between neighbouring pins is short against the wavelength (a tenth of it
is about 8 cm at 200 MHz in FR4), and while the board model's inductance is that of the frequencies in
question. The compact model takes its inductance at the highest frequency of the board model run, so for EMI
studies run the board model up to 100–200 MHz (*Compact model only* is enough). Its resistance stays the DC
one, so the damping at those frequencies is somewhat low. The capacitance is also only as finely distributed as
the pins are.

**Example: the demonstration buck** (the compact-only board model of 6.10a, 12 nets, of which D1-A and D2-A have
no pin): 125 capacitors, 22.1 pF in all, in 22 minutes with the check (13.5 minutes for the 0.2 mm solve). The largest are:

| Nets | C |
|---|---|
| GND – output (J2 pin 1) | 7.19 pF |
| GND – input after L1 (C4 pad 1) | 5.37 pF |
| GND – input connector (J1 pin 2) | 3.66 pF |
| GND – switch node (J3 pin 2) | 1.84 pF |
| GND – D2 cathode (gate drive) | 1.13 pF |
| switch node – Q2 gate | 0.20 pF |

These are 1 to 5 % above the figures of versions up to 1.0.11 (21.7 pF in all), which left the copper layers'
own thickness beside the copper out of the mesh: no field passed through a copper layer's plane except at the
conductors, so the traces' sidewalls had no fringing field. That slab is now meshed (air on the outer layers,
the resin on inner ones), which also doubles the mesh. On a board with inner planes the old mesh made the
dielectric layers separate pieces and the solve did not converge; see §6.16 for that and for the solver
fallback.

**Checks** on that board:
- *The model adds up.* QSpice's AC impedance between a pin of two nets (all other nets floating) gives the
  effective capacitance of the Elmer matrix to four digits: 7.151 pF output – GND, 2.243 pF switch node – GND,
  1.683 pF input – switch node. So the split over the pins loses nothing.
- *Mesh* (measured with versions up to 1.0.11). The same board at 0.4, 0.2 and 0.1 mm gave figures that fall with the cell, as finite elements should.
  The 0.2 mm figures are within 1.8 % of the 0.1 mm ones in the median and 6.8 % at most (31 minutes at 0.1 mm);
  the 0.4 mm figures are within 6.3 % and 21 %. About half of the difference the mesh check reports is what is
  left at the chosen cell.
- *Plausibility.* The input plane (C4 pad 1) overlaps the bottom ground pour by 135 mm² across the 1.51 mm core
  (εr 4.5): 3.55 pF as a parallel plate. Elmer gives 5.37 pF, the rest being the fringing field and the ground
  pour beside it on the same layer.

### 6.11 Board-ready QSpice schematic: the circuit on the board model, written for you

*SPICE > Board-Ready QSpice Schematic* writes a **copy** of the circuit's schematic with the board model in it:
the board symbol above the drawing, and every connection the board's copper now carries going through the
board's pins. Your schematic is not changed; the copy goes next to it (`<name>_on_board_compact.qsch` or
`<name>_on_board.qsch`, never over an existing file), so its `.lib` and DLL paths still work.

1. Choose the board model (the newest one of the project is proposed), its version (*Compact*, the default, or
   *Full*, see 6.10) and the circuit's `.qsch` (the schematic
   the loss run's waveforms came from is proposed: the same name as the `.qraw`). *Read* checks that the
   drawing reads the way QSpice reads it (its own netlist, QUX).
2. The table lists the board's terminals and, for each, the schematic pin it stands for (`Part.pin`):
   - from the loss run: a terminal given the current `I(X)` with the factor -1 (current into the board =
     -I(X)) is pin 1 of X, with +1 pin 2. A node that joins only two pins is followed outward: a 0 V
     current-sense source in series with a MOSFET drain ends at the source's outer pin, which is where the
     board is (the loss run keeps this mapping from this version on; older runs fall back to names);
   - by name: `Q2_D` is pin D of Q2, `L1_IN` / `L1_OUT` pins 1 / 2 of L1. A connector (J1, J2) is usually
     not a part of the schematic: choose its source or load pins yourself (`V1.+`, `Rload.2` ...).

   The board's part pins need no choice: `C4.2` is pin 2 of the schematic part C4 (pad 1 = pin 1).
3. *Write the schematic*. On every net the board carries, the wiring is kept where it joins pins of the same
   board pin and cut half way between pins of different board pins; each piece gets a net label named like its
   board pin (a bank's capacitors keep one bus and one label). The other parts on such a net follow the part
   they belong with: a gate driver's reference goes to its MOSFET's source pin, found through the nets the board
   does not carry; anything else (a voltage-sense source, the control circuit's ground) goes to the net's home
   pin: the pin at an independent source, else a connector's. The circuit's ground stays the ground: the ground
   net's home pin is labelled `GND`. The control circuit is not redrawn. The labels carry the board pins' long
   names, so a label whose text would land on a part's text, a part, another label or a wire is moved to the
   end of a short stub (with a bend where needed) that leads its text into free space. QSpice places a net
   label's text by the wires at its point, not by its justification, so the stub decides where the text goes.
   In a crowded spot the stub can be long (up to about 1700 units on the demonstration buck, around C7 and R1).
4. Before the file is written, QSpice netlists the result and the app checks it: with the board's pins of each
   net shorted together it must be the original circuit element by element, every pin must sit on its board
   pin, and no two board pins may share a node. When a choice is wrong (two terminals of one board net on two
   different nets of the schematic, for example a drain terminal on the MOSFET's drain instead of the sense
   source before it) nothing is written and the message names the pins.

The result lists every choice it made, so a different one (a driver referenced to the ground plane instead of
the source pin) is a label to change in QSpice. Add your `.save` / `.tran` changes there too: the directives are
copied as they are. Checked on the buck converter of the demonstration: the netlist is the same, element by
element, as the hand-edited board schematic of the video.

### 6.12 Conducted emissions (CISPR 25): LISN, EMI receiver and limits

*SPICE > Conducted Emissions (CISPR 25, LISN + EMI Receiver)* simulates the conducted emission test of CISPR 25
(voltage method, 150 kHz to 108 MHz) on a QSpice circuit and compares the result with the limits. Use it on the
board-ready schematic (6.11) with the copper capacitance (6.10b): the board's inductances, their coupling and the
copper's capacitance are then part of the path the noise takes to the supply. Your schematic is not changed: the
test bench is a netlist in a new run folder, `EMI\<schematic>\` in the project (next to the schematic, in
`EMI\`, when it belongs to no project).

**The test bench.** The app takes QSpice's own netlist of the schematic, cuts the supply source out of the
circuit and lets it feed the circuit through a LISN (line impedance stabilisation network, also called an
artificial network) in each supply line, the circuit of the book this test follows (Hansen & Barchanski, *EMC
Simulation of Electronic Systems*, Fig. 2.24 and Ch. 10): 5 µH in the line, 1 µF from its supply side to the
table, 100 nF from its circuit side to the measurement port, 1 kΩ there and the receiver's 50 Ω, all grounded
to the metal table. The table is a node of its own (`EMI_TABLE`); the circuit's ground stays node 0, and the
receiver voltages are taken against the table. The supply's negative side is tied to the table by 1 MΩ, which
only fixes the DC level.

| Setting | Meaning |
|---|---|
| QSpice schematic | the circuit; the last board-ready schematic written is proposed |
| Supply source | the independent voltage source that supplies the circuit; a DC source on a pin of the board model, or with a series resistance, is proposed |
| LISN | 5 µH (CISPR 25) or 50 µH (CISPR 16-1-2, the same circuit with the larger inductor) |
| Supply return | *through its own LISN* (two LISNs: a circuit grounded remotely in the vehicle) or *grounded at the table* (one LISN, in the positive line: a circuit grounded within 200 mm) |
| Limits | CISPR 25 class 1 to 5 (5 is the strictest) |
| Supply wires | the wires from the LISNs to the circuit: 200 mm, 50 mm over the table (CISPR 25), conductor diameter, spacing of the two; each wire's inductance, the mutual inductance, the capacitance to the table and between the wires, from the formulas of round wires over a ground plane, as two lumped sections. Unticked: the LISNs sit at the circuit's pins |
| Capacitance to the table | the common-mode path: a circuit node and its capacitance to the table (a switch node through a MOSFET's tab insulation to a grounded heat sink: tens of pF; the circuit's ground through the case). Without any, only the differential-mode noise is seen, and the two lines read the same |
| Stop time | the end of the transient run; the schematic's `.tran` is proposed |
| Record | the end of the run that the receiver reads: it must be the steady state, after the soft start. At least 0.4 ms (the 9 kHz filter needs it); 1 ms is the default |
| Max. time step | QSpice's largest step over the whole run, 2 ns by default (at most 4.6 ns for 108 MHz) |
| Simulator | QSPICE64 (faster) or QSPICE80 |

The run (`testbench.cir`) has the schematic's directives with its `.tran` replaced, its `.step`, `.ac`, `.op`
and `.save` lines left out (listed in the notes), and `.save` of the receiver voltages only, so the file stays
small. Relative `.lib` paths are made absolute and DLLs that the netlist names are copied beside it.

**The receiver** (CISPR 16-1-1, as a time-domain receiver does it). The record is made uniform (1 ns),
detrended so that its two ends meet, and transformed once. For each receiver frequency (every 4.5 kHz below 30
MHz, every 60 kHz above) the spectrum is weighted by a Gaussian filter of the band's 6 dB bandwidth (9 kHz below
30 MHz, 120 kHz above) and transformed back: the receiver's IF envelope over the record. The **peak** detector
is its largest value, the **average** detector its mean, over the part of the record that the record's ends do
not reach through the filter. The reading is calibrated like a receiver's: a sine of amplitude A reads A/√2.
The **quasi-peak** detector (CISPR 16-1-1) follows the envelope: it charges with 1 ms while the envelope is
above it and discharges with 160 ms (550 ms above 30 MHz), and a critically damped meter of 160 ms (100 ms)
reads its output. The record is the steady state, so it is taken as repeating: the detector's periodic state
is solved for directly, without simulating the half second the detector needs to settle.
For a signal that repeats faster than the bandwidth (a converter switching at 100 kHz, below 30 MHz) all three
detectors read the same, as the harmonics of the switching frequency; above 30 MHz (120 kHz) the same converter
is a pulsed signal for the receiver and the peak reads higher than the average, as in a real test.

**Limits.** CISPR 25's average limits of the book's Table 10.1 (after Adamczyk, 2018): LW 0.15 to 0.30 MHz, MW
0.53 to 1.8 MHz, SW 5.9 to 6.2 MHz, CB 26 to 28 MHz, VHF I 30 to 54 MHz, TV I 41 to 88 MHz, VHF II 68 to 87
MHz and FM 76 to 108 MHz, for classes 1 to 5; the peak limits are 20 dB above them (checked for class 5 against
the published peak limits of LW, MW, CB and FM). No quasi-peak limits are given: I could not check them against a
published table, so they are left for you to enter (`"qp"` of each band in `emi_limits.json`). A band passes
CISPR 25 when it is under the average limit and under the peak or the quasi-peak limit; when a band is over the
peak limit but under the average limit and has no quasi-peak limit, the summary says so. **Check the limits
against your copy of the standard or the customer's specification**: they are written to `emi_limits.json` in
the run folder; after you edit that file the run can be evaluated again without simulating
(`python -m app.emi <run>\config.json --evaluate` in the application's folder).

**The result.** A window with the spectra of both lines (peak, quasi-peak and average, dBµV) against the limit
lines, and a table per band and detector: the highest level, where, the limit and the margin (limit minus level:
negative is over the limit), the band's verdict, and the smallest margin of all. The run folder keeps it: `emi_spectrum.png`,
`emi_spectrum.csv` (every receiver frequency), `emi.txt`, `emi_result.json`, and the test bench with its
waveforms (`testbench.cir`, `.qraw`: open the `.cir` in QSpice to look at the LISN voltages, `V(EMI_P_RX)` and
`V(EMI_N_RX)` against `V(EMI_TABLE)`).

**How long.** The board model makes the run slow: its small inductances and the copper's capacitance ring at
hundreds of MHz at every switching edge. On the demonstration buck (100 kHz, 4.6 ms at 2 ns, QSPICE64) the bench
took 20 s without the board model, 3 minutes on the compact board model and 6 to 10 minutes with its copper
capacitance. Make the run no longer than the circuit needs to settle: start a long soft start with a shorter
one for this test, or start from the operating point.

**Checks.** If the record is 0.8 ms or longer, the receiver also reads its two halves separately and reports
the largest difference between them in any band's highest level (bands more than 40 dB under the limit are
skipped). Over 3 dB is reported as *not steady*: start the record later. The demonstration buck's settled record
differs by 2.3 dB; a record taken during its soft start differs by 5.9 dB.

How the app was checked:
- The receiver alone: a sine reads its rms value to 0.01 dB, the filter is 6.02 dB down at ±4.5 kHz, and a
  100 kHz pulse train reads its Fourier harmonics below 30 MHz with peak and average equal.
- The quasi-peak against the pulse response of CISPR 16-1-1 (impulses of 0.316 µVs below 30 MHz and
  0.044 µVs above, which a receiver must read as 66 dBµV at 100 Hz):

  | Repetition | Band B (9 kHz): app, standard | Band C (120 kHz): app, standard |
  |---|---|---|
  | 100 Hz (absolute) | 66.6 dBµV, 66 ±1.5 | 65.9 dBµV, 66 ±1.5 |
  | 1000 Hz | +4.6 dB, +4.5 ±1.0 | +8.6 dB, +8.0 ±1.0 |
  | 20 Hz | -7.5 dB, -6.5 ±1.0 | -10.6 dB, -9.0 ±1.0 |
  | 10 Hz | -12.0 dB, -10.0 ±1.5 | -16.0 dB, -14.0 ±1.5 |

  At 1 kHz and more, which is where a converter's emission repeats, it is within the standard's tolerance. At
  20 Hz and less the detector with the standard's nominal time constants reads 1 to 2 dB low (the same with the
  detector alone, so it is the textbook detector, not the filter): slow bursts would read a little optimistic.
- The demonstration buck (12 V to 5 V, 100 kHz, an input filter of 47 µH and 27 µF), two LISNs, no wires, no
  capacitance to the table. Without the board model the LISN reads -1 dBµV at 200 kHz and -49 dBµV at 1 MHz:
  the filter's attenuation, as a hand estimate gives. On the compact board model it reads a flat comb of
  about 12 dBµV from 1 to 30 MHz, rising to 25 dBµV at 100 MHz, the same with and without the copper's
  capacitance. A flat comb is what impulses at the switching edges give: the hot loop's current step couples
  into the input wiring through the board's mutual inductances (about 14 pH would do it), past the filter.
  No input filter removes this: the layout does.
- The simulation itself: the band maxima agree within 1.5 dB (2.2 dB in SW) at time steps of 2, 1 and 0.5 ns,
  within 1 dB with tolerances 10 to 1000 times tighter (reltol 1e-4, vntol 1 nV), and within about 1 dB between
  QSPICE64 and QSPICE80.

**Limits of the model.** The common-mode path is only what you enter as capacitance to the table. The board
model is lumped, for up to about 200 MHz (6.10b). The LISN is the standard's ideal circuit (a real one departs
from it above 108 MHz). The supply wires are two lumped sections. The quasi-peak reads 1 to 2 dB low for
repetition rates of 20 Hz and less (above). The limits must be checked against the standard you test to.

### 6.13 Compare two runs

*Extract > Compare Two Runs* puts two runs of the same kind side by side: two layouts of a board, the board
before and after a change, two operating points, two cooling cases, the circuit with and without a filter. It
reads only the results the two runs saved: nothing is computed again (a comparison takes a second or two) and
nothing in the runs is changed.

Choose run A and run B from the list of the project's runs (newest first, with their kind), or *Browse...*
for a run elsewhere (the run folder or its `Results` folder). The window says whether the two can be compared;
*Compare* is enabled only for two runs of the same kind.

| Kind | What is compared |
|---|---|
| Operating point (Losses) | total losses, copper and the parts' ESR; highest J (rms, peak, in a via barrel); highest voltage drop; copper loss per net and per layer; ESR loss and rms current per part; rms current per terminal |
| Board temperature (Thermal) | highest temperature, copper highest and mean, board mean; highest and mean per layer; heat generated and where it leaves (top, bottom, edges, heat sink, part bodies); body temperature per part and its margin to the part's limit |
| R, L extraction and board model | R and L of every port at every frequency the two have in common; the named loops (L, R) and the common-source mutual inductance, when both have them (SPICE > Loop Inductances, [§6.10a](#610a-loop-inductances-hot-loop-gate-loops-common-source-inductance)) |
| Conducted emissions (EMI) | per line, band and detector (peak, quasi-peak, average): the highest level and the margin to the limit |

**The result.** A window with a chart and a table, and a new folder `Compare\<A>_vs_<B>\` in the project (beside
run A's folder outside a project) with `compare.txt` (the table), `compare.csv` (the same, for a spreadsheet),
`compare.png` (the chart) and `compare.json`.
- *What differs in the settings*: the saved settings that are not the same in the two runs (grid, frequencies,
  copper temperature, the current waveforms, cooling, the EMI options and limits). Read it first: it says what
  the comparison is a comparison of.
- The table: A, B, B - A and the change in %. Losses, currents, R and L get a change in %; temperatures and
  dB levels only the difference (a change in % of a temperature in °C means nothing).
- Rows are matched by name: nets, parts, terminals, ports, loops, bands. Something that exists only in one run
  (a part added, a terminal renamed) is shown with `-` on the other side.
- The chart: losses per net and per part (operating point); B - A of the temperatures and of the parts with the
  largest change (board temperature: a 2 K change is invisible on bars from 0 to 130 °C); loop inductances and
  common-source inductance, or the ports with the largest change (R, L); the two spectra (emissions: the
  highest level within each 1/60 decade, peak and average, with the limits of A).

A check of a comparison: the demonstration buck's operating point with the copper at 25 °C against another with
the copper at 20 °C gives a copper loss 1.9 % lower, which is copper's resistance coefficient (0.39 %/K) times
5 K. The settings list shows the other differences between those two runs (the grid, the terminal names).

From the command line (in the application's folder): `python -m app.compare <run A> <run B> [output folder]`.

Loops are matched by their names, which name the capacitor bank they close through: when a layout change moves
the loop to another bank (`via BANK2` becomes `via BANK3`) the two appear as two different loops; compare them
in `compare.csv`.

### 6.14 Parameter sweeps: copper, dielectric, parts left out, copper temperature

What if the copper were 70 µm instead of 35, the core thinner, or one capacitor of the bank left out? A
parameter sweep answers that without redrawing the board: the same operating point (or board model) runs once
per value of one parameter, on a copy of the board with that parameter changed. The board in the application
is not changed.

**Starting one.** *Extract > Parameter Sweep*, then *Operating point* or *Board model*: its dialog opens as
usual (waveforms and mapping, grid, frequencies) and its settings are the settings of every run of the sweep.
The question *Run now / Add to the queue* of those two analyses has a third button, *Parameter sweep...*, that
does the same. Then the sweep dialog:

| Setting | Meaning |
|---|---|
| Parameter | *Copper thickness* (µm), *Dielectric thickness* (mm), *Parts left out*, *Copper temperature* (°C) |
| Layers | copper: all copper layers, the outer or the inner layers, or one layer; dielectric: one layer or all of them. The present thickness is shown |
| Values | the values, separated by commas (`35, 70, 105`). A value equal to the board as drawn is left out (that run is there already) |
| Parts | the parts to leave out: each one on its own (one run per part), or all of them together (one run) |
| Also run the board as drawn | the reference the other runs are compared with (on by default; its run gets the run name you gave) |
| Sweep name | the folder `Sweeps\<name>` |

*Review the runs* builds every run and lists its grid, a rough time and the memory; *Queue the runs* puts them in
the project's run queue ([§6.5f](#65f-run-queue-several-runs-one-after-the-other)), one folder each:
`Losses\<run>` for the board as drawn and `Losses\<run>__<change>` for the others (`SPICE\` for a board
model). Start the queue when the computer is free: the runs go one after the other, each when enough memory is
free, e.g. overnight.

**The summary.** When the queue has run the sweep's runs it writes `Sweeps\<name>\sweep.txt`, `sweep.csv` and
`sweep.png`; *Extract > Parameter Sweep Summary* shows it (also part way, with the runs that have finished).
Every run is a column (R1 the board as drawn) with the same rows as *Compare Two Runs* ([§6.13](#613-compare-two-runs)):
losses per net, layer and part, J, voltage drop and terminal currents for an operating point; the named loops,
the common-source inductance and the port R and L for a board model. Losses, currents, R and L carry the change
against R1 in brackets. The chart plots the main figures against the parameter: the total and copper losses, the
highest J and voltage drop (operating point), the loop inductances and common-source inductance (board model).

What each parameter does to the model:
- *Copper thickness*: the thickness of the copper of the chosen layers; the copper shapes stay as drawn. With
  the fast z grid the copper stays one cell high and its resistivity is scaled ([§6.5d](#65d-operating-point-losses-current-density-and-voltage-drop-from-current-waveforms)), so the grid does not grow.
- *Dielectric thickness*: the copper-to-copper spacing, which sets the inductance of a loop closed through two
  layers. When the chosen layers differ in thickness now, every run gives them all the same value (the dialog
  says so).
- *Parts left out*: the part is not on the board in that run. In an operating point the other parts take its
  current; in a board model its pins are gone (a bank of three becomes a bank of two).
- *Copper temperature*: the copper's resistivity, all else the same.

A board model made with the loss run's temperature map (copper resistivity per voxel) is swept with the
copper temperature of the dialog instead: the map belongs to the grid of the board as drawn.

From the command line (in the application's folder): `python -m app.sweep <project>\Sweeps\<name>` writes the
summary again.

### 6.15 LTspice and ngspice: waveform files and board model symbols

QSpice, LTspice and ngspice write their waveforms in the same SPICE *raw* format, and the board model is plain
SPICE (resistors, inductors with `K` couplings, controlled and behavioural sources, capacitors), so all three can
be used on both ends (LTspice with a copy of the model, see below): the operating point reads their waveform files, and the board model comes with a symbol
for each of them. ngspice has no schematic of its own: on Windows its schematic front end is KiCad's simulator,
so its symbol is a KiCad symbol library.

**Waveform files.** *Operating Point from Current Waveforms* (§6.5d) and *DC bias from a simulation* (§6.5d,
curves) open `.raw` files as they open QSpice's `.qraw`:
- *LTspice*: the `.raw` of a transient run, as it is (binary or `-ascii`, compressed or not). LTspice saves
  every current unless the netlist says otherwise. Stepped runs (`.step`): the first step.
- *ngspice*: `ngspice -b -r out.raw circuit.cir`, or `write out.raw all` in a `.control` block. ngspice saves
  only the currents of voltage sources and inductors unless the netlist has `.options savecurrents`: add it to
  get the capacitors' and resistors' currents. ngspice writes the names in lower case and its own way
  (`i(@c4[i])`, `i(l2)`, `v(out)`); they are offered as `I(C4)`, `I(L2)`, `V(OUT)`. A file with several
  analyses (an `.op` before the `.tran`) gives the transient.
- The netlist beside the file with the same name (`<name>.net`, which LTspice writes, or `<name>.cir`) gives the
  directions, `I(C4) [in -> 0]`: in all three simulators `I(X)` enters the part at its first node.
- AC analyses are refused: the operating point needs a time record.

Checked on an open-loop copy of the demonstration buck's power stage (the same parts, ideal switches, 2 ms)
run in all three: the rms currents of C1 to C15, L1 and L2 over the last 100 µs agree within 0.1 %.

**Board model symbols.** Every board model (§6.10), its compact version and the `_C` versions with the copper
capacitance (§6.10b) come with three symbols beside the `.lib`, all with the same pin layout (the circuit's
terminals on the left, the banks' pin pairs on the right):
- `<run>.qsym` for QSpice;
- `<run>.asy` for LTspice: copy it into the folder of your schematic (LTspice looks for symbols there) and
  place it. It names `<run>_LTspice.sub` with its full path, so no `.lib` line is needed. That file is the same
  subcircuit with `Rser=0` on every inductor. LTspice puts 1 mΩ in series with every inductor that has neither
  an `Rser` nor a `K` coupling. That is as much as the milliohm resistors of the full model's ladders, so the
  full model came out wrong and took over ten minutes instead of seconds. ngspice refuses `Rser` on an inductor,
  hence the separate copy. Without the symbol, in LTspice: `.lib <folder>\<run>_LTspice.sub` (not the `.lib`)
  and the `X` line;
- `<run>.kicad_sym` for KiCad: add it in *Preferences > Manage Symbol Libraries* and place the symbol. Its
  `Sim.Library`, `Sim.Name` and `Sim.Pins` fields give KiCad's simulator the `.lib`, the subcircuit and the
  pin order, so it simulates without further settings.
- ngspice without KiCad: `.include <folder>\<run>.lib` and the `X` line of `board_pins.txt`.

For a board model made before this version: `python -c "from app.symbols import write_for_lib;
write_for_lib(r'<folder>\<run>.lib')"` in the program folder writes the `.asy`, `_LTspice.sub` and `.kicad_sym`.

Checked by driving the board model's pins with two pulsed currents and comparing every pin voltage with QSpice:
the compact model of the demonstration's gate loops (36 pins) differed by at most 0.7 % in LTspice and 0.3 % in
ngspice (of the largest pin voltage), its `_C` version with 126 capacitors by 0.8 % and 0.15 %, the full model
of the buck (22 pins, 4700 elements) by 1.3 % and 0.2 %. KiCad 10 read the symbol, wrote the `.include` and
netlisted all 22 pins in the subcircuit's order. Run time of that full model: 5 s in QSpice, 10 s in ngspice,
8 to 15 s in LTspice; the compact models run in one to five seconds everywhere.

Drive the board model as the circuit does. A pulsed current source wired straight to two pins with nothing
across it forces its edges through the board's inductance; LTspice's integration then rings and gives a
different answer (QSpice and ngspice do not). Any real circuit has a path across the source (a switch's
capacitance, a capacitor, a resistor): with 50 mΩ across each source the three simulators agreed as above.

What stays QSpice-only: the board-ready schematic (§6.11) and the conducted-emissions test bench (§6.12), which
write and run QSpice schematics.

### 6.16 Boards with more than two layers: blind and buried vias

Inner layers are imported like the outer ones: each one is a copper layer of the stackup (§6.3), numbered
from the top down. What a multilayer board adds is the **hole that does not go through**: a *blind* via joins
an outer layer to one or more inner layers, a *buried* via joins inner layers only. Such a hole carries
current, heat and charge between its own layers and is no connection at all on the others, where other nets
may run right under or over it.

**Where the layers come from.** CAD tools write one drill file per layer pair. Each drill file's layers
are read from:
1. its X2 comment, which KiCad and current Altium write in the header:
   `; #@! TF.FileFunction,Plated,1,2,Blind` (layers 1 to 2), `…,Plated,2,3,Buried`, `…,Plated,1,4,PTH`;
2. else KiCad's file names for the pairs, `<board>-front-in1.drl`, `<board>-in1-in2.drl`,
   `<board>-back-in2.drl` (also `-L1-L2`-style names);
3. else nothing: the file's holes are through holes, as before.

The layer-mapping dialog (§6.1) shows what was found in the *Holes join* column and lets you set it for a
file that says nothing (Altium before X2, Xpedition, Allegro: look at the drill report of your CAD tool for
the layer pairs). What you set is saved with the project and used again on reload and by the board
temperature (§6.5e). On the board, a blind or buried hole has an orange ring; the status bar names its
layers ("blind, top to inner_01").

The X2 comment also says *Plated* or *NonPlated*, so KiCad's `-PTH.drl` and `-NPTH.drl` are no longer
"plating unknown". KiCad writes blind and buried vias into the IPC-356 netlist as `307` records, which were
skipped before: those vias now get their net from the netlist like any other.

**What uses it:**

| Where | A blind/buried hole … |
|---|---|
| Net names (netlist, *Nets from copper connectivity*) | joins copper only on its own layers; a netlist record at the hole names copper only there |
| PyPEEC (R/L, operating point, board model) | is a column only from its first to its last copper layer; holes of different layer pairs are separate groups, each with the resistance of its own barrels |
| FastHenry | has barrel walls only between its own layers |
| Elmer capacitance (§6.7, §6.10b) | is a cylinder only through its own layers |
| Board temperature (§6.5e) | adds its barrel copper only to the dielectrics between its layers |

**Checked** on a 4-layer test board made in KiCad (1.5 mm: 35 µm outer, 17.5 µm inner copper; 0.2 mm
prepregs, 1.0 mm core, εr 4.5). A 0.5 mm trace of net SIG runs 10 mm on each layer, from the top through a
blind top–In1 via, a buried In1–In2 via and a blind In2–bottom via to the bottom. Under and over each via, on
the layers it does not reach, lie 6 × 8 mm copper patches of other nets. In1 and In2 carry a 40 × 26 mm plane
pair (GND, VCC). For the resistance, a second version of the board has a 20 mm SIG trace on the bottom starting
right under the first blind via, where that via does not reach:

| Check | Expected | Result |
|---|---|---|
| Nets (netlist, and connectivity without net names) | the patches stay separate nets | 5 separate nets; SIG is one net on its 4 layers |
| DC resistance top → bottom, PyPEEC (0.05 mm cells) | 59.0 mΩ of trace (ρL/wt per layer) + ≈1 mΩ of barrels | 59.2 mΩ |
| The same, FastHenry | as above | 57.2 mΩ |
| The same with every hole taken as through (as before) | | 32.9 mΩ (PyPEEC), 32.5 mΩ (FastHenry): the first via shorted the top to the bottom trace |
| In1–In2 plane pair, Elmer (0.2 mm) | ε₀εr·A/d = 41.4 pF + fringing | 45.0 pF |
| In2 patch – bottom patch, 0.2 mm apart | ε₀εr·A/d = 9.6 pF + fringing | 10.7 pF |
| SIG – bottom patch under the top–In1 via | small: the via does not reach it | 0.09 pF |
| The same capacitance model with every hole through | | the via cylinders run through four patches of other nets ("Nets … touch in the copper") |
| Thermal: barrel copper of a top–In1 via | only in the top prepreg | only there; the core and the lower prepreg are plain FR4 |

A real 4-layer board with through vias only (the parallel-capacitor board) gives exactly the same thermal
model as before, and the import of every fab folder at hand is unchanged except where the new rules apply.

**Copper capacitance on multilayer boards: three fixes.** The capacitance solve (§6.7, §6.10b) did not
converge on this board at all, also with through vias and with the versions up to 1.0.11 ("IterSolve: Too
many iterations"). Three things were wrong, and all three are fixed:
1. The copper layers' own thickness beside the copper was not meshed, so the air and every dielectric layer
   were separate pieces of mesh, joined only through the conductors. On a two-layer board this only cost the
   traces' sidewall fringing (the figures rise by 1 to 5 %, see §6.10b); with inner planes the solve broke
   down. That slab is now meshed, with the resin's εr on inner layers and air on outer ones.
2. The ILU(1) preconditioner of the iterative solver stalls on some meshes (the residual stuck at 3·10⁻³
   after 10,000 iterations). When it does, the solve is repeated by itself with a diagonal (Jacobi)
   preconditioner, which converged here in 1,800 iterations; the log says so. Where ILU(1) works it stays,
   being 2 to 3 times faster.
3. A few curved (quadratic) elements could come out inverted on thin layers; they are now detected and the
   mesh made with straight-edged elements where needed, and the mesh is optimized before going quadratic.

The test board's full capacitance run (8 nets, 1.2 million elements at 0.2 mm) took 45 minutes.

**Xpedition layer names.** Siemens/Mentor Xpedition names its copper `…l1t.gdo`, `…l2.gdo` …
`…l6b.gdo` (layer number, `t`/`b` on the outer layers). When a folder has exactly one `t` and one `b` copper
file, these are now top and bottom copper and the others inner layers in their order; before, all six came
up as inner layers and had to be fixed by hand.

Not modelled: back-drilling (a through hole drilled out from one side; the drill file does not say how
deep), and filled or capped vias.

## 7. Recipes

### 7.1 A gate-drive loop (the demonstration board)

Three edge ports: drive trace (connector pin → gate resistor), gate trace (resistor → MOSFET gate), return
(plane from the MOSFET source to the connector return). Suggested settings, sweep 0.01–120 MHz at 3 per decade.
Measured on this board (100 MHz): drive trace 211 mΩ / 19.7 nH (DC 48.9 mΩ), gate trace 8.7 mΩ / 0.45 nH,
return plane 19 mΩ / 14.1 nH, mutual between drive trace and return −11.8 nH. A 6.8 Ω gate resistor dominates
the gate loop: switching from the first model of this board to the refined one (skin effect, true pour shape,
pad-edge trace starts) changed the first gate-voltage peak by only 0.16 V. The same parasitics matter far more
in a loop with little damping.

### 7.2 A plane with capacitors along its perimeter

Your rectifier-cathode plane with ceramic capacitors around the edge. A single two-point port is wrong: it
forces one current path and ignores how the capacitors share current.

1. Make sure both the plane and the return plane have the right net and the true outline is followed
   (*Follow the true pour shape* on).
2. Plane net: choose a reference pad (the diode cathode). One **edge port from the reference to each
   capacitor's plane pad**. Return net: one edge port from a common return reference to each capacitor's
   return pad. Click on pads/vias so the terminals snap to the pad centres.
3. Extract R and L once (the run time grows with the number of ports).
4. Elmer: one **point port on the plane** and one on the return plane; the capacitance between them is
   distributed over the terminals automatically.
5. SPICE: pruning at 1–5 % removes the weak couplings between distant capacitors.
6. QSpice: tie the reference pins together, put each capacitor's own model (C, ESR, ESL, with DC-bias
   derating) between its plane pin and return pin, the diode between the reference pins of the two nets. Define
   ports **at the pad**, and let the capacitor model carry only its own ESL/ESR, otherwise the mounting
   inductance is counted twice.
7. First try two ports (reference→nearest capacitor and →farthest capacitor). If the plane inductance
   between them is well below the capacitors' ESL (say under 20–30 %), a simple lumped bank is enough.

*This case has been built and tested piece by piece (multi-port extraction, true-outline planes, pruning,
capacitance distribution) but not yet run on a real capacitor-bank board.*

### 7.3 A long trace over a ground plane

Use the extraction as is while the trace is electrically short: for a 24 mm microstrip (0.25 mm wide on a
0.2 mm FR-4 core) the delay is 0.145 ns, 0.03 of a 5 ns edge, and the phase shift at 108 MHz is 5.6° — a lumped
port is accurate. Above about **λ/20 (≈ 8 cm of FR-4 microstrip at 108 MHz)** or when edge time < 8×delay, split
the trace into several ports in series (each ≲ λ/20 long) with a matching return port each. Capacitance is then
distributed over the sections automatically. A `T` (lossless) transmission-line element is the alternative
when you only need the delay and the return plane is unbroken: Z₀ ≈ √(L′/C′), delay = length × √(L′C′) — the
extracted loop values (loop L = L₁ + L₃ − 2|M| = 10.3 nH, C = 4.1 pF for the 24 mm trace above, against
9.1 nH and 2.3 pF from a microstrip formula) let you compute them.
QSpice's lossy line (`O`/LTRA) takes *constant* R, L, C, G per metre, so it cannot follow the
resistance rise from skin effect (×4 here); the uniform RC line (`U`) has no inductance and is for on-chip wires.

---

## 8. Checking that the numbers make sense

1. **DC resistance.** For a trace, `R ≈ ρ·length/(width·thickness)` with ρ = 1.72·10⁻⁸ Ω·m. The model's `R0`
   must agree to a few percent (pads shorten a short trace: the trace starts at the pad edge).
2. **Trend with frequency.** Resistance must **rise** and self-inductance must **fall** with frequency. If
   resistance rises while inductance stays constant the data is not physical.
3. **Skin depth.** `δ = 66 µm/√f[MHz]`. If the review says the layout resolves the skin depth only up to X MHz,
   results above X are not trustworthy.
4. **Convergence.** Repeat with a cell 30 % smaller. Inductance should move by < 2 %. High-frequency resistance
   of a plane-dominated port converges more slowly (it was still rising ~9 % per step below 0.175 mm on the
   demonstration board).
5. **Reciprocity.** Mutual terms Z₁₂ and Z₂₁ should agree to about 1 %.
6. **The fit.** The SPICE result dialog reports the worst error per port; it should be well under 5 %.
7. **The model in QSpice.** Drive one port with a 1 A AC source, others open, and compare the voltage with
   `Zc.mat` at 3 frequencies. Agreement to < 1 % was obtained on the demonstration board.

---

## 9. Troubleshooting

| Symptom | Cause | What to do |
|---|---|---|
| Import asks "Which file is which layer?" | names and X2 gave no answer | choose roles; only copper, drills and netlist matter |
| Import says "no copper layer found" | roles not set | choose top/bottom/inner copper for the Gerbers |
| Nets missing for pads/vias | Gerbers have no X2 net attribute | import the IPC-356 netlist (File menu); without one, tick *Nets from copper connectivity* (§6.2) |
| Altium layers look like solid copper | clear-polarity cut-outs not applied (versions before Dec 2026) | update; re-import |
| A pour has no net | pours never carry one | *Assign net to selection* |
| "Cannot generate deck: No edge ports" | none defined | define edge ports first |
| Warning "point didn't match any net" | a click was on bare board | click on a pad, via, trace or pour of the net |
| "No stackup defined" | stackup empty | Edit > Board Stackup |
| FastHenry: `Huh? filament not expected length` | trace `nwinc` > 1 together with plane `nhinc` > 1 | the program now avoids it; if you see it, deck was made by an old version — regenerate |
| Import: `i/j coordinates given for linear D01 operation` | a Gerber file writes interpolation codes as `G1`/`G2`/`G3` instead of `G01`/`G02`/`G03` (Xpedition/Mentor Graphics does this everywhere) — a gerbonara 1.6.3 bug, not a problem with your file | fixed automatically (`app/gerber_fixups.py` pads them before parsing); update if you still see this |
| FastHenry: results are all NaN | a floating conductor, near-coincident attach points, or a zone with no contact | read the deck warnings; check every net has a port or via on it |
| FastHenry: `coincident with another node` | reference point between plane nodes | regenerate with this version |
| `Multiple boundaries found around one hole region` | a cut-out isolates copper | use a finer cell |
| FastHenry takes forever / runs out of memory | too many nodes × filaments × ports × points | coarser cell, fewer points/decade, lower `nhinc` (accept the warned error), fewer ports |
| `Zc.mat` has fewer frequencies than expected | FastHenry was closed early | rerun and wait for the last "Frequency =" |
| "ElmerGrid.exe not found" | Elmer path not set | Extract > Set Elmer Bin Directory |
| Capacitance missing between two nets | one has no point port | add a point port on it, regenerate the Elmer case |
| SPICE: "Zc.mat is NxN but M ports were supplied" | port set changed after the FastHenry run | regenerate the deck and rerun |
| SPICE fit error > 5 % | too few frequency points for the band | more points per decade or a narrower band |
| QSpice: a model behaves like another | two `.SUBCKT` with the same name | give each a unique name |
| QSpice: "zero resistance" | old file with a zero element | regenerate (zero-valued R and L are omitted) |

---

## 10. What the model does not include

* **Vias** are modelled as plated barrels (R and L of the barrel) when *Model each via…* is on. Blind and
  buried vias join only their own layers when the drill file says which (X2 comment, KiCad's layer-pair file
  names) or you set it in the layer mapping (§6.16). Not modelled: the via **pad and antipad** effects on
  the planes beyond what the plane mesh shows, back-drilled stubs, filled or capped vias, and the plating
  thickness is an assumption you set.
  The Elmer DC extractor (`app/elmer_dc.py`) still treats a via as a solid copper cylinder, which is about
  3× less resistive than a 25 µm plated wall.
* **The pour is meshed to the cell size**: slits, spokes and necks narrower than a cell are lost (thermal
  reliefs are approximated by a one-node bridge and reported).
* **Dielectric loss and frequency-dependent permittivity** (Df is stored, not used); capacitance is static.
* **Copper roughness**, plating and solder-mask effects.
* **Components**: capacitors' ESR/ESL, diodes, MOSFETs, cables — you add them in the schematic.
* **Radiation.** Only conducted paths and near-field parasitics.
* **Capacitance to anything not in the Elmer run** (other nets, chassis, the outside world).
* **Long traces as transmission lines** are handled by splitting into sections, not automatically (§7.3).
* R/L/C **extraction** is validated end to end on a two-layer board and on a synthetic 4-layer board with
  blind and buried vias (§6.16), against hand calculations, not against measurement. A real 6-layer,
  ~46,000-feature Xpedition/Mentor Graphics export has been **imported** successfully (see §9, "unpadded
  G-codes"), but not yet taken through FastHenry/Elmer extraction.
* **ODB++ and IPC-2581** input are not supported (Gerber + drill + IPC-356 only).
* **Board temperature (§6.5e):** part bodies are boxes with one conductance to their pads; a body's own
  internal hot spot is estimated (1.5 × its mean rise), not solved. Forced air is a clean stream along the
  board: wakes behind tall parts, enclosures and fan swirl are not modelled. Other heat sources have the
  power you give; their own losses are not computed.
* **Electro-thermal loop:** each step solves the losses at the temperature of the step before (a fixed-point
  iteration). Thermal runaway, where the loss grows faster with temperature than the cooling, would show as
  steps that do not settle; the loop stops after the steps you allow and says so.

---

## 11. Files, tools and where things are saved

| File | Written by | Meaning |
|---|---|---|
| `*.inp` | Generate FastHenry Deck | FastHenry input; comment lines at the top list the settings used |
| `Zc.mat` | PyPEEC or FastHenry | impedance matrix per frequency (PyPEEC: in the folder you chose; FastHenry: next to the `.inp`) |
| `case.json`, `result.json` | PyPEEC extraction | the problem as solved; status, timing, grid and notes of the run |
| `op/`, `solution.pkl.gz` | Operating point | report, maps (`combined.vtu`, `harmonics.pvd`, `period.pvd`), component table; the kept solution (§6.5d) |
| `project.json`, `README.txt` | File > New / Save Project | the board and the folder layout (§3a) |
| `Thermal\<loss run>__<case>/` | Board Temperature from the Losses | `Results\`: `thermal_report.txt`, `thermal_summary.json`, temperature maps, `thermal_grid.vtr`, `open_in_paraview.py`; `Elmer\`: the solver case (§6.5e) |
| `Reports\<run>.pdf` | Operating-Point Report | the PDF and `<run>_files\` (its HTML and figures) |
| `fields/` | PyPEEC extraction with maps | `<port>.pvd` (open in ParaView; time = frequency), `<port>_fNNN.vtu` (one per frequency), `open_in_paraview.py` (prepared view: `paraview --script=open_in_paraview.py`), `summary.csv`, `nets.txt`. An earlier `fields` folder in the same place is renamed `fields.previousN`, never deleted |
| `board.msh`, `case.sif` | Generate Elmer Case | mesh and solver input |
| `cmatrix.txt` | Elmer | raw capacitance matrix (farads) |
| `cmatrix_labeled.txt` | Run Elmer / Write Labeled Capacitance Matrix | readable version |
| `*.sub` | Generate SPICE Subcircuit | the model |
| annotations `*.json` | File > Save Annotations | stackup, ports, pour nets |

Helper scripts (not in the menus) in `tools/fh_scaling/`: `make_board_compare.py` (writes a family of decks
of the demonstration board), `run_deck.py`, `run_all.py`, `run_board.py` (run decks one after another,
copy the deck path to the clipboard, record CPU time and memory), `collect.py`, `collect_board.py` (tables of
R and L). They need `pip install psutil` and contain hard-coded paths of the development machine; edit the constants
at the top before use.
`app/elmer_dc.py` is a DC-resistance and via-current-sharing extractor (Elmer); it is not connected to the GUI yet.

---

## 12. Glossary

| Term | Meaning |
|---|---|
| **Edge port** | two clicks on one net: a series piece of copper (R, L) |
| **Point port** | one click on a pad/via: marks a net for capacitance |
| **Partial inductance** | inductance attributed to one stretch of conductor; loops emerge from the mutual terms |
| **Mutual inductance / coupling** | how much of one port's current flux links another port; sign depends on current direction |
| **Skin depth δ** | depth at which current has fallen to 1/e; 6.6 µm in copper at 100 MHz |
| **`nhinc`, `nwinc`, `rh`, `rw`** | FastHenry filament counts (thickness, width) and size ratios |
| **Cell** | plane node spacing |
| **Contact patch** | group of plane nodes tied together under a pad or via |
| **Star (of ports)** | several ports sharing one reference terminal, describing a multi-terminal plane |
| **Foster ladder** | `R0 + L∞ + Σ(Rk ‖ Lk)`: passive equivalent of R(f)+jωL(f) |
| **Pruning** | dropping weak port-to-port couplings from the model |
| **Zc.mat** | port impedance matrix per frequency (FastHenry's text format; PyPEEC writes the same) |
| **Voxel** | one box of PyPEEC's uniform grid |
| **.vtu / .pvd** | ParaView's file for one map / the list of maps of one port, one per frequency |
| **IPC-D-356** | text netlist with the net of every pad and via; the only place net names live for most CAD tools |
| **X2 attributes** | metadata inside Gerber files (net names, layer function) |
