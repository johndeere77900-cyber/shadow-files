import io
import json
import unittest
from unittest.mock import patch

from shadow_platform.ai import (
    AIChatSettings,
    CloudflareAIChatClient,
    AIServiceError,
)


class FakeResponse:
    def __init__(self, payload, status=200):
        self._data = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self, *args, **kwargs):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class AIServiceClientTests(unittest.TestCase):
    def setUp(self):
        self.settings = AIChatSettings(
            endpoint="https://example.test",
            secret="secret",
            timeout=5.0,
        )
        self.client = CloudflareAIChatClient(self.settings)

    def test_chat_parses_success(self):
        payload = {
            "ok": True,
            "answer": "Hello",
            "sources": [{"id": "doc-1", "title": "Doc"}],
            "conversation_id": "conv-1",
            "actions": [{"name": "prepare_publish", "description": "prep", "requires_confirmation": True}],
            "requires_confirmation": True,
        }

        def fake_urlopen(request, timeout=None):
            return FakeResponse(payload)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            response = self.client.chat(
                conversation_id="conv-1",
                message="hi",
                history=[{"role": "user", "content": "earlier"}],
                metadata={"update_id": 1},
            )
        self.assertTrue(response.ok)
        self.assertEqual(response.answer, "Hello")
        self.assertEqual(response.conversation_id, "conv-1")
        self.assertEqual(len(response.sources), 1)
        self.assertEqual(response.sources[0].identifier, "doc-1")
        self.assertTrue(response.requires_confirmation)
        self.assertEqual(len(response.actions), 1)

    def test_unauthorized_rejected(self):
        import urllib.error

        def fake_urlopen(request, timeout=None):
            raise urllib.error.HTTPError(
                url="https://example.test/v1/ai/chat",
                code=401,
                msg="unauthorized",
                hdrs=None,
                fp=io.BytesIO(b'{"ok":false,"error":"bad"}'),
            )

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(AIServiceError) as ctx:
                self.client.chat(conversation_id="conv-1", message="hi")
        self.assertIn("unauthorized", str(ctx.exception).lower())

    def test_rate_limit(self):
        import urllib.error

        def fake_urlopen(request, timeout=None):
            raise urllib.error.HTTPError(
                url="https://example.test/v1/ai/chat",
                code=429,
                msg="rate",
                hdrs=None,
                fp=io.BytesIO(b'{"ok":false,"error":"rate"}'),
            )

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(AIServiceError) as ctx:
                self.client.chat(conversation_id="conv-1", message="hi")
        self.assertIn("rate limit", str(ctx.exception).lower())

    def test_bounded_history(self):
        settings = AIChatSettings(endpoint="https://example.test", secret="secret", max_history_turns=2)
        client = CloudflareAIChatClient(settings)
        captured = {}

        def fake_urlopen(request, timeout=None):
            captured["body"] = json.loads(request.data.decode("utf-8"))
            return FakeResponse({"ok": True, "answer": "ok", "conversation_id": "c"})

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            client.chat(
                conversation_id="c",
                message="now",
                history=[
                    {"role": "user", "content": "a"},
                    {"role": "assistant", "content": "b"},
                    {"role": "user", "content": "c"},
                    {"role": "assistant", "content": "d"},
                ],
            )
        self.assertEqual(len(captured["body"]["history"]), 2)
        self.assertEqual(captured["body"]["history"][0]["content"], "c")

    def test_invalid_json_raises(self):
        class BadResponse(FakeResponse):
            def read(self, *args, **kwargs):
                return b"not-json"

        def fake_urlopen(request, timeout=None):
            return BadResponse({})

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(AIServiceError):
                self.client.chat(conversation_id="c", message="hi")


if __name__ == "__main__":
    unittest.main()
