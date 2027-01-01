# Codatiel artwork

The open **C** curves into a tail. Two slashes form the crest, and a curved
`>` forms the beak. The cockatiel has a separate eye and orange cheek.

| Artwork | Where to use it |
| --- | --- |
| [Hybrid mark](../../../codatiel_i2/dashboard_templates/logo.svg) | Dashboard and web, 24 px and up. The eye becomes solid at 36 px and below. |
| [Small mark](../../../codatiel_i2/dashboard_templates/logo-16.svg) | Favicons and 16–20 px icons. The heavier strokes and wider beak gap keep the silhouette clear. |
| [Wordmark](logo-wordmark.svg) | Standalone headers that need the name drawn as paths. |
| [Badge](logo-badge.svg) | README, avatars and unknown backgrounds. The dark tile carries its own contrast. |
| [Blink](logo-animated.svg) | Optional animation. The eye blinks once when the viewer allows motion. |
| [Compact](logo.txt) and [large](logo-large.txt) ASCII | Plain text and terminals. [ascii_anim.py](ascii_anim.py) prints plain text when piped. |

The two dashboard marks ship in the Python package. The dashboard embeds them
directly, so it needs no external requests or documentation files.

## Colour and accessibility

| Dashboard surface | Outline and eye | Cheek |
| --- | --- | --- |
| Light `#f6f9f9` | `#10373a` (12.17∶1) | `#de550b` (3.67∶1) |
| Dark `#121a1e` | `#e8f5f1` (15.74∶1) | `#ff8c47` (7.63∶1) |

The ratios compare each solid colour with the background. The dashboard
embeds the full mark inline so its ink follows the live name in both
themes and forced colours. The favicon carries a matching tile so it
stays visible when the browser tab and page use different themes.

Use `alt=""` beside the live name and `alt="Codatiel"` for a standalone mark.
Wrap ASCII art in `<pre role="img" aria-label="Codatiel">`.

## Terminal output

Pipes receive the plain logo regardless of terminal width. In a terminal
narrower than 20 columns, the script shows only the product name. Set
`CODATIEL_NO_ANIM` or `CI` (even to an empty value) to disable animation.
A non-empty `NO_COLOR` or `TERM=dumb` also disables it.
