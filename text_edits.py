"""
text_edits.py - text adjustments for eagle_sch2pdf.

The adjustments (moved, rotated, reworded or hidden text, and added notes)
live in a small JSON file next to the schematic: USB_Hub.sch ->
USB_Hub.textpos.json. The .sch itself is never written.

Every movable text has a key:
    NAME|part|gate            reference designator
    VALUE|part|gate           component value
    LABEL|sheet|net|x|y       net label  (EAGLE gives these no id, so the
    NOTE|sheet|x|y|text       note        original position is part of the key)
Positions are stored as offsets in mm from where the schematic puts the text.
"""

import json
import math
import os
import tempfile

FILE_VERSION = 1
NOTE_LAYER = '97'
KINDS = ('NAME', 'VALUE', 'LABEL', 'NOTE')


class EditsError(Exception):
    pass


def edits_path(sch_path):
    return os.path.splitext(sch_path)[0] + '.textpos.json'


def empty():
    return {'version': FILE_VERSION, 'items': {}, 'notes': []}


def _number(value, what, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value) or not low <= value <= high:
        raise EditsError(f"{what} is not a valid number: {value!r}")
    return value


def _string(value, what):
    if not isinstance(value, str) or len(value) > 20000:
        raise EditsError(f"{what} is not valid text")
    return value


def validate(data):
    """Check an adjustments structure and return a clean copy of it."""
    if not isinstance(data, dict) or not isinstance(data.get('items', {}), dict) \
            or not isinstance(data.get('notes', []), list):
        raise EditsError("not a text adjustments file")
    if data.get('version') != FILE_VERSION:
        raise EditsError(f"unsupported file version {data.get('version')!r}")
    out = empty()
    for key, e in data.get('items', {}).items():
        if not isinstance(e, dict) or key.split('|')[0] not in KINDS:
            raise EditsError(f"bad entry {key!r}")
        clean = {}
        for f in ('dx', 'dy'):
            if e.get(f):
                clean[f] = round(_number(e[f], f"{key} {f}", -1e5, 1e5), 4)
        if e.get('angle') is not None:
            clean['angle'] = _number(e['angle'], f"{key} angle", 0, 360)
        if e.get('size') is not None:
            clean['size'] = _number(e['size'], f"{key} size", 0.1, 500)
        if e.get('text') is not None:
            clean['text'] = _string(e['text'], key)
            clean['was'] = _string(e.get('was'), f"{key} original text")
        if e.get('hidden'):
            clean['hidden'] = True
        if clean:
            out['items'][key] = clean
    for n in data.get('notes', []):
        if not isinstance(n, dict):
            raise EditsError("bad note entry")
        out['notes'].append({
            'sheet': int(_number(n.get('sheet'), "note sheet", 1, 10000)),
            'x': round(_number(n.get('x'), "note x", -1e5, 1e5), 4),
            'y': round(_number(n.get('y'), "note y", -1e5, 1e5), 4),
            'angle': _number(n.get('angle', 0), "note angle", 0, 360),
            'size': _number(n.get('size', 1.778), "note size", 0.1, 500),
            'text': _string(n.get('text'), "note"),
        })
    return out


def load(path):
    """Read an adjustments file. A missing file means no adjustments; a
    damaged one is an error, so it is never silently ignored or replaced."""
    if not os.path.exists(path):
        return empty()
    try:
        with open(path, encoding='utf-8') as f:
            return validate(json.load(f))
    except (ValueError, EditsError) as e:
        raise EditsError(f"Cannot read {os.path.basename(path)}: {e}")


def save(path, data):
    """Write atomically, so a crash cannot leave a half-written file."""
    data = validate(data)
    if not data['items'] and not data['notes'] and not os.path.exists(path):
        return data
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)),
                               prefix='.textpos-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=1, ensure_ascii=False)
            f.write('\n')
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return data


def _num(v):
    return f"{float(v):g}"


class TextLayout:
    """Decides where each movable text goes. The renderer hands every one to
    place(), which returns it adjusted, or None when it is not to be drawn."""

    def __init__(self, edits=None):
        self.edits = edits or empty()
        self.sheet = 1
        self.start_pass()

    def start_pass(self):
        """Call before each run over the sheets."""
        self.seen = {}       # how often each base key came up
        self.keys = set()
        self.changed = {}    # key -> (kind, original text, new text)
        self.stale = {}      # key -> (text the edit was made for, text now)

    def key(self, kind, *parts):
        if kind in ('LABEL', 'NOTE'):
            parts = (str(self.sheet),) + parts
        base = '|'.join((kind,) + parts)
        n = self.seen[base] = self.seen.get(base, 0) + 1
        key = base if n == 1 else f"{base}|#{n}"
        self.keys.add(key)
        return key

    def place(self, kind, key, x, y, text, size, layer, anchor):
        """Returns (x, y, text, size, anchor, edited) or None."""
        e = self.edits['items'].get(key)
        if e is None:
            return x, y, text, size, anchor, False
        if 'text' in e:
            if e['was'] != text:
                # The schematic has changed since: its text wins.
                self.stale[key] = (e['was'], text)
            else:
                if e['text'] != text and kind != 'NOTE':
                    self.changed[key] = (kind, text, e['text'])
                text = e['text']
        if e.get('hidden'):
            return None
        if 'angle' in e:
            anchor = (e['angle'],) + tuple(anchor[1:])
        return (x + e.get('dx', 0), y + e.get('dy', 0), text,
                e.get('size', size), anchor, True)

    def sheet_notes(self):
        return [n for n in self.edits['notes'] if n['sheet'] == self.sheet]

    def unmatched(self):
        """Adjustments whose text is no longer in the schematic."""
        return [k for k in self.edits['items'] if k not in self.keys]


def describe(key):
    """'NAME|C5|G$1' -> 'name C5' for messages."""
    p = key.split('|')
    if p[0] in ('NAME', 'VALUE'):
        return f"{p[0].lower()} of {p[1]}"
    if p[0] == 'LABEL':
        return f"net label {p[2]} (sheet {p[1]})"
    return f"note \"{'|'.join(p[4:])[:40]}\" (sheet {p[1]})"


def report_lines(layout, sheet_count):
    """Plain-language messages about adjustments the user should know of."""
    out = []
    for key, (_kind, old, new) in layout.changed.items():
        out.append(f"Reworded in the PDF only: {describe(key)}, "
                   f"\"{old}\" is shown as \"{new}\"")
    for key, (was, now) in layout.stale.items():
        out.append(f"Rewording not applied: {describe(key)} was \"{was}\" and "
                   f"is now \"{now}\" in the schematic")
    for key in layout.unmatched():
        out.append(f"Not applied, no longer in the schematic: {describe(key)}")
    lost = sum(n['sheet'] > sheet_count for n in layout.edits['notes'])
    if lost:
        out.append(f"{lost} added note(s) are on a sheet that no longer exists")
    return out
