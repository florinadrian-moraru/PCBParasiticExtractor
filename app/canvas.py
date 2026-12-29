"""Interactive 2D board viewer: renders a BoardModel and lets the user click
features/vias to select a net, or drop point/edge ports for later FastHenry /
Elmer port definition."""
from __future__ import annotations

import math

from PySide6.QtCore import Qt, Signal, QRectF, QPointF
from PySide6.QtGui import QPen, QBrush, QColor, QPainterPath, QTransform, QPainter
from PySide6.QtWidgets import (
    QGraphicsView, QGraphicsScene, QGraphicsPathItem, QGraphicsEllipseItem,
    QGraphicsRectItem,
)

from .model import BoardModel

_LAYER_PALETTE = [
    QColor(200, 90, 60), QColor(60, 140, 200), QColor(90, 180, 90),
    QColor(200, 170, 60), QColor(160, 90, 190), QColor(90, 190, 190),
    QColor(190, 90, 140), QColor(140, 140, 140),
]
_HIGHLIGHT = QColor(255, 230, 0)
_VIA_COLOR = QColor(30, 30, 30)
_PARTIAL_VIA_RING = QColor(230, 120, 0)        # ring around a blind/buried hole


def span_label(v) -> str:
    """'blind/buried, top to inner_01' for a hole that joins only some layers, '' for a through hole."""
    if not getattr(v, "start_layer", None):
        return ""
    a, b = (k.replace("_copper", "") for k in (v.start_layer, v.end_layer))
    kind = "blind" if "top" in (a, b) or "bottom" in (a, b) else "buried"
    return f"{kind}, {a} to {b}"
_PORT_POINT_COLOR = QColor(220, 0, 0)
_PORT_EDGE_COLOR = QColor(0, 160, 0)
_HOVER_COLOR = QColor(255, 255, 255)

MODE_SELECT = "select"
MODE_PORT_POINT = "port_point"
MODE_PORT_EDGE = "port_edge"
MODE_COMPONENT = "component"        # two clicks: pad 1, pad 2 of a two-terminal part
MODE_DRIVE = "drive"                # one click: a pad where an operating-point current enters / leaves
_COMPONENT_COLOR = QColor(255, 140, 0)
_DRIVE_COLOR = QColor(0, 120, 255)
_REFERENCE_COLOR = QColor(40, 40, 40)


