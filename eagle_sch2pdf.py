#!/usr/bin/env python3
"""
eagle_sch2pdf.py

Convert an EAGLE .sch (XML) schematic file into a PDF, one page per sheet,
without needing the EAGLE application installed.

Usage:
    python3 eagle_sch2pdf.py input.sch [output.pdf] [--values] [--no-edits]
    python3 eagle_sch2pdf.py input.sch --edit [--values]

--edit opens the schematic in the browser to move, rotate, reword or hide
text and to add notes. That is saved in input.textpos.json next to the
schematic (which is never modified) and applied to every later conversion;
--no-edits ignores it.

Supports EAGLE 6.x-9.x schematic XML. Renders:
  - part symbols (wires, pins, circles, rectangles, polygons, text)
  - part reference designators / values (including "smashed"/relocated ones)
  - sheet-level "plain" annotations (frames, notes, text)
  - nets (wires, junctions, net-name labels)
  - busses

This is a from-scratch geometric renderer (no EAGLE license needed) so it
will not be pixel-identical to EAGLE's own output, but it preserves layout,
connectivity, reference designators, values, and net labels.
"""

import sys
import os
import shutil
import subprocess
import datetime
import math
import cmath
import xml.etree.ElementTree as ET
from reportlab.pdfgen import canvas
from reportlab.lib.colors import Color
from reportlab.pdfbase.pdfmetrics import stringWidth

import text_edits

MM_TO_PT = 72.0 / 25.4  # 1mm in PDF points

# ---------------------------------------------------------------------------
# Layer colors - matches GAA Custom Electronics' EAGLE print/export scheme
# (measured directly from reference EAGLE-generated PDFs: green nets, dark
# red/maroon symbols-pins-text-frame, gray notes/info).
# ---------------------------------------------------------------------------
_GREEN = Color(0 / 255, 132 / 255, 0 / 255)
_MAROON = Color(140 / 255, 0 / 255, 0 / 255)
_GRAY = Color(128 / 255, 128 / 255, 128 / 255)

_BLACK = Color(0.0, 0.0, 0.0)

LAYER_COLORS = {
    91: _GREEN,    # Nets
    92: _GREEN,    # Busses
    93: _MAROON,   # Pins
    94: _MAROON,   # Symbols (incl. frame/title-block artwork)
    95: _BLACK,    # Names (reference designators - R1, C1, etc.)
    96: _BLACK,    # Values
    97: _GRAY,     # Info / notes
    98: _GRAY,     # Guide
    99: _GRAY,     # SpiceOrder
    102: _GRAY,    # Vscore
    20: _GRAY,     # Dimension
    48: _GRAY,     # Document
    150: _GRAY,    # Notes
}
DEFAULT_COLOR = _GRAY

PIN_LENGTHS = {"point": 0.0, "short": 2.54, "middle": 5.08, "long": 7.62}

# EAGLE frame/title-block symbols use these dynamic ">VARIABLE" placeholders,
# resolved by the EAGLE application itself at print time (not stored in the
# XML). We approximate them from the input file so title blocks read
# sensibly instead of showing the literal ">DRAWING_NAME" etc.
DOC_VARS = {}


def layer_color(layer):
    try:
        layer = int(layer)
    except (TypeError, ValueError):
        return DEFAULT_COLOR
    return LAYER_COLORS.get(layer, DEFAULT_COLOR)


def strip_ns(tag):
    return tag.split('}')[-1] if '}' in tag else tag


# ---------------------------------------------------------------------------
# Transform helpers
# ---------------------------------------------------------------------------
class Transform:
    """Affine transform: rotate-then-mirror-then-translate, EAGLE style."""

    def __init__(self, tx=0.0, ty=0.0, angle=0.0, mirror=False):
        self.tx = tx
        self.ty = ty
        self.angle = angle
        self.mirror = mirror
        rad = math.radians(angle)
        self.cos = math.cos(rad)
        self.sin = math.sin(rad)

    def apply(self, x, y):
        # Rotate first, then mirror (negate the resulting x) - NOT
        # mirror-then-rotate. Verified against FAIMSrecCtrlR1_0.sch: for a
        # rot="MR270" part, a pin at local (-2.54,0) must land at the
        # instance-relative offset (0,+2.54) to match its net's actual wire
        # endpoint - mirror-then-rotate gives (0,-2.54) instead, which is
        # what was making mirrored parts (Q3/Q4 there) render flipped.
        rx = x * self.cos - y * self.sin
        ry = x * self.sin + y * self.cos
        if self.mirror:
            rx = -rx
        return (rx + self.tx, ry + self.ty)

    def apply_angle(self, a):
        a = a + self.angle
        if self.mirror:
            a = 180.0 - a
        return a % 360.0

    @staticmethod
    def identity():
        return Transform()


def parse_rot(rot_str):
    """Parse an EAGLE rot attribute like 'MR90' -> (angle_degrees, mirror)."""
    if not rot_str:
        return 0.0, False
    mirror = 'M' in rot_str
    s = rot_str.replace('M', '').replace('R', '')
    try:
        angle = float(s) if s else 0.0
    except ValueError:
        angle = 0.0
    return angle, mirror


def combine(parent: Transform, child_tx, child_ty, child_angle, child_mirror):
    """Compose a child local transform with its parent transform."""
    # child point (0,0) maps through child's own rot/mirror around its own
    # origin first is not needed here; instances give absolute placement
    # (tx,ty,angle,mirror) directly in parent space, so we just build a new
    # transform in the parent's coordinate frame.
    angle = child_angle
    mirror = child_mirror
    px, py = parent.apply(child_tx, child_ty)
    total_angle = parent.apply_angle(angle) if not parent.mirror else (
        (180.0 - angle - parent.angle) % 360.0
    )
    # Simplify: since sheets are the top-level (identity) frame in this tool,
    # parent is always identity when placing part instances. Keep it simple:
    return Transform(px, py, (parent.angle + angle) % 360.0,
                      parent.mirror != mirror)


# ---------------------------------------------------------------------------
# Library / symbol / device parsing
# ---------------------------------------------------------------------------
class Library:
    def __init__(self):
        self.symbols = {}      # (lib, symbol_name) -> list of primitive dicts
        self.gates = {}        # (lib, deviceset_name) -> list of gate dicts
        self.prefixes = {}     # (lib, deviceset_name) -> prefix string
        self.pads = {}         # (lib, deviceset_name, device_name, gate, pin_name) -> pad string


