# Ticker Tracker — solarpunk design

The interface is a night garden and a sunlit workbench: optimistic, grown rather than machined, and still dense enough to read as a trading tool. Color carries mood. Text, arrows, and signs carry meaning.

## Type

| Role | Family | Use |
| --- | --- | --- |
| Display | [Fraunces](https://fonts.google.com/specimen/Fraunces) | Wordmark, `h1`–`h2`, widget titles |
| UI | [Nunito Sans](https://fonts.google.com/specimen/Nunito+Sans) | Body, controls, table text, chart labels |
| Figures | [JetBrains Mono](https://fonts.google.com/specimen/JetBrains+Mono) | Prices, percents, tickers (tabular numerals) |

Eyebrow labels (`.uppercase`) stay in Nunito Sans so small caps don't fight the serif.

## Color

Two themes, switched with the header control and `data-theme` on `<html>`. The choice is stored in `localStorage` under `theme` and follows `prefers-color-scheme` when nothing is saved.

Gains are **leaf**. Losses are **clay**. They differ in hue, and every gain/loss figure also carries an arrow (`▲` / `▼`) plus a `+` or `−` where the formatter owns the string. Verdicts, strategy chips, and chart legends are labeled in words. Chart moving averages also use different dash patterns (SMA 20 long dash, SMA 50 dotted, SMA 200 sparse) so a series is not identified by color alone.

Chart.js reads the `--chart-*` tokens at draw time, including when the theme changes. On the price chart, close is sun, SMA 20 is leaf, SMA 50 is teal, and SMA 200 is stone. RSI is teal, with a clay 70-line and a leaf 30-line. MACD is sun, its signal is ember, and the histogram is leaf for a gain and clay for a loss.

### Night garden (`dark`, default)

| Token | Value | Role |
| --- | --- | --- |
| `--bg` | `#101E17` | Page, forest floor |
| `--bg-card` | `#173026` | Cards and widgets |
| `--bg-hover` | `#234033` | Hover and active nav |
| `--bg-input` | `#12261C` | Fields |
| `--line` | `#3A5E4A` | Quiet dividers |
| `--line-strong` | `#5C8A70` | Card and field edges (3:1 against the page) |
| `--ink` | `#F4F7F0` | Primary text |
| `--ink-dim` | `#C9D8CA` | Secondary text |
| `--ink-faint` | `#A9C2AE` | Tertiary text, still ≥ 4.5:1 on `--bg` and `--bg-card` |
| `--brand-fill` | `#E2B15C` | Sun button fill |
| `--brand-dark` | `#C9963E` | Button hover |
| `--brand-ink` | `#F0C56A` | Links, active tab, brand text |
| `--on-brand` | `#1C1408` | Text on sun buttons |
| `--sun` / `--leaf` / `--teal` | `#F0C56A` / `#8ED9A8` / `#7DDFD2` | Logo and motifs |
| `--up` / `--up-text` | `#4EAF78` / `#8ED9A8` | Gain mark / gain text |
| `--down` / `--down-text` | `#E08A68` / `#F2B09A` | Loss mark / loss text |
| `--warn` | `#F0A05A` | Ember, distinct from sun gold |
| `--accent` | `#8EE0D4` | Water teal |
| `--focus` | `#F0C56A` | Keyboard focus ring |

### Sunlit cream (`light`)

| Token | Value | Role |
| --- | --- | --- |
| `--bg` | `#F4EFE3` | Page |
| `--bg-card` | `#FFFBF4` | Cards |
| `--bg-hover` | `#E9E1CE` | Hover |
| `--bg-input` | `#FFFBF4` | Fields |
| `--line` | `#D9CDB4` | Quiet dividers |
| `--line-strong` | `#8C7348` | Card and field edges |
| `--ink` | `#17281F` | Primary text |
| `--ink-dim` | `#2C4A3A` | Secondary text |
| `--ink-faint` | `#3E5C4C` | Tertiary text, ≥ 4.5:1 on cream and card |
| `--brand-fill` | `#C4892A` | Sun button fill |
| `--brand-dark` | `#B07A22` | Button hover |
| `--brand-ink` | `#7A4E0A` | Links and brand text |
| `--on-brand` | `#1C1408` | Text on sun buttons |
| `--sun` / `--leaf` / `--teal` | `#A86B16` / `#1B7A3E` / `#0C6E62` | Logo on cream |
| `--up` / `--up-text` | `#1B7A3E` / `#0F6A32` | Gain mark / gain text |
| `--down` / `--down-text` | `#B8432A` / `#8E341C` | Loss mark / loss text |
| `--warn` | `#9A4E0C` | Ember text |
| `--accent` | `#0C6E62` | Teal |
| `--focus` | `#7A4E0A` | Keyboard focus ring |

Tooltips use a deep-forest bubble (`--tooltip-bg` `#12261C` / `#1A3326`) with `--tooltip-ink` and `--tooltip-dim`, so light mode does not put dark type on a dark bubble.

Chart series tokens (`--chart-close`, `--chart-sma20`, `--chart-sma50`, `--chart-sma200`, `--chart-band`, `--chart-rsi`, `--chart-macd`, `--chart-signal`, `--chart-up`, `--chart-down`, and the `*-fill` partners) are theme-specific so lines stay at least 3:1 against the card. Analyst and sector bars use `--rating-strong-buy`, `--rating-buy`, `--rating-hold`, `--rating-sell`, and `--rating-strong-sell`, with text labels beside them.

Soft washes (`--up-soft`, `--down-soft`, `--brand-soft`, and their borders) back badges. Badge text uses the text-safe token, checked against the wash composited on the card.

## Shape and motif

Cards and widgets are 18px rounds. Buttons, the wordmark lockup, and nav items are pills. The page background is a fixed sun glow, a leaf glow, and a tiled sun-and-sprig motif (`--motif`) at low opacity. The header carries a thin leaf–sun–teal rule. The mark is an inline SVG (sunrise arc, three rounded bars, a rising stroke) painted with `--brand-ink`, `--sun`, `--leaf`, `--teal`, and `--ink`, so "ticker" and the ring stay visible on both themes. `static/favicon.svg` is the same mark on a forest tile.

## Where the tokens live

All of the values above are custom properties on `:root` / `[data-theme="dark"]` and `[data-theme="light"]` in `index.html`. Tailwind's `theme.extend.colors` points at those variables (`bg`, `ink`, `brand`, `up`, `down`, `sun`, `leaf`, `moss`, `clay`, …), so utility classes such as `text-ink-faint` and `text-brand` follow the theme. `text-brand` uses `--brand-ink` (contrast-safe). Button fills use `--brand-fill`.

`prefers-reduced-motion: reduce` cuts CSS transitions and animations to a single frame, and Chart.js turns its animation off.
