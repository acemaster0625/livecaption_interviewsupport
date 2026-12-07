"""Turn overlapping Live Captions snapshots into stable text additions."""

from dataclasses import dataclass
from difflib import SequenceMatcher
import re
import unicodedata


_UNSPACED_LETTERS = (
    r"\u3005\u3007\u3041-\u309f\u30a0-\u30ff\uff66-\uff9f"
    r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
    r"\U00020000-\U0002ee5f\U0002f800-\U0002fa1f\U00030000-\U000323af"
)
_CJK_PUNCTUATION = "、。！？；：（）「」『』【】《》〈〉"
_UNSPACED = re.compile(rf"[{_UNSPACED_LETTERS}{_CJK_PUNCTUATION}]")
_SPACED_LETTER = rf"(?:(?![{_UNSPACED_LETTERS}])\w)"
_TOKEN = re.compile(
    rf"[{_UNSPACED_LETTERS}]|{_SPACED_LETTER}+(?:[’'\-]{_SPACED_LETTER}+)*|[^\w\s]"
)
_OPENING_PUNCTUATION = frozenset("¿¡([{‘“\"«（「『【《〈")
_SENTENCE_END = frozenset(".!?…。！？")
_MAX_CHARACTERS = 4096
_MAX_TOKENS = 256
_CLEAR_SECONDS = 1.5


def _is_word(text: str) -> bool:
    return text[0].isalnum() or text[0] == "_"


@dataclass
class _ObservedToken:
    text: str
    separated: bool
    first_seen: float
    delivered_prefix: str = ""

    @property
    def match_key(self) -> str:
        return self.text.casefold().replace("’", "'")

    def retain_observation(self, previous: "_ObservedToken") -> None:
        self.first_seen = previous.first_seen
        self.delivered_prefix = previous.delivered_prefix


