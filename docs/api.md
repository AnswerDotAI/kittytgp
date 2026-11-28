---
title: API Reference
description: Render PNGs with kitty Unicode placeholders, size grids, and probe terminal support
module: kittytgp
---

`kittytgp` transmits PNG data over the kitty graphics protocol and displays it through `U+10EEEE` Unicode placeholder text so images move with scrollback and work inside tmux.

## Rendering

Call `render_png()` to write directly to stdout (or another binary stream), `build_render_bytes()` to assemble the complete byte payload, or `render_parts()` when your application writes the transmission escape sequence and placeholder text separately.

```python
w, h = png_size('plot.png')
cols, rows = fit_grid(w, h, max_cols=40)
transmit, placeholder = render_parts('plot.png', cols=cols, rows=rows)
```

{{< doc render_png >}}

{{< doc build_render_bytes >}}

{{< doc render_parts >}}

## Sizing and geometry

`png_size()` reads dimensions directly from the PNG header. `fit_grid()` computes the largest placeholder grid that fits a column and row budget without consulting a terminal, while `get_terminal_geometry()` queries the live TTY or tmux pane for cell dimensions.

{{< doc png_size >}}

{{< doc fit_grid >}}

{{< doc kittytgp.core.get_terminal_geometry >}}

{{< doc kittytgp.core.TerminalGeometry >}}

## Probing terminal support

Send `kitty_probe()` followed by a DA1 query to test whether a terminal supports kitty graphics, then pass the collected response to `kitty_supported()`. When replies cannot reach your process (such as inside tmux), fall back to `kitty_env_hint()`.

{{< doc kitty_probe >}}

{{< doc kitty_supported >}}

{{< doc kitty_env_hint >}}

## Helpers

{{< doc kittytgp.core.normalize_image_id >}}
