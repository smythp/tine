"""Screenshot capture, Set-of-Mark annotation, and grid overlay.

capture() takes a screenshot via the GNOME Shell extension D-Bus API.
annotate() draws numbered ref labels on bounding boxes using PIL.
grid_overlay() draws a labeled coordinate grid on a screenshot.
list_windows() returns window geometry via the ListWindows D-Bus method.
"""

import ast
import json
import os
import re
import subprocess
import tempfile

from PIL import Image, ImageDraw, ImageFont

from tine.refs import bbox_center

# D-Bus constants
DBUS_DEST = 'org.gnome.Shell'
DBUS_PATH = '/org/gnome/OCRScreenshot'
DBUS_IFACE = 'org.gnome.OCRScreenshot'

# GLib excludes vertical tab from the whitespace it skips between tokens.
_GVARIANT_WHITESPACE = ' \t\n\r\f'
_SURROGATE = re.compile(r'[\ud800-\udfff]')

# gdbus prints ListWindows as a one-element GVariant tuple. Match the
# quotes and escapes it can print before handing the string to Python.
_LIST_WINDOWS_TUPLE = re.compile(rf"""
    \([{_GVARIANT_WHITESPACE}]*
    (?P<string>
        (?P<quote>['"])
        (?:
            (?!(?P=quote)) [^\\\x00-\x1f\x7f]
            | \\ (?: [abfnrtv'"\\] | u[0-9a-fA-F]{{4}} | U[0-9a-fA-F]{{8}} )
        )*
        (?P=quote)
    )
    [{_GVARIANT_WHITESPACE}]*,[{_GVARIANT_WHITESPACE}]*\)
""", re.VERBOSE)


def _gdbus_call(method, *args):
    """Call a D-Bus method on the OCRScreenshot interface."""
    cmd = [
        'gdbus', 'call', '--session',
        '--dest', DBUS_DEST,
        '--object-path', DBUS_PATH,
        '--method', f'{DBUS_IFACE}.{method}',
    ] + list(args)
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    if result.returncode != 0:
        # Service error messages can contain window titles.
        raise RuntimeError(f'D-Bus call {method} failed (exit status {result.returncode})')
    return result.stdout.strip(_GVARIANT_WHITESPACE)


def capture(output_path=None):
    """Capture a full screenshot via GNOME Shell extension.

    Args:
        output_path: Path to save PNG. If None, uses a temp file.

    Returns:
        Path to the saved screenshot.

    Raises:
        RuntimeError: If the D-Bus call fails or returns false.
    """
    if output_path is None:
        fd, output_path = tempfile.mkstemp(suffix='.png', prefix='tine-screenshot-')
        os.close(fd)

    stdout = _gdbus_call('Full', output_path)

    if '(false' in stdout:
        raise RuntimeError(f'Screenshot capture failed: {stdout}')

    # GNOME Shell extension returns before the file is fully flushed.
    # Wait for the file to be readable as a valid PNG.
    import time
    for _ in range(20):
        try:
            with open(output_path, 'rb') as f:
                header = f.read(8)
                if header[:4] == b'\x89PNG':
                    # Check that the file has an IEND chunk (fully written)
                    f.seek(-12, 2)
                    tail = f.read(12)
                    if b'IEND' in tail:
                        break
        except (OSError, ValueError):
            pass
        time.sleep(0.05)

    return output_path


