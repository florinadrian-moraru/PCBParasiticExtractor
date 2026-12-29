"""Work out what each file of a fabrication-output folder is (top copper, inner layer 2, plated
drill, IPC-356 netlist, silkscreen ...), independent of which CAD tool wrote it.

Evidence, strongest first:
  1. the file's own Gerber X2 attribute  %TF.FileFunction,Copper,L2,Inr*%  (KiCad, current Altium,
     Xpedition and most modern tools write it);
  2. the naming convention of the CAD tool. The tables are gerbonara's (Altium .GTL/.GBL/.G1/.GP1,
     KiCad, Siemens/Mentor Xpedition .gdo/.ncd, Eagle, OrCAD, gEDA, DipTrace, Target, Allegro .art,
     PADS .pho, Zuken); the convention that matches most files of the folder wins;
  3. words in the file name (top, bottom, L3, inner2, drill, pth ...);
  4. otherwise the role stays undecided and the caller asks the user (see LayerMappingDialog).

The file CONTENT decides what kind of file it is (Gerber / Excellon drill / IPC-356), never the
extension: Altium calls its drill file .TXT, KiCad .DRL, Xpedition .ncd.

gerbonara itself needs at least six recognisable files before it accepts an automatic mapping; a
folder with only the two copper layers, a drill and a netlist (all this application needs) failed.
This module classifies file by file and hands gerbonara an explicit mapping instead.
"""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from gerbonara.layer_rules import MATCH_RULES
from gerbonara.layers import _layername_autoguesser, identify_file

# roles a file can have for this application. Everything else (silk, mask, paste, outline,
# documentation) is 'ignore': the extraction only needs copper, drills and the netlist.
ROLE_TOP, ROLE_BOTTOM = "top copper", "bottom copper"
ROLE_DRILL_PLATED, ROLE_DRILL_NONPLATED, ROLE_DRILL_UNKNOWN = "drill plated", "drill nonplated", "drill unknown"
ROLE_NETLIST, ROLE_IGNORE = "netlist", "ignore"
_NOT_CAM_EXT = {"log", "err", "fdl", "py", "sh", "md", "rst", "zip", "pdf", "svg", "ps", "png", "jpg", "bmp",
                "html", "htm", "csv", "xlsx", "docx", "rpt", "bom", "pos", "step", "stp", "kicad_pcb", "pcbdoc"}

_X2_FUNCTION = re.compile(r"%TF\.FileFunction,([^*%]*)\*%", re.IGNORECASE)
# the same attribute in an Excellon header comment (KiCad, Altium 20+ ...):  ; #@! TF.FileFunction,Plated,1,2,Blind
_X2_EXCELLON = re.compile(r";\s*#@!\s*TF\.FileFunction,([^\r\n]*)", re.IGNORECASE)

BOTTOM = -1                       # layer number of the bottom copper in a span (whatever the layer count)


@dataclass
class FabFile:
    path: Path
    kind: str                     # 'gerber' | 'excellon' | 'ipc356' | 'other'
    role: Optional[str] = None    # see ROLE_*, 'inner_NN copper', or None = undecided
    how: str = ""                 # the evidence, shown to the user
    # drill files: the copper layers the holes connect, (first, last) numbered from the top (1 = top copper,
    # BOTTOM = bottom copper); None = every layer (through holes, or nothing says otherwise)
    span: Optional[tuple] = None
    span_how: str = ""

    @property
    def name(self) -> str:
        return self.path.name


class FabMappingNeeded(Exception):
    """Some files could not be assigned a role automatically. `files` is the classification so far."""

    def __init__(self, files: list, message: str):
        super().__init__(message)
        self.files = files


def inner_role(n: int) -> str:
    return f"inner_{n:02d} copper"


def is_inner(role: Optional[str]) -> bool:
    return bool(role) and role.startswith("inner_")