def parse_symbol_primitives(symbol_el):
    prims = []
    for el in symbol_el:
        tag = strip_ns(el.tag)
        attrib = dict(el.attrib)
        if tag == 'text':
            attrib['_text'] = (el.text or '').strip()
        prims.append((tag, attrib))
    return prims


def parse_libraries(root):
    lib = Library()
    for library_el in root.iter():
        if strip_ns(library_el.tag) != 'library':
            continue
        lib_name = library_el.get('name')
        symbols_el = None
        devicesets_el = None
        for child in library_el:
            ctag = strip_ns(child.tag)
            if ctag == 'symbols':
                symbols_el = child
            elif ctag == 'devicesets':
                devicesets_el = child
        if symbols_el is not None:
            for sym in symbols_el:
                if strip_ns(sym.tag) != 'symbol':
                    continue
                sym_name = sym.get('name')
                lib.symbols[(lib_name, sym_name)] = parse_symbol_primitives(sym)
        if devicesets_el is not None:
            for ds in devicesets_el:
                if strip_ns(ds.tag) != 'deviceset':
                    continue
                ds_name = ds.get('name')
                prefix = ds.get('prefix', '')
                gates = []
                gates_el = ds.find('gates')
                if gates_el is not None:
                    for g in gates_el:
                        if strip_ns(g.tag) != 'gate':
                            continue
                        gates.append({
                            'name': g.get('name'),
                            'symbol': g.get('symbol'),
                            'x': float(g.get('x', 0)),
                            'y': float(g.get('y', 0)),
                        })
                lib.gates[(lib_name, ds_name)] = gates
                lib.prefixes[(lib_name, ds_name)] = prefix
                # Physical pad numbers (e.g. SOT223 pad 2) come from each
                # device variant's own <connects> table, mapping a gate's
                # pin name to a pad name/number - this is what lets a pin
                # marked visible="pad"/"both" show a real pin number.
                devices_el = ds.find('devices')
                if devices_el is not None:
                    for dev in devices_el:
                        if strip_ns(dev.tag) != 'device':
                            continue
                        dev_name = dev.get('name', '')
                        connects_el = dev.find('connects')
                        if connects_el is None:
                            continue
                        for conn in connects_el:
                            if strip_ns(conn.tag) != 'connect':
                                continue
                            key = (lib_name, ds_name, dev_name,
                                   conn.get('gate'), conn.get('pin'))
                            lib.pads[key] = conn.get('pad', '')
    return lib


def parse_parts(root):
    parts = {}
    for part_el in root.iter():
        if strip_ns(part_el.tag) != 'part':
            continue
        name = part_el.get('name')
        parts[name] = {
            'library': part_el.get('library'),
            'deviceset': part_el.get('deviceset'),
            'device': part_el.get('device', ''),
            'value': part_el.get('value', ''),
        }
    return parts


# ---------------------------------------------------------------------------
# Drawing primitives -> reportlab canvas
# ---------------------------------------------------------------------------
DASH_PATTERNS = {
    'shortdash': [3, 2],
    'longdash': [6, 3],
    'dashdot': [6, 2, 1.5, 2],
}


def arc_points(x1, y1, x2, y2, curve_deg, max_segments=24):
    """EAGLE draws a curved <wire> as an arc from (x1,y1) to (x2,y2) that
    sweeps 'curve_deg' degrees (signed - positive is counterclockwise).
    This is what gives logic-gate bodies (OR/AND/XOR), capacitor plates,
    etc. their curved outlines - previously rendered as a straight chord.
    Returns a polyline approximation as a list of (x,y) points in the same
    coordinate space as the endpoints, suitable for feeding through the
    same Transform.apply() used for straight points."""
    if not curve_deg:
        return [(x1, y1), (x2, y2)]
    a = math.radians(curve_deg)
    z1 = complex(x1, y1)
    z2 = complex(x2, y2)
    eia = cmath.exp(1j * a)
    denom = 1 - eia
    if abs(denom) < 1e-9:
        return [(x1, y1), (x2, y2)]
    # Solve for the arc center c such that rotating (z1-c) by angle a about
    # c lands on z2: (z1-c)*e^{ia} = z2-c  =>  c = (z2 - z1*e^{ia})/(1-e^{ia})
    center = (z2 - z1 * eia) / denom
    v1 = z1 - center
    n = max(4, min(max_segments, int(abs(curve_deg) / 8) + 2))
    pts = []
    for i in range(n + 1):
        t = a * i / n
        p = center + v1 * cmath.exp(1j * t)
        pts.append((p.real, p.imag))
    return pts


def draw_wire(c, transform, attrib, scale, default_layer, default_width='0.15'):
    """Draw a <wire> element: a straight segment, or - if it carries a
    'curve' attribute - an arc, approximated as a polyline."""
    x1, y1 = float(attrib['x1']), float(attrib['y1'])
    x2, y2 = float(attrib['x2']), float(attrib['y2'])
    width = attrib.get('width', default_width)
    layer = attrib.get('layer', default_layer)
    style = attrib.get('style')
    curve = attrib.get('curve')
    curve_deg = float(curve) if curve else 0.0
    if not curve_deg:
        draw_line(c, transform, x1, y1, x2, y2, width, layer, scale, style=style)
        return
    pts = [transform.apply(px, py) for px, py in arc_points(x1, y1, x2, y2, curve_deg)]
    c.setStrokeColor(layer_color(layer))
    c.setLineWidth(max(float(width or 0.15), 0.1) * scale)
    pattern = DASH_PATTERNS.get(style)
    if pattern:
        c.setDash([v * scale for v in pattern])
    path = c.beginPath()
    path.moveTo(pts[0][0] * scale, pts[0][1] * scale)
    for wx, wy in pts[1:]:
        path.lineTo(wx * scale, wy * scale)
    c.drawPath(path, stroke=1, fill=0)
    if pattern:
        c.setDash([])


def draw_line(c, transform, x1, y1, x2, y2, width, layer, scale, style=None):
    p1 = transform.apply(x1, y1)
    p2 = transform.apply(x2, y2)
    c.setStrokeColor(layer_color(layer))
    lw = max(float(width or 0.15), 0.1) * scale
    c.setLineWidth(lw)
    pattern = DASH_PATTERNS.get(style)
    if pattern:
        c.setDash([v * scale for v in pattern])
    c.line(p1[0] * scale, p1[1] * scale, p2[0] * scale, p2[1] * scale)
    if pattern:
        c.setDash([])


