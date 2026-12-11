"""Drawing helpers of the design system: cut-corner panels, buttons, avatars, the bridge."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from bifrost.gui import pixel
from bifrost.gui import theme as t

Role = str  # "primary" | "neutral" | "danger"


def cut_points(rect: Any, cut: int = t.CUT) -> list[tuple[int, int]]:
    """Corners of ``rect`` with the top-left and bottom-right corners cut off."""
    x, y, r, b = rect.left, rect.top, rect.right - 1, rect.bottom - 1
    return [(x + cut, y), (r, y), (r, b - cut), (r - cut, b), (x, b), (x, y + cut)]


def _mix(a: t.Color, b: t.Color, amount: float) -> t.Color:
    return (
        int(a[0] + (b[0] - a[0]) * amount),
        int(a[1] + (b[1] - a[1]) * amount),
        int(a[2] + (b[2] - a[2]) * amount),
    )


def shadow(pygame: Any, surface: Any, rect: Any, cut: int = t.CUT, lift: int = 6) -> None:
    """A soft drop shadow under a cut-corner box: a few stacked, fading layers."""
    spread = lift + 6
    layer = pygame.Surface((rect.width + 2 * spread, rect.height + 2 * spread), pygame.SRCALPHA)
    for step in range(4, 0, -1):
        grow = step * 2
        box = pygame.Rect(
            spread - grow, spread - grow + lift, rect.width + 2 * grow, rect.height + 2 * grow
        )
        pygame.draw.polygon(layer, (0, 0, 0, 44), cut_points(box, cut + grow))
    surface.blit(layer, (rect.x - spread, rect.y - spread))


def panel(
    pygame: Any,
    surface: Any,
    rect: Any,
    fill: t.Color = t.SURFACE,
    border: t.Color | None = t.BORDER,
    border_width: int = 1,
    cut: int = t.CUT,
    raised: bool = True,
    lift: int = 6,
) -> None:
    """A cut-corner box. A raised one has a drop shadow and a light top edge."""
    if raised:
        shadow(pygame, surface, rect, cut, lift)
    points = cut_points(rect, cut)
    pygame.draw.polygon(surface, fill, points)
    if raised:
        # the light catching the top edge, from the cut corner to the right corner
        pygame.draw.line(
            surface,
            _mix(fill, (255, 255, 255), 0.12),
            (rect.left + cut + 1, rect.top + 1),
            (rect.right - 3, rect.top + 1),
        )
    if border is not None:
        pygame.draw.polygon(surface, border, points, border_width)


_backdrop_cache: dict[tuple[int, int], Any] = {}


def backdrop(pygame: Any, surface: Any) -> None:
    """The screen background: a dark vertical gradient, a faint dot grid and two soft glows."""
    size = surface.get_size()
    if size not in _backdrop_cache:
        width, height = size
        image = pygame.Surface(size)
        top, bottom = (17, 20, 36), t.BG
        for y in range(height):
            image.fill(_mix(top, bottom, y / max(1, height - 1)), (0, y, width, 1))
        glow = pygame.Surface(size, pygame.SRCALPHA)
        for center, color in (
            ((int(width * 0.88), int(height * 0.18)), t.ACCENT_2),
            ((int(width * 0.10), int(height * 0.95)), t.ACCENT),
        ):
            radius_max = 480
            for radius in range(radius_max, 0, -8):  # each ring overwrites: alpha rises inward
                alpha = int(20 * (1 - radius / radius_max) ** 1.6)
                pygame.draw.circle(glow, (*color, alpha), center, radius)
        image.blit(glow, (0, 0))
        dots = pygame.Surface(size, pygame.SRCALPHA)
        for gy in range(0, height, 28):
            for gx in range(0, width, 28):
                dots.fill((*t.ACCENT, 30), (gx, gy, 2, 2))
        image.blit(dots, (0, 0))
        _backdrop_cache[size] = image
    surface.blit(_backdrop_cache[size], (0, 0))


def focus_ring(pygame: Any, surface: Any, rect: Any, cut: int = t.CUT) -> None:
    """The mark of the focused element: a bright outline and a soft step of glow."""
    for grow, alpha in ((10, 26), (5, 52)):
        halo = pygame.Surface(
            (rect.width + 2 * grow + 2, rect.height + 2 * grow + 2), pygame.SRCALPHA
        )
        box = pygame.Rect(1, 1, rect.width + 2 * grow, rect.height + 2 * grow)
        pygame.draw.polygon(halo, (*t.ACCENT, alpha), cut_points(box, cut + grow // 2), 3)
        surface.blit(halo, (rect.x - grow - 1, rect.y - grow - 1))
    pygame.draw.polygon(surface, t.ACCENT, cut_points(rect, cut), 3)


def bridge(pygame: Any, surface: Any, y: int) -> None:
    """The thin strip of stepped colour across the screen."""
    width = surface.get_width()
    bands = len(t.BRIDGE)
    for index, color in enumerate(t.BRIDGE):
        left = width * index // bands
        right = width * (index + 1) // bands
        surface.fill(color, (left, y, right - left, t.BRIDGE_H))


def wordmark(pygame: Any, surface: Any, x: int, y: int, scale: int = 3) -> int:
    """BIFROST in the pixel font; returns its width."""
    image = pixel.text_surface(pygame, "BIFROST", scale, t.ACCENT)
    surface.blit(image, (x, y))
    return int(image.get_width())


def caption(pygame: Any, surface: Any, text: str, x: int, y: int, color: t.Color = t.MUTED) -> int:
    """A small pixel-font label; returns its width."""
    image = pixel.text_surface(pygame, text, 2, color)
    surface.blit(image, (x, y))
    return int(image.get_width())


_ROLE_COLORS: dict[str, tuple[t.Color, t.Color]] = {
    # role: (idle outline/icon, focused fill)
    "primary": (t.ACCENT, t.ACCENT_DIM),
    "neutral": (t.MUTED, t.SURFACE_HI),
    "danger": (t.ERROR, (66, 26, 38)),
}


def button(
    pygame: Any,
    surface: Any,
    font: Any,
    rect: Any,
    label: str,
    icon: str | None,
    role: Role,
    focused: bool,
) -> None:
    """A secondary action: cut-corner button with an optional pixel icon."""
    tone, focus_fill = _ROLE_COLORS[role]
    panel(
        pygame,
        surface,
        rect,
        fill=focus_fill if focused else t.SURFACE,
        border=tone if focused else t.BORDER,
        border_width=2 if focused else 1,
        cut=8,
    )
    if focused:
        focus_ring(pygame, surface, rect, 8)
    text = font.render(label, t.TEXT if focused else t.MUTED)
    gap = 12
    icon_w = 0
    glyph = None
    if icon is not None:
        glyph = pixel.icon_surface(pygame, icon, 3, tone)
        icon_w = glyph.get_width() + gap
    left = rect.centerx - (icon_w + text.get_width()) // 2
    if glyph is not None:
        surface.blit(glyph, (left, rect.centery - glyph.get_height() // 2))
    surface.blit(text, (left + icon_w, rect.centery - text.get_height() // 2))


def tag(pygame: Any, surface: Any, font: Any, text: str, x: int, y: int, color: t.Color) -> int:
    """A small label with a pixel dot, e.g. "Playing now"; returns its width."""
    dot = pixel.icon_surface(pygame, "dot", 3, color)
    surface.blit(dot, (x, y + (font.linesize - dot.get_height()) // 2))
    label = font.render(text, color)
    surface.blit(label, (x + dot.get_width() + 8, y))
    return int(dot.get_width() + 8 + label.get_width())


_avatar_cache: dict[tuple[Path, int, int], Any] = {}


def avatar(
    pygame: Any,
    surface: Any,
    fonts: Any,
    rect: Any,
    name: str,
    picture: Path | None,
    cut: int = 14,
) -> None:
    """A user's picture clipped to a cut-corner square, or their initial on a plain tile."""
    image = None
    if picture is not None:
        key = (picture, rect.width, cut)
        if key not in _avatar_cache:
            try:
                loaded = pygame.image.load(str(picture)).convert_alpha()
                scaled = pygame.transform.smoothscale(loaded, rect.size)
                mask = pygame.Surface(rect.size, pygame.SRCALPHA)
                local = pygame.Rect(0, 0, *rect.size)
                pygame.draw.polygon(mask, (255, 255, 255, 255), cut_points(local, cut))
                scaled.blit(mask, (0, 0), special_flags=pygame.BLEND_RGBA_MIN)
                _avatar_cache[key] = scaled
            except (pygame.error, OSError):
                _avatar_cache[key] = None
        image = _avatar_cache[key]
    if image is not None:
        surface.blit(image, rect)
    else:
        panel(pygame, surface, rect, fill=t.ACCENT_DIM, border=None, cut=cut, raised=False)
        initial = fonts.display.render(name[:1].upper(), t.ACCENT)
        surface.blit(initial, initial.get_rect(center=rect.center))
    pygame.draw.polygon(surface, t.BORDER, cut_points(rect, cut), 2)
