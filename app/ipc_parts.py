"""Reference designators of the board's parts from the IPC-356 netlist, found by their pads.

A component is placed by clicking two pads; when both pads are pads of the same part in the netlist (same
side, the click's pad centre within the record's pad or 0.1 mm of its centre), that part's designator
(C1133 ...) is proposed as the component's name. Using the layout's designators in the QSpice schematic too
makes the mapping of simulated currents to parts direct."""
import os

_CACHE = {}


def _records(path: str) -> list:
    """[(refdes, pin, x, y, w, h, access_layer)] of the non-via test records, in mm."""
    key = (os.path.abspath(path), os.path.getmtime(path))
    if key not in _CACHE:
        import gerbonara as gn
        out = []
        for r in gn.Netlist.open(path).test_records:
            if not r.ref_des or r.x is None or r.y is None or r.is_via:
                continue

            def mm(v):
                return (r.unit.convert_to("mm", v) if r.unit is not None else v) if v is not None else 0.0
            out.append((r.ref_des, r.pin, mm(r.x), mm(r.y), mm(r.w), mm(r.h), r.access_layer or 0))
        _CACHE.clear()
        _CACHE[key] = out
    return _CACHE[key]


def _side_ok(access: int, side: str, n_cu: int) -> bool:
    if access == 0 or not side:                         # through-hole, or the side is not known
        return True
    return (access == 1) if side == "top" else (access == n_cu if n_cu else access != 1)


def parts_at(path: str, x: float, y: float, side: str = "", n_cu: int = 0, tol: float = 0.1) -> set:
    """Designators that have a pad at (x, y) mm."""
    found = set()
    for ref, _pin, px, py, w, h, acc in _records(path):
        if not _side_ok(acc, side, n_cu):
            continue
        dx, dy = abs(x - px), abs(y - py)
        if (dx <= tol and dy <= tol) or (w and h and dx <= max(w, h) / 2 and dy <= max(w, h) / 2
                                         and dx <= w / 2 + tol and dy <= h / 2 + tol) \
                or (w and h and dx <= h / 2 + tol and dy <= w / 2 + tol and max(dx, dy) <= max(w, h) / 2):
            found.add(ref)                                  # pad sizes may be given unrotated: either way round
    return found


def designator(path: str, p0, p1, side: str = "", n_cu: int = 0) -> str:
    """The designator both pads belong to, or "" (none, or more than one candidate)."""
    if not path or not os.path.exists(path):
        return ""
    try:
        common = parts_at(path, *p0, side, n_cu) & parts_at(path, *p1, side, n_cu)
    except Exception:                                       # noqa: BLE001 - a netlist the reader cannot take
        return ""
    return next(iter(common)) if len(common) == 1 else ""