def draw_circle(c, transform, x, y, radius, width, layer, scale, filled=False):
    p = transform.apply(x, y)
    c.setStrokeColor(layer_color(layer))
    c.setLineWidth(max(float(width or 0.15), 0.1) * scale)
    c.circle(p[0] * scale, p[1] * scale, radius * scale, stroke=1, fill=1 if filled else 0)


def draw_rect(c, transform, x1, y1, x2, y2, layer, scale):
    pts = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    pts = [transform.apply(px, py) for px, py in pts]
    c.setStrokeColor(layer_color(layer))
    c.setLineWidth(0.15 * scale)
    path = c.beginPath()
    path.moveTo(pts[0][0] * scale, pts[0][1] * scale)
    for px, py in pts[1:]:
        path.lineTo(px * scale, py * scale)
    path.close()
    c.drawPath(path, stroke=1, fill=0)


def draw_frame(c, transform, attrib, scale):
    """Draw an EAGLE drawing-border/reference-grid <frame> primitive: an
    outer rectangle, an inner rectangle inset by the tick band, tick marks
    at each column/row boundary, and centered column-number / row-letter
    labels in the band. Matches EAGLE's standard A-size frame look (measured
    tick-band width of 2.54mm / 0.1in from reference EAGLE PDF output)."""
    x1, y1 = float(attrib['x1']), float(attrib['y1'])
    x2, y2 = float(attrib['x2']), float(attrib['y2'])
    cols = max(int(float(attrib.get('columns', 1))), 1)
    rows = max(int(float(attrib.get('rows', 1))), 1)
    layer = attrib.get('layer', '94')
    color = layer_color(layer)
    margin = 2.54  # mm

    def line(ax, ay, bx, by):
        p1 = transform.apply(ax, ay)
        p2 = transform.apply(bx, by)
        c.line(p1[0] * scale, p1[1] * scale, p2[0] * scale, p2[1] * scale)

    c.saveState()
    c.setStrokeColor(color)
    c.setFillColor(color)
    c.setLineWidth(max(0.1016, 0.1) * scale)

    # outer + inner rectangles
    for (ox1, oy1, ox2, oy2) in (
        (x1, y1, x2, y2),
        (x1 + margin, y1 + margin, x2 - margin, y2 - margin),
    ):
        line(ox1, oy1, ox2, oy1)
        line(ox2, oy1, ox2, oy2)
        line(ox2, oy2, ox1, oy2)
        line(ox1, oy2, ox1, oy1)

    col_w = (x2 - x1) / cols
    row_h = (y2 - y1) / rows

    font_size = 2.2 * scale
    c.setFont("Helvetica", font_size)

    for i in range(1, cols):
        xpos = x1 + i * col_w
        line(xpos, y2 - margin, xpos, y2)
        line(xpos, y1, xpos, y1 + margin)
    for i in range(cols):
        label = str(i + 1)
        cx = x1 + (i + 0.5) * col_w
        p_top = transform.apply(cx, y2 - margin / 2)
        p_bot = transform.apply(cx, y1 + margin / 2)
        c.drawCentredString(p_top[0] * scale, (p_top[1] * scale) - font_size * 0.35, label)
        c.drawCentredString(p_bot[0] * scale, (p_bot[1] * scale) - font_size * 0.35, label)

    for j in range(1, rows):
        ypos = y2 - j * row_h
        line(x1, ypos, x1 + margin, ypos)
        line(x2 - margin, ypos, x2, ypos)
    for j in range(rows):
        label = chr(ord('A') + j)
        cy = y2 - (j + 0.5) * row_h
        p_left = transform.apply(x1 + margin / 2, cy)
        p_right = transform.apply(x2 - margin / 2, cy)
        c.drawCentredString(p_left[0] * scale, (p_left[1] * scale) - font_size * 0.35, label)
        c.drawCentredString(p_right[0] * scale, (p_right[1] * scale) - font_size * 0.35, label)

    c.restoreState()


def draw_polygon(c, transform, vertices, layer, scale):
    if len(vertices) < 2:
        return
    pts = [transform.apply(vx, vy) for vx, vy in vertices]
    c.setStrokeColor(layer_color(layer))
    c.setLineWidth(0.1 * scale)
    path = c.beginPath()
    path.moveTo(pts[0][0] * scale, pts[0][1] * scale)
    for px, py in pts[1:]:
        path.lineTo(px * scale, py * scale)
    path.close()
    c.drawPath(path, stroke=1, fill=0)


# Text is boosted relative to strict mm-to-pt geometric scale so labels stay
# legible - EAGLE schematics are normally read on-screen/zoomed, and a
# literal 1:1 scale renders quite small on a fixed page.
TEXT_SIZE_BOOST = 1.35


def text_display_angle(angle):
    """EAGLE never actually displays upside-down text: whenever the nominal
    rotation would put a reader's "up" between 90 deg and 270 deg, it
    silently re-renders the text at (angle-180) so it stays readable.
    Returns (display_angle, flipped)."""
    raw_angle = angle % 360.0
    flipped = 90 < raw_angle < 270
    display_angle = ((raw_angle + 180) % 360) if flipped else raw_angle
    return display_angle, flipped


def text_anchor(rot_str, eagle_align=None, parent=None):
    """Work out how an EAGLE text sits on its anchor point.

    rot_str is the text's own rot (e.g. "R90", "MR0"), eagle_align its
    align attribute ("bottom-left" when absent, "center", "top-right"...)
    and parent the Transform of the part it belongs to, if its position is
    relative to that part.

    A mirrored text is not drawn with mirrored letters - it stays readable
    but extends the other way from its anchor. So the text's own "along"
    and "up" directions are followed through every rotation and mirror, and
    then compared with the axes it is finally displayed on.

    Returns (display_angle, halign, valign): halign is left/center/right
    and valign bottom/center/top, naming the part of the displayed text
    that sits on the anchor."""
    angle, mirror = parse_rot(rot_str)
    frames = [Transform(0, 0, angle, mirror)]
    if parent is not None:
        frames.append(Transform(0, 0, parent.angle, parent.mirror))

    def world(vx, vy):
        for f in frames:
            vx, vy = f.apply(vx, vy)
        return vx, vy

    along = world(1.0, 0.0)
    up = world(0.0, 1.0)
    # Rounded so that float noise cannot tip an exact 90/270 into a flip.
    raw = round(math.degrees(math.atan2(along[1], along[0])), 6) % 360.0
    display_angle, h_swapped = text_display_angle(raw)
    rad = math.radians(display_angle)
    v_swapped = (up[0] * -math.sin(rad) + up[1] * math.cos(rad)) < 0

    eagle_align = eagle_align or 'bottom-left'
    if eagle_align == 'center':
        valign, halign = 'center', 'center'
    else:
        valign, _, halign = eagle_align.partition('-')
    if h_swapped:
        halign = {'left': 'right', 'right': 'left'}.get(halign, halign)
    if v_swapped:
        valign = {'bottom': 'top', 'top': 'bottom'}.get(valign, valign)
    return display_angle, halign, valign


