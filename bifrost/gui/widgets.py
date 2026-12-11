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


def panel(
    pygame: Any,
    surface: Any,
    rect: Any,
    fill: t.Color = t.SURFACE,
    border: t.Color | None = t.BORDER,
    border_width: int = 1,
    cut: int = t.CUT,
) -> None:
    """A cut-corner box."""
    points = cut_points(rect, cut)
    pygame.draw.polygon(surface, fill, points)
    if border is not None:
        pygame.draw.polygon(surface, border, points, border_width)


def focus_ring(pygame: Any, surface: Any, rect: Any, cut: int = t.CUT) -> None:
    """The mark of the focused element: a bright outline and a soft step of glow."""
    glow = rect.inflate(10, 10)
    pygame.draw.polygon(surface, t.ACCENT_DIM, cut_points(glow, cut + 4), 3)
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
        panel(pygame, surface, rect, fill=t.ACCENT_DIM, border=None, cut=cut)
        initial = fonts.display.render(name[:1].upper(), t.ACCENT)
        surface.blit(initial, initial.get_rect(center=rect.center))
    pygame.draw.polygon(surface, t.BORDER, cut_points(rect, cut), 2)
