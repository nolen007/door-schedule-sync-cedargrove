# Design

Source of truth: `app/static/style.css` (tokens at the top, components below). Templates
extend `app/templates/base.html`. No JS framework; no inline `style=""`.

## Look
Warm paper, near-black ink, one desaturated green accent. Flat: hairline rules and space
separate sections. No shadows, gradients, pill buttons, or emoji.

## Tokens
| Role | Token | Value |
|---|---|---|
| Page / panel / sunk | `--paper` / `--raised` / `--sunk` | #f6f4ee / #fdfcf8 / #ece8dd |
| Text | `--ink`, `--ink-2`, `--ink-3` | #1c1d1a, #4b4c45, #5c5d52 (6:1 on paper) |
| Lines | `--rule`, `--rule-soft`, `--control-edge` | #d6d1c2, #e4e0d3, #8b8776 (inputs, 3:1+) |
| Accent | `--accent`, `--accent-strong` | #2a5f4f, #1d4739 |
| Status | `--ok` / `--warn` / `--error` (+ `-tint`, `-edge`) | green / amber / red text on tinted fill |

Spacing `--space-1..7`: 4, 8, 12, 16, 24, 32, 48px. Radius 4px. Tap target `--tap` 44px.
Page width 66rem; reading measure 68ch.

## Type
Atkinson Hyperlegible Next, self-hosted (`static/fonts`), weights 400/600/650 only.
Base 16px, ratio 1.2: sm .875, base 1, md 1.2 (h2), lg 1.44, xl 1.728rem (h1).
Mono for IDs, fingerprints, logs. Numbers use tabular figures (`.tnum`, `.num`).
Body text is left-aligned.

## Layout
- `.container` page frame; `.topnav` with `aria-current` on the active section.
- `.page-header`: h1 + `.lede` one-line helper; one primary action may sit at its right.
- `.section`: padding plus a top hairline, with an h2.

## Components
- **Buttons**: solid accent (primary), `.secondary` outlined, `.danger` plain red text.
  One primary per view. Same height as inputs.
- **Forms**: `.stacked-form` (panel, max 30rem, `.wide` 42rem). Labels sit above fields;
  `.hint` help sits below. `.inline-fields` for paired inputs. Focus ring is 3px accent.
- **Tables**: wrap in `.table-wrap`; add `.stack` plus `data-label` on cells so rows stack
  with labelled cells under 48rem. `.num` right-aligns numbers; `.row-actions` for links.
- **Badges**: `.badge` + `badge-ok | warn | error | neutral | unknown`. Always text,
  with a small shape (disc, triangle, diamond, dashed ring) so it is not colour-only.
- **Notices**: `p.ok`, `p.error`, `.notice`, `.attention` flat tinted bars with a shape marker.
- **Facts**: `dl.facts` for key/value (Settings). **Details**: hairline disclosure for logs
  and advanced options. **Steps**: `.steps` wizard header.

## Motion
Colour transitions of 120ms only; none under `prefers-reduced-motion`.
