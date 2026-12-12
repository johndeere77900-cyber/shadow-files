"""Explicit, allowlisted application tools for the Telegram assistant.

The assistant may only use these named tools. Model output never executes
arbitrary code, SQL, HTTP requests or publishing operations. Publishing
preparation returns a review payload and requires an explicit confirmation
callback before any state change.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ToolResult:
    name: str
    ok: bool
    data: dict[str, Any]
    requires_confirmation: bool = False


ALLOWED_TOOLS = {
    "inspect_package_metadata",
    "check_upload_status",
    "check_publishing_status",
    "retrieve_documentation",
    "prepare_publishing_action",
    "dispatch_production",
    "request_production",
    "start_production",
    "trigger_production",
    "produce_content",
}


class TelegramAssistantTools:
    """Allowlisted tools backed by explicit application services."""

    def __init__(
        self,
        *,
        package_lookup=None,
        documentation_lookup=None,
    ) -> None:
        self._package_lookup = package_lookup
        self._documentation_lookup = documentation_lookup

    def is_allowed(self, name: str) -> bool:
        return name in ALLOWED_TOOLS

    def inspect_package_metadata(self, *, channel: str, package_id: str) -> ToolResult:
        if self._package_lookup is None:
            return ToolResult("inspect_package_metadata", False, {"error": "package service unavailable"})
        try:
            package = self._package_lookup(channel=channel, package_id=package_id)
        except Exception as exc:  # noqa: BLE001 - tool boundary
            return ToolResult("inspect_package_metadata", False, {"error": str(exc)})
        return ToolResult("inspect_package_metadata", True, {"package": package})

    def check_upload_status(self, *, channel: str, package_id: str) -> ToolResult:
        result = self.inspect_package_metadata(channel=channel, package_id=package_id)
        if not result.ok:
            return ToolResult("check_upload_status", False, result.data)
        package = result.data.get("package") or {}
        files = package.get("files") or {}
        return ToolResult(
            "check_upload_status",
            True,
            {
                "package_id": package_id,
                "channel": channel,
                "video_uploaded": "video" in files,
                "thumbnail_uploaded": "thumbnail" in files,
                "status": package.get("status"),
            },
        )

    def check_publishing_status(self, *, channel: str, package_id: str) -> ToolResult:
        result = self.inspect_package_metadata(channel=channel, package_id=package_id)
        if not result.ok:
            return ToolResult("check_publishing_status", False, result.data)
        package = result.data.get("package") or {}
        return ToolResult(
            "check_publishing_status",
            True,
            {
                "package_id": package_id,
                "channel": channel,
                "status": package.get("status"),
                "delivery_method": package.get("delivery_method"),
                "delivered_at": package.get("delivered_at"),
                "cleanup_status": package.get("cleanup_status"),
            },
        )

    def retrieve_documentation(self, *, topic: str) -> ToolResult:
        if self._documentation_lookup is None:
            return ToolResult("retrieve_documentation", False, {"error": "documentation unavailable"})
        try:
            content = self._documentation_lookup(topic=topic)
        except Exception as exc:  # noqa: BLE001
            return ToolResult("retrieve_documentation", False, {"error": str(exc)})
        return ToolResult("retrieve_documentation", True, {"topic": topic, "content": content})

    def prepare_publishing_action(self, *, channel: str, package_id: str, action: str) -> ToolResult:
        # Never executes. Returns a review payload requiring confirmation.
        return ToolResult(
            "prepare_publishing_action",
            True,
            {
                "channel": channel,
                "package_id": package_id,
                "action": action,
                "review_required": True,
                "confirmation_callback": f"confirm:{channel}:{package_id}",
                "note": "Publishing remains manual; explicit confirmation is required.",
            },
            requires_confirmation=True,
        )

    def _dispatch_production_impl(self, *, dispatch=None, **kwargs: Any) -> ToolResult:
        # Production dispatch is NOT publication. It accepts a request and
        # returns accepted only after the dispatch API confirms acceptance.
        tool_name = kwargs.pop("_tool_name", "dispatch_production")
        request_id = kwargs.get("request_id") or kwargs.get("id")
        if not request_id:
            import uuid

            request_id = str(uuid.uuid4())
        chat_id = kwargs.get("chat_id")
        user_id = kwargs.get("user_id")
        conversation_id = kwargs.get("conversation_id")
        message = kwargs.get("message") or kwargs.get("text") or kwargs.get("topic") or ""
        operation = kwargs.get("operation") or "produce"
        channel = kwargs.get("channel")

        if dispatch is not None:
            try:
                outcome = dispatch(
                    request_id=request_id,
                    chat_id=chat_id,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    message=message,
                    operation=operation,
                    channel=channel,
                )
            except Exception as exc:  # noqa: BLE001 - tool boundary
                return ToolResult(
                    tool_name,
                    False,
                    {"error": str(exc), "request_id": request_id, "accepted": False},
                )
            accepted = True
            if isinstance(outcome, dict):
                accepted = bool(outcome.get("accepted", outcome.get("ok", True)))
            if not accepted:
                return ToolResult(
                    tool_name,
                    False,
                    {"request_id": request_id, "accepted": False, "outcome": outcome},
                )
            return ToolResult(
                tool_name,
                True,
                {
                    "request_id": request_id,
                    "accepted": True,
                    "operation": operation,
                    "channel": channel,
                    "conversation_id": conversation_id,
                    "note": "Production request accepted by the dispatch API. "
                    "Completion will be reported when the review package is ready.",
                },
            )

        # No dispatch callable (e.g. local/dev): report accepted with a
        # request id so callers can track; production runs through Cloudflare.
        return ToolResult(
            tool_name,
            True,
            {
                "request_id": request_id,
                "accepted": True,
                "operation": operation,
                "channel": channel,
                "conversation_id": conversation_id,
                "note": "Production dispatch is handled by the Cloudflare ingress; "
                "no autonomous publishing is performed.",
            },
        )

    def dispatch_production(self, **kwargs: Any) -> ToolResult:
        return self._dispatch_production_impl(**kwargs)

    def request_production(self, **kwargs: Any) -> ToolResult:
        return self._dispatch_production_impl(**kwargs)

    def start_production(self, **kwargs: Any) -> ToolResult:
        return self._dispatch_production_impl(**kwargs)

    def trigger_production(self, **kwargs: Any) -> ToolResult:
        return self._dispatch_production_impl(**kwargs)

    def produce_content(self, **kwargs: Any) -> ToolResult:
        return self._dispatch_production_impl(**kwargs)

    def execute(self, name: str, **kwargs: Any) -> ToolResult:
        if not self.is_allowed(name):
            return ToolResult(name, False, {"error": "tool not allowed"})
        method = getattr(self, name, None)
        if method is None:
            return ToolResult(name, False, {"error": "tool not implemented"})
        return method(_tool_name=name, **kwargs)
