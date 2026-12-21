"""Render PNG images over the kitty graphics protocol using `U+10EEEE` Unicode placeholders.

Unicode placeholder text moves with terminal scrollback and works inside tmux (when `allow-passthrough` is enabled). Call `render_png` to write directly to a binary stream, `build_render_bytes` to assemble the complete byte payload, or `render_parts` to get transmission escape sequences and placeholder text separately.

```python
w, h = png_size('plot.png')
cols, rows = fit_grid(w, h, max_cols=40)
transmit, placeholder = render_parts('plot.png', cols=cols, rows=rows)
```

Invalid PNG data, non-positive sizes or chunk sizes, invalid `passthrough` modes, or out-of-range image IDs raise `ValueError`; failing to detect terminal cell dimensions raises `RuntimeError`.
"""
# - order: 1
# - title: API Reference

import argparse, base64, math, os, secrets, shutil, struct, subprocess, sys
from operator import index
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import BinaryIO

try:
    import fcntl
    import termios
except ImportError:  # pragma: no cover
    fcntl = None
    termios = None

__all__ = [
    "render_png", "build_render_bytes", "render_parts",
    "png_size", "fit_grid", "get_terminal_geometry", "TerminalGeometry",
    "kitty_probe", "kitty_supported", "kitty_env_hint", "normalize_image_id", "PNG_SIGNATURE",
]

PLACEHOLDER = "\U0010EEEE"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
DEFAULT_CHUNK_SIZE = 4096


"""## Rendering

Call `render_png` to write directly to stdout (or another binary stream), `build_render_bytes` to assemble the complete byte payload, or `render_parts` when your application writes the transmission escape sequence and placeholder text separately.
"""

def render_png(
    png: str | os.PathLike[str] | bytes, # Path to a PNG file or raw PNG bytes
    *,
    cols: int | None = None,             # Target width in terminal cells (inferred from terminal geometry if omitted)
    rows: int | None = None,             # Target height in terminal cells (inferred from terminal geometry if omitted)
    image_id: int | None = None,         # 24-bit kitty image ID (random when `None`)
    passthrough: str = "auto",           # Wrap APC escapes for tmux (`'auto'`, `'none'`, or `'tmux'`)
    cell_width_px: int | None = None,    # Manual terminal cell width in pixels
    cell_height_px: int | None = None,   # Manual terminal cell height in pixels
    chunk_size: int = DEFAULT_CHUNK_SIZE,# Base64 bytes per graphics transmit chunk
    newline: bool = True,                # Append a trailing newline after the placeholder grid?
    out: BinaryIO | None = None,         # Destination binary stream (defaults to `sys.stdout.buffer`)
) -> int:                                # 24-bit kitty image ID written to `out`
    "Render `png` to `out` (default `sys.stdout.buffer`) as kitty transmit escapes followed by Unicode placeholders."
    image_id = normalize_image_id(image_id)
    stream = out or sys.stdout.buffer
    payload = build_render_bytes(png, cols=cols, rows=rows, image_id=image_id, passthrough=passthrough,
        cell_width_px=cell_width_px, cell_height_px=cell_height_px, chunk_size=chunk_size, newline=newline, out=stream)
    stream.write(payload)
    stream.flush()
    return image_id

def build_render_bytes(
    png: str | os.PathLike[str] | bytes, # Path to a PNG file or raw PNG bytes
    *,
    cols: int | None = None,             # Target width in terminal cells (inferred from terminal geometry if omitted)
    rows: int | None = None,             # Target height in terminal cells (inferred from terminal geometry if omitted)
    image_id: int | None = None,         # 24-bit kitty image ID (random when `None`)
    passthrough: str = "auto",           # Wrap APC escapes for tmux (`'auto'`, `'none'`, or `'tmux'`)
    cell_width_px: int | None = None,    # Manual terminal cell width in pixels
    cell_height_px: int | None = None,   # Manual terminal cell height in pixels
    chunk_size: int = DEFAULT_CHUNK_SIZE,# Base64 bytes per graphics transmit chunk
    newline: bool = True,                # Append a trailing newline after the placeholder grid?
    out: BinaryIO | None = None,         # Binary stream whose fd is queried when `cols` or `rows` is omitted
) -> bytes:                              # Complete kitty transmit + UTF-8 placeholder byte payload
    "Build the full byte payload (transmit escape sequences plus UTF-8 placeholder grid) for `png`."
    transmit,grid = _render(png, cols, rows, image_id, passthrough, cell_width_px, cell_height_px, chunk_size, out, newline)
    return transmit + (grid + ("\n" if newline else "")).encode()