# files this application (or ParaView, QSpice, LTspice, KiCad ...) writes next to the CAM files; never CAM data.
# Results saved into the fab folder put an XML .vtu there that gerbonara's sniffer took for Excellon.
_NOT_CAM_SUFFIXES = {".vtu", ".vtp", ".vtk", ".pvd", ".pvsm", ".pkl", ".gz", ".zip", ".7z", ".json", ".csv",
                     ".py", ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".svg", ".mp4", ".avi", ".ogv", ".pdf",
                     ".qraw", ".raw", ".asc", ".asy", ".kicad_sym", ".qsch", ".msh", ".mat", ".sif", ".inp", ".step",
                     ".stp", ".md", ".html",
                     ".kicad_pcb", ".kicad_pro", ".kicad_prl", ".kicad_sch", ".lck", ".log"}


def _sniff(path: Path):
    """(kind, text head) from the content."""
    if path.suffix.lower() in _NOT_CAM_SUFFIXES:
        return "other", ""
    try:
        with open(path, "rb") as fh:
            head = fh.read(4096)
    except OSError:
        return "other", ""
    if b"\x00" in head or head.lstrip()[:5] in (b"<?xml", b"<VTKF") or head.lstrip()[:1] in (b"{", b"["):
        return "other", ""                                # binary, XML or JSON: not Gerber/Excellon/IPC-356
    try:
        data = path.read_text(errors="replace")
    except OSError:
        return "other", ""
    kind = identify_file(data)
    return {"gerber": "gerber", "excellon": "excellon", "ipc356": "ipc356"}.get(kind, "other"), data[:20000]


def _role_from_x2(head: str) -> Optional[tuple[str, str]]:
    """(role, evidence) from %TF.FileFunction, or None if absent/unrecognised."""
    m = _X2_FUNCTION.search(head)
    if not m:
        return None
    parts = [p.strip() for p in m.group(1).split(",")]
    func = parts[0].lower()
    txt = f"Gerber X2 FileFunction '{m.group(1)}'"
    if func == "copper":
        pos = parts[2].lower() if len(parts) > 2 else ""
        num = re.match(r"l(\d+)", parts[1].lower()) if len(parts) > 1 else None
        if pos == "top":
            return ROLE_TOP, txt
        if pos.startswith("bot"):
            return ROLE_BOTTOM, txt
        if pos.startswith("inr") and num:
            return inner_role(max(int(num.group(1)) - 1, 1)), txt      # L2 is the first inner layer
        return None
    if func in ("plated", "nonplated", "profile", "legend", "soldermask", "paste", "glue", "carbonmask",
                "goldmask", "peelablemask", "silvermask", "tinmask", "depthroute", "vcut", "viafill",
                "component", "other", "drillmap", "fabrication", "assembly", "array", "keep-out", "keepout"):
        return ROLE_IGNORE, txt
    return None


def _drill_x2(head: str) -> Optional[tuple]:
    """(plated True/False/None, span or None, evidence) from an Excellon file's X2 FileFunction comment."""
    m = _X2_EXCELLON.search(head)
    if not m:
        return None
    parts = [p.strip() for p in m.group(1).split(",")]
    func = parts[0].lower()
    plated = True if func == "plated" else False if func == "nonplated" else None
    span = None
    if len(parts) >= 3 and parts[1].isdigit() and parts[2].isdigit():
        a, b = sorted((int(parts[1]), int(parts[2])))
        n = _x2_layer_count(head)
        span = (a, BOTTOM if (n and b >= n) else b)
    return plated, span, f"X2 FileFunction '{m.group(1).strip()}'"


def _x2_layer_count(head: str) -> Optional[int]:
    """The board's copper layer count, as far as a drill file says (the PTH file spans 1..n); None if unknown."""
    m = _X2_EXCELLON.search(head)
    parts = [p.strip() for p in m.group(1).split(",")] if m else []
    # a through file is 1..n; a blind/buried file does not tell n -- the caller fixes it up from the folder
    if len(parts) >= 4 and parts[3].lower() in ("pth", "npth") and parts[2].isdigit():
        return int(parts[2])
    return None


_SPAN_TOKEN = r"(front|top|back|bottom|bot|in\d{1,2}|l\d{1,2})"
_SPAN_NAME = re.compile(rf"(?:^|[-_.\s]){_SPAN_TOKEN}[-_]{_SPAN_TOKEN}(?:[-_.\s]|$)", re.IGNORECASE)