def draw_text(c, transform, x, y, text, size, layer, scale, align='left',
              anchor=None):
    """anchor is a text_anchor() result, for texts that carry their own
    EAGLE rot/align. Without it (pin names and pad numbers) the text follows
    the transform's angle, using align."""
    if not text:
        return
    lines = text.split('\n')
    p = transform.apply(x, y)
    c.saveState()
    c.setFillColor(layer_color(layer))
    font_size = max(float(size or 1.27), 0.6) * scale * TEXT_SIZE_BOOST
    c.translate(p[0] * scale, p[1] * scale)
    # Critically, the anchor point moves too when flipped - the stored
    # (x,y) was meant to be the bottom-left corner of the *un-flipped*
    # text, so once flipped it becomes that text's top-right corner
    # instead (mirrored both horizontally and vertically). Only rotating
    # without moving the anchor - which is what earlier versions of this
    # script did - leaves flipped text sitting on the wrong side of its
    # anchor, which is what caused many of the overlaps against
    # neighboring notes/labels.
    if anchor is not None:
        display_angle, effective_align, valign = anchor
    else:
        display_angle, flipped = text_display_angle(transform.angle)
        # A 180-degree flip mirrors the local frame horizontally too, so
        # whichever side the text was meant to grow toward swaps sides.
        effective_align = align
        if flipped:
            effective_align = {'left': 'right', 'right': 'left',
                               'center': 'center'}[align]
        valign = 'top' if flipped else 'bottom'
    c.rotate(display_angle)
    c.setFont("Helvetica", font_size)
    # Compress width back down by (roughly) the inverse of the size boost,
    # so taller/more-legible text still occupies about the same horizontal
    # footprint the original 1:1 layout assumed - this avoids introducing
    # new overlaps beyond whatever the original design already had.
    c.scale(1.0 / TEXT_SIZE_BOOST, 1.0)
    line_height = font_size * 1.05
    ascent = font_size * 0.75  # approx cap-height, for the flipped anchor
    n = len(lines)
    draw_fn = {
        'left': c.drawString,
        'right': c.drawRightString,
        'center': c.drawCentredString,
    }[effective_align]
    # EAGLE anchors a (possibly multi-line) text block at the bottom-left of
    # the WHOLE block, not the top of its first line - confirmed by
    # measuring a reference EAGLE-rendered PDF, where a 4-line note's last
    # line sat exactly on the stored anchor y and the earlier lines stacked
    # upward from there. So the last line goes at the anchor, and earlier
    # lines are placed progressively above it.
    for i, line in enumerate(lines):
        if not line:
            continue
        ypos = (n - 1 - i) * line_height
        if valign == 'top':
            # The block's top edge lands at the anchor, so line 0 (the
            # first line of the text) sits at -ascent and each later line
            # goes further down/negative from there.
            ypos = -ascent - i * line_height
        elif valign == 'center':
            ypos -= ((n - 1) * line_height + ascent) / 2
        draw_fn(0, ypos, line)
    c.restoreState()


def put_text(c, bbox, texts, kind, key, x, y, text, size, layer, scale, anchor):
    """Draw one movable text (name, value, net label or note) at sheet
    position (x,y), after applying any adjustment made to it."""
    edited = False
    if texts is not None:
        placed = texts.place(kind, key, x, y, text, size, layer, anchor)
        if placed is None:
            return
        x, y, text, size, anchor, edited = placed
    if bbox is not None:
        bbox.add(x, y)
        if edited:
            # Adjusted text can end up outside the original drawing, so make
            # the page large enough for all of it.
            for px, py in text_corners(x, y, text, size, anchor):
                bbox.add(px, py)
    if c is not None:
        draw_text(c, Transform.identity(), x, y, text, size, layer, scale,
                  anchor=anchor)


def text_corners(x, y, text, size, anchor):
    """Corners in mm of the box draw_text() fills."""
    angle, halign, valign = anchor
    lines = text.split('\n')
    fs = max(float(size or 1.27), 0.6) * TEXT_SIZE_BOOST
    w = max(stringWidth(s, 'Helvetica', fs) for s in lines) / TEXT_SIZE_BOOST
    h = (len(lines) - 1) * fs * 1.05 + fs * 0.75
    x0 = {'left': 0, 'center': -w / 2, 'right': -w}[halign]
    y0 = {'bottom': 0, 'center': -h / 2, 'top': -h}[valign]
    t = Transform(x, y, angle)
    return [t.apply(px, py) for px in (x0, x0 + w) for py in (y0, y0 + h)]


def draw_pin(c, transform, pin_attrib, scale, show_names=True, pad=None):
    x = float(pin_attrib.get('x', 0))
    y = float(pin_attrib.get('y', 0))
    rot_str = pin_attrib.get('rot', '')
    angle, mirror = parse_rot(rot_str)
    length_name = pin_attrib.get('length', 'long')
    length = PIN_LENGTHS.get(length_name, 2.54)
    visible = pin_attrib.get('visible', 'both')
    name = pin_attrib.get('name', '')

    rad = math.radians(angle)
    dx, dy = math.cos(rad), math.sin(rad)
    ex, ey = x + dx * length, y + dy * length

    p1 = transform.apply(x, y)
    p2 = transform.apply(ex, ey)
    c.setStrokeColor(layer_color(93))
    c.setLineWidth(0.15 * scale)
    c.line(p1[0] * scale, p1[1] * scale, p2[0] * scale, p2[1] * scale)

    # No dot is drawn here: EAGLE only marks an explicit <junction> (a real
    # multi-way tee), not every ordinary pin-to-wire connection. Junction
    # dots are drawn separately in render_nets from the file's own
    # <junction> elements.

    if show_names and visible in ('pin', 'both') and name and not name.startswith('N$'):
        # place name near the body end of the pin, offset slightly outward.
        # Pin names (e.g. "+IN", "VCC1") are part of the symbol artwork -
        # keep them in the Pins color, distinct from the part's reference
        # designator/value text (which render_instance draws separately).
        offset = 1.0
        lx, ly = ex + dx * offset, ey + dy * offset
        # Which way should the name grow from that point? It should grow
        # toward the body, i.e. in the same direction the stub points -
        # so project the stub's actual WORLD-space direction (p2-p1, which
        # already reflects the instance's rotation AND mirror) onto the
        # text's own rendering axis (its display angle, after any
        # upside-down flip). A mirrored part flips which side a pin is
        # visually on, so deciding this from the pin's un-mirrored local
        # direction alone (as an earlier version did) got it backwards for
        # every mirrored part - that's what was pushing pin-name text like
        # "+VOUT"/"-VOUT" out past the body instead of into it.
        text_angle, _ = text_display_angle(transform.angle)
        rad2 = math.radians(text_angle)
        axis_x, axis_y = math.cos(rad2), math.sin(rad2)
        stub_wx, stub_wy = p2[0] - p1[0], p2[1] - p1[1]
        dot = stub_wx * axis_x + stub_wy * axis_y
        if dot > 1e-6:
            name_align = 'left'
        elif dot < -1e-6:
            name_align = 'right'
        else:
            name_align = 'center'
        draw_text(c, transform, lx, ly, name, 1.4, 93, scale, align=name_align)

    # Physical pad number (e.g. "2" for a SOT223 GND pin) - EAGLE shows
    # this whenever the pin's visible setting is "pad" or "both", pulled
    # from the assigned device's pin-to-pad mapping. This is purely
    # additive: it never replaces or recolors the name text drawn above,
    # it only adds the number (in black). It sits just inside the pin's
    # connection point (between the wire and the body, along the stub),
    # not out past the tip into open space.
    if pad and visible in ('pad', 'both'):
        offset = 0.8
        nx, ny = x + dx * offset, y + dy * offset
        draw_text(c, transform, nx, ny, pad, 1.2, 95, scale, align='center')


