"""Scene cards and image fitting rendered locally with Pillow."""

from __future__ import annotations

from pathlib import Path

from shadow_platform.capabilities import CapabilityRegistry
from shadow_platform.errors import PlatformError

FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
)


def _font(size: int):
    from PIL import ImageFont

    for candidate in FONT_CANDIDATES:
        if Path(candidate).is_file():
            return ImageFont.truetype(candidate, size)
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # pragma: no cover - very old Pillow
        return ImageFont.load_default()


def _wrap(draw, text: str, font, max_width: int) -> list[str]:
    words = text.split()
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if draw.textlength(candidate, font=font) <= max_width or not current:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def render_scene_card(
    output: Path,
    *,
    width: int,
    height: int,
    heading: str,
    body: str,
    index: int,
    capabilities: CapabilityRegistry,
    primary_color: str = "#0d0f14",
    secondary_color: str = "#c8a24a",
    channel_name: str = "",
) -> Path:
    """Draw a documentary-style title card for one scene."""

    capabilities.require("image.compose")
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (width, height), primary_color)
    draw = ImageDraw.Draw(image)

    accent = max(4, width // 480)
    draw.rectangle([0, 0, width, accent * 3], fill=secondary_color)
    draw.rectangle(
        [width // 12, height // 3, width // 12 + accent, height * 2 // 3],
        fill=secondary_color,
    )

    heading_font = _font(max(28, width // 18))
    body_font = _font(max(18, width // 44))
    meta_font = _font(max(14, width // 70))

    margin = width // 8
    max_text_width = width - margin * 2

    heading_lines = _wrap(draw, heading.upper(), heading_font, max_text_width)[:3]
    y = height // 4
    for line in heading_lines:
        draw.text((margin, y), line, font=heading_font, fill="#f5f2ea")
        y += int(heading_font.size * 1.2)

    y += int(height * 0.04)
    body_text = body.strip()
    if len(body_text) > 320:
        body_text = body_text[:317].rsplit(" ", 1)[0] + "…"
    for line in _wrap(draw, body_text, body_font, max_text_width)[:7]:
        draw.text((margin, y), line, font=body_font, fill="#cfcabf")
        y += int(body_font.size * 1.45)

    footer = f"SCENE {index + 1:02d}"
    if channel_name:
        footer = f"{channel_name.upper()}  ·  {footer}"
    draw.text(
        (margin, height - margin // 2),
        footer,
        font=meta_font,
        fill=secondary_color,
    )

    output.parent.mkdir(parents=True, exist_ok=True)
    image.save(output, format="PNG")
    return output


def fit_image(
    source: Path,
    output: Path,
    width: int,
    height: int,
    *,
    overlay_heading: str | None = None,
    capabilities: CapabilityRegistry,
) -> Path:
    """Cover-crop an asset to the render size, with an optional heading."""

    capabilities.require("image.compose")
    from PIL import Image, ImageDraw

    with Image.open(source) as raw:
        image = raw.convert("RGB")

    scale = max(width / image.width, height / image.height)
    resized = image.resize(
        (max(1, int(image.width * scale)), max(1, int(image.height * scale))),
        Image.LANCZOS,
    )
    left = (resized.width - width) // 2
    top = (resized.height - height) // 2
    cropped = resized.crop((left, top, left + width, top + height))

    if overlay_heading:
        draw = ImageDraw.Draw(cropped, "RGBA")
        bar_height = max(70, height // 9)
        draw.rectangle(
            [0, height - bar_height, width, height], fill=(8, 9, 12, 190)
        )
        font = _font(max(20, width // 40))
        draw.text(
            (width // 24, height - bar_height + bar_height // 3),
            overlay_heading[:80],
            font=font,
            fill="#f5f2ea",
        )

    output.parent.mkdir(parents=True, exist_ok=True)
    cropped.save(output, format="PNG")
    return output


def ensure_available(capabilities: CapabilityRegistry) -> None:
    if not capabilities.available("image.compose"):
        raise PlatformError(
            "Pillow is required to compose scene cards and thumbnails locally."
        )
