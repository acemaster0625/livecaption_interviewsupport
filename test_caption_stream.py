import unittest

from caption_stream import StableCaptions


class StableCaptionsTests(unittest.TestCase):
    def setUp(self):
        self.stream = StableCaptions(stability_seconds=0.25, include_existing=True)

    def settle(self, text, start):
        return self.stream.observe(text, start) + self.stream.observe(text, start + 0.5)

    def test_rolling_snapshot_emits_only_new_suffix(self):
        first = self.settle("Tell me about your background.", 0)
        second = self.settle("your background. What are you looking for?", 1)
        self.assertEqual(first + second, "Tell me about your background. What are you looking for?")

    def test_rolling_snapshot_with_an_internal_revision(self):
        first = self.settle("Our team is looking for someone who can write SQL.", 0)
        second = self.settle("looking for someone who could write SQL. How about you?", 1)
        self.assertEqual(first + second, "Our team is looking for someone who can write SQL. How about you?")

    def test_rolling_snapshot_captures_words_scrolled_off_before_stabilizing(self):
        self.assertEqual(self.stream.observe("Today we have two openings", 0), "")
        text = self.settle("have two openings on the team.", 0.1)
        self.assertEqual(text, "Today we have two openings on the team.")

    def test_relocated_period_does_not_swallow_new_words(self):
        first = self.settle("I work.", 0)
        second = self.settle("I work in HR.", 1)
        self.assertEqual(first, "I work.")
        self.assertEqual(second, " in HR.")

    def test_relocated_period_after_word_revision_keeps_new_words(self):
        first = self.settle("We are hiring engineering.", 0)
        second = self.settle("We are hiring engineers for the team.", 1)
        self.assertEqual(first, "We are hiring engineering.")
        self.assertEqual(second, " for the team.")

    def test_unsettled_word_is_replaced_before_delivery(self):
        self.assertEqual(self.stream.observe("We are hiri", 0), "")
        self.assertEqual(self.settle("We are hiring.", 0.1), "We are hiring.")

    def test_partial_word_already_delivered_can_be_completed_without_overlap(self):
        self.assertEqual(self.settle("The office is in Bos", 0), "The office is in Bos")
        self.assertEqual(self.stream.observe("The office is in Boston", 1), "")
        self.assertEqual(self.settle("The office is in Bo", 1.1), "")
        self.assertEqual(self.settle("The office is in Boston.", 2), "ton.")

    def test_single_partial_word_can_be_completed_without_overlap(self):
        self.assertEqual(self.settle("Inter", 0), "Inter")
        self.assertEqual(self.settle("Interview time.", 1), "view time.")

    def test_a_single_blank_with_a_polling_gap_does_not_duplicate_text(self):
        self.assertEqual(self.settle("Our next interview is tomorrow.", 0), "Our next interview is tomorrow.")
        self.assertEqual(self.stream.observe("", 0.6), "")
        self.assertEqual(self.settle("Our next interview is tomorrow.", 2.5), "")

    def test_truncated_redraw_does_not_duplicate_the_returning_suffix(self):
        self.assertEqual(self.settle("Hello. Welcome back.", 0), "Hello. Welcome back.")
        self.assertEqual(self.settle("Hello.", 1), "")
        self.assertEqual(self.settle("Hello. Welcome back. How are you?", 2), " How are you?")

    def test_sustained_clear_preserves_pending_speech_and_allows_a_repeat(self):
        self.assertEqual(self.stream.observe("Yes.", 0), "")
        self.assertEqual(self.stream.observe("", 0.1), "")
        self.assertEqual(self.stream.observe("", 1.7), "Yes.")
        self.assertEqual(self.settle("Yes.", 2), " Yes.")

    def test_repeated_word_after_completed_sentence_is_new(self):
        first = self.settle("Sure.", 0)
        second = self.settle("Sure, let's meet on Tuesday.", 1)
        self.assertEqual(first + second, "Sure. Sure, let's meet on Tuesday.")

    def test_rebaseline_skips_stale_captions_and_keeps_spacing(self):
        stream = StableCaptions(stability_seconds=0.25)
        self.assertEqual(stream.observe("Old audio.", 0), "")
        self.assertEqual(stream.observe("Old audio. Hello.", 0.1), "")
        self.assertEqual(stream.observe("Old audio. Hello.", 0.6), "Hello.")
        stream.rebaseline()
        self.assertEqual(stream.observe("Paused audio.", 1), "")
        self.assertEqual(stream.observe("Paused audio. Welcome back.", 1.1), "")
        self.assertEqual(stream.observe("Paused audio. Welcome back.", 1.6), " Welcome back.")


if __name__ == "__main__":
    unittest.main()
