"""Local thumbnail studio with brand templates and contrast checks."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path

from shadow_platform.capabilities import CapabilityRegistry
from shadow_platform.errors import PlatformError
from shadow_platform.production.cards import _font, _wrap

THUMB_WIDTH = 1280
THUMB_HEIGHT = 720
MIN_CONTRAST = 4.5


def _hex_to_rgb(value: str) -> tuple[int, int, int]:
    value = value.strip().lstrip("#")
    if len(value) != 6:
        raise PlatformError(f"Brand colour must be a 6-digit hex value: {value!r}")
    return tuple(int(value[index:index + 2], 16) for index in (0, 2, 4))  # type: ignore[return-value]


def _luminance(rgb: tuple[int, int, int]) -> float:
    channels = []
    for channel in rgb:
        ratio = channel / 255.0
        channels.append(
            ratio / 12.92 if ratio <= 0.03928 else ((ratio + 0.055) / 1.055) ** 2.4
        )
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def contrast_ratio(foreground: tuple[int, int, int], background: tuple[int, int, int]) -> float:
    lighter = max(_luminance(foreground), _luminance(background))
    darker = min(_luminance(foreground), _luminance(background))
    return round((lighter + 0.05) / (darker + 0.05), 2)


@dataclass(frozen=True)
class Thumbnail:
    path: str
    variant: str
    width: int
    height: int
    contrast_ratio: float

    def as_dict(self) -> dict:
        return asdict(self)


class ThumbnailStudio:
    def __init__(self, capabilities: CapabilityRegistry) -> None:
        self._capabilities = capabilities

    def build(
        self,
        *,
        output_dir: str | Path,
        title: str,
        channel_name: str,
        primary_color: str,
        secondary_color: str,
        variants: tuple[str, ...] = ("bold", "split"),
    ) -> list[Thumbnail]:
        self._capabilities.require("image.compose")
        from PIL import Image, ImageDraw

        directory = Path(output_dir)
        directory.mkdir(parents=True, exist_ok=True)

        primary = _hex_to_rgb(primary_color)
        secondary = _hex_to_rgb(secondary_color)
        text_color = (245, 242, 234) if _luminance(primary) < 0.4 else (12, 13, 17)
        ratio = contrast_ratio(text_color, primary)
        if ratio < MIN_CONTRAST:
            # choose the readable alternative rather than shipping unreadable art
            alternative = (12, 13, 17) if _luminance(text_color) > 0.4 else (245, 242, 234)
            if contrast_ratio(alternative, primary) > ratio:
                text_color = alternative
                ratio = contrast_ratio(text_color, primary)

        results: list[Thumbnail] = []
        short_title = title.strip() or channel_name

        for variant in variants:
            image = Image.new("RGB", (THUMB_WIDTH, THUMB_HEIGHT), primary)
            draw = ImageDraw.Draw(image)

            if variant == "bold":
                draw.rectangle(
                    [0, 0, THUMB_WIDTH, 22], fill=secondary
                )
                title_font = _font(96)
                margin = 72
                lines = _wrap(draw, short_title.upper(), title_font, THUMB_WIDTH - margin * 2)[:3]
                y = 120
                for line in lines:
                    draw.text((margin, y), line, font=title_font, fill=text_color)
                    y += 112
                draw.text(
                    (margin, THUMB_HEIGHT - 96),
                    channel_name.upper(),
                    font=_font(30),
                    fill=secondary,
                )
            elif variant == "split":
                draw.rectangle(
                    [0, 0, THUMB_WIDTH // 3, THUMB_HEIGHT], fill=secondary
                )
                draw.text(
                    (36, THUMB_HEIGHT // 2 - 20),
                    channel_name.upper()[:14],
                    font=_font(34),
                    fill=primary,
                )
                title_font = _font(84)
                lines = _wrap(
                    draw, short_title.upper(), title_font, THUMB_WIDTH - THUMB_WIDTH // 3 - 96
                )[:4]
                y = 110
                for line in lines:
                    draw.text((THUMB_WIDTH // 3 + 48, y), line, font=title_font, fill=text_color)
                    y += 100
            else:  # grid variant
                title_font = _font(76)
                y = 80
                for line in _wrap(draw, short_title.upper(), title_font, THUMB_WIDTH - 96)[:4]:
                    draw.text((48, y), line, font=title_font, fill=text_color)
                    y += 92
                for column in range(6):
                    draw.rectangle(
                        [48 + column * 190, THUMB_HEIGHT - 40, 48 + column * 190 + 120, THUMB_HEIGHT - 20],
                        fill=secondary,
                    )

            path = directory / f"thumbnail-{variant}.png"
            image.save(path, format="PNG")
            results.append(
                Thumbnail(
                    path=str(path),
                    variant=variant,
                    width=THUMB_WIDTH,
                    height=THUMB_HEIGHT,
                    contrast_ratio=ratio,
                )
            )

        return results