# ---------------------------------------------------------------------------
# Bounding-box pre-pass
# ---------------------------------------------------------------------------
class BBox:
    def __init__(self):
        self.minx = self.miny = float('inf')
        self.maxx = self.maxy = float('-inf')

    def add(self, x, y):
        self.minx = min(self.minx, x)
        self.maxx = max(self.maxx, x)
        self.miny = min(self.miny, y)
        self.maxy = max(self.maxy, y)

    def valid(self):
        return self.minx <= self.maxx


def bbox_of_primitive(bbox, transform, tag, attrib):
    if tag == 'wire':
        curve = attrib.get('curve')
        if curve:
            x1, y1 = float(attrib['x1']), float(attrib['y1'])
            x2, y2 = float(attrib['x2']), float(attrib['y2'])
            for px, py in arc_points(x1, y1, x2, y2, float(curve)):
                bbox.add(*transform.apply(px, py))
        else:
            for (xk, yk) in (('x1', 'y1'), ('x2', 'y2')):
                x, y = float(attrib[xk]), float(attrib[yk])
                bbox.add(*transform.apply(x, y))
    elif tag in ('pin',):
        x, y = float(attrib.get('x', 0)), float(attrib.get('y', 0))
        bbox.add(*transform.apply(x, y))
    elif tag in ('circle',):
        x, y = float(attrib.get('x', 0)), float(attrib.get('y', 0))
        r = float(attrib.get('radius', 0))
        for ddx, ddy in ((r, 0), (-r, 0), (0, r), (0, -r)):
            bbox.add(*transform.apply(x + ddx, y + ddy))
    elif tag in ('rectangle',):
        x1, y1 = float(attrib['x1']), float(attrib['y1'])
        x2, y2 = float(attrib['x2']), float(attrib['y2'])
        for x, y in ((x1, y1), (x2, y1), (x2, y2), (x1, y2)):
            bbox.add(*transform.apply(x, y))
    elif tag in ('text',):
        x, y = float(attrib.get('x', 0)), float(attrib.get('y', 0))
        bbox.add(*transform.apply(x, y))
    elif tag == 'polygon':
        pass  # vertices handled by caller iterating children
    elif tag == 'frame':
        x1, y1 = float(attrib['x1']), float(attrib['y1'])
        x2, y2 = float(attrib['x2']), float(attrib['y2'])
        for x, y in ((x1, y1), (x2, y1), (x2, y2), (x1, y2)):
            bbox.add(*transform.apply(x, y))


# ---------------------------------------------------------------------------
# Sheet rendering
# ---------------------------------------------------------------------------
def render_symbol(c, transform, prims, scale, show_pin_names=True, bbox=None,
                   pad_for=None):
    for tag, attrib in prims:
        if tag == 'wire':
            if bbox is not None:
                bbox_of_primitive(bbox, transform, tag, attrib)
            if c is not None:
                draw_wire(c, transform, attrib, scale, default_layer='94')
        elif tag == 'pin':
            if bbox is not None:
                bbox_of_primitive(bbox, transform, tag, attrib)
            if c is not None:
                pad = pad_for(attrib.get('name', '')) if pad_for else None
                draw_pin(c, transform, attrib, scale, show_names=show_pin_names,
                         pad=pad)
        elif tag == 'circle':
            x, y = float(attrib.get('x', 0)), float(attrib.get('y', 0))
            r = float(attrib.get('radius', 0))
            width = attrib.get('width', '0.15')
            layer = attrib.get('layer', '94')
            if bbox is not None:
                bbox_of_primitive(bbox, transform, tag, attrib)
            if c is not None:
                draw_circle(c, transform, x, y, r, width, layer, scale)
        elif tag == 'rectangle':
            x1, y1 = float(attrib['x1']), float(attrib['y1'])
            x2, y2 = float(attrib['x2']), float(attrib['y2'])
            layer = attrib.get('layer', '94')
            if bbox is not None:
                bbox_of_primitive(bbox, transform, tag, attrib)
            if c is not None:
                draw_rect(c, transform, x1, y1, x2, y2, layer, scale)
        elif tag == 'text':
            x, y = float(attrib.get('x', 0)), float(attrib.get('y', 0))
            text = attrib.get('_text', '')
            if text.upper() in ('>NAME', '>VALUE'):
                continue  # handled separately with real part name/value
            if text.upper().lstrip('>') in DOC_VARS:
                text = DOC_VARS[text.upper().lstrip('>')]
            size = attrib.get('size', '1.27')
            layer = attrib.get('layer', '95')
            if bbox is not None:
                bbox_of_primitive(bbox, transform, tag, attrib)
            if c is not None:
                draw_text(c, transform, x, y, text, size, layer, scale,
                          anchor=text_anchor(attrib.get('rot'),
                                             attrib.get('align'), transform))
        elif tag == 'frame':
            if bbox is not None:
                bbox_of_primitive(bbox, transform, tag, attrib)
            if c is not None:
                draw_frame(c, transform, attrib, scale)


