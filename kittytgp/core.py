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

from __future__ import annotations
import argparse
import base64
import math
import os
import secrets
import shutil
import struct
import subprocess
import sys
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
    payload = build_render_bytes(
        png,
        cols=cols,
        rows=rows,
        image_id=image_id,
        passthrough=passthrough,
        cell_width_px=cell_width_px,
        cell_height_px=cell_height_px,
        chunk_size=chunk_size,
        newline=newline,
        out=out,
    )
    stream = out or sys.stdout.buffer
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
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")

    png_data, image_width_px, image_height_px = _read_png(png)
    image_id = normalize_image_id(image_id)
    passthrough = _resolve_passthrough(passthrough)

    if cols is None or rows is None:
        stream = out or sys.stdout.buffer
        geometry = get_terminal_geometry(
            stream.fileno(),
            cell_width_px=cell_width_px,
            cell_height_px=cell_height_px,
        )
        cols, rows = _fit_cells(
            image_width_px,
            image_height_px,
            geometry,
            cols=cols,
            rows=rows,
            newline=newline,
        )

    pieces = _iter_transmit_chunks(
        png_data,
        cols=cols,
        rows=rows,
        image_id=image_id,
        chunk_size=chunk_size,
        passthrough=passthrough,
    )
    pieces.append(_placeholder_grid(cols, rows, image_id).encode("utf-8"))
    if newline:
        pieces.append(b"\n")
    return b"".join(pieces)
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
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    png_data, image_width_px, image_height_px = _read_png(png)
    image_id = normalize_image_id(image_id)
    passthrough = _resolve_passthrough(passthrough)
    if cols is None or rows is None:
        geometry = get_terminal_geometry(
            sys.stdout.buffer.fileno() if fileno is None else fileno,
            cell_width_px=cell_width_px,
            cell_height_px=cell_height_px,
        )
        cols, rows = _fit_cells(image_width_px, image_height_px, geometry, cols=cols, rows=rows, newline=False)
    pieces = _iter_transmit_chunks(
        png_data, cols=cols, rows=rows, image_id=image_id, chunk_size=chunk_size, passthrough=passthrough)
    return b"".join(pieces), _placeholder_grid(cols, rows, image_id)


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
    out: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        out.append(chr(int(line.split(";", 1)[0], 16)))
    if not out:
        raise RuntimeError("Could not load kitty row/column diacritics")
    return tuple(out)


DIACRITICS = _load_diacritics()


def _parse_png_size(data: bytes) -> tuple[int, int]:
    if not data.startswith(PNG_SIGNATURE):
        raise ValueError("input is not a PNG file")
    if len(data) < 24:
        raise ValueError("PNG is too short")
    ihdr_len = struct.unpack(">I", data[8:12])[0]
    if ihdr_len != 13 or data[12:16] != b"IHDR":
        raise ValueError("PNG does not start with an IHDR chunk")
    width, height = struct.unpack(">II", data[16:24])
    if width <= 0 or height <= 0:
        raise ValueError("PNG has invalid dimensions")
    return width, height


def _read_png(path_or_bytes: str | os.PathLike[str] | bytes) -> tuple[bytes, int, int]:
    if isinstance(path_or_bytes, bytes):
        data = path_or_bytes
    else:
        data = Path(path_or_bytes).read_bytes()
    width, height = _parse_png_size(data)
    return data, width, height


def png_size(
    png: str | os.PathLike[str] | bytes, # Path to a PNG file or raw PNG bytes
) -> tuple[int, int]:                    # `(width_px, height_px)` read from the PNG IHDR header
    "Return `(width, height)` in pixels read directly from the PNG header."
    _, width, height = _read_png(png)
    return width, height


def _ioctl_winsize(fileno: int) -> tuple[int, int, int, int] | None:
    if fcntl is None or termios is None:
        return None
    try:
        packed = fcntl.ioctl(fileno, termios.TIOCGWINSZ, struct.pack("HHHH", 0, 0, 0, 0))
        rows, cols, xpixel, ypixel = struct.unpack("HHHH", packed)
    except OSError:
        return None
    return rows, cols, xpixel, ypixel


