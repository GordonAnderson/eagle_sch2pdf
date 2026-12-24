"""
text_editor.py - browser-based text editor for eagle_sch2pdf.

Serves one page from this computer only (127.0.0.1, random port, random
token) showing the schematic drawn by the same code that writes the PDF.
Saving writes the .textpos.json file and the PDF. The server stops when the
page says it is being closed - never because the page has gone quiet, since
browsers drop connections of pages that are still open and being worked in.
"""

import hmac
import json
import os
import secrets
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape, quoteattr

import eagle_sch2pdf as e2p
import text_edits

SCALE = 3.0          # same pt/mm as convert(), so the sizes agree
CLOSE_GRACE_S = 4.0  # a page reload must reconnect within this
MAX_BODY = 20_000_000


class _Path:
    def __init__(self):
        self.ops = []

    def moveTo(self, x, y):
        self.ops.append(('M', x, y))

    def lineTo(self, x, y):
        self.ops.append(('L', x, y))

    def close(self):
        self.ops.append(('Z',))


class SvgCanvas:
    """The part of reportlab's canvas that eagle_sch2pdf draws with, writing
    SVG instead of PDF. y is negated, since SVG's runs downward."""

    def __init__(self):
        self.out = []
        self.m = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        self.stroke = self.fill = '#000000'
        self.width = 1.0
        self.dash = []
        self.font_size = 10.0
        self.stack = []

    # -- state
    def saveState(self):
        self.stack.append((self.m, self.stroke, self.fill, self.width,
                           self.dash, self.font_size))

    def restoreState(self):
        (self.m, self.stroke, self.fill, self.width,
         self.dash, self.font_size) = self.stack.pop()

    def _mul(self, a, b, c, d, e, f):
        A, B, C, D, E, F = self.m
        self.m = (a * A + b * C, a * B + b * D, c * A + d * C, c * B + d * D,
                  e * A + f * C + E, e * B + f * D + F)

    def translate(self, x, y):
        self._mul(1, 0, 0, 1, x, y)

    def rotate(self, deg):
        t = e2p.Transform(angle=deg)
        self._mul(t.cos, t.sin, -t.sin, t.cos, 0, 0)

    def scale(self, x, y):
        self._mul(x, 0, 0, y, 0, 0)

    def setStrokeColor(self, color):
        self.stroke = '#' + color.hexval()[2:]

    def setFillColor(self, color):
        self.fill = '#' + color.hexval()[2:]

    def setLineWidth(self, w):
        self.width = w

    def setDash(self, d):
        self.dash = d

    def setFont(self, _name, size):
        self.font_size = size

    # -- drawing
    def _pt(self, x, y):
        a, b, c, d, e, f = self.m
        return f"{a * x + c * y + e:.2f} {-(b * x + d * y + f):.2f}"

    def _emit(self, d, stroke, fill):
        dash = (f' stroke-dasharray="{" ".join(f"{v:g}" for v in self.dash)}"'
                if self.dash else '')
        self.out.append(
            f'<path d="{d}" fill="{self.fill if fill else "none"}" '
            f'stroke="{self.stroke if stroke else "none"}" '
            f'stroke-width="{self.width:.3f}"{dash}/>')

    def beginPath(self):
        return _Path()

    def drawPath(self, path, stroke=1, fill=0):
        self._emit(''.join(op[0] + (self._pt(*op[1:]) if len(op) > 1 else '')
                           for op in path.ops), stroke, fill)

    def line(self, x1, y1, x2, y2):
        self._emit(f'M{self._pt(x1, y1)}L{self._pt(x2, y2)}', 1, 0)

    def circle(self, x, y, r, stroke=1, fill=0):
        self._emit(f'M{self._pt(x - r, y)}A{r:.3f} {r:.3f} 0 1 0 '
                   f'{self._pt(x + r, y)}A{r:.3f} {r:.3f} 0 1 0 '
                   f'{self._pt(x - r, y)}Z', stroke, fill)

    def _text(self, x, y, text, anchor):
        a, b, c, d, e, f = self.m
        self.out.append(
            f'<text transform="matrix({a:.5f} {-b:.5f} {-c:.5f} {d:.5f} '
            f'{e:.3f} {-f:.3f})" x="{x:.3f}" y="{-y:.3f}" '
            f'font-size="{self.font_size:.3f}" fill="{self.fill}" '
            f'text-anchor={quoteattr(anchor)}>{escape(text)}</text>')

    def drawString(self, x, y, text):
        self._text(x, y, text, 'start')

    def drawRightString(self, x, y, text):
        self._text(x, y, text, 'end')

    def drawCentredString(self, x, y, text):
        self._text(x, y, text, 'middle')


class _Collector(text_edits.TextLayout):
    """Takes the movable texts out of the drawing and lists them instead."""

    def __init__(self):
        super().__init__()
        self.items = []

    def place(self, kind, key, x, y, text, size, layer, anchor):
        angle, halign, valign = anchor
        self.items.append({
            'key': key, 'kind': kind, 'x': x, 'y': y, 'text': text,
            'size': float(size or 1.27), 'angle': angle, 'h': halign,
            'v': valign, 'color': '#' + e2p.layer_color(layer).hexval()[2:],
        })
        return None


