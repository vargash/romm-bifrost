"""Design tokens shared by every screen: colours, spacing, type sizes.

The look is a dark, high-contrast console interface with a light retro touch: cut
corners instead of rounded ones, a thin stepped "bridge" strip of colour, and a pixel
font only for the wordmark and small captions. Text that has to be read stays in the
regular font, large enough for a TV.
"""

from __future__ import annotations

Color = tuple[int, int, int]

# Surfaces, darkest to lightest
BG: Color = (12, 14, 24)
SURFACE: Color = (21, 24, 38)
SURFACE_HI: Color = (31, 36, 58)
BORDER: Color = (47, 54, 82)

# Accents: cyan leads, magenta is the second voice
ACCENT: Color = (86, 214, 232)
ACCENT_DIM: Color = (22, 56, 74)
ACCENT_2: Color = (236, 98, 190)

# Text
TEXT: Color = (233, 236, 247)
MUTED: Color = (142, 150, 176)
FAINT: Color = (86, 93, 118)

# Status
OK: Color = (110, 226, 150)
WARN: Color = (246, 198, 84)
ERROR: Color = (244, 108, 122)

# The bridge: the strip of colour under the header
BRIDGE: tuple[Color, ...] = (
    (240, 84, 96),
    (246, 148, 84),
    (246, 206, 92),
    (112, 214, 140),
    (86, 214, 232),
    (96, 140, 240),
    (170, 112, 238),
)

RADIUS = 10  # kept for screens not yet moved to cut corners
CUT = 10  # size of a cut corner
GAP = 12
MARGIN = 28
HEADER_H = 80
FOOTER_H = 60
BRIDGE_H = 4  # height of the bridge strip (the colours are split across its width)

DISPLAY_SIZE = 64
TITLE_SIZE = 38
BODY_SIZE = 28
NOTE_SIZE = 22
