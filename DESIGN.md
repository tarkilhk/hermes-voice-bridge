# Hermes Voice Bridge design guide

This is the visual and interaction specification for the [admin UI](docs/admin-ui.md). It pairs the **Airpost Aurora Gold** mark with a calm, machined **Channel Rack × Split Workbench** console built on anodized graphite (dark) and cool porcelain (light) surfaces over a continuous Chladni acoustic resonance canvas.

![Room console identity sheet. Light porcelain and dark anodized graphite channel strips over Chladni acoustic waves, state icons, token swatches, typography, spacing and keyboard focus.](docs/ui/identity.svg)

## Mark as keystone

Use [Airpost Aurora Gold](assets/icons/icon.svg) untouched on light or dark backgrounds. Keep the wing (`#7CBBFA`) unoutlined. Only the mint speech bubble (`#58E9CE`) carries the gold contour (`#D49A18`), enclosing the deep-ink microphone (`#0A2635`). Use [favicon.svg](assets/icons/favicon.svg) at 32 px or smaller. See the [icon guide](assets/icons/README.md) for exports.

| Original pigment | Role in the console |
| --- | --- |
| Wing `#7CBBFA` | Interactive links, primary actions, slider fills and focus rings (`#0F5A9C` on light) |
| Bubble `#58E9CE` | Active voice states — Listening, Thinking, Speaking (`#006B5E` on light) |
| Contour `#D49A18` | Restrained architectural brass: top-rail horizon line, active channel selection edge, dock marker and slider midpoint ticks (`#996C08` for meaningful light UI) |
| Microphone `#0A2635` | Grounding structural ink; dark mode shifts to neutral anodized graphite so the icon pigments stand out cleanly without teal background wash |

## Surfaces, materials and colors

Use each foreground on its theme's surface or recessed aperture. For filled primary actions, pair Action fill with Action foreground. Never use `#7CBBFA`, `#58E9CE`, or `#D49A18` as body text on light surfaces. All functional foreground/background pairs exceed WCAG AA (4.5:1 for text; 3:1 for control borders, icons and focus rings).

| Role | Light (Porcelain) | Dark (Anodized Graphite) | Use |
| --- | --- | --- | --- |
| Canvas | `#EAEEF2` | `#080B0E` | Outer continuous Chladni background |
| Primary surface | `#FAFCFD` | `#101419` | Console chassis, room rows, inspector body (`rgba` `0.90–0.92` over canvas) |
| Recessed surface | `#E8EDF1` | `#0B0E12` | Cloud mic apertures, column headers, sub-bar, bottom dock, inputs |
| Equipment rail | `#10161C` | `#07090C` | Top console header (`#F4F7FA` / `#F2F5F8` text, `#9EABB6` / `#98A5B1` muted) |
| Hairline divider | `#C6D1DA` | `#232B33` | 1 px structural seams between panes, rows and dock cells |
| Control border | `#5C6F7E` | `#667583` | Interactive button outlines and input borders (`≥ 3.9:1`) |
| Text | `#0C1C26` | `#F2F5F8` | Room names and primary information (`≥ 14.7:1`) |
| Detail | `#485B69` | `#9AA7B3` | Device names, legends and supporting text (`≥ 5.9:1`) |
| Action / focus | `#0F5A9C` | `#7CBBFA` | Links, filled action fill, slider progress, focus ring (`≥ 6.8:1`) |
| Action hover / fg | `#0B467B` / `#FAFCFD` | `#A0CFFC` / `#080B0E` | Primary button hover fill and foreground text (`≥ 6.8:1`) |
| Voice active | `#006B5E` | `#58E9CE` | Listening, Thinking, Speaking (`≥ 5.4:1`) |
| Cloud mic sending | `#874800` | `#FFCC66` | Confirmed outgoing cloud audio icon and copy (`≥ 6.3:1`) |
| Sending aperture | `#FBF1DF` | `#201A0F` | Warm ochre well fill + 3 px left tally bar while confirmed sending |
| Fault | `#A92D3E` | `#FFA1A8` | Offline speaker, failed check or error (`≥ 6.5:1`) |
| Aurora Gold accent | `#996C08` (UI) / `#D49A18` (trim) | `#D49A18` | 1 px header horizon sheen, 3 px selected row edge, 2 px active dock marker, slider midpoint ticks |

## Chladni acoustic background

Both Light and Dark themes use a seamless inline-SVG **Chladni acoustic resonance pattern** (fine standing-wave interference curves and concentric harmonic rings in sky, mint and brass hairlines) rendered strictly on the **continuous page background canvas**:

- **Background stays background.** Never apply the pattern selectively to an individual selected row or isolated card.
- All room rows share the exact same clean matte surface. Selecting a room uses only a subtle uniform surface tint (`rgba(15, 90, 156, 0.065)` light / `rgba(255, 255, 255, 0.055)` dark) plus the 3 px left Aurora Gold edge.
- In the 0-speaker standby state, the central rack bay opens directly onto the continuous Chladni background holding a clean matte standby plate.