class BoardCanvas(QGraphicsView):
    netClicked = Signal(str)                     # net_name (may be None)
    featureClicked = Signal(object)               # CopperFeature or Via
    pointPortRequested = Signal(float, float, object)   # x, y, feature_or_via_or_None
    edgePortRequested = Signal(float, float, float, float)  # x1,y1,x2,y2
    componentRequested = Signal(float, float, float, float)  # pad 1 x,y, pad 2 x,y
    driveRequested = Signal(float, float)                     # x, y
    cursorInfo = Signal(str)                      # board coordinates (and what is under the cursor) for the status bar

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHint(QPainter.Antialiasing)
        self.setDragMode(QGraphicsView.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.AnchorUnderMouse)

        self._model: BoardModel | None = None
        self._layer_colors: dict[str, QColor] = {}
        self._layer_visible: dict[str, bool] = {}
        self._items_by_uid: dict[int, QGraphicsPathItem] = {}
        self._highlighted_net: str | None = None
        self._front_layer: str | None = None
        self._mode = MODE_SELECT
        self._edge_first_point: tuple[float, float] | None = None
        self._edge_preview_item = None
        self._hover_item = None
        self._hover_outline = None
        self._markers: list = []
        self._obj_index = (None, {})                 # uid -> feature / via, built on the first hover
        self._hover_text = ""
        self.setMouseTracking(True)

    # ---------------------------------------------------------------- mode
    def set_mode(self, mode: str) -> None:
        self._mode = mode
        self._edge_first_point = None
        self._clear_edge_preview()

    # -------------------------------------------------------------- render
    def load_model(self, model: BoardModel) -> None:
        self._model = model
        self._scene.clear()
        self._items_by_uid.clear()
        self._layer_colors.clear()
        self._layer_visible.clear()
        self._hover_item = None
        self._hover_outline = None
        self._edge_preview_item = None
        self._markers = []

        for i, layer in enumerate(model.layers()):
            self._layer_colors[layer] = _LAYER_PALETTE[i % len(_LAYER_PALETTE)]
            self._layer_visible[layer] = True

        for feat in model.features:
            item = self._make_feature_item(feat)
            if item is not None:
                self._scene.addItem(item)
                self._items_by_uid[feat.uid] = item

        for via in model.vias:
            item = QGraphicsEllipseItem(
                via.x - via.drill_dia / 2, -(via.y + via.drill_dia / 2),
                via.drill_dia, via.drill_dia,
            )
            item.setBrush(QBrush(_VIA_COLOR))
            if via.start_layer:
                ring = QPen(_PARTIAL_VIA_RING)
                ring.setWidthF(max(via.drill_dia * 0.25, 0.04))
                item.setPen(ring)
            else:
                item.setPen(QPen(Qt.NoPen))
            item.setData(0, via.uid)
            item.setData(1, via.net_name)
            item.setData(2, "via")
            self._scene.addItem(item)
            self._items_by_uid[via.uid] = item

        x0, y0, x1, y1 = model.bounds()
        margin = max(x1 - x0, y1 - y0) * 0.05 or 1.0
        self._scene.setSceneRect(x0 - margin, -(y1 + margin), (x1 - x0) + 2 * margin, (y1 - y0) + 2 * margin)
        self.fitInView(self._scene.sceneRect(), Qt.KeepAspectRatio)
        self._recompute_z()

    def _make_feature_item(self, feat) -> QGraphicsPathItem | None:
        path = QPainterPath()
        pen = QPen(self._layer_colors.get(feat.layer, QColor(120, 120, 120)))
        if feat.kind == "line":
            x1, y1, x2, y2, w = feat.geom
            path.moveTo(x1, -y1)
            path.lineTo(x2, -y2)
            pen.setWidthF(max(w, 0.02))
            pen.setCapStyle(Qt.RoundCap)
        filled = feat.kind in ("circle", "rect", "arcpoly")
        if feat.kind == "circle":
            x, y, r = feat.geom
            path.addEllipse(QPointF(x, -y), r, r)
        elif feat.kind == "rect":
            x, y, w, h, rot = feat.geom
            path.addRect(-w / 2, -h / 2, w, h)
        elif feat.kind == "arcpoly":
            (outline,) = feat.geom
            if not outline:
                return None
            path.moveTo(outline[0][0], -outline[0][1])
            for px, py in outline[1:]:
                path.lineTo(px, -py)
            path.closeSubpath()
        elif feat.kind != "line":
            return None

        item = QGraphicsPathItem(path)
        if feat.kind == "rect":
            # geom[4] (rotation, degrees) is legitimately 0.0 for an
            # axis-aligned pad -- that must not skip setPos, or the pad
            # renders at the scene origin instead of its real location.
            item.setPos(feat.geom[0], -feat.geom[1])
            if feat.geom[4]:
                item.setTransform(QTransform().rotate(-feat.geom[4]))
        if filled:
            item.setPen(QPen(Qt.NoPen))
            item.setBrush(QBrush(self._layer_colors.get(feat.layer, QColor(120, 120, 120))))
        else:
            item.setPen(pen)
        item.setData(0, feat.uid)
        item.setData(1, feat.net_name)
        item.setData(2, feat.kind)
        item.setData(3, feat.layer)
        item.setData(4, feat.is_zone)
        return item

    # -------------------------------------------------------------- layers
    def set_layer_visible(self, layer: str, visible: bool) -> None:
        self._layer_visible[layer] = visible
        for feat in self._model.features if self._model else []:
            if feat.layer == layer:
                item = self._items_by_uid.get(feat.uid)
                if item is not None:
                    item.setVisible(visible)

    def bring_layer_to_front(self, layer: str) -> None:
        """Raise every item on `layer` above all other copper layers (vias
        always stay above copper; a net highlight always stays above
        everything). Selecting a layer row in the side panel calls this."""
        self._front_layer = layer
        self._recompute_z()

    def _recompute_z(self) -> None:
        for uid, item in self._items_by_uid.items():
            kind = item.data(2)
            if kind == "via":
                base = 10
            else:
                layer = item.data(3)
                on_front = layer == self._front_layer
                if item.data(4):  # is_zone: a pour/fill must sit below the
                    # pads and traces flashed onto the same layer, or it
                    # visually swallows anything it wraps around.
                    base = 3 if on_front else -2
                else:
                    base = 5 if on_front else 0
            is_hit = self._highlighted_net is not None and item.data(1) == self._highlighted_net
            item.setZValue(base + (20 if is_hit else 0))

    # ------------------------------------------------------------ highlight
    def highlight_net(self, net_name: str | None) -> None:
        self._highlighted_net = net_name
        for uid, item in self._items_by_uid.items():
            item_net = item.data(1)
            is_hit = net_name is not None and item_net == net_name
            layer = item.data(3)
            base_color = self._layer_colors.get(layer, _VIA_COLOR) if layer else _VIA_COLOR
            color = _HIGHLIGHT if is_hit else base_color
            if isinstance(item, QGraphicsEllipseItem):
                item.setBrush(QBrush(_HIGHLIGHT if is_hit else _VIA_COLOR))
            else:
                if item.brush().style() != Qt.NoBrush:
                    item.setBrush(QBrush(color))
                else:
                    pen = item.pen()
                    pen.setColor(color)
                    item.setPen(pen)
        self._recompute_z()

    # ------------------------------------------------------------- picking
    def _item_at_ignoring_hover(self, pos):
        """itemAt(), but never returns the hover-outline overlay or the
        edge-port dashed preview line -- both are drawn deliberately on top
        of / right at the cursor, which would otherwise make them win the
        hit-test exactly where the user needs feedback most (approaching a
        pad while defining the second point of an edge port)."""
        overlays = [i for i in (self._hover_outline, self._edge_preview_item) if i is not None] +             [i for i in self._markers if i.isVisible()]
        for i in overlays:
            i.setVisible(False)
        item = self.itemAt(pos)
        for i in overlays:
            i.setVisible(True)
        return item

    def mousePressEvent(self, event):
        scene_pt = self.mapToScene(event.pos())
        x, y = scene_pt.x(), -scene_pt.y()

        if self._mode == MODE_SELECT:
            item = self._item_at_ignoring_hover(event.pos())
            net_name = item.data(1) if item is not None else None
            self.netClicked.emit(net_name)
            if item is not None and self._model is not None:
                obj = self._find_object(item.data(0))
                if obj is not None:
                    self.featureClicked.emit(obj)
            return super().mousePressEvent(event)

        if self._mode == MODE_PORT_POINT:
            item = self._item_at_ignoring_hover(event.pos())
            obj = self._find_object(item.data(0)) if item is not None else None
            self.pointPortRequested.emit(x, y, obj)
            return

        if self._mode in (MODE_PORT_EDGE, MODE_COMPONENT):
            if self._edge_first_point is None:
                self._edge_first_point = (x, y)
                self._show_edge_preview(x, y, x, y)
            else:
                x0, y0 = self._edge_first_point
                self._edge_first_point = None
                self._clear_edge_preview()
                if self._mode == MODE_PORT_EDGE:
                    self.edgePortRequested.emit(x0, y0, x, y)
                else:
                    self.componentRequested.emit(x0, y0, x, y)
            return

        if self._mode == MODE_DRIVE:
            self.driveRequested.emit(x, y)
            return

        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        self._update_hover(event.pos())
        scene_pt = self.mapToScene(event.pos())
        x, y = scene_pt.x(), -scene_pt.y()
        if self._mode in (MODE_PORT_EDGE, MODE_COMPONENT) and self._edge_first_point is not None:
            x0, y0 = self._edge_first_point
            self._show_edge_preview(x0, y0, x, y)
        self._emit_cursor(x, y)
        super().mouseMoveEvent(event)

    def _emit_cursor(self, x: float, y: float) -> None:
        if self._model is None:
            return
        mm_per_px = 1.0 / max(abs(self.transform().m11()), 1e-12)   # decimals as fine as one screen pixel
        nd = min(4, max(1, math.ceil(-math.log10(mm_per_px)) if mm_per_px < 1 else 1))
        txt = f"X {x:9.{nd}f}   Y {y:9.{nd}f} mm"
        if self._edge_first_point is not None:   # placing an edge port / a component: distance from the 1st point
            x0, y0 = self._edge_first_point
            txt += (f"   |   from 1st point: dX {x - x0:+.{nd}f}  dY {y - y0:+.{nd}f}  "
                    f"d {math.hypot(x - x0, y - y0):.{nd}f} mm")
        if self._hover_text:
            txt += "   |   " + self._hover_text
        self.cursorInfo.emit(txt)

    def _describe(self, obj) -> str:
        """Short text for the status bar: what the cursor is on."""
        net = getattr(obj, "net_name", None) or "no net"
        if hasattr(obj, "drill_dia"):
            what = "slot" if getattr(obj, "slot_center", None) else ("via / hole" if obj.is_plated else "unplated hole")
            span = span_label(obj)
            return f"{what} drill {obj.drill_dia:.3f} mm, net {net}" + (f" ({span})" if span else "")
        kind = "zone" if obj.is_zone else {"line": "track", "circle": "pad", "rect": "pad",
                                            "arcpoly": "pad / region"}.get(obj.kind, obj.kind)
        extra = f" width {obj.geom[4]:.3f} mm" if obj.kind == "line" and len(obj.geom) > 4 else ""
        ref = f", {obj.ref_des}" if getattr(obj, "ref_des", None) else ""
        return f"{kind}{extra} on {obj.layer}, net {net}{ref}"

    def leaveEvent(self, event):
        self._clear_hover()
        self.cursorInfo.emit("")
        super().leaveEvent(event)

    def _clear_hover(self):
        self._hover_text = ""
        self._hover_item = None
        if self._hover_outline is not None:
            self._scene.removeItem(self._hover_outline)
            self._hover_outline = None

    def _update_hover(self, view_pos) -> None:
        """Outline whatever pad/trace/via/zone is under the cursor, so the
        user can see exactly what a click will land on before committing --
        especially important when defining ports, where a miss just means a
        floating node."""
        item = self._item_at_ignoring_hover(view_pos)
        if item is None or item.data(0) is None:
            self._clear_hover()
            return
        if item is self._hover_item:
            return

        self._hover_item = item
        obj = self._find_object(item.data(0))
        self._hover_text = self._describe(obj) if obj is not None else ""
        if self._hover_outline is not None:
            self._scene.removeItem(self._hover_outline)

        scale = self.transform().m11() or 1.0
        outset = 3.0 / scale
        rect = item.sceneBoundingRect().adjusted(-outset, -outset, outset, outset)
        outline = QGraphicsRectItem(rect)
        pen = QPen(_HOVER_COLOR)
        pen.setCosmetic(True)
        pen.setWidth(2)
        outline.setPen(pen)
        outline.setBrush(QBrush(Qt.NoBrush))
        outline.setZValue(1000)
        self._scene.addItem(outline)
        self._hover_outline = outline

    def set_markers(self, components, drive_terminals) -> None:
        """Overlay of the placed components (orange bar pad to pad + name) and drive terminals (blue
        circle; dark = 0 V reference) for the operating-point solve."""
        from PySide6.QtWidgets import QGraphicsEllipseItem, QGraphicsLineItem, QGraphicsSimpleTextItem
        for it in self._markers:
            self._scene.removeItem(it)
        self._markers = []

        def label(text, x, y, color):
            tx = QGraphicsSimpleTextItem(text)
            tx.setBrush(QBrush(color))
            tx.setFlag(tx.GraphicsItemFlag.ItemIgnoresTransformations, True)
            tx.setPos(x, -y)
            tx.setZValue(1e6)
            self._scene.addItem(tx)
            self._markers.append(tx)

        for c in components:
            (x0, y0), (x1, y1) = c.pads
            ln = QGraphicsLineItem(x0, -y0, x1, -y1)
            pen = QPen(_COMPONENT_COLOR)
            pen.setWidthF(0.3)
            pen.setStyle(Qt.SolidLine if c.side == "top" else Qt.DashLine)
            ln.setPen(pen)
            ln.setZValue(1e6)
            self._scene.addItem(ln)
            self._markers.append(ln)
            label(c.name + ("" if c.side == "top" else " (bot)"), (x0 + x1) / 2, (y0 + y1) / 2, _COMPONENT_COLOR)
        for d in drive_terminals:
            color = _REFERENCE_COLOR if d.reference else _DRIVE_COLOR
            for (x, y) in d.points:
                el = QGraphicsEllipseItem(x - 0.5, -y - 0.5, 1.0, 1.0)
                pen = QPen(color)
                pen.setWidthF(0.25)
                el.setPen(pen)
                el.setZValue(1e6)
                self._scene.addItem(el)
                self._markers.append(el)
            x, y = d.points[0]
            label(d.name + (" (0 V)" if d.reference else ""), x + 0.6, y + 0.6, color)

    def _show_edge_preview(self, x0, y0, x1, y1):
        self._clear_edge_preview()
        path = QPainterPath()
        path.moveTo(x0, -y0)
        path.lineTo(x1, -y1)
        item = QGraphicsPathItem(path)
        pen = QPen(_PORT_EDGE_COLOR)
        pen.setWidthF(0.15)
        pen.setStyle(Qt.DashLine)
        item.setPen(pen)
        item.setZValue(30)
        self._scene.addItem(item)
        self._edge_preview_item = item

    def _clear_edge_preview(self):
        if self._edge_preview_item is not None:
            self._scene.removeItem(self._edge_preview_item)
            self._edge_preview_item = None

    def _find_object(self, uid):
        if self._model is None or uid is None:
            return None
        key = (id(self._model), id(self._model.features), len(self._model.features), len(self._model.vias))
        if self._obj_index[0] != key:                # hovering looks objects up all the time: index them once
            idx = {}
            for v in self._model.vias:
                idx.setdefault(v.uid, v)
            for f in self._model.features:           # a feature wins over a via with the same uid (as before)
                idx[f.uid] = f
            self._obj_index = (key, idx)
        return self._obj_index[1].get(uid)

    def wheelEvent(self, event):
        factor = 1.25 if event.angleDelta().y() > 0 else 0.8
        self.scale(factor, factor)
