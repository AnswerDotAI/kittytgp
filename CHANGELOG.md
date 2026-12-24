# Release notes

<!-- do not remove -->

## 0.0.7

### Bug Fixes

- Respect image grid dimensions and placeholder limits ([#8](https://github.com/AnswerDotAI/kittytgp/pull/8)), thanks to [@jph00](https://github.com/jph00)


## 0.0.6

### Bug Fixes

- Reject invalid terminal cell dimensions before sizing a PNG ([#7](https://github.com/AnswerDotAI/kittytgp/pull/7)), thanks to [@jph00](https://github.com/jph00)


## 0.0.5

### Bug Fixes

- Fix PNG sizing for output streams without a file descriptor ([#6](https://github.com/AnswerDotAI/kittytgp/pull/6)), thanks to [@jph00](https://github.com/jph00)


## 0.0.4

### Bug Fixes

- Reject oversized image IDs ([#5](https://github.com/AnswerDotAI/kittytgp/pull/5)), thanks to [@jph00](https://github.com/jph00)


## 0.0.3

### New Features

- Add public `png_size` and `fit_grid` helpers for headless image sizing, and reuse `fit_grid` in `_fit_cells` ([#4](https://github.com/AnswerDotAI/kittytgp/issues/4))
- Add `render_parts`, kitty probe/support detection, and tmux passthrough warning to public API ([#3](https://github.com/AnswerDotAI/kittytgp/issues/3))


## 0.0.2

- minor update


## 0.0.1

- init release
