# Hermes Voice Bridge design guide

This is a visual reference for the [proposed admin UI](docs/admin-ui.md). The examples show one fictional speaker at two moments in a request. They are not live readings or working controls.

![Room console identity sheet. The Kitchen speaker shows Listening both while buffering locally and while sending mic audio to the cloud. Light and dark colors, state icons, typography, spacing and focus follow.](docs/ui/identity.svg)

## Mark and colors

Use [Airpost Aurora Gold](assets/icons/icon.svg) on light or dark backgrounds. Keep the wing unoutlined. Only the microphone bubble has a gold edge. Use [favicon.svg](assets/icons/favicon.svg) at 32 px or smaller. See the [icon guide](assets/icons/README.md) for exports and exact artwork colors.

Choose colors by role. Use each foreground on its theme's surface. For a filled action, reverse the pair. Never use the bright wing, bubble or gold as text on white.

| Role | Light | Dark | Use |
| --- | --- | --- | --- |
| Surface | `#FFFFFF` | `#102438` | Room background, filled button text |
| Text | `#102438` | `#FFFFFF` | Room name and primary information |
| Detail | `#486175` | `#B8CDDF` | Device name and supporting text |
| Action | `#145EA8` | `#7CBBFA` | Links, button fill and focus ring |
| Voice | `#006D60` | `#58E9CE` | Active voice state |
| Sending | `#844D00` | `#FFCC66` | Confirmed cloud microphone transmission |
| Fault | `#AC3344` | `#FFA7AC` | Offline device or failed operation |

## Type and layout

Use the system sans stack. Set room headings at 32/40 px bold, section labels at 22/28 bold and body text at 16/24 regular. Use local monospace at 16/24 for measurements. The second number is line height. Use relative units in the UI so text can grow.

Build on a 4 px grid. Leave 8 px between an icon and its label, 12 px between related lines, 16 px between rows, 24 px inside panels and 32 px between sections. Let long names wrap. On narrow screens, stack the state below the room name and keep transmission visible without opening details.

## Room status

Lead with the room, then name the device. Pair each state with a distinct static symbol and a visible label. Idle means local wake-word detection. Listening means the device is taking a request. Thinking means Hermes is working. Speaking means the device is playing a reply. Offline means the device is unreachable.

Give cloud transmission its own line. Use "Sending mic audio to cloud" or "Not sending mic audio to cloud" only with current evidence. Show "Cloud mic status unknown" when reports are missing or stale. Listening can start with [local buffering](docs/design.md#wake-word-and-audio-privacy). Speaking can allow interruption. Neither state proves whether the bridge is sending audio to the cloud. Keep transcripts, account details and private identifiers out of room summaries.

## Controls and checks

Use specific verbs such as "View device". Give controls an 8 px radius and a target of at least 44 × 44 px. Leave a 3 px gap before a 2 px focus ring. Test keyboard order, long room names, 200% zoom and both themes. Check at least 4.5:1 contrast for text and 3:1 for meaningful icons and focus indicators.

Keep [the chart](docs/ui/identity.svg) self-contained. If the approved artwork changes, copy the original vector group from `assets/icons/icon.svg` without restyling it. Render the SVG directly and check the Markdown embed after edits.