def render_parts(
    png: str | os.PathLike[str] | bytes, # Path to a PNG file or raw PNG bytes
    *,
    cols: int | None = None,             # Target width in terminal cells (inferred if omitted)
    rows: int | None = None,             # Target height in terminal cells (inferred if omitted)
    image_id: int | None = None,         # 24-bit kitty image ID (random when `None`)
    passthrough: str = "auto",           # Wrap APC escapes for tmux (`'auto'`, `'none'`, or `'tmux'`)
    cell_width_px: int | None = None,    # Manual terminal cell width in pixels
    cell_height_px: int | None = None,   # Manual terminal cell height in pixels
    chunk_size: int = DEFAULT_CHUNK_SIZE,# Base64 bytes per graphics transmit chunk
    fileno: int | None = None,           # File descriptor queried for terminal geometry when `cols` or `rows` is omitted
) -> tuple[bytes, str]:                  # `(transmit_bytes, placeholder_grid_text)`
    """Return the kitty transmit bytes and the placeholder-grid text separately.

    Useful for apps that route control bytes and printable text separately. With explicit `cols` and `rows` no terminal is consulted, so this works fully headless (`fit_grid` computes `cols` and `rows` from a column budget).
    """
    return _render(png, cols, rows, image_id, passthrough, cell_width_px, cell_height_px, chunk_size, fileno)


def _render(png, cols, rows, image_id, passthrough, cell_width_px, cell_height_px, chunk_size, target, newline=False):
    if chunk_size <= 0: raise ValueError("chunk_size must be positive")
    data = png if isinstance(png, bytes) else Path(png).read_bytes()
    width,height = png_size(data)
    image_id = normalize_image_id(image_id)
    passthrough = _resolve_passthrough(passthrough)
    if cols is None or rows is None:
        fileno = target if isinstance(target, int) else (target or sys.stdout.buffer).fileno()
        geom = get_terminal_geometry(fileno, cell_width_px=cell_width_px, cell_height_px=cell_height_px)
        cols,rows = _fit_cells(width, height, geom, cols, rows, newline)
    grid = _placeholder_grid(cols, rows, image_id)
    return _transmit(data, cols, rows, image_id, chunk_size, passthrough), grid


"""## Sizing and geometry

`png_size` reads dimensions directly from the PNG header. `fit_grid` computes the largest placeholder grid that fits a column and row budget without consulting a terminal, while `get_terminal_geometry` queries the live TTY or tmux pane for cell dimensions.
"""


@dataclass(frozen=True)
class TerminalGeometry:
    "Terminal grid and character cell dimensions in pixels."
    cols: int           # Terminal width in columns
    rows: int           # Terminal height in rows
    cell_width_px: int  # Character cell width in pixels
    cell_height_px: int # Character cell height in pixels


def _load_diacritics() -> tuple[str, ...]:
    text = resources.files("kittytgp").joinpath("rowcolumn_diacritics.txt").read_text(encoding="utf-8")
    lines = map(str.strip, text.splitlines())
    out = tuple(chr(int(s.partition(';')[0], 16)) for s in lines if s and not s.startswith('#'))
    if not out: raise RuntimeError("Could not load kitty row/column diacritics")
    return out


DIACRITICS = _load_diacritics()


def png_size(
    png: str | os.PathLike[str] | bytes, # Path to a PNG file or raw PNG bytes
) -> tuple[int, int]:                    # `(width_px, height_px)` read from the PNG IHDR header
    "Return `(width, height)` in pixels read directly from the PNG header."
    if not isinstance(png, bytes):
        with open(png, 'rb') as f: png = f.read(24)
    if not png.startswith(PNG_SIGNATURE): raise ValueError("input is not a PNG file")
    if len(png) < 24: raise ValueError("PNG is too short")
    size,kind,width,height = struct.unpack_from(">I4sII", png, 8)
    if size!=13 or kind!=b"IHDR": raise ValueError("PNG does not start with an IHDR chunk")
    if not width or not height: raise ValueError("PNG has invalid dimensions")
    return width,height