def list_windows():
    """List open windows with geometry and app identification.

    Returns:
        List of dicts with: title, wm_class, app_id, x, y, width, height, focused.

    Raises:
        RuntimeError: If the D-Bus call fails.
        json.JSONDecodeError: If the reply can't be parsed.
    """
    stdout = _gdbus_call('ListWindows')

    if stdout.startswith('('):
        match = _LIST_WINDOWS_TUPLE.fullmatch(stdout)
        if match is None:
            raise json.JSONDecodeError('Invalid ListWindows tuple', '', 0)
        try:
            payload = ast.literal_eval(match['string'])
        except (SyntaxError, ValueError):
            # A SyntaxError from literal_eval can include the original reply.
            payload = None
        # GVariant strings contain UTF-8 and cannot contain NUL.
        if payload is None or '\x00' in payload or _SURROGATE.search(payload):
            raise json.JSONDecodeError('Invalid ListWindows tuple', '', 0)
        stdout = payload

    try:
        windows = json.loads(stdout)
    except json.JSONDecodeError as error:
        # Keep the reason and location without attaching the window titles.
        error.doc = ''
        raise error.with_traceback(None) from None

    if not isinstance(windows, list) or any(not isinstance(window, dict) for window in windows):
        raise json.JSONDecodeError('ListWindows payload must be a list of objects', '', 0)

    # json.loads combines valid surrogate pairs, but leaves lone surrogates
    # that cannot be written to UTF-8 output.
    pending = [windows]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value)
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str) and _SURROGATE.search(value):
            raise json.JSONDecodeError('ListWindows payload contains invalid Unicode', '', 0)

    return windows


def annotate(image_path, ref_cache, output_path=None, scale=1.0):
    """Draw Set-of-Mark overlays on a screenshot.

    Draws colored bounding boxes with ref number labels at each ref's position.

    Args:
        image_path: Path to input screenshot PNG.
        ref_cache: Dict mapping ref_id -> {role, name, bbox: {x, y, w, h}}.
                   Bboxes are in logical coordinates (AT-SPI2).
        output_path: Path to save annotated image. If None, overwrites input.
        scale: Display scale factor. Logical coords * scale = physical pixels.

    Returns:
        Path to the annotated image.
    """
    if scale <= 0:
        raise ValueError(f'Scale must be positive, got {scale}')

    if output_path is None:
        output_path = image_path

    img = Image.open(image_path)
    draw = ImageDraw.Draw(img)

    font = _load_bold_font(14)

    for ref_id, ref_data in ref_cache.items():
        # Skip non-dict entries (e.g. _app metadata key)
        if not isinstance(ref_data, dict):
            continue
        bbox = ref_data.get('bbox', {})
        center = bbox_center(bbox)
        if center is None:
            continue

        x = bbox.get('x', 0)
        y = bbox.get('y', 0)
        w = bbox.get('w', 0)
        h = bbox.get('h', 0)

        if w <= 0 or h <= 0:
            continue

        # Scale logical coords to physical pixels
        try:
            px = int(x * scale)
            py = int(y * scale)
            pw = int(w * scale)
            ph = int(h * scale)
        except (OverflowError, ValueError):
            continue

        # Draw bounding box rectangle
        outline_color = (255, 0, 0)
        try:
            draw.rectangle([px, py, px + pw, py + ph], outline=outline_color, width=2)
        except (OverflowError, SystemError, ValueError):
            continue

        # Draw ref number label
        ref_num = ref_id.replace('ref_', '')
        label = ref_num

        # Background for label readability
        label_bbox = draw.textbbox((0, 0), label, font=font)
        label_w = label_bbox[2] - label_bbox[0] + 4
        label_h = label_bbox[3] - label_bbox[1] + 4
        label_x = px
        label_y = py - label_h if py - label_h >= 0 else py

        try:
            draw.rectangle([label_x, label_y, label_x + label_w, label_y + label_h],
                           fill=(255, 0, 0))
            draw.text((label_x + 2, label_y + 2), label, fill=(255, 255, 255), font=font)
        except (OverflowError, SystemError, ValueError):
            pass

    img.save(output_path)
    return output_path


