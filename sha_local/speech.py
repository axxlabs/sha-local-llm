# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Speech, with the servers of the Audio Model: what a person said becomes text (`transcribe`, whisper.cpp), and an
answer becomes sound (`say`, Piper) in the voice of its own language (`voice_of`). The sound is only ever in memory:
nothing here writes it, and nothing logs a word of it."""

from __future__ import annotations

import asyncio
import functools
import io
import logging
import re
import time
import wave
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field

import httpx
import mistune
from py3langid.langid import MODEL_FILE, LanguageIdentifier

from .markers import SCREEN
from .models import HEARD_LANGUAGES, SPEECH_TO_TEXT_URL, TEXT_TO_SPEECH_URL, VOICES

log = logging.getLogger("sha.speech")

RATE = 16_000  # samples a second of what a device sends: 16-bit, one channel
CHUNK = RATE  # bytes of one `audio` message: half a second
MOST = 60  # chunks of one utterance: 30 seconds, one window of the model
PASS_EVERY = 1.0  # seconds of new sound before the utterance is transcribed again
UNHEARD = 8.0  # seconds with no word at all before the utterance ends with nothing
STALLED = 3.0  # seconds with no sound from the device before the utterance is dropped: no sound comes
SILENCE = (1.0, 5.0, 2.0)  # seconds with no new word that end an utterance: least, most, and when none is given
FEWEST_WORDS = 4  # words below which the language of a text is not detected
SURE = 0.7  # the least probability at which a detected language that has no voice is believed
ENGLISH = "en"
HEAR_ANY = "auto"
SENTENCE = 300  # characters of one piece of speech, at most
ANSWERS = 120  # seconds one call of a server may take
REPLY_BUTTON_ADDRESS = "#reply"


def wav(pcm: bytes) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return out.getvalue()


def silence_of(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not SILENCE[0] <= value <= SILENCE[1]:
        return SILENCE[2]
    return float(value)


class _Plain(mistune.HTMLRenderer):
    """An answer as it is said: the words, with no mark, no address, no table and no code."""

    def text(self, text: str) -> str:
        return text

    def emphasis(self, text: str) -> str:
        return text

    def strong(self, text: str) -> str:
        return text

    def codespan(self, text: str) -> str:
        return text

    def link(self, text: str, url: str, title=None) -> str:
        return "" if url.startswith(REPLY_BUTTON_ADDRESS) else text

    def image(self, text: str, url: str, title=None) -> str:
        return ""

    def linebreak(self) -> str:
        return " "

    def softbreak(self) -> str:
        return " "

    def inline_html(self, html: str) -> str:
        return ""

    def paragraph(self, text: str) -> str:
        return text + "\n"

    def heading(self, text: str, level: int, **attrs) -> str:
        return text + ".\n"

    def block_text(self, text: str) -> str:
        return text

    def block_code(self, code: str, info=None) -> str:
        return ""

    def block_quote(self, text: str) -> str:
        return text

    def block_html(self, html: str) -> str:
        return ""

    def thematic_break(self) -> str:
        return ""

    def list(self, text: str, ordered: bool, **attrs) -> str:
        return text

    def list_item(self, text: str) -> str:
        return text.strip() + "\n"


_plain = mistune.create_markdown(renderer=_Plain(escape=False), plugins=["strikethrough", "table"])
_plain.renderer.register("table", lambda renderer, text: "")
_SCREEN = re.compile(rf"[ \t]*<\s*{SCREEN}\s*>(.*?)(?:<\s*/\s*{SCREEN}\s*>[ \t]*|\Z)", re.S | re.I)
_SCREEN_END = re.compile(rf"<\s*/\s*{SCREEN}\s*>", re.I)
_URL = re.compile(r"https?://\S+")
_PICTURE = re.compile(
    "\\s*[\u200d\u20e3\u2190-\u21ff\u2300-\u23ff\u25a0-\u27bf\u2b00-\u2bff\ufe00-\ufe0f\U0001f000-\U0001faff\U000e0020-\U000e007f]+"
)
_DOT = re.compile(r"\s+[·•]\s+")
_END = re.compile(r"(?<=[.!?…:;])\s+")
_PAUSE = re.compile(r"(?<=,)\s+")


def parts(answer: str) -> tuple[str, str]:
    """An answer of a voice topic as its voice part and its text part. The text part is what is inside the screen
    tags, the blocks joined in order, an unclosed one to the end. The voice part is all the rest, in order, with its
    line breaks; a closing tag alone is dropped. No tag: all of it is the voice part."""
    shown = "\n\n".join(block.strip() for block in _SCREEN.findall(answer) if block.strip())
    say = re.sub(r"[ \t]+\n", "\n", _SCREEN_END.sub("", _SCREEN.sub(" ", answer)))
    return re.sub(r"\n{3,}", "\n\n", say).strip(), shown


def stored(answer: str) -> dict:
    """What the chat item of an answer of a voice topic has: `say`, the voice part, and `text`, the voice part, an
    empty line and the text part, for all that reads an item as one text."""
    say, shown = parts(answer)
    return {"say": say, "text": "\n\n".join(filter(None, [say, shown]))}


def sentences(text: str) -> list[str]:
    """The pieces of an answer to say, in order: its sentences without Markdown, addresses and pictures (an emoji,
    an arrow, a shape: the voices say their names), a dot between two parts as a comma, a long one cut at a comma,
    then at a space."""
    out: list[str] = []
    for line in _DOT.sub(", ", _PICTURE.sub("", _URL.sub("", str(_plain(text))))).splitlines():
        for sentence in _END.split(" ".join(line.split())):
            piece = ""
            for part in _PAUSE.split(sentence) if len(sentence) > SENTENCE else [sentence]:
                for word in [part] if len(part) <= SENTENCE else part.split(" "):
                    if piece and len(piece) + 1 + len(word) > SENTENCE:
                        out.append(piece)
                        piece = ""
                    piece = f"{piece} {word}".strip()
            if any(c.isalnum() for c in piece):
                out.append(piece)
    return out


def words_of(text: str) -> int:
    """The words of a text: its pieces between spaces that have a letter. A number, an emoji and a mark are none."""
    return sum(any(c.isalpha() for c in piece) for piece in text.split())


def locked_language(value: object) -> str | None:
    """The language that a page locked: one of `HEARD_LANGUAGES`, else none."""
    return value if isinstance(value, str) and value in HEARD_LANGUAGES else None


@functools.cache
def _detector() -> LanguageIdentifier:
    return LanguageIdentifier.from_model_file(MODEL_FILE, norm_probs=True)


def language_of(text: str, locked: str | None = None) -> str | None:
    """The language of an answer as it is said, as two letters. Fewer than `FEWEST_WORDS` words: the locked one,
    None with no lock. With a lock: the likeliest of the locked language and the languages that have a voice. With
    none: the detected language when it has a voice or a probability of `SURE` or more, else the likeliest language
    that has a voice."""
    said = " ".join(sentences(text))
    if words_of(said) < FEWEST_WORDS:
        return locked
    ranked = _detector().rank(said)
    likeliest, probability = ranked[0]
    if locked is None and probability >= SURE:
        return likeliest
    return next(language for language, _ in ranked if language in VOICES or language == locked)


@dataclass
class Heard:
    text: str = ""
    language: str = ""


@dataclass
class Speech:
    client: httpx.AsyncClient
    stt: str = SPEECH_TO_TEXT_URL
    tts: str = TEXT_TO_SPEECH_URL
    last: dict[str, str] = field(default_factory=dict)  # by account: the language of the answer read before

    async def _inference(self, pcm: bytes, detect_speech: bool, language: str = HEAR_ANY) -> dict:
        fields = {"response_format": "verbose_json", "language": language, "temperature": "0"}
        if detect_speech:
            fields["vad"] = "true"
        r = await self.client.post(
            f"{self.stt}/inference", data=fields, files={"file": ("said.wav", wav(pcm), "audio/wav")}, timeout=ANSWERS
        )
        r.raise_for_status()
        return r.json()

    async def warm(self) -> bool:
        """One pass through the model: the first after a start takes most of a minute."""
        started = time.monotonic()
        try:
            await self._inference(bytes(RATE * 2), False)
        except (httpx.HTTPError, ValueError):
            return False
        log.info("speech to text answered its first pass in %.1f s", time.monotonic() - started)
        return True

    async def transcribe(self, pcm: bytes, locked: str | None = None) -> Heard:
        """What the sound says, heard as the locked language when there is one; nothing when no speech is in it."""
        found = await self._inference(pcm, True, locked or HEAR_ANY)
        text = " ".join(str(found.get("text") or "").replace("\n", "").split())
        return Heard(text, str(found.get("detected_language") or "") if text else "")

    def voice_of(self, account: str, text: str, locked: str | None = None) -> tuple[str, str | None]:
        """The language of an answer and the voice that reads it (None: no voice speaks that language). With no
        lock, an answer of too few words takes the language of the answer read before, then English."""
        language = language_of(text, locked) or self.last.get(account) or ENGLISH
        if language in VOICES:
            self.last[account] = language
        return language, VOICES.get(language)

    async def say(self, text: str, voice: str) -> AsyncIterator[tuple[int, bytes]]:
        """The answer as sound, a piece at a time: the samples a second and the 16-bit samples of each."""
        for piece in sentences(text):
            r = await self.client.post(f"{self.tts}/synthesize", json={"text": piece, "voice": voice}, timeout=ANSWERS)
            r.raise_for_status()
            with wave.open(io.BytesIO(r.content)) as w:
                yield w.getframerate(), w.readframes(w.getnframes())


@dataclass
class Utterance:
    """What one person says after a tap, as it comes: transcribed again with each second of new sound, so the
    words show while they talk, and ended by a tap, by `silence` seconds with no new word, or at its longest."""

    id: str
    device: str
    silence: float
    locked: str | None = None
    pcm: bytearray = field(default_factory=bytearray)
    chunks: int = 0
    ended: bool = False
    dropped: bool = False
    stalled: bool = False
    more: asyncio.Event = field(default_factory=asyncio.Event)

    def add(self, n: object, pcm: bytes) -> bool:
        if n != self.chunks or self.chunks >= MOST or not 0 < len(pcm) <= CHUNK or len(pcm) % 2:
            return False
        self.pcm += pcm
        self.chunks += 1
        self.more.set()
        return True

    def end(self, dropped: bool = False) -> None:
        self.ended, self.dropped = True, self.dropped or dropped
        self.more.set()

    async def heard(self, speech: Speech, partial: Callable[[str], Awaitable[None]]) -> Heard:
        """Transcribes as the sound comes, tells each new text, and gives the last one when the utterance ends."""
        found, passed, changed = Heard(), 0, time.monotonic()
        passes: list[float] = []
        while True:
            while not self.ended and len(self.pcm) - passed < PASS_EVERY * RATE * 2:
                self.more.clear()
                try:
                    await asyncio.wait_for(self.more.wait(), STALLED)
                except TimeoutError:
                    self.stalled = True
                    self.end(dropped=True)
            if self.dropped:
                return Heard()
            if len(self.pcm) > passed:
                passed, began = len(self.pcm), time.monotonic()
                now = await speech.transcribe(bytes(self.pcm[:passed]), self.locked)
                passes.append(time.monotonic() - began)
                if now.text != found.text:
                    found, changed = now, time.monotonic()
                    if not self.ended:
                        await partial(found.text)
            quiet = time.monotonic() - changed
            if self.ended and passed == len(self.pcm):
                log.info(
                    "heard %.1f s of sound in %d passes, the longest %.2f s, %.1f s after the last new word",
                    passed / RATE / 2,
                    len(passes),
                    max(passes, default=0),
                    quiet,
                )
                return Heard() if self.dropped else found
            if self.chunks >= MOST or quiet >= (self.silence if found.text else UNHEARD):
                self.ended = True