class StableCaptions:
    """Track a bounded caption window and emit text once it settles."""

    def __init__(self, stability_seconds: float = 0.65, *, include_existing: bool = False) -> None:
        self._stability_seconds = stability_seconds
        self._include_existing = include_existing
        self.reset()

    def reset(self) -> None:
        """Forget the current window and start again at the next snapshot."""
        self.rebaseline()
        self._skip_baseline = not self._include_existing
        self._last_delivered = ""

    def rebaseline(self) -> None:
        """Skip the next snapshot, keeping the previous transcript's spacing."""
        self._tokens: list[_ObservedToken] = []
        self._accounted = 0
        self._skip_baseline = True
        self._blank_since: float | None = None

    def observe(self, text: str, now: float) -> str:
        """Return new stable text using monotonic time supplied by the caller."""
        tokens = self._tokenize(text, now)
        if self._skip_baseline:
            self._skip_baseline = False
            self._tokens = tokens
            self._accounted = len(tokens)
            return ""

        # A blank UI element can be transient during a caption refresh.
        if not tokens:
            if self._blank_since is None:
                self._blank_since = now
            elif now - self._blank_since >= max(_CLEAR_SECONDS, self._stability_seconds):
                settled = self._take_stable_text(now)
                self._tokens = []
                self._accounted = 0
                return settled
            return ""

        self._blank_since = None
        # A redraw can briefly show just the start of an accounted snapshot.
        # Keep its delivered suffix as the overlap anchor if it reappears.
        if len(tokens) < self._accounted and all(
            old.match_key == new.match_key for old, new in zip(self._tokens, tokens)
        ):
            del self._tokens[self._accounted:]
            return ""

        self._accounted, rolled_off = self._align(tokens)
        self._tokens = tokens
        return rolled_off + self._take_stable_text(now)

    @staticmethod
    def _tokenize(text: str, now: float) -> list[_ObservedToken]:
        if len(text) > _MAX_CHARACTERS:
            tail = text[-_MAX_CHARACTERS:]
            _, separator, remainder = tail.partition(" ")
            text = remainder if separator else tail

        text = unicodedata.normalize("NFC", text)
        tokens = []
        previous_end = 0
        for match in _TOKEN.finditer(text):
            tokens.append(_ObservedToken(match.group(), match.start() > previous_end, now))
            previous_end = match.end()

        return tokens[-_MAX_TOKENS:]

    def _align(self, tokens: list[_ObservedToken]) -> tuple[int, str]:
        previous_keys = [token.match_key for token in self._tokens]
        current_keys = [token.match_key for token in tokens]
        if previous_keys == current_keys:
            for old, new in zip(self._tokens, tokens):
                new.retain_observation(old)
            return self._accounted, ""

        shared_words = {word for word in previous_keys if _is_word(word)}.intersection(current_keys)
        if not shared_words:
            return self._accounted_after_full_replacement(previous_keys, tokens), ""

        # Prefer the known end of the previous window. A generic sequence
        # match can instead choose an older occurrence of a repeated phrase.
        overlap = self._rolling_overlap(previous_keys, current_keys)
        if overlap:
            return self._align_overlap(tokens, len(previous_keys), overlap)

        # A recognizer often moves the period when it extends a sentence.
        # Matching that mark at its new position would swallow the added words.
        word_end = 1 + max(index for index, key in enumerate(previous_keys) if _is_word(key))
        previous_complete = self._accounted == len(previous_keys) and not _SENTENCE_END.isdisjoint(
            previous_keys[word_end:]
        )
        previous_words = previous_keys[:word_end]
        if word_end < len(previous_keys):
            overlap = self._rolling_overlap(previous_words, current_keys)
            repeated_word = (
                previous_complete
                and sum(map(_is_word, current_keys[:overlap])) == 1
                and any(map(_is_word, current_keys[overlap:]))
            )
            if overlap and not repeated_word:
                return self._align_overlap(tokens, word_end, overlap)

        matcher = SequenceMatcher(None, previous_words, current_keys, autojunk=False)
        match_start = self._revision_start(previous_words, current_keys, matcher, previous_complete)
        if match_start is None:
            return 0, ""

        rolled_off = self._take_text(match_start) if self._accounted < match_start else ""
        if match_start:
            matcher.set_seq1(previous_words[match_start:])

        previous_accounted = min(self._accounted, word_end)
        accounted = 0
        for operation, old_start, old_end, new_start, new_end in matcher.get_opcodes():
            old_start += match_start
            old_end += match_start
            if operation == "equal":
                for offset in range(new_end - new_start):
                    tokens[new_start + offset].retain_observation(self._tokens[old_start + offset])

            if (
                operation == "replace"
                and old_start == word_end - 1
                and old_end == word_end
                and self._carry_delivered_prefix(self._tokens[old_start], tokens[new_start])
            ):
                accounted = new_start
                continue

            if operation == "replace" and old_start < previous_accounted <= old_end:
                removed = previous_keys[old_start:previous_accounted]
                replacement = current_keys[new_start:new_end]
                accounted = new_start + self._accounted_replacement_length(removed, replacement)
                continue

            if old_end <= previous_accounted and old_start < previous_accounted:
                accounted = new_end
            elif old_start < previous_accounted:
                accounted = min(new_end, new_start + previous_accounted - old_start)

        return self._skip_revised_punctuation(tokens, accounted, word_end), rolled_off

    def _align_overlap(
        self, tokens: list[_ObservedToken], previous_end: int, overlap: int
    ) -> tuple[int, str]:
        old_start = previous_end - overlap
        for offset in range(overlap):
            tokens[offset].retain_observation(self._tokens[old_start + offset])

        rolled_off = ""
        # A multiword match confirms the previous prefix is leaving the display.
        if self._accounted < old_start and sum(_is_word(token.text) for token in tokens[:overlap]) >= 2:
            rolled_off = self._take_text(old_start)
        accounted = max(0, min(previous_end, self._accounted) - old_start)
        return self._skip_revised_punctuation(tokens, accounted, previous_end), rolled_off

    def _skip_revised_punctuation(
        self, tokens: list[_ObservedToken], accounted: int, previous_end: int
    ) -> int:
        if self._accounted > previous_end:
            while accounted < len(tokens):
                text = tokens[accounted].text
                if _is_word(text) or text in _OPENING_PUNCTUATION:
                    break
                accounted += 1
        return accounted

    @staticmethod
    def _rolling_overlap(previous: list[str], current: list[str]) -> int:
        for length in range(min(len(previous), len(current)), 0, -1):
            prefix = current[:length]
            if previous[-length:] == prefix and any(map(_is_word, prefix)):
                return length
        return 0

    @staticmethod
    def _revision_start(
        previous: list[str], current: list[str], matcher: SequenceMatcher, previous_complete: bool
    ) -> int | None:
        first_previous_word = next(index for index, key in enumerate(previous) if _is_word(key))
        first_current_word = next(index for index, key in enumerate(current) if _is_word(key))
        previous_tail = len(previous) - 1
        scroll_start = None

        for block in matcher.get_matching_blocks():
            matched_words = sum(map(_is_word, previous[block.a:block.a + block.size]))
            leading_offset = first_previous_word - block.a
            matches_both_starts = (
                0 <= leading_offset < block.size
                and block.b + leading_offset == first_current_word
            )
            if matches_both_starts and (not previous_complete or matched_words >= 2):
                return 0

            # Establish scroll overlap near the new start and through the old
            # tail, allowing corrections between the two matching positions.
            if scroll_start is None and block.b <= first_current_word + 2 and matched_words >= 2:
                scroll_start = max(0, block.a - block.b)
            matches_old_end = block.a <= previous_tail < block.a + block.size
            if scroll_start is not None and matches_old_end and abs(block.a - block.b - scroll_start) <= 2:
                return scroll_start
        return None

    @staticmethod
    def _accounted_replacement_length(removed: list[str], replacement: list[str]) -> int:
        remaining_words = sum(_is_word(token) for token in removed)
        for index, token in enumerate(replacement):
            if _is_word(token):
                if not remaining_words:
                    return index
                remaining_words -= 1
        return len(replacement)

    def _carry_delivered_prefix(self, previous: _ObservedToken, current: _ObservedToken) -> bool:
        prefix = previous.delivered_prefix
        common_length = min(len(prefix), len(current.text))
        if (
            prefix
            and prefix == self._last_delivered
            and not _UNSPACED.fullmatch(prefix)
            and _is_word(current.text)
            and current.text[:common_length].casefold() == prefix[:common_length].casefold()
        ):
            current.delivered_prefix = prefix
            return True
        return False

    def _accounted_after_full_replacement(self, previous: list[str], current: list[_ObservedToken]) -> int:
        # A partial word may grow before the next word appears. With no overlap,
        # the rest of a completely different window is treated as fresh speech.
        if len(previous) == 1 and _is_word(previous[0]):
            old_word = previous[0]
            for index, token in enumerate(current):
                if _is_word(token.text):
                    if self._carry_delivered_prefix(self._tokens[0], token):
                        return index
                    if self._accounted and len(old_word) >= 2 and token.match_key.startswith(old_word):
                        return index + 1
                    break
        return 0

    def _take_stable_text(self, now: float) -> str:
        end = self._accounted
        while end < len(self._tokens) and now - self._tokens[end].first_seen >= self._stability_seconds:
            end += 1
        return self._take_text(end)

    def _take_text(self, end: int) -> str:
        pieces = []
        for index in range(self._accounted, end):
            token = self._tokens[index]
            if token.delivered_prefix:
                suffix = token.text[len(token.delivered_prefix):]
                if suffix:
                    pieces.append(suffix)
                    token.delivered_prefix = self._last_delivered = token.text
                continue

            is_word = _is_word(token.text)
            if not self._last_delivered and not is_word and token.text not in _OPENING_PUNCTUATION:
                continue

            previous_unspaced = bool(_UNSPACED.fullmatch(self._last_delivered))
            current_unspaced = bool(_UNSPACED.fullmatch(token.text))
            separated = token.separated and not (previous_unspaced and current_unspaced)
            starts_shifted_word = (
                index == 0
                and is_word
                and not (previous_unspaced or current_unspaced)
                and self._last_delivered not in _OPENING_PUNCTUATION
            )
            if self._last_delivered and (separated or starts_shifted_word):
                pieces.append(" ")

            pieces.append(token.text)
            token.delivered_prefix = self._last_delivered = token.text

        self._accounted = end
        return "".join(pieces)