_BOLD_FONT_PATHS = (
    # Debian / Ubuntu
    '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
    # Arch (when ttf-dejavu is installed)
    '/usr/share/fonts/TTF/DejaVuSans-Bold.ttf',
    # Fedora / RHEL
    '/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf',
    '/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf',
    # Arch / Fedora default (Liberation)
    '/usr/share/fonts/liberation/LiberationSans-Bold.ttf',
    '/usr/share/fonts/liberation-sans/LiberationSans-Bold.ttf',
    # GNOME default
    '/usr/share/fonts/Adwaita/AdwaitaSans-Bold.ttf',
)

_BOLD_FONT_NAMES = ('DejaVuSans-Bold.ttf', 'LiberationSans-Bold.ttf')


def _load_bold_font(size):
    """Load a bold sans-serif font at the requested point size.

    Tries known distro paths first, then PIL's name-based resolution (which
    searches system font directories), and finally the PIL bitmap default.
    The bitmap default ignores `size` and renders at ~10 px, so a caller
    that ends up on that path should treat any font-sized overlay as broken
    — but returning it avoids a hard crash on minimal systems.
    """
    for path in _BOLD_FONT_PATHS:
        try:
            return ImageFont.truetype(path, size)
        except (OSError, IOError):
            continue
    for name in _BOLD_FONT_NAMES:
        try:
            return ImageFont.truetype(name, size)
        except (OSError, IOError):
            continue
    return ImageFont.load_default()


