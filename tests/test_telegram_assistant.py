import unittest
from unittest.mock import MagicMock

from app.telegram.assistant import TelegramAssistant
from app.telegram.conversation_memory import UpdateDeduplicator
from app.telegram.messages import IncomingMessage
from shadow_platform.ai import CloudflareAIChatClient, AIServiceError


class FakeAI:
    def __init__(self, answer="AI answer", fail=False, sources=None, actions=None, requires_confirmation=False):
        self.answer = answer
        self.fail = fail
        self.sources = sources or []
        self.actions = actions or []
        self.requires_confirmation = requires_confirmation
        self.calls = []

    def chat(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise AIServiceError("service timeout")
        from shadow_platform.ai import AIChatResponse, AIChatSource, AIChatAction

        return AIChatResponse(
            ok=True,
            answer=self.answer,
            sources=[AIChatSource(identifier=s.get("id", ""), title=s.get("title", "")) for s in self.sources],
            conversation_id=kwargs["conversation_id"],
            actions=[AIChatAction(name=a["name"], description=a.get("desc", ""), requires_confirmation=a.get("rc", True)) for a in self.actions],
            requires_confirmation=self.requires_confirmation,
        )


class TelegramAssistantTests(unittest.TestCase):
    def _msg(self, text="hello", chat="123", user="123", mid="1"):
        return IncomingMessage(message_id=mid, chat_id=chat, user_id=user, text=text, timestamp="2026-01-01T00:00:00+00:00")

    def test_start(self):
        assistant = TelegramAssistant(authorized_chat_id="123")
        resp = assistant.handle_message(self._msg("/start"))
        self.assertEqual(len(resp.messages), 1)
        self.assertIn("ready", resp.messages[0].text.lower())

    def test_help(self):
        assistant = TelegramAssistant(authorized_chat_id="123")
        resp = assistant.handle_message(self._msg("/help"))
        self.assertIn("Available commands", resp.messages[0].text)

    def test_ordinary_text_uses_ai(self):
        ai = FakeAI(answer="Here is the answer.")
        assistant = TelegramAssistant(ai_client=ai, authorized_chat_id="123")
        resp = assistant.handle_message(self._msg("What is status?"))
        self.assertTrue(resp.used_ai)
        self.assertFalse(resp.failed)
        self.assertIn("Here is the answer.", resp.messages[0].text)
        self.assertEqual(len(ai.calls), 1)

    def test_unauthorized_chat_rejected(self):
        ai = FakeAI()
        assistant = TelegramAssistant(ai_client=ai, authorized_chat_id="123")
        resp = assistant.handle_message(self._msg("hi", chat="999", user="999"))
        self.assertFalse(resp.used_ai)
        self.assertIn("not authorized", resp.messages[0].text.lower())
        self.assertEqual(len(ai.calls), 0)

    def test_ai_failure_fallback(self):
        ai = FakeAI(fail=True)
        assistant = TelegramAssistant(ai_client=ai, authorized_chat_id="123")
        resp = assistant.handle_message(self._msg("hi"))
        self.assertTrue(resp.failed)
        self.assertIn("timed out", resp.messages[0].text.lower())

    def test_conversation_isolation(self):
        ai = FakeAI(answer="ok")
        assistant = TelegramAssistant(ai_client=ai, authorized_chat_id="")
        # chat A
        assistant.handle_message(self._msg("hello A", chat="1", user="1", mid="1"))
        # chat B
        assistant.handle_message(self._msg("hello B", chat="2", user="2", mid="2"))
        # Ensure memory stores separately
        mem_a = assistant.memory.get("1", "1")
        mem_b = assistant.memory.get("2", "2")
        self.assertEqual(len(mem_a), 2)
        self.assertEqual(len(mem_b), 2)
        self.assertIn("hello A", mem_a[0].content)
        self.assertIn("hello B", mem_b[0].content)

    def test_duplicate_update_id(self):
        assistant = TelegramAssistant(authorized_chat_id="123")
        dedup = UpdateDeduplicator()
        assistant.update_dedup = dedup
        r1 = assistant.handle_message(self._msg("hi"), update_id=42)
        r2 = assistant.handle_message(self._msg("hi"), update_id=42)
        self.assertEqual(len(r1.messages), 1)
        self.assertEqual(len(r2.messages), 0)

    def test_message_splitting(self):
        long_text = "x" * 5000
        assistant = TelegramAssistant(authorized_chat_id="123")
        chunks = assistant._split(long_text, limit=100)
        self.assertTrue(all(len(c) <= 100 for c in chunks))
        self.assertEqual("".join(chunks), long_text)

    def test_publishing_preparation_no_execution(self):
        assistant = TelegramAssistant(authorized_chat_id="123")
        resp = assistant.prepare_publishing_review(
            message=self._msg("prep"),
            channel="shadow-files",
            package_id="PKG-12345678",
            action="review",
        )
        self.assertIn("No publication was performed", resp.messages[0].text)

    def test_sources_appended(self):
        ai = FakeAI(answer="Answer.", sources=[{"id": "doc-1", "title": "Doc Title"}])
        assistant = TelegramAssistant(ai_client=ai, authorized_chat_id="123")
        resp = assistant.handle_message(self._msg("hi"))
        self.assertIn("Sources:", resp.messages[0].text)
        self.assertIn("Doc Title", resp.messages[0].text)

    def test_empty_ai_answer_fallback(self):
        ai = FakeAI(answer="   ")
        assistant = TelegramAssistant(ai_client=ai, authorized_chat_id="123")
        resp = assistant.handle_message(self._msg("hi"))
        self.assertIn("could not generate", resp.messages[0].text.lower())

    def test_no_ai_configured(self):
        assistant = TelegramAssistant(ai_client=None, authorized_chat_id="123")
        resp = assistant.handle_message(self._msg("hi"))
        self.assertTrue(resp.failed)
        self.assertIn("not configured", resp.messages[0].text.lower())


if __name__ == "__main__":
    unittest.main()