## Typography and geometry

Use `IBM Plex Sans` with crisp system sans fallback (`"IBM Plex Sans", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif`) and `IBM Plex Mono` / local monospace (`tabular-nums`) for measurements, latencies, channel numbers and uppercase `10–12 px` micro-legends (`0.08em` tracking). Cap heading weight at `600` (SemiBold) rather than heavy `700` everywhere:

- Room names: `20–24 px` (`1.25–1.5rem`) SemiBold, `-0.02em` tracking.
- Page / inspector titles: `22–28 px` (`1.375–1.75rem`) SemiBold.
- Body and controls: `16/24 px` (`1rem/1.5rem`) Regular/Medium.
- Measurements and mono inputs: `15–16 px` (`0.9375–1rem`) tabular monospace.

Build on a `4 px` grid with **sharp, boxy hardware geometry**: `0–2 px` chassis corners, `3–4 px` control and aperture corners, `1 px` hairline seams, and **zero standing drop shadows** on panels or rows.

## Channel Rack × Split Workbench layout

Avoid floating rounded cards on gray backdrops and avoid modal overlay drawers for everyday room inspection:

1. **Dark Equipment Top Rail (`56–60 px`):** Anchors `icon.svg`, title, live WebSocket indicator, Hermes Gateway & GPT-Live Voice latency readouts, Theme toggle and Sign out. Closed by a subtle `1 px` left-to-right Aurora Gold horizon sheen (`#D49A18 → transparent`).
2. **House Summary Sub-bar:** Room count, aggregate cloud-mic sending status, `Check connections` and `Refresh status`.
3. **Airy 1-Glance Channel Rack (default):** Full-width horizontal speaker rows divided by `1 px` hairlines with aligned columns (`Channel / Room | Voice State | Cloud Microphone | Device`). Every speaker's Cloud Mic Aperture aligns vertically down the page for one-glance privacy auditing.
4. **Flush `1 px` Split-Pane Workbench (on demand):** Clicking any room row or bottom-dock cell splits the chassis cleanly along a `1 px` vertical seam, opening the live **Device Inspector**, **Unpaired Speakers**, **Independent Timeouts**, or **Bridge Connections** pane inline while keeping rooms live on the left. `Close ×` or `Esc` returns to the wide 1-glance rack.
5. **3-Column Bottom Dock:** Permanently houses **Unpaired speakers**, **Voice & room timeouts**, and **Bridge connections** separated by `1 px` vertical hairlines, with a `2 px` top gold marker on the active dock tool.

On narrow viewports (`≤ 760 px`), stack channel columns cleanly into readable rows and keep cloud microphone transmission permanently visible without opening details.

## Room status and privacy

Lead with the room, then name the device. Pair each state with a distinct static symbol and visible text:

- **Idle** (circle with horizontal bar, Detail): local wake-word detection.
- **Listening** (five vertical bars, Voice): taking a request.
- **Thinking** (three solid dots, Voice): Hermes is working.
- **Speaking** (speaker with two arcs, Voice): playing a reply.
- **Offline** (slashed wireless, Fault): speaker unreachable.

Always show cloud microphone transmission inside its own **recessed Cloud Mic Aperture**:

- **Sending mic audio to cloud** (cloud with upward arrow, warm ochre aperture + 3 px left tally bar): only with fresh, confirmed evidence of outgoing cloud audio.
- **Not sending mic audio to cloud** (slashed cloud, neutral recessed aperture): fresh evidence of idle, local buffering, local-bridge-only, or offline state.
- **Cloud mic status unknown** (cloud with question mark, neutral recessed aperture): missing, stale, or reconnecting status.

Keep transcripts, recordings, conversation history, memory management, approvals, credentials and raw device IDs out of room summaries.

## Controls, accessibility and anti-slop guardrails

- Use explicit action verbs (`View device`, `Pair device`, `Assign room`, `Save volume`, `Play test audio`, `Save sensitivity`, `Save timeouts`, `Check connections`).
- Keep interactive targets at least `44 × 44 px` with a `2 px` focus ring and `3 px` offset (`outline-offset: 3px`).
- Test keyboard navigation, focus restoration, long room names, `200%` zoom, `320 px` narrow reflow and both themes.
- **Do not** wrap rooms in puffy (`12–16 px`) drop-shadowed cards or put solid filled primary buttons on every room row.
- **Do not** add pulsing/glowing animations, decorative sine-wave banners, or marketing copy on sign-in and standby screens.
- **Do not** patch the Chladni background pattern onto individual rows; keep background strictly background.

Keep [the chart](docs/ui/identity.svg) self-contained and copy the vector group verbatim from `assets/icons/icon.svg` without restyling it.