def _tmux_cell_size() -> tuple[int, int] | None:
    if not os.environ.get("TMUX"):
        return None
    try:
        proc = subprocess.run(
            ["tmux", "display-message", "-p", "#{client_cell_width} #{client_cell_height}"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except Exception:
        return None
    parts = proc.stdout.strip().split()
    if len(parts) != 2:
        return None
    try:
        width, height = (int(parts[0]), int(parts[1]))
    except ValueError:
        return None
    if width <= 0 or height <= 0:
        return None
    return width, height


def _geometry_from_fileno(
    fileno: int,
    *,
    cell_width_px: int | None,
    cell_height_px: int | None,
) -> TerminalGeometry | None:
    winsize = _ioctl_winsize(fileno)
    if winsize is None:
        return None
    rows, cols, xpixel, ypixel = winsize
    if cols <= 0 or rows <= 0:
        return None
    if cell_width_px is not None and cell_height_px is not None:
        return TerminalGeometry(cols=cols, rows=rows, cell_width_px=cell_width_px, cell_height_px=cell_height_px)
    if xpixel > 0 and ypixel > 0:
        return TerminalGeometry(
            cols=cols,
            rows=rows,
            cell_width_px=max(1, xpixel // cols),
            cell_height_px=max(1, ypixel // rows),
        )
    tmux_cell = _tmux_cell_size()
    if tmux_cell is not None:
        return TerminalGeometry(cols=cols, rows=rows, cell_width_px=tmux_cell[0], cell_height_px=tmux_cell[1])
    return None


def get_terminal_geometry(
    fileno: int,                      # TTY file descriptor to query via `TIOCGWINSZ`
    *,
    cell_width_px: int | None = None, # Manual character cell width in pixels
    cell_height_px: int | None = None,# Manual character cell height in pixels
) -> TerminalGeometry:                # Detected terminal grid and pixel cell dimensions
    "Query `fileno` (falling back to `/dev/tty` and tmux) for terminal grid and cell dimensions."
    geom = _geometry_from_fileno(fileno, cell_width_px=cell_width_px, cell_height_px=cell_height_px)
    if geom is not None:
        return geom
    try:
        with open("/dev/tty", "rb", buffering=0) as tty:
            geom = _geometry_from_fileno(tty.fileno(), cell_width_px=cell_width_px, cell_height_px=cell_height_px)
    except OSError:
        geom = None
    if geom is not None:
        return geom
    size = shutil.get_terminal_size(fallback=(80, 24))
    if cell_width_px is not None and cell_height_px is not None:
        return TerminalGeometry(
            cols=size.columns,
            rows=size.lines,
            cell_width_px=cell_width_px,
            cell_height_px=cell_height_px,
        )
    raise RuntimeError("unable to determine terminal cell size; pass --cell-size, --cols, or --rows")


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


def _fit_cells(
    image_width_px: int,
    image_height_px: int,
    geometry: TerminalGeometry,
    *,
    cols: int | None,
    rows: int | None,
    newline: bool,
) -> tuple[int, int]:
    if cols is not None and cols <= 0:
        raise ValueError("cols must be positive")
    if rows is not None and rows <= 0:
        raise ValueError("rows must be positive")

    cw = geometry.cell_width_px
    ch = geometry.cell_height_px

    if cols is not None and rows is not None:
        return cols, rows
    if cols is not None:
        rows = math.ceil((image_height_px * cols * cw) / (image_width_px * ch))
        return max(1, cols), max(1, rows)
    if rows is not None:
        cols = math.ceil((image_width_px * rows * ch) / (image_height_px * cw))
        return max(1, cols), max(1, rows)

    return fit_grid(
        image_width_px,
        image_height_px,
        max(1, geometry.cols),
        max(1, geometry.rows - (1 if newline else 0)),
        cell_width_px=cw,
        cell_height_px=ch,
    )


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


def _iter_transmit_chunks(
    png_data: bytes,
    *,
    cols: int,
    rows: int,
    image_id: int,
    chunk_size: int,
    passthrough: str,
) -> list[bytes]:
    encoded = base64.standard_b64encode(png_data)
    chunks = [encoded[i : i + chunk_size] for i in range(0, len(encoded), chunk_size)] or [b""]
    out: list[bytes] = []
    for i, chunk in enumerate(chunks):
        more = 1 if i < len(chunks) - 1 else 0
        meta = f"a=T,f=100,q=2,U=1,i={image_id},c={cols},r={rows}," if i == 0 else ""
        out.append(_graphics_apc(f"{meta}m={more}", chunk, passthrough=passthrough))
    return out


def _placeholder_grid(cols: int, rows: int, image_id: int) -> str:
    if rows > len(DIACRITICS):
        raise ValueError(f"too many rows for kitty Unicode placeholders: {rows} > {len(DIACRITICS)}")
    if cols <= 0 or rows <= 0:
        raise ValueError("cols and rows must be positive")
    r = (image_id >> 16) & 255
    g = (image_id >> 8) & 255
    b = image_id & 255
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
    if image_id is None:
        return secrets.randbelow((1 << 24) - 1) + 1
    image_id &= 0xFFFFFFFF
    if image_id == 0:
        raise ValueError("image_id must be non-zero")
    if image_id >= (1 << 24):
        raise ValueError("image_id must fit in 24 bits for this minimal renderer")
    return image_id


def _parse_cell_size(value: str) -> tuple[int, int]:
    value = value.lower()
    if "x" not in value:
        raise argparse.ArgumentTypeError("cell size must be WIDTHxHEIGHT")
    left, right = value.split("x", 1)
    try:
        width, height = int(left), int(right)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("cell size must be WIDTHxHEIGHT") from exc
    if width <= 0 or height <= 0:
        raise argparse.ArgumentTypeError("cell size must use positive integers")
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
