import unittest

from shadow_platform.channel_routing import (
    CLARIFICATION_TEXT,
    channel_display_name,
    explicit_channel,
    resolve_channel_intent,
)


class ChannelRoutingTests(unittest.TestCase):
    def test_general_channel_phrases(self):
        for text in (
            "Make a video for Shadow Files.",
            "I want a video for Shadow Files.",
            "Create a new Shadow Files video.",
            "Make a video for my main channel.",
            "Make a video for the general channel.",
        ):
            with self.subTest(text=text):
                self.assertEqual(
                    resolve_channel_intent(text).slug, "shadow-files"
                )

    def test_football_channel_phrases(self):
        for text in (
            "Make a video for football.",
            "Create a football video.",
            "Make a video for Shadow Files Football.",
            "I want a video for the football channel.",
            "Make a video for Football Odessa.",
            "Make a soccer video.",
        ):
            with self.subTest(text=text):
                self.assertEqual(resolve_channel_intent(text).slug, "football")

    def test_explicit_channel_beats_a_topic_mention(self):
        intent = resolve_channel_intent(
            "Make a video for Shadow Files about the history of football."
        )
        self.assertEqual(intent.slug, "shadow-files")
        self.assertEqual(intent.reason, "explicit")

    def test_a_topic_alone_is_not_a_channel_choice(self):
        self.assertIsNone(
            resolve_channel_intent("Make a video about football tactics.").slug
        )
        self.assertEqual(resolve_channel_intent("Make a video about football.").reason, "none")

    def test_remembered_channel_is_reused_when_text_is_silent(self):
        intent = resolve_channel_intent(
            "Now make a video about the latest transfer news.",
            remembered="football",
        )
        self.assertEqual(intent.slug, "football")
        self.assertEqual(intent.reason, "remembered")

    def test_explicit_choice_overrides_memory(self):
        intent = resolve_channel_intent(
            "Make a video for Shadow Files about a cold case.",
            remembered="football",
        )
        self.assertEqual(intent.slug, "shadow-files")

    def test_explicit_channel_ignores_memory(self):
        self.assertIsNone(explicit_channel("make a video about a cold case"))
        self.assertEqual(explicit_channel("make a video for football"), "football")

    def test_display_names(self):
        self.assertEqual(channel_display_name("shadow-files"), "Shadow Files")
        self.assertEqual(channel_display_name("football"), "Shadow Files Football")
        self.assertIn("Shadow Files Football", CLARIFICATION_TEXT)


if __name__ == "__main__":
    unittest.main()