def get_gate_symbol(lib: Library, library_name, deviceset, gate_name):
    gates = lib.gates.get((library_name, deviceset), [])
    for g in gates:
        if g['name'] == gate_name:
            return g
    return None


def render_instance(c, lib: Library, parts, instance_attrib, scale, bbox=None,
                     show_values=False, texts=None):
    part_name = instance_attrib.get('part')
    gate_name = instance_attrib.get('gate')
    x = float(instance_attrib.get('x', 0))
    y = float(instance_attrib.get('y', 0))
    rot_str = instance_attrib.get('rot', '')
    angle, mirror = parse_rot(rot_str)

    part = parts.get(part_name)
    if part is None:
        return
    library_name = part['library']
    deviceset = part['deviceset']

    gate = get_gate_symbol(lib, library_name, deviceset, gate_name)
    if gate is None:
        return
    symbol_name = gate['symbol']
    prims = lib.symbols.get((library_name, symbol_name), [])

    # instance transform: place gate's local origin at (x,y) with rot/mirror.
    # Gate offset (gate['x'], gate['y']) is relative to the *device*, already
    # baked into symbol coordinates in most EAGLE files' schematic view, so
    # we only need the instance transform itself.
    inst_t = Transform(x, y, angle, mirror)

    device_name = part.get('device', '')

    def pad_for(pin_name):
        return lib.pads.get((library_name, deviceset, device_name, gate_name, pin_name))

    render_symbol(c, inst_t, prims, scale, bbox=bbox, pad_for=pad_for)

    # NAME / VALUE text: use symbol's placeholder location/orientation if
    # present, else fall back near the origin.
    name_pos = None
    value_pos = None
    for tag, attrib in prims:
        if tag != 'text':
            continue
        text_upper = attrib.get('_text', '').upper()
        if text_upper == '>NAME':
            name_pos = attrib
        elif text_upper == '>VALUE':
            value_pos = attrib

    overrides = instance_attrib.get('_overrides', {})

    def emit(placeholder, text, layer_default, override_key):
        # EAGLE only shows NAME/VALUE where the symbol itself defines a
        # placeholder (many power/supply symbols omit ">NAME" entirely) -
        # so skip silently if the symbol never placed one, rather than
        # inventing a default position.
        override = overrides.get(override_key)
        if not text:
            return
        if override is not None:
            if override.get('display') in ('no', 'off'):
                return
            # "Smashed" parts store the NAME/VALUE text's own absolute
            # sheet position/rotation (the user dragged the label away
            # from its default spot) - use that directly, no further
            # transform by the part's own placement.
            px, py = float(override.get('x', 0)), float(override.get('y', 0))
            size = override.get('size', '1.27')
            layer = override.get('layer', str(layer_default))
            anchor = text_anchor(override.get('rot'), override.get('align'))
            t = Transform.identity()
        elif placeholder is not None:
            px, py = float(placeholder.get('x', 0)), float(placeholder.get('y', 0))
            size = placeholder.get('size', '1.27')
            layer = placeholder.get('layer', str(layer_default))
            anchor = text_anchor(placeholder.get('rot'),
                                 placeholder.get('align'), inst_t)
            t = inst_t
        else:
            return
        wx, wy = t.apply(px, py)
        key = texts.key(override_key, part_name, gate_name) if texts else None
        put_text(c, bbox, texts, override_key, key, wx, wy, text, size, layer,
                 scale, anchor)

    emit(name_pos, part_name, 95, 'NAME')
    value_text = instance_attrib.get('_value_override', part.get('value', ''))
    if show_values:
        emit(value_pos, value_text, 96, 'VALUE')
    elif texts:
        # Known but not shown, so its adjustment is not reported as lost.
        texts.key('VALUE', part_name, gate_name)


def render_plain(c, plain_el, scale, bbox=None, texts=None):
    for el in plain_el:
        tag = strip_ns(el.tag)
        attrib = dict(el.attrib)
        t = Transform.identity()
        if tag == 'wire':
            if bbox is not None:
                bbox_of_primitive(bbox, t, tag, attrib)
            if c is not None:
                draw_wire(c, t, attrib, scale, default_layer='97')
        elif tag == 'text':
            x, y = float(attrib.get('x', 0)), float(attrib.get('y', 0))
            text = (el.text or '').strip()
            size = attrib.get('size', '1.778')
            layer = attrib.get('layer', '97')
            key = (texts.key('NOTE', attrib.get('x', '0'), attrib.get('y', '0'),
                             text) if texts else None)
            put_text(c, bbox, texts, 'NOTE', key, x, y, text, size, layer, scale,
                     text_anchor(attrib.get('rot'), attrib.get('align')))
        elif tag == 'rectangle':
            x1, y1 = float(attrib['x1']), float(attrib['y1'])
            x2, y2 = float(attrib['x2']), float(attrib['y2'])
            layer = attrib.get('layer', '97')
            if bbox is not None:
                bbox_of_primitive(bbox, t, tag, attrib)
            if c is not None:
                draw_rect(c, t, x1, y1, x2, y2, layer, scale)
        elif tag == 'circle':
            x, y = float(attrib.get('x', 0)), float(attrib.get('y', 0))
            r = float(attrib.get('radius', 0))
            width = attrib.get('width', '0.15')
            layer = attrib.get('layer', '97')
            if bbox is not None:
                bbox_of_primitive(bbox, t, tag, attrib)
            if c is not None:
                draw_circle(c, t, x, y, r, width, layer, scale)
        elif tag == 'frame':
            if bbox is not None:
                bbox_of_primitive(bbox, t, tag, attrib)
            if c is not None:
                draw_frame(c, t, attrib, scale)


def render_nets(c, nets_el, scale, bbox=None, texts=None):
    if nets_el is None:
        return
    t = Transform.identity()
    for net_el in nets_el:
        if strip_ns(net_el.tag) != 'net':
            continue
        net_name = net_el.get('name', '')
        for seg_el in net_el:
            if strip_ns(seg_el.tag) != 'segment':
                continue
            for el in seg_el:
                tag = strip_ns(el.tag)
                attrib = dict(el.attrib)
                if tag == 'wire':
                    if bbox is not None:
                        bbox_of_primitive(bbox, t, tag, attrib)
                    if c is not None:
                        draw_wire(c, t, attrib, scale, default_layer='91',
                                  default_width='0.1524')
                elif tag == 'junction':
                    x, y = float(attrib.get('x', 0)), float(attrib.get('y', 0))
                    if bbox is not None:
                        bbox.add(x, y)
                    if c is not None:
                        c.setFillColor(layer_color(91))
                        c.circle(x * scale, y * scale, 0.5 * scale, stroke=0, fill=1)
                elif tag == 'label':
                    x, y = float(attrib.get('x', 0)), float(attrib.get('y', 0))
                    size = attrib.get('size', '1.778')
                    layer = attrib.get('layer', '95')
                    key = (texts.key('LABEL', net_name, attrib.get('x', '0'),
                                     attrib.get('y', '0')) if texts else None)
                    put_text(c, bbox, texts, 'LABEL', key, x, y, net_name, size,
                             layer, scale, text_anchor(attrib.get('rot'),
                                                       attrib.get('align')))