def _tmux_cell_size():
    if not os.environ.get("TMUX"): return
    try:
        cmd = ["tmux", "display-message", "-p", "#{client_cell_width} #{client_cell_height}"]
        out = subprocess.run(cmd, check=True, capture_output=True, text=True)
        width,height = map(int, out.stdout.split())
        if min(width, height)>0: return width,height
    except (OSError, subprocess.CalledProcessError, ValueError): return None


def _geometry_from_fileno(fileno, manual):
    if fcntl is None or termios is None: return
    try: packed = fcntl.ioctl(fileno, termios.TIOCGWINSZ, struct.pack("HHHH", 0, 0, 0, 0))
    except OSError: return
    rows,cols,xpixel,ypixel = struct.unpack("HHHH", packed)
    if not cols or not rows: return
    if manual: return TerminalGeometry(cols, rows, *manual)
    if xpixel and ypixel:
        return TerminalGeometry(cols, rows, max(1,xpixel//cols), max(1,ypixel//rows))
    if size := _tmux_cell_size(): return TerminalGeometry(cols, rows, *size)


def get_terminal_geometry(
    fileno: int,                      # TTY file descriptor to query via `TIOCGWINSZ`
    *,
    cell_width_px: int | None = None, # Manual character cell width in pixels
    cell_height_px: int | None = None,# Manual character cell height in pixels
) -> TerminalGeometry:                # Detected terminal grid and pixel cell dimensions
    "Query `fileno` (falling back to `/dev/tty` and tmux) for terminal grid and cell dimensions."
    manual = None if cell_width_px is None or cell_height_px is None else (cell_width_px, cell_height_px)
    geom = _geometry_from_fileno(fileno, manual)
    if geom is not None: return geom
    try:
        with open("/dev/tty", "rb", buffering=0) as tty:
            geom = _geometry_from_fileno(tty.fileno(), manual)
    except OSError: pass
    if geom is not None: return geom
    if manual:
        return TerminalGeometry(*shutil.get_terminal_size(fallback=(80, 24)), *manual)
    raise RuntimeError("unable to determine terminal cell size; pass --cell-size or both --cols and --rows")


def fit_grid(
    width_px: int,  # Image width in pixels
    height_px: int,  # Image height in pixels
    max_cols: int,  # Most columns the grid may use
    max_rows: int | None = None,  # Most rows the grid may use, or None for as many as placeholders can address
    cell_width_px: float = 1,  # Cell width, measured in image pixels
    cell_height_px: float = 2,  # Cell height, measured in image pixels
) -> tuple[int, int]:            # `(cols, rows)` placeholder grid dimensions
    """Return `(cols, rows)` of the largest placeholder grid for a `width_px` by `height_px` image within the budget.

    Preserves the image's aspect ratio without scaling past native pixel size. The default 1-by-2 cell size suits callers without terminal cell dimensions; pass the terminal's real cell size for true-size rendering. No terminal is consulted.

    ```{python}
    assert fit_grid(200, 100, max_cols=40) == (40, 10)
    ```
    """
    if max_rows is None:
        max_rows = len(DIACRITICS)
    if min(width_px, height_px, max_cols, max_rows, cell_width_px, cell_height_px) <= 0:
        raise ValueError("image size, budget and cell size must be positive")
    scale = min(max_cols * cell_width_px / width_px, max_rows * cell_height_px / height_px, 1.0)
    cols = math.ceil(width_px * scale / cell_width_px)
    rows = math.ceil(height_px * scale / cell_height_px)
    return min(cols, max_cols), min(rows, max_rows)  # float rounding can put a ceil one past the budget


def _fit_cells(width, height, geom, cols, rows, newline):
    cw,ch = geom.cell_width_px,geom.cell_height_px
    if cols is not None:
        if cols <= 0: raise ValueError("cols must be positive")
        return cols, max(1, math.ceil(height * cols * cw / (width * ch)))
    if rows is not None:
        if rows <= 0: raise ValueError("rows must be positive")
        return max(1, math.ceil(width * rows * ch / (height * cw))), rows
    return fit_grid(width, height, max(1, geom.cols), max(1, geom.rows - int(newline)), cw, ch)


def _tmux_passthrough_enabled() -> bool | None:
    "Effective `allow-passthrough` for this pane (inherited options included), or None when tmux cannot be asked."
    try:
        out = subprocess.run(["tmux", "show-options", "-pAqv", "allow-passthrough"],
                             capture_output=True, text=True, timeout=1)
        return out.stdout.strip() in ("on", "all")
    except Exception:
        return None


_warned_passthrough = False


def _warn_passthrough_off() -> None:
    "Warn (once) when tmux would silently swallow the graphics transmit -- the classic invisible-images cause."
    global _warned_passthrough
    if _warned_passthrough or _tmux_passthrough_enabled() is not False: return
    _warned_passthrough = True
    print("kittytgp: tmux 'allow-passthrough' is off (the default since tmux 3.3a), so image data "
          "cannot reach your terminal and placeholders will show nothing.\nFix now:  tmux set -g allow-passthrough on\n"
          "Persist:  add 'set -g allow-passthrough on' to ~/.tmux.conf", file=sys.stderr)


def _resolve_passthrough(mode: str) -> str:
    if mode not in {"auto", "none", "tmux"}:
        raise ValueError("passthrough must be 'auto', 'none', or 'tmux'")
    if mode == "auto":
        mode = "tmux" if os.environ.get("TMUX") else "none"
    if mode == "tmux": _warn_passthrough_off()
    return mode


def _wrap_tmux_passthrough(seq: bytes) -> bytes:
    return b"\x1bPtmux;" + seq.replace(b"\x1b", b"\x1b\x1b") + b"\x1b\\"


def _graphics_apc(control: str, payload: bytes, *, passthrough: str) -> bytes:
    seq = b"\x1b_G" + control.encode("ascii") + b";" + payload + b"\x1b\\"
    return _wrap_tmux_passthrough(seq) if passthrough == "tmux" else seq


def _transmit(png_data, cols, rows, image_id, chunk_size, passthrough):
    encoded = base64.standard_b64encode(png_data)
    header = f"a=T,f=100,q=2,U=1,i={image_id},c={cols},r={rows},"

    def packet(i):
        end = i + chunk_size
        control = f"{header if i==0 else ''}m={int(end<len(encoded))}"
        return _graphics_apc(control, encoded[i:end], passthrough=passthrough)

    return b"".join(packet(i) for i in range(0, len(encoded), chunk_size))


def _placeholder_grid(cols: int, rows: int, image_id: int) -> str:
    if rows > len(DIACRITICS):
        raise ValueError(f"too many rows for kitty Unicode placeholders: {rows} > {len(DIACRITICS)}")
    if cols <= 0 or rows <= 0:
        raise ValueError("cols and rows must be positive")
    r,g,b = image_id.to_bytes(3, 'big')
    prefix = f"\x1b[38;2;{r};{g};{b}m"
    line_fill = PLACEHOLDER * max(0, cols - 1)
    lines = [PLACEHOLDER + DIACRITICS[row] + line_fill for row in range(rows)]
    return prefix + "\n".join(lines) + "\x1b[39m"


KITTY_PROBE_ID = 4242


"""## Probing terminal support

Send `kitty_probe` followed by a DA1 query to test whether a terminal supports kitty graphics, then pass the collected response to `kitty_supported`. When replies cannot reach your process (such as inside tmux), fall back to `kitty_env_hint`.
"""


def kitty_probe(
    passthrough: str = "auto", # Wrap APC query for tmux (`'auto'`, `'none'`, or `'tmux'`)
) -> bytes:                    # Escape bytes combining a 1x1 `a=q` graphics query with a fencing DA1 query
    """Return escape bytes probing kitty-graphics support, fenced by a DA1 query.

    Supporting terminals answer the `a=q` query before answering DA1; once the DA1 reply arrives without a graphics reply, the terminal lacks kitty-graphics support.
    """
    passthrough = _resolve_passthrough(passthrough)
    q = _graphics_apc(f"i={KITTY_PROBE_ID},s=1,v=1,a=q,t=d,f=24", b"AAAA", passthrough=passthrough)
    return q + b"\x1b[c"


def kitty_supported(
    response: bytes, # Raw bytes read from the terminal after sending `kitty_probe` until the DA1 reply
) -> bool:           # `True` when `response` contains the kitty graphics reply
    "Return `True` when `response` contains the kitty graphics reply to `kitty_probe`."
    return f"\x1b_Gi={KITTY_PROBE_ID}".encode("ascii") in response


def _tmux_client_term(env) -> str:
    "The attached tmux client's terminal name (e.g. 'xterm-ghostty'), '' outside tmux or on any failure."
    if not env.get("TMUX"): return ""
    try:
        out = subprocess.run(["tmux", "display-message", "-p", "#{client_termname}"],
                             capture_output=True, text=True, timeout=1)
        return out.stdout.strip()
    except Exception:
        return ""


def kitty_env_hint(
    env: dict[str, str] | None = None, # Environment mapping to inspect (defaults to `os.environ`)
) -> bool:                             # `True` when environment variables or attached tmux client indicate kitty graphics
    """Check environment evidence of kitty-graphics support for cases where probe replies cannot arrive (such as inside tmux).

    Checks terminal ID variables (`KITTY_WINDOW_ID`, `GHOSTTY_RESOURCES_DIR`), `TERM` and `TERM_PROGRAM`, and finally queries tmux for the attached client terminal name.
    """
    if env is None: env = os.environ
    term, prog = env.get("TERM", ""), env.get("TERM_PROGRAM", "").lower()
    if (env.get("KITTY_WINDOW_ID") or env.get("GHOSTTY_RESOURCES_DIR")
            or "kitty" in term or "ghostty" in term or prog in ("ghostty", "wezterm")): return True
    client = _tmux_client_term(env)
    return "kitty" in client or "ghostty" in client


"""## Helpers"""


def normalize_image_id(
    image_id: int | None, # Desired 24-bit positive image ID, or `None` to generate a random ID
) -> int:                 # Validated non-zero 24-bit image ID
    "Validate `image_id` as a non-zero 24-bit integer, or generate a random valid ID when `None`."
    if image_id is None: return secrets.randbelow((1 << 24) - 1) + 1
    image_id = index(image_id)
    if not 0 < image_id < (1 << 24): raise ValueError("image_id must be a non-zero 24-bit integer")
    return image_id


def _parse_cell_size(value: str) -> tuple[int, int]:
    try: width, height = map(int, value.lower().split("x"))
    except ValueError as exc: raise argparse.ArgumentTypeError("cell size must be WIDTHxHEIGHT") from exc
    if width <= 0 or height <= 0: raise argparse.ArgumentTypeError("cell size must use positive integers")
    return width, height


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Render a PNG with kitty Unicode placeholders")
    parser.add_argument("png", help="Path to a PNG file, or - to read PNG bytes from stdin")
    parser.add_argument("--cols", type=int, help="target width in terminal cells")
    parser.add_argument("--rows", type=int, help="target height in terminal cells")
    parser.add_argument("--cell-size", type=_parse_cell_size, help="manual terminal cell size in pixels, e.g. 10x20")
    parser.add_argument("--image-id", type=lambda s: int(s, 0), help="24-bit image id (decimal or 0x-prefixed hex)")
    parser.add_argument(
        "--passthrough",
        choices=("auto", "none", "tmux"),
        default="auto",
        help="wrap kitty APC commands for tmux passthrough",
    )
    parser.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE, help="base64 bytes per graphics chunk")
    parser.add_argument("--no-newline", action="store_true", help="do not print a trailing newline after the image")
    return parser


def _load_cli_png(arg: str) -> bytes | str:
    return sys.stdin.buffer.read() if arg == "-" else arg


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    cell_width_px = cell_height_px = None
    if args.cell_size is not None:
        cell_width_px, cell_height_px = args.cell_size
    try:
        render_png(
            _load_cli_png(args.png),
            cols=args.cols,
            rows=args.rows,
            image_id=args.image_id,
            passthrough=args.passthrough,
            cell_width_px=cell_width_px,
            cell_height_px=cell_height_px,
            chunk_size=args.chunk_size,
            newline=not args.no_newline,
        )
    except Exception as exc:
        parser.exit(1, f"kittytgp: {exc}\n")
    return 0