def _span_from_name(name: str) -> Optional[tuple]:
    """Layer pair from a drill file name: KiCad writes one file per pair, '<board>-front-in1.drl',
    '<board>-in1-in2.drl', '<board>-in2-back.drl'; other tools use 'L1-L2' style names."""
    stem = name.rsplit(".", 1)[0]
    m = _SPAN_NAME.search(stem)
    if not m:
        return None

    def num(t):
        t = t.lower()
        if t in ("front", "top"):
            return 1
        if t in ("back", "bottom", "bot"):
            return BOTTOM
        if t.startswith("in"):
            return int(t[2:]) + 1                       # In1 is the layer below the top: L2
        return int(t[1:])
    a, b = num(m.group(1)), num(m.group(2))
    if a == BOTTOM:
        a, b = b, a
    if b != BOTTOM and a > b:
        a, b = b, a
    if a == b:
        return None
    return a, b


def span_text(span: Optional[tuple]) -> str:
    if span is None:
        return "all layers (through)"
    a, b = span
    return f"L{a} - " + ("bottom" if b == BOTTOM else f"L{b}")


def span_layer_keys(span: Optional[tuple], n_cu: int) -> Optional[tuple]:
    """(first, last) model layer key ('top_copper', 'inner_02_copper', 'bottom_copper') of a span on a board of
    n_cu copper layers; None = every layer."""
    if span is None or n_cu < 2:
        return None
    a, b = span
    b = n_cu if b == BOTTOM else min(b, n_cu)
    a = max(1, min(a, n_cu))
    if a == 1 and b == n_cu or a >= b:
        return None

    def key(k):
        return "top_copper" if k == 1 else "bottom_copper" if k == n_cu else f"inner_{k - 1:02d}_copper"
    return key(a), key(b)


def _rule_matches(files: list[Path]) -> dict:
    """{generator: {Path: rule key}} for every convention that matches at least one file."""
    out = {}
    for gen, rules in copy.deepcopy(MATCH_RULES).items():
        rules.pop("header regex", None)
        hit = {}
        for key, regex in rules.items():
            for f in files:
                if f in hit:
                    continue
                m = re.fullmatch(regex, f.name, re.IGNORECASE)
                if m:
                    hit[f] = ("inner_" + "".join(g or "" for g in m.groups()) + " copper") if key == "inner copper" else key
        if hit:
            out[gen] = hit
    return out


_KEY_TO_ROLE = {
    "top copper": ROLE_TOP, "bottom copper": ROLE_BOTTOM,
    "drill plated": ROLE_DRILL_PLATED, "drill nonplated": ROLE_DRILL_NONPLATED, "drill unknown": ROLE_DRILL_UNKNOWN,
    "other netlist": ROLE_NETLIST,
}
_IGNORED_KEYS = {"top mask", "top silk", "top paste", "bottom mask", "bottom silk", "bottom paste",
                 "mechanical outline", "other unknown", "excellon params", "gerber params", "ipc-2581"}


def classify_files(paths: list[Path]) -> list[FabFile]:
    files = []
    for p in sorted(paths):
        ext = p.suffix.lower().lstrip(".")
        kind, head = _sniff(p) if ext not in _NOT_CAM_EXT else ("other", "")
        files.append(FabFile(p, kind))
        files[-1]._head = head                                     # type: ignore[attr-defined]

    conv = _rule_matches([f.path for f in files if f.kind != "other" or f.path.suffix.lower().lstrip(".") not in _NOT_CAM_EXT])
    # the convention that explains the most files of this folder
    ranked = sorted(conv.items(), key=lambda kv: -len([1 for p in kv[1] if any(f.path == p and f.kind != "other" for f in files)]))
    order = [g for g, _ in ranked]

    for f in files:
        if f.kind == "other":
            if f.path.suffix.lower().lstrip(".") in _NOT_CAM_EXT:
                f.role, f.how = ROLE_IGNORE, "not a CAM file"
            else:
                # readme / unknown text: the name may still say netlist
                key = _layername_autoguesser(f.name)
                f.role, f.how = (ROLE_NETLIST, f"file name '{f.name}' suggests a netlist") if "netlist" in key else \
                    (ROLE_IGNORE, "neither Gerber, Excellon nor IPC-356")
            continue
        if f.kind == "ipc356":
            f.role, f.how = ROLE_NETLIST, "IPC-D-356 netlist (content)"
            continue

        if f.kind == "gerber":
            x2 = _role_from_x2(f._head)                            # type: ignore[attr-defined]
            if x2:
                f.role, f.how = x2
                continue

        _by_name(f, conv, order)
        if f.kind == "excellon":
            _drill_details(f)

    # two files claiming the same outer layer through X2 (a tool that writes the same attribute on
    # inner layers, or a copy): the CAD tool's naming convention breaks the tie
    for role in (ROLE_TOP, ROLE_BOTTOM):
        claim = [f for f in files if f.role == role]
        if len(claim) > 1:
            for f in claim:
                old = (f.role, f.how)
                f.role, f.how = None, ""
                _by_name(f, conv, order)
                if f.role is None:
                    f.role, f.how = old

    _xpedition_outer(files)
    _renumber_inner(files)
    _fix_spans(files)
    return files