def grid_overlay(image_path, cols=5, rows=3, output_path=None):
    """Draw a percentage-based labeled coordinate grid on a screenshot.

    The image is divided into COLS x ROWS equal cells (sub-pixel variance
    is hidden by rounding). Every cell is fully on-screen by construction,
    so click targets derived from cell labels never land offscreen.

    Lines are drawn as a hazard-tape stack — a 14 px black casing under a
    10 px yellow core — so they remain visible over any background. Each
    cell gets a corner badge in the top-left: yellow fill (rgb 255,255,0
    alpha 235) with a 3 px black outline and bold black label text
    (``A1``, ``B2``, ...). Badge font size scales with cell height so the
    label is legible at any resolution.

    Args:
        image_path: Path to input screenshot PNG.
        cols: Number of grid columns (default 5).
        rows: Number of grid rows (default 3).
        output_path: Path to save gridded image. If None, overwrites input.

    Returns:
        Path to the gridded image.
    """
    if cols < 1:
        raise ValueError(f'cols must be >= 1, got {cols}')
    if rows < 1:
        raise ValueError(f'rows must be >= 1, got {rows}')

    if output_path is None:
        output_path = image_path

    img = Image.open(image_path).convert('RGBA')
    width, height = img.size

    x_edges = [round(c * width / cols) for c in range(cols + 1)]
    y_edges = [round(r * height / rows) for r in range(rows + 1)]

    overlay = Image.new('RGBA', (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    casing = (0, 0, 0, 255)
    core = (255, 255, 0, 255)
    casing_w = 14
    core_w = 10

    # Interior vertical lines
    for c in range(1, cols):
        x = x_edges[c]
        draw.line([(x, 0), (x, height)], fill=casing, width=casing_w)
        draw.line([(x, 0), (x, height)], fill=core, width=core_w)

    # Interior horizontal lines
    for r in range(1, rows):
        y = y_edges[r]
        draw.line([(0, y), (width, y)], fill=casing, width=casing_w)
        draw.line([(0, y), (width, y)], fill=core, width=core_w)

    img = Image.alpha_composite(img, overlay)

    # Corner badges — drawn on a separate RGBA layer so the yellow fill can
    # be semi-transparent while the outline and text stay fully opaque.
    badge_layer = Image.new('RGBA', (width, height), (0, 0, 0, 0))
    badge_draw = ImageDraw.Draw(badge_layer)

    for row in range(rows):
        cell_h = y_edges[row + 1] - y_edges[row]
        font_pt = max(1, round(cell_h * 64 / 360))
        font = _load_bold_font(font_pt)
        for col in range(cols):
            label = f'{_col_label(col)}{row + 1}'
            tb = badge_draw.textbbox((0, 0), label, font=font)
            tw = tb[2] - tb[0]
            th = tb[3] - tb[1]
            pad_x = max(4, font_pt // 4)
            pad_y = max(2, font_pt // 6)
            bw = tw + 2 * pad_x
            bh = th + 2 * pad_y
            bx0 = x_edges[col]
            by0 = y_edges[row]
            bx1 = bx0 + bw
            by1 = by0 + bh
            badge_draw.rectangle(
                [bx0, by0, bx1, by1],
                fill=(255, 255, 0, 235),
                outline=(0, 0, 0, 255),
                width=3,
            )
            # Pillow's textbbox returns ink extents with a positive offset on
            # tb[0] / tb[1]; subtract it so the glyph sits inside the padding.
            badge_draw.text(
                (bx0 + pad_x - tb[0], by0 + pad_y - tb[1]),
                label,
                fill=(0, 0, 0, 255),
                font=font,
            )

    img = Image.alpha_composite(img, badge_layer)
    img = img.convert('RGB')
    img.save(output_path)
    return output_path


def target_subcell_center(x, y, pick, region_size=100):
    """Return the (new_x, new_y) center of a sub-cell in a 3x3 grid around (x, y).

    Sub-cells use numpad layout:
        7 | 8 | 9
        4 | 5 | 6
        1 | 2 | 3

    Args:
        x: Center x coordinate of the target region.
        y: Center y coordinate of the target region.
        pick: Sub-cell number 1-9 (numpad layout).
        region_size: Size of the 3x3 region in pixels.

    Returns:
        (new_x, new_y) center of the chosen sub-cell.

    Raises:
        ValueError: If pick is not 1-9.
    """
    if not (1 <= pick <= 9):
        raise ValueError(f'pick must be 1-9, got {pick}')

    cell_size = region_size / 3
    half = region_size // 2

    # Numpad layout: column (0=left, 1=center, 2=right)
    # and row (0=bottom, 1=middle, 2=top)
    col = (pick - 1) % 3       # 1,4,7->0  2,5,8->1  3,6,9->2
    row = (pick - 1) // 3      # 1,2,3->0  4,5,6->1  7,8,9->2

    # Convert to pixel offsets from top-left of region
    # row 0 = bottom = largest y, row 2 = top = smallest y
    new_x = int(x - half + col * cell_size + cell_size / 2)
    new_y = int(y - half + (2 - row) * cell_size + cell_size / 2)

    return (new_x, new_y)


def target_overlay(image_path, x, y, region_size=100, output_path=None):
    """Draw a crosshair and 3x3 sub-grid at (x, y) on a screenshot.

    The sub-grid cells are labeled 1-9 in numpad layout:
        7 | 8 | 9
        4 | 5 | 6
        1 | 2 | 3

    Args:
        image_path: Path to input screenshot PNG.
        x: Target x coordinate in physical pixels.
        y: Target y coordinate in physical pixels.
        region_size: Size of the 3x3 region in pixels (default 100).
        output_path: Path to save annotated image. If None, overwrites input.

    Returns:
        Path to the annotated image.
    """
    if region_size <= 0:
        raise ValueError(f'region_size must be positive, got {region_size}')

    if output_path is None:
        output_path = image_path

    img = Image.open(image_path).convert('RGB')
    draw = ImageDraw.Draw(img)

    color = (0, 255, 255)  # cyan
    half = region_size // 2
    cell_size = region_size / 3
    img_w, img_h = img.size

    # Region bounds
    rx0 = x - half
    ry0 = y - half
    rx1 = x + half
    ry1 = y + half

    # Draw crosshair lines (full image width/height)
    draw.line([(x, 0), (x, img_h)], fill=color, width=1)
    draw.line([(0, y), (img_w, y)], fill=color, width=1)

    # Draw 3x3 grid box outline
    draw.rectangle([rx0, ry0, rx1, ry1], outline=color, width=2)

    # Draw internal grid lines (2 vertical, 2 horizontal)
    for i in range(1, 3):
        gx = int(rx0 + i * cell_size)
        draw.line([(gx, ry0), (gx, ry1)], fill=color, width=1)
        gy = int(ry0 + i * cell_size)
        draw.line([(rx0, gy), (rx1, gy)], fill=color, width=1)

    font = _load_bold_font(12)

    # Label cells 1-9 (numpad layout)
    for pick in range(1, 10):
        cx, cy = target_subcell_center(x, y, pick, region_size)
        label = str(pick)
        label_bbox = draw.textbbox((0, 0), label, font=font)
        lw = label_bbox[2] - label_bbox[0]
        lh = label_bbox[3] - label_bbox[1]
        lx = cx - lw // 2
        ly = cy - lh // 2
        # Background for readability
        draw.rectangle([lx - 1, ly - 1, lx + lw + 1, ly + lh + 1], fill=(0, 0, 0))
        draw.text((lx, ly), label, fill=color, font=font)

    img.save(output_path)
    return output_path


def _col_label(index):
    """Convert a zero-based column index to a letter label (A, B, ..., Z, AA, AB, ...)."""
    result = ''
    i = index
    while True:
        result = chr(ord('A') + i % 26) + result
        i = i // 26 - 1
        if i < 0:
            break
    return result


def parse_grid_cell(cell_str):
    """Parse a grid cell label like 'B3' into (col_index, row_index).

    Column is letters (A=0, B=1, ..., Z=25, AA=26, ...).
    Row is 1-based number (1=0, 2=1, ...).

    Returns:
        (col_index, row_index) tuple, both zero-based.

    Raises:
        ValueError: If the cell string is not valid.
    """
    m = re.match(r'^([A-Z]+)(\d+)$', cell_str.upper())
    if not m:
        raise ValueError(f'Invalid grid cell: {cell_str!r} (expected format like A1, B3, AA12)')
    col_str = m.group(1)
    row_str = m.group(2)

    # Convert column letters to zero-based index
    col = 0
    for ch in col_str:
        col = col * 26 + (ord(ch) - ord('A') + 1)
    col -= 1  # zero-based

    row = int(row_str) - 1  # zero-based
    if row < 0:
        raise ValueError(f'Row must be >= 1, got {row_str}')

    return (col, row)


def grid_cell_center(cell_str, width, height, cols=5, rows=3):
    """Return the (x, y) pixel center of a grid cell on a width x height image.

    Cell boundaries use ``round(c * width / cols)`` and ``round(r * height /
    rows)`` — the same formula ``grid_overlay`` uses — so the returned pixel
    always lies inside the cell that was drawn. Since the grid divides the
    whole image, every cell center is guaranteed to be within
    ``[0, width) x [0, height)``.

    Args:
        cell_str: Grid cell label like 'B3'.
        width: Image width in physical pixels.
        height: Image height in physical pixels.
        cols: Number of grid columns (default 5).
        rows: Number of grid rows (default 3).

    Returns:
        (x, y) center of the cell in physical pixels.

    Raises:
        ValueError: If the cell is out of range for the given cols/rows.
    """
    if cols < 1:
        raise ValueError(f'cols must be >= 1, got {cols}')
    if rows < 1:
        raise ValueError(f'rows must be >= 1, got {rows}')
    col, row = parse_grid_cell(cell_str)
    if col >= cols:
        raise ValueError(
            f'Cell {cell_str!r} column is out of range for a {cols}x{rows} grid'
        )
    if row >= rows:
        raise ValueError(
            f'Cell {cell_str!r} row is out of range for a {cols}x{rows} grid'
        )
    x0 = round(col * width / cols)
    x1 = round((col + 1) * width / cols)
    y0 = round(row * height / rows)
    y1 = round((row + 1) * height / rows)
    return ((x0 + x1) // 2, (y0 + y1) // 2)