def render_busses(c, busses_el, scale, bbox=None):
    if busses_el is None:
        return
    t = Transform.identity()
    for bus_el in busses_el:
        if strip_ns(bus_el.tag) != 'bus':
            continue
        bus_name = bus_el.get('name', '')
        for seg_el in bus_el:
            if strip_ns(seg_el.tag) != 'segment':
                continue
            for el in seg_el:
                tag = strip_ns(el.tag)
                attrib = dict(el.attrib)
                if tag == 'wire':
                    if bbox is not None:
                        bbox_of_primitive(bbox, t, tag, attrib)
                    if c is not None:
                        draw_wire(c, t, attrib, scale, default_layer='92',
                                  default_width='0.3')


# ---------------------------------------------------------------------------
# Main conversion
# ---------------------------------------------------------------------------
def find_sheets(root):
    for el in root.iter():
        if strip_ns(el.tag) == 'sheets':
            return [s for s in el if strip_ns(s.tag) == 'sheet']
    return []


class Schematic:
    """A parsed .sch file, ready to be drawn sheet by sheet."""

    def __init__(self, input_path):
        self.path = input_path
        root = ET.parse(input_path).getroot()
        self.lib = parse_libraries(root)
        self.parts = parse_parts(root)
        self.sheets = find_sheets(root)
        if not self.sheets:
            raise RuntimeError(
                "No <sheet> elements found - not a valid EAGLE schematic?")

        self.drawing_name = os.path.splitext(os.path.basename(input_path))[0]
        fmt = "%-m/%-d/%y %-I:%M %p"
        now = datetime.datetime.now()
        try:
            mtime = datetime.datetime.fromtimestamp(os.path.getmtime(input_path))
        except Exception:
            mtime = now
        self.last_date_time = mtime.strftime(fmt)
        self.plot_date_time = now.strftime(fmt)

        self.instances = []
        for sheet_el in self.sheets:
            instance_attribs = []
            for inst in sheet_el.iterfind('instances/instance'):
                attrib = dict(inst.attrib)
                overrides = {}
                for child in inst:
                    if strip_ns(child.tag) != 'attribute':
                        continue
                    aname = child.get('name', '').upper()
                    if aname in ('NAME', 'VALUE'):
                        overrides[aname] = dict(child.attrib)
                attrib['_overrides'] = overrides
                instance_attribs.append(attrib)
            self.instances.append(instance_attribs)

    def draw_sheet(self, c, idx, scale, bbox=None, show_values=False, texts=None):
        """Draw sheet idx (from 0) on c, or only measure it if c is None."""
        DOC_VARS.clear()
        DOC_VARS.update({
            'DRAWING_NAME': self.drawing_name,
            'SHEET': f"{idx + 1}/{len(self.sheets)}",
            'LAST_DATE_TIME': self.last_date_time,
            'PLOT_DATE_TIME': self.plot_date_time,
        })
        sheet_el = self.sheets[idx]
        if texts:
            texts.sheet = idx + 1
        for attrib in self.instances[idx]:
            render_instance(c, self.lib, self.parts, attrib, scale, bbox=bbox,
                             show_values=show_values, texts=texts)
        plain_el = sheet_el.find('plain')
        if plain_el is not None:
            render_plain(c, plain_el, scale, bbox=bbox, texts=texts)
        render_nets(c, sheet_el.find('nets'), scale, bbox=bbox, texts=texts)
        render_busses(c, sheet_el.find('busses'), scale, bbox=bbox)
        for n in (texts.sheet_notes() if texts else []):
            anchor = (n['angle'], 'left', 'bottom')
            if bbox is not None:
                for px, py in text_corners(n['x'], n['y'], n['text'], n['size'],
                                           anchor):
                    bbox.add(px, py)
            if c is not None:
                draw_text(c, Transform.identity(), n['x'], n['y'], n['text'],
                          n['size'], text_edits.NOTE_LAYER, scale, anchor=anchor)


def convert(input_path, output_path, scale_pt_per_mm=3.0, margin_mm=10.0,
            show_values=False, edits=None):
    """Write the PDF. edits is a text_edits structure, or None to use the
    schematic's own .textpos.json if it has one. Returns a list of messages
    about text adjustments worth telling the user."""
    sch = Schematic(input_path)
    if edits is None:
        edits = text_edits.load(text_edits.edits_path(input_path))
    count = len(sch.sheets)

    # ---- pass 1: bounding boxes ----
    texts = text_edits.TextLayout(edits)
    boxes = []
    for idx in range(count):
        bbox = BBox()
        sch.draw_sheet(None, idx, scale_pt_per_mm, bbox=bbox,
                       show_values=show_values, texts=texts)
        if not bbox.valid():
            bbox.add(0, 0)
            bbox.add(100, 100)
        boxes.append(bbox)

    # ---- pass 2: actual drawing ----
    texts.start_pass()
    c = canvas.Canvas(output_path)
    for idx, bbox in enumerate(boxes):
        width_pt = (bbox.maxx - bbox.minx + 2 * margin_mm) * scale_pt_per_mm
        height_pt = (bbox.maxy - bbox.miny + 2 * margin_mm) * scale_pt_per_mm
        c.setPageSize((width_pt, height_pt))

        # shift so bbox.minx,miny (minus margin) maps to (0,0)
        c.saveState()
        c.translate((-bbox.minx + margin_mm) * scale_pt_per_mm,
                    (-bbox.miny + margin_mm) * scale_pt_per_mm)
        sch.draw_sheet(c, idx, scale_pt_per_mm, show_values=show_values,
                       texts=texts)
        c.restoreState()

        # sheet footer label
        c.setFont("Helvetica", 8)
        c.setFillColor(Color(0.4, 0.4, 0.4))
        c.drawString(6, 6, f"Sheet {idx + 1} of {count}  -  {input_path}")

        c.showPage()

    c.save()
    return text_edits.report_lines(texts, count)