def _by_name(f: FabFile, conv: dict, order: list) -> None:
    """Role from the CAD tool's naming convention, else from words in the file name. Sets f.role/f.how
    (role None = still undecided)."""
    key = gen = None
    for g in order:
        if f.path in conv[g]:
            key, gen = conv[g][f.path], g
            break
    if key is not None:
        if key == "autoguess":
            key = None                                          # allegro/pads: fall through to the name words
        elif key in _KEY_TO_ROLE:
            f.role, f.how = _KEY_TO_ROLE[key], f"'{f.path.suffix or f.name}' is {gen}'s name for {key}"
        elif is_inner(key):
            f.role, f.how = key, f"'{f.path.suffix or f.name}' is {gen}'s name for an inner copper layer"
        elif key in _IGNORED_KEYS:
            f.role, f.how = ROLE_IGNORE, f"{gen} name for {key}"
        if f.role:
            # a 'drill' name on a Gerber (or the reverse) means the extension is shared: trust the content
            if f.role.startswith("drill") and f.kind == "gerber":
                f.role, f.how = None, ""
            elif f.role in (ROLE_TOP, ROLE_BOTTOM) or is_inner(f.role) or f.role == ROLE_IGNORE:
                if f.kind == "excellon":
                    f.role, f.how = ROLE_DRILL_UNKNOWN, "Excellon content (extension is shared with a layer name)"
            if f.role:
                return

    # words in the name
    words = _layername_autoguesser(f.name)
    if f.kind == "excellon":
        f.role = ROLE_DRILL_NONPLATED if words.endswith("nonplated") else ROLE_DRILL_PLATED if words.endswith("plated") \
            else ROLE_DRILL_UNKNOWN
        f.how = "Excellon drill file (content)"
        return
    side, _, use = words.partition(" ")
    if use == "copper" and side == "top":
        f.role, f.how = ROLE_TOP, f"word 'top/front' in the file name"
    elif use == "copper" and side == "bottom":
        f.role, f.how = ROLE_BOTTOM, f"word 'bottom/back' in the file name"
    elif use == "copper" and side.startswith("inner_"):
        f.role, f.how = inner_role(int(side.split("_")[1])), "layer number in the file name"
    elif use in ("silk", "mask", "paste", "outline"):
        f.role, f.how = ROLE_IGNORE, f"file name looks like {use}"
    else:
        f.role, f.how = None, "unrecognised -- choose what this layer is"



_XP_LAYER = re.compile(r"(?:^|.*[-_ .])l(\d{1,2})([tb]?)$", re.IGNORECASE)


