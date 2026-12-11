"""Removing credentials and addresses from text that is about to be kept.

Pattern matching cannot know every secret: a passphrase made of ordinary words
looks like any other words. So the person is shown what was stored, and
`skillimp log redact --ask` removes exact text afterwards.
"""

from __future__ import annotations

import re

from skillimprover.pipeline.skills_api import SECRET_PATTERN

REPLACEMENT = "[redacted]"

# Removing needs wider patterns than the upload check's detecting: the whole value, not just its start.
_KNOWN = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.DOTALL),
    re.compile(r"\bBearer\s+[\w.~+/=-]{8,}"),
    re.compile(r"\bgithub_pat_\w+"),
    # The name may sit inside a longer one (AWS_SECRET_ACCESS_KEY), but not "tokenizer" or "max_tokens".
    # An unquoted value needs eight characters with a digit or symbol, so "password: required" stays.
    re.compile(
        r"(?i)(?<![A-Za-z0-9])\w*(api[_-]?key|secret|password|passwd|token)(?!iz|s\s*[:=]\s*\d+(?!\w))\w*[\"']?\s*[:=]\s*"
        # Not the value itself: read from the environment, a <placeholder>, "(required)" or a function call.
        r"(?!os\.environ|os\.getenv|process\.env|\$\{?\w|<[^<>\s]*>|\([a-z ]+\)|(?-i:[a-z_][a-z_.]*)\([^\s]*\))"
        r"(\"[^\"]*\"|'[^']*'|(?=\S*(?:\d|[^\w\s.,;:!?)\]'\"]))\S{8,})"
    ),
    # "--password VALUE", but not a sentence about the flag: the value needs a digit or symbol.
    re.compile(
        r"(?i)(?<!\S)--(?:[\w-]*-)?(api[_-]?key|secret|password|passwd|token)[ =]+"
        r"(?![<$(-])(?=\S*(?:\d|[^\w\s.,;:!?]))\S{6,}"
    ),
    # The ending must be letters, so a package pin such as react@18.2.0 is not taken for an address.
    re.compile(r"(?<![\w.+-])(?!git@)[\w.+-]+@(?!\d+\.\d)[\w-]+(\.[\w-]+)*\.[A-Za-z]{2,}\b"),
)
_URL = re.compile(r"https?://\S+")
_WORD = re.compile(r"[A-Za-z0-9+/_=-]{20,}")


# A hex string introduced as one of these is a public identifier.
_PUBLIC_HEX = re.compile(r"(?i)(commit|sha1|sha256|sha|digest|hash|revision|rev|fixed in|request[ _-]?id)[\s:=#]*$")


_CHUNK = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")  # split at capitals and digits


def _reads_as_words(word: str) -> bool:
    """Names such as s3GetObjectV2Command split into long chunks, many of them
    words; generated values split into short ones."""
    chunks = _CHUNK.findall(word)
    words = sum(len(c) for c in chunks if len(c) >= 4 and c[1:].islower())
    return sum(map(len, chunks)) >= 2.4 * len(chunks) and words >= 0.4 * len(word)


def _looks_random(word: str) -> bool:
    """Capitals, small letters and digits together, not reading as words. Measured
    on random 24, 32 and 40 character values it misses about 5%, 3% and 2%."""
    if len(word) >= 32 and re.fullmatch(r"(?=.*\d)(?=.*[a-fA-F])[0-9a-fA-F]+", word):
        return True
    mixed = any(c.isupper() for c in word) and any(c.islower() for c in word) and any(c.isdigit() for c in word)
    return mixed and not _reads_as_words(word)


def redact(text: str) -> str:
    for pattern in _KNOWN:
        text = pattern.sub(REPLACEMENT, text)
    text = SECRET_PATTERN.sub(REPLACEMENT.encode(), text.encode("utf-8")).decode("utf-8", "replace")
    # A link's long path is not a secret, so the catch-all steps over links.
    kept, end = [], 0
    for url in _URL.finditer(text):
        kept += [_remove_random(text[end : url.start()]), url.group()]
        end = url.end()
    return "".join([*kept, _remove_random(text[end:])])


def _remove_random(text: str) -> str:
    def replace(match: re.Match) -> str:
        public = re.fullmatch(r"[0-9a-fA-F]+", match.group()) and _PUBLIC_HEX.search(text[: match.start()])
        if public or not _looks_random(match.group()):
            return match.group()
        return REPLACEMENT

    return _WORD.sub(replace, text)