def run_cli(args):
    show_values = False
    for flag in ('--values', '--show-values'):
        if flag in args:
            show_values = True
            args.remove(flag)
    edit = '--edit' in args
    no_edits = '--no-edits' in args
    args = [a for a in args if a not in ('--edit', '--no-edits')]
    if not args:
        print("Give the .sch file to use, e.g. eagle_sch2pdf.py input.sch")
        sys.exit(1)
    input_path = args[0]
    output_path = args[1] if len(args) > 1 else os.path.splitext(input_path)[0] + '.pdf'
    if edit:
        import text_editor
        text_editor.run(input_path, output_path, show_values)
        return
    messages = convert(input_path, output_path, show_values=show_values,
                       edits=text_edits.empty() if no_edits else None)
    print(f"Wrote {output_path}")
    for m in messages:
        print("  " + m)


def _osascript(script):
    """Run an AppleScript via osascript, feeding it on stdin (avoids shell-
    quoting headaches for multi-line / quote-containing scripts). Returns
    (returncode, stdout_stripped, stderr_stripped)."""
    proc = subprocess.run(['osascript', '-'], input=script, text=True,
                           capture_output=True)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def _pick_input_file_osascript():
    script = ('POSIX path of (choose file with prompt '
              '"Select an EAGLE schematic (.sch) file" of type {"sch"})')
    rc, out, _err = _osascript(script)
    if rc != 0:
        # User clicked Cancel (-128) or another error - either way, no file
        # was chosen, so exit quietly like the tkinter path does.
        return None
    return out


def _ask_include_values_osascript():
    prompt = ('Include component values (e.g. \\"10K\\", \\"100uF\\") on '
              'the schematic?\\n\\nChoose No to show only reference '
              'designators (R1, C1, ...).')
    script = (f'button returned of (display dialog "{prompt}" '
              'with title "Component values" '
              'buttons {"No", "Yes"} default button "Yes")')
    rc, out, _err = _osascript(script)
    if rc != 0:
        return False
    return out == 'Yes'


def _ask_action_osascript():
    """Returns 'convert', 'edit', or None if cancelled."""
    script = ('button returned of (display dialog "Convert straight to PDF, or '
              'open the schematic in your browser first to move, edit or add '
              'text?" with title "EAGLE schematic to PDF" '
              'buttons {"Cancel", "Adjust text", "Convert"} '
              'default button "Convert" cancel button "Cancel")')
    rc, out, _err = _osascript(script)
    if rc != 0:
        return None
    return 'edit' if out == 'Adjust text' else 'convert'


def _done_text(output_path, messages):
    text = f"Saved:\n{output_path}"
    if messages:
        shown = messages[:8]
        text += "\n\nText adjustments:\n" + "\n".join(shown)
        if len(messages) > len(shown):
            text += f"\n...and {len(messages) - len(shown)} more"
    return text


def _show_message_osascript(title, message, is_error=False):
    safe_message = message.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n')
    icon = ' with icon stop' if is_error else ''
    script = (f'display dialog "{safe_message}" with title "{title}" '
              f'buttons {{"OK"}} default button "OK"{icon}')
    _osascript(script)


def run_gui_osascript():
    """macOS-native file-picker/dialog flow using osascript (AppleScript).
    Needs no extra Python packages - osascript ships with every Mac."""
    input_path = _pick_input_file_osascript()
    if not input_path:
        return  # user cancelled - just exit quietly

    action = _ask_action_osascript()
    if action is None:
        return
    include_values = _ask_include_values_osascript()
    output_path = os.path.splitext(input_path)[0] + '.pdf'

    try:
        if action == 'edit':
            import text_editor
            text_editor.run(input_path, output_path, include_values)
            return
        messages = convert(input_path, output_path, show_values=include_values)
    except Exception as e:
        _show_message_osascript("Conversion failed",
                                 f"Could not convert this file:\n\n{e}",
                                 is_error=True)
        sys.exit(1)

    _show_message_osascript("Done", _done_text(output_path, messages))


def run_gui_tkinter():
    """Cross-platform fallback file-picker/dialog flow using tkinter."""
    import tkinter as tk
    from tkinter import filedialog, messagebox

    root = tk.Tk()
    root.withdraw()  # we only want the dialog boxes, not an empty window

    input_path = filedialog.askopenfilename(
        title="Select an EAGLE schematic (.sch) file",
        filetypes=[("EAGLE schematic", "*.sch"), ("All files", "*.*")],
    )
    if not input_path:
        return  # user cancelled - just exit quietly

    adjust = messagebox.askyesnocancel(
        "EAGLE schematic to PDF",
        "Open the schematic in your browser first, to move, edit or add text?\n\n"
        "Choose No to convert straight to PDF.", default='no')
    if adjust is None:
        return

    include_values = messagebox.askyesno(
        "Component values",
        'Include component values (e.g. "10K", "100uF") on the schematic?\n\n'
        "Choose No to show only reference designators (R1, C1, ...).",
    )

    output_path = os.path.splitext(input_path)[0] + '.pdf'

    try:
        if adjust:
            import text_editor
            text_editor.run(input_path, output_path, include_values)
            return
        messages = convert(input_path, output_path, show_values=include_values)
    except Exception as e:
        messagebox.showerror("Conversion failed", f"Could not convert this file:\n\n{e}")
        sys.exit(1)

    messagebox.showinfo("Done", _done_text(output_path, messages))


def run_gui():
    """No file given on the command line (e.g. launched by double-clicking) -
    prompt with a native file-picker dialog instead of a terminal usage
    message. On macOS this uses osascript (AppleScript) directly, which
    ships with every Mac and needs no extra Python packages regardless of
    which Python interpreter is running this script. Falls back to tkinter
    (if available) on other platforms or if osascript is missing."""
    if sys.platform == 'darwin' and shutil.which('osascript'):
        run_gui_osascript()
        return

    try:
        run_gui_tkinter()
    except ImportError:
        print("Usage: python3 eagle_sch2pdf.py input.sch [output.pdf] [--values]")
        print()
        print("No file was given, and no GUI file-picker is available on")
        print("this system (osascript not found, and tkinter isn't")
        print("installed for this Python). Pass a filename on the command")
        print("line, or install tkinter - e.g. on macOS with Homebrew")
        print("Python: brew install python-tk")
        sys.exit(1)


def main():
    args = sys.argv[1:]
    if args:
        run_cli(args)
    else:
        run_gui()


if __name__ == '__main__':
    main()