def page_data(input_path, output_path, show_values):
    sch = e2p.Schematic(input_path)
    sheets = []
    for idx in range(len(sch.sheets)):
        bbox, texts, c = e2p.BBox(), _Collector(), SvgCanvas()
        sch.draw_sheet(None, idx, SCALE, bbox=bbox, show_values=True)
        sch.draw_sheet(c, idx, SCALE, show_values=True, texts=texts)
        if not bbox.valid():
            bbox.add(0, 0)
            bbox.add(100, 100)
        sheets.append({'svg': ''.join(c.out), 'items': texts.items,
                       'box': [bbox.minx - 10, bbox.miny - 10,
                               bbox.maxx + 10, bbox.maxy + 10]})
    return {
        'name': os.path.basename(input_path),
        'pdf': os.path.basename(output_path),
        'editsFile': os.path.basename(text_edits.edits_path(input_path)),
        'scale': SCALE, 'boost': e2p.TEXT_SIZE_BOOST,
        'noteColor': '#' + e2p.layer_color(text_edits.NOTE_LAYER).hexval()[2:],
        'showValues': show_values, 'sheets': sheets,
        'edits': text_edits.load(text_edits.edits_path(input_path)),
    }


class EditorServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, input_path, output_path, show_values):
        super().__init__(('127.0.0.1', 0), _Handler)
        self.input_path = input_path
        self.output_path = output_path
        self.show_values = show_values
        self.token = secrets.token_urlsafe(24)
        self.lock = threading.Lock()
        self.pages = set()   # ids of pages that have not said goodbye
        self.pages_lock = threading.Lock()
        self.closing = None
        # Read it once now, so a bad schematic or adjustments file is
        # reported before a browser opens.
        page_data(input_path, output_path, show_values)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_port}/?t={self.token}"

    def page_open(self, page):
        with self.pages_lock:
            self.pages.add(page)
            if self.closing:
                self.closing.cancel()
                self.closing = None

    def page_closed(self, page):
        with self.pages_lock:
            if page not in self.pages:
                return
            self.pages.remove(page)
            if not self.pages:
                self.closing = threading.Timer(CLOSE_GRACE_S, self.stop_if_unused)
                self.closing.daemon = True
                self.closing.start()

    def stop_if_unused(self):
        with self.lock:  # let a save in progress finish
            with self.pages_lock:
                if self.pages:
                    return
            self.shutdown()

    def save(self, body):
        with self.lock:
            edits = text_edits.validate(body.get('edits'))
            self.show_values = bool(body.get('showValues'))
            # PDF to a temporary name first: if it fails, neither file changes.
            tmp = self.output_path + '.tmp'
            try:
                messages = e2p.convert(self.input_path, tmp,
                                       show_values=self.show_values, edits=edits)
                text_edits.save(text_edits.edits_path(self.input_path), edits)
                os.replace(tmp, self.output_path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            return messages


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def _reply(self, status, body, ctype='application/json'):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', ctype + '; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.end_headers()
        self.wfile.write(body)

    def _allowed(self):
        """Only our own page may talk to this server."""
        host_ok = self.headers.get('Host') == f"127.0.0.1:{self.server.server_port}"
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        token = query.get('t', [''])[0]
        self.page = query.get('page', [''])[0][:64]
        if host_ok and hmac.compare_digest(token.encode(),
                                           self.server.token.encode()):
            return True
        self._reply(403, {'error': 'Not allowed'})
        return False

    def do_GET(self):
        if not self._allowed():
            return
        route = self.path.partition('?')[0]
        try:
            if route == '/':
                here = os.path.dirname(os.path.abspath(__file__))
                with open(os.path.join(here, 'text_editor.html'), 'rb') as f:
                    self._reply(200, f.read(), 'text/html')
            elif route == '/data':
                s = self.server
                self._reply(200, page_data(s.input_path, s.output_path,
                                           s.show_values))
            elif route == '/ping':
                self.server.page_open(self.page)
                self._reply(200, {})
            else:
                self._reply(404, {'error': 'Not found'})
        except Exception as e:
            self._reply(500, {'error': str(e)})

    def do_POST(self):
        if not self._allowed():
            return
        route = self.path.partition('?')[0]
        try:
            size = int(self.headers.get('Content-Length', 0))
            if not 0 <= size <= MAX_BODY:
                raise ValueError("Too much data")
            body = self.rfile.read(size)
            if route == '/save':
                self._reply(200, {'messages': self.server.save(json.loads(body))})
            elif route == '/closed':
                self._reply(200, {})
                self.server.page_closed(self.page)
            else:
                self._reply(404, {'error': 'Not found'})
        except Exception as e:
            self._reply(500, {'error': str(e)})


def run(input_path, output_path, show_values=False, open_browser=True):
    server = EditorServer(input_path, output_path, show_values)
    print(f"Editing text of {os.path.basename(input_path)} in your browser.")
    print("Leave this window open; it finishes when you close the page.")
    print("(If it ever does not, save in the page and then close this window.)")
    print(f"If the page did not open, go to: {server.url}", flush=True)
    if open_browser:
        webbrowser.open(server.url)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    print("Editor closed.")
