# Ticker Tracker — solarpunk design

The interface is a night garden and a sunlit workbench: optimistic, grown rather than machined, and still dense enough to read as a trading tool. Color carries mood. Text, arrows, and signs carry meaning.

## Type

| Role | Family | Use |
| --- | --- | --- |
| Display | [Fraunces](https://fonts.google.com/specimen/Fraunces) | Wordmark, page titles (20px / 650), card titles (17px / 620, sentence case) |
| UI | [Nunito Sans](https://fonts.google.com/specimen/Nunito+Sans) | Body, controls, table text, chart labels |
| Figures | [JetBrains Mono](https://fonts.google.com/specimen/JetBrains+Mono) | Prices, percents, tickers (tabular numerals) |

Eyebrow labels (`.uppercase`) stay in Nunito Sans so small caps don't fight the serif. Nothing in the UI sits below 11px; 11px is reserved for strategy badges and the small muted tag.

## Color

Two themes, switched with the header control and `data-theme` on `<html>`. The choice is stored in `localStorage` under `theme` and follows `prefers-color-scheme` when nothing is saved.

Gains are **leaf**. Losses are **clay**. They differ in hue, and every gain/loss figure also carries an arrow (`▲` / `▼`) plus a `+` or `−` where the formatter owns the string. A win rate or Wilson score has no sign, so it carries the arrow only. Near-zero figures keep the sign and use primary ink. CALL and PUT are direction, not a gain or a loss: they use neutral text with a thin `↗` or `↘`. Verdicts, strategy chips, and chart legends are labeled in words. Chart moving averages also use different dash patterns (SMA 20 long dash, SMA 50 dotted, SMA 200 sparse) so a series is not identified by color alone.

Chart.js reads the `--chart-*` tokens at draw time, including when the theme changes. On the price chart, close is sun, SMA 20 is leaf, SMA 50 is teal, and SMA 200 is stone. RSI is teal, with a clay 70-line and a leaf 30-line. MACD is sun, its signal is ember, and the histogram is leaf for a gain and clay for a loss.

### Night garden (`dark`, default)

| Token | Value | Role |
| --- | --- | --- |
| `--bg` | `#0D1A13` | Page, forest floor |
| `--bg-card` | `#1A3328` | Cards and widgets |
| `--bg-inset` | `#142A20` | Status line, table header, ticker tags |
| `--bg-hover` | `#26463A` | Hover and active nav |
| `--bg-input` | `#10231A` | Fields |
| `--line` | `#345544` | Quiet dividers and decorative tag edges |
| `--line-card` | `#5F8F75` | Card and widget edges |
| `--line-strong` | `#739F87` | Fields and ghost buttons |
| `--ink` | `#F4F7F0` | Primary text |
| `--ink-dim` | `#CFDDD0` | Secondary text |
| `--ink-faint` | `#AFC7B4` | Tertiary text, still ≥ 4.5:1 on `--bg` and `--bg-card` |
| `--brand-fill` | `#E8B95F` | Sun button fill |
| `--brand-line-solid` | `#F0C56A` | Sun button edge |
| `--brand-dark` | `#C9963E` | Button hover |
| `--brand-ink` | `#F0C56A` | Links, active tab, brand text |
| `--on-brand` | `#1C1408` | Text on sun buttons |
| `--sun` / `--leaf` / `--teal` | `#F0C56A` / `#8ED9A8` / `#7DDFD2` | Logo and motifs |
| `--up` / `--up-text` | `#4EAF78` / `#8FE0AC` | Gain mark / gain text |
| `--down` / `--down-text` | `#E08A68` / `#F5AE96` | Loss mark / loss text |
| `--warn` | `#F0A05A` | Ember, distinct from sun gold |
| `--accent` | `#8EE0D4` | Water teal |
| `--focus` | `#F0C56A` | Keyboard focus ring |
| `--header-bg` | `#0F1F17` | Header |
| `--chip-on-bg` / `--chip-on-ink` | `#8FE0AC` / `#0D2417` | Trading chip |
| `--chip-signal-bg` / `--chip-signal-ink` / `--chip-signal-line` | `#234A38` / `#D6EEDC` / `#6FA98A` | Signals chip |
| `--chip-muted-bg` / `--chip-muted-ink` / `--chip-muted-line` | `#45302A` / `#F8BDA8` / `#C98068` | Muted chip |
| `--chip-off-bg` / `--chip-off-ink` / `--chip-off-line` | `#152C21` / `#A3B8A8` / `#6B8A78` | Off chip and disabled buttons |

### Sunlit cream (`light`)

| Token | Value | Role |
| --- | --- | --- |
| `--bg` | `#EFE8D8` | Page |
| `--bg-card` | `#FFFDF8` | Cards |
| `--bg-inset` | `#F6F0E2` | Status line, table header, ticker tags |
| `--bg-hover` | `#E6DDC8` | Hover |
| `--bg-input` | `#FFFFFF` | Fields |
| `--line` | `#DCD1B9` | Quiet dividers and decorative tag edges |
| `--line-card` | `#72825F` | Card and widget edges |
| `--line-strong` | `#846B40` | Fields and ghost buttons |
| `--ink` | `#17281F` | Primary text |
| `--ink-dim` | `#2C4A3A` | Secondary text |
| `--ink-faint` | `#46604F` | Tertiary text, ≥ 4.5:1 on cream and card |
| `--brand-fill` | `#D39A35` | Sun button fill |
| `--brand-line-solid` | `#8A5A10` | Sun button edge |
| `--brand-dark` | `#B07A22` | Button hover |
| `--brand-ink` | `#7A4E0A` | Links and brand text |
| `--on-brand` | `#1C1408` | Text on sun buttons |
| `--sun` / `--leaf` / `--teal` | `#A86B16` / `#1B7A3E` / `#0C6E62` | Logo on cream |
| `--up` / `--up-text` | `#1B7A3E` / `#0B6630` | Gain mark / gain text |
| `--down` / `--down-text` | `#B8432A` / `#9C2F1A` | Loss mark / loss text |
| `--warn` | `#9A4E0C` | Ember text |
| `--accent` | `#0C6E62` | Teal |
| `--focus` | `#7A4E0A` | Keyboard focus ring |
| `--header-bg` | `#F6F1E4` | Header |
| `--chip-on-bg` / `--chip-on-ink` | `#17693A` / `#FFFFFF` | Trading chip |
| `--chip-signal-bg` / `--chip-signal-ink` / `--chip-signal-line` | `#E1EEDC` / `#1C4A30` / `#4F8060` | Signals chip |
| `--chip-muted-bg` / `--chip-muted-ink` / `--chip-muted-line` | `#FBE6DC` / `#8E2F18` / `#B8593F` | Muted chip |
| `--chip-off-bg` / `--chip-off-ink` / `--chip-off-line` | `#F9F4E9` / `#56604F` / `#857A60` | Off chip and disabled buttons |

Tooltips use a deep-forest bubble (`--tooltip-bg` `#12261C` / `#1A3326`) with `--tooltip-ink` and `--tooltip-dim`, so light mode does not put dark type on a dark bubble.

Chart series tokens (`--chart-close`, `--chart-sma20`, `--chart-sma50`, `--chart-sma200`, `--chart-band`, `--chart-rsi`, `--chart-macd`, `--chart-signal`, `--chart-up`, `--chart-down`, and the `*-fill` partners) are theme-specific so lines stay at least 3:1 against the card. Analyst and sector bars use `--rating-strong-buy`, `--rating-buy`, `--rating-hold`, `--rating-sell`, and `--rating-strong-sell`, with text labels beside them.

Soft washes (`--up-soft`, `--down-soft`, `--brand-soft`, and their borders) back badges. Badge text uses the text-safe token, checked against the wash composited on the card.

`--line` dividers and ticker-tag edges sit below 3:1 on purpose (1.49 light, 1.63 dark). Tags are identified by their text and ✕. Cards are identified by `--line-card`.

## Shape and motif

Cards and widgets are 14px rounds with a `--line-card` edge, no sheen, and a tight shadow (`0 1px 0 rgba(48,36,16,.06), 0 2px 6px rgba(48,36,16,.08)` in light; `0 1px 0 rgba(0,0,0,.35), 0 4px 12px rgba(0,0,0,.28)` in dark). Buttons, fields, selects, and nav items are 10px rounds. Ticker tags are 8px; strategy badges and status labels are 6px. Strategy chips are pills on desktop and 10px two-line tiles on mobile. Status labels, including verdicts, use the tag shape. Pills are reserved for strategy state.

Section headings and dashboard widgets use the same stroke line icons as the Alerts bell and book. Functional marks stay as signs: `▲` `▼`, `✓` `✗`, and the remove `✕`.

Backfilled Bullseye rows keep full-contrast text, an inset row wash, and a "backfilled" tag. The forward-only progress fill is solid leaf when the Stage 2 gate is met and solid brand ink while it is not.

The gold button is a flat `--brand-fill` with a `--brand-line-solid` edge. Disabled buttons use the off-chip fill, text, and dashed edge.

The page background is one gold glow at the top right, one 420px sun drawing at the top right (17% opacity in light, 15% in dark), and one 260 × 420px sprig under the nav. Neither drawing sits behind text. Below 768px the page is a plain background color.

The header carries a thin leaf–sun–teal rule. The mark is an inline SVG (sunrise arc, three rounded bars, a rising stroke) painted with `--brand-ink`, `--sun`, `--leaf`, `--teal`, and `--ink`, so "ticker" and the ring stay visible on both themes. `static/favicon.svg` is the same mark on a forest tile.

Card padding is 20px on desktop and 16px on mobile. Control height is 38px on desktop, 34px for filters, and 44px on mobile. Ticker remove buttons are at least 24px targets.

## Where the tokens live

All of the values above are custom properties on `:root` / `[data-theme="dark"]` and `[data-theme="light"]` in `index.html`. Tailwind's `theme.extend.colors` points at those variables (`bg`, `ink`, `brand`, `up`, `down`, `sun`, `leaf`, `moss`, `clay`, …), so utility classes such as `text-ink-faint` and `text-brand` follow the theme. `text-brand` uses `--brand-ink` (contrast-safe). Button fills use `--brand-fill`.

`prefers-reduced-motion: reduce` cuts CSS transitions and animations to a single frame, and Chart.js turns its animation off.
