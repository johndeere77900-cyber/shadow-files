"""Native Shadow Files production studio.

Video rendering, narration, subtitles, thumbnails and quality control all
run locally. FFmpeg is the underlying codec engine; the workflow, timing
model, edit planning and quality gates are Shadow Files' own.
"""

from shadow_platform.production.assets import AssetLibrary
from shadow_platform.production.media import probe_media
from shadow_platform.production.narration import NarrationEngine
from shadow_platform.production.quality import QualityController
from shadow_platform.production.render import VideoRenderer
from shadow_platform.production.subtitles import SubtitleEngine
from shadow_platform.production.thumbnails import ThumbnailStudio
from shadow_platform.production.timeline import Timeline, TimelineBuilder

__all__ = [
    "AssetLibrary",
    "NarrationEngine",
    "QualityController",
    "SubtitleEngine",
    "ThumbnailStudio",
    "Timeline",
    "TimelineBuilder",
    "VideoRenderer",
    "probe_media",
]