def _xpedition_outer(files: list[FabFile]) -> None:
    """Siemens/Mentor Xpedition names its copper 'l1t.gdo', 'l2.gdo' ... 'l6b.gdo': the layer number, plus 't' /
    'b' on the two outer layers. Without an X2 attribute those came up as inner layers. When the folder has
    exactly one such 't' and one 'b' copper file and no other top/bottom copper, they are top and bottom and
    the plain 'l<N>' files the inner layers N - 1."""
    hits = []                                             # (file, layer number, 't' / 'b' / '')
    for f in files:
        if f.kind != "gerber" or not (is_inner(f.role) or f.role is None):
            continue
        m = _XP_LAYER.match(f.path.stem)
        if m:
            hits.append((f, int(m.group(1)), m.group(2).lower()))
    tops = [h for h in hits if h[2] == "t"]
    bots = [h for h in hits if h[2] == "b"]
    if len(tops) != 1 or len(bots) != 1 or any(f.role in (ROLE_TOP, ROLE_BOTTOM) for f in files):
        return
    (top, n_top, _), (bot, n_bot, _) = tops[0], bots[0]
    if n_top >= n_bot:
        return                                            # 't' must be the lower layer number
    txt = "Xpedition layer name (l<N>t = top, l<N>b = bottom)"
    top.role, top.how = ROLE_TOP, txt
    bot.role, bot.how = ROLE_BOTTOM, txt
    for f, n, tb in hits:
        if not tb and n_top < n < n_bot:
            f.role, f.how = inner_role(n - n_top), f"Xpedition layer name: layer {n}"


def _drill_details(f: FabFile) -> None:
    """Plating and layer span of an Excellon file from its X2 comment, else the span from its name."""
    x2 = _drill_x2(getattr(f, "_head", ""))
    if x2:
        plated, span, txt = x2
        drill_roles = (None, ROLE_DRILL_UNKNOWN, ROLE_DRILL_PLATED, ROLE_DRILL_NONPLATED)
        if plated is not None and f.role in drill_roles:              # the file's own statement wins
            f.role, f.how = (ROLE_DRILL_PLATED if plated else ROLE_DRILL_NONPLATED), txt
        if span is not None:
            f.span, f.span_how = span, txt
            if span[0] == 1 and span[1] == BOTTOM:
                f.span = None
            return
    span = _span_from_name(f.name)
    if span is not None:
        f.span, f.span_how = span, f"layer pair in the file name '{f.name}'"


def _fix_spans(files: list[FabFile]) -> None:
    """X2 numbers a blind/buried span by layer (1..n): the last layer is the bottom only if n is known. n is the
    folder's copper count, or what a through drill file of the folder says."""
    n_cu = sum(1 for f in files if f.role in (ROLE_TOP, ROLE_BOTTOM) or is_inner(f.role))
    for f in files:
        n = _x2_layer_count(getattr(f, "_head", ""))
        if n:
            n_cu = n
            break
    for f in files:
        if f.span and f.span[1] != BOTTOM and n_cu >= 2 and f.span[1] >= n_cu:
            f.span = (f.span[0], BOTTOM)
        if f.span and f.span[0] == 1 and f.span[1] == BOTTOM:
            f.span = None


def _renumber_inner(files: list[FabFile]) -> None:
    """Inner layers keep their order but get consecutive numbers 1..k (two CAD numbering schemes,
    e.g. Altium mid-layers G1.. and planes GP1.., can produce the same number twice)."""
    inner = sorted((f for f in files if is_inner(f.role)),
                   key=lambda f: (int(re.search(r"inner_(\d+)", f.role).group(1)), f.name.lower()))
    for k, f in enumerate(inner, 1):
        if f.role != inner_role(k):
            f.how += f" (inner layers are numbered in ascending order: this is inner {k})"
            f.role = inner_role(k)


def scan_folder(directory: str) -> list[FabFile]:
    # sub-folders are searched (some tools write the drill files into one), but hidden ones are not:
    # a .git / .history version store holds compressed objects that can look like CAM files
    root = Path(directory)
    files = [p for p in root.glob("**/*")
             if p.is_file() and not any(part.startswith(".") for part in p.relative_to(root).parts)]
    return classify_files(files)


def missing_roles(files: list[FabFile]) -> list[str]:
    """Why the mapping cannot be used yet (empty = ready)."""
    msgs = []
    undecided = [f.name for f in files if f.role is None]
    if undecided:
        msgs.append("no role chosen for: " + ", ".join(undecided))
    roles = [f.role for f in files]
    if ROLE_TOP not in roles and ROLE_BOTTOM not in roles and not any(is_inner(r) for r in roles):
        msgs.append("no copper layer found")
    for r in (ROLE_TOP, ROLE_BOTTOM):
        if roles.count(r) > 1:
            msgs.append(f"more than one file is '{r}'")
    return msgs
