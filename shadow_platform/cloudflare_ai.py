"""Compatibility alias module."""

from shadow_platform.ai import *  # noqa: F401,F403
from shadow_platform.ai import CloudflareAIChatClient

CloudflareAIClient = CloudflareAIChatClient
AIChatClient = CloudflareAIChatClient
AIServiceClient = CloudflareAIChatClient
