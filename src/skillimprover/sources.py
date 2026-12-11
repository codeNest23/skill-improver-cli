"""Opening the pages an edit cites, and looking for what the edit introduces.

A model summarising a page can report something the page does not say. This
check asks no model: a command, flag or version the edit adds either appears on
a cited page or it does not. It cannot judge whether the surrounding sentence is
true.

The address comes from a model, so the fetcher only reaches public hosts on the
usual ports, sends no query string and checks every redirect again.
"""

from __future__ import annotations

import html
import http.client
import ipaddress
import re
import socket
import ssl
import threading
import time
from urllib.parse import urljoin, urlsplit

_PORTS = {"http": 80, "https": 443}
_MAX_URL = 300
_MAX_BYTES = 3_000_000
_TIMEOUT = 15
_DEADLINE = 30  # for the whole page, however slowly it trickles in
# No pattern can scan past the next "<", and an unclosed block runs to the end once: linear on any input.
_SKIPPED = re.compile(r"(?is)<(script|style|noscript|template)\b[^<>]*>.*?(?:</\1\s*>|\Z)|<!--.*?(?:-->|\Z)")
_BLOCK = re.compile(r"(?i)</?(p|div|br|li|ul|ol|tr|td|th|h[1-6]|pre|table|section|article|header|footer|nav)\b[^<>]*>")
_TAG = re.compile(r"<[^<>]*>")
# Flags such as --json, and words carrying a digit or one of @ . _ : / = : commands, paths, versions.
_TERM = re.compile(r"--[A-Za-z][\w-]+|[@\w][\w@.:/+=-]*\w")
# Inside a shell command every word counts, one-letter flags included.
_SHELL_WORD = re.compile(r"(?<![\w-])-{1,2}[A-Za-z][\w-]*|[@\w][\w@.:/+=-]*")
_URL = re.compile(r"https?://\S+")
_PROSE = {"e.g", "i.e", "and/or", "etc", "vs", "a.m", "p.m", "he/she", "yes/no", "on/off", "input/output",
          "read/write", "true/false", "either/or", "w/o"}
# IPv6 ranges that carry or stand for an IPv4 address, plus the retired site-local range.
_WRAPPED = tuple(ipaddress.ip_network(n) for n in (
    "::/96", "::ffff:0:0:0/96", "64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32", "fec0::/10"))


def _allowed_address(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if ip.version == 6 and any(ip in network for network in _WRAPPED):
        return False
    return ip.is_global and not ip.is_multicast


def read_page(url: str) -> str | None:
    """The visible text of a public page, or None if it may not or cannot be read."""
    deadline = time.monotonic() + _DEADLINE
    for _hop in range(4):
        connection = cutoff = None
        try:  # everything here comes from a model or a stranger's server
            parts = urlsplit(url)
            port = parts.port
            if (
                parts.scheme not in _PORTS or not parts.hostname or parts.username or parts.query
                or len(url) > _MAX_URL or port not in (None, _PORTS[parts.scheme])
            ):
                return None
            # Before connecting, so a private address is never even tried.
            found = socket.getaddrinfo(parts.hostname, port or _PORTS[parts.scheme], type=socket.SOCK_STREAM)
            if not all(_allowed_address(info[4][0]) for info in found):
                return None
            if parts.scheme == "https":
                connection = http.client.HTTPSConnection(
                    parts.hostname, port or _PORTS["https"], timeout=_TIMEOUT, context=ssl.create_default_context()
                )
            else:
                connection = http.client.HTTPConnection(parts.hostname, port or _PORTS["http"], timeout=_TIMEOUT)
            connection.connect()
            # And on the open socket, so a name cannot resolve differently after the check.
            if not _allowed_address(connection.sock.getpeername()[0]):
                return None
            cutoff = threading.Timer(max(0.1, deadline - time.monotonic()), _hang_up, [connection.sock])
            cutoff.daemon = True
            cutoff.start()
            connection.request("GET", parts.path or "/", headers={"User-Agent": "skillimp-source-check", "Accept": "text/*"})
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                url = urljoin(url, response.getheader("Location", "")).split("#")[0]
                continue
            kind = response.getheader("Content-Type", "")
            if response.status != 200 or not (kind.startswith("text/") or "json" in kind or "xml" in kind):
                return None
            body = response.read(_MAX_BYTES)
            if time.monotonic() >= deadline:
                return None  # cut off part way: do not judge an edit against half a page
            return visible_text(body.decode("utf-8", "replace"))
        except (OSError, http.client.HTTPException, ValueError, UnicodeError):
            return None
        finally:
            if cutoff:
                cutoff.cancel()
            if connection:
                connection.close()
    return None


def _hang_up(sock) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def visible_text(markup: str) -> str:
    """Inline tags vanish, so code highlighted in pieces joins up again."""
    return html.unescape(_TAG.sub("", _BLOCK.sub(" ", _SKIPPED.sub(" ", markup))))


_SHELLS = ("", "bash", "sh", "shell", "console", "zsh", "fish", "powershell", "pwsh", "ps1", "cmd", "bat")
# Comments, quoted text and <placeholders> are not commands.
_NOT_COMMANDS = re.compile(r"(?m)(?:^|(?<=\s))#.*$|\"[^\"\n]*\"|'[^'\n]*'|<[^<>\n]*>")


def _plain_numbers(text: str) -> str:
    return re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)  # "10,000" and "10000"


def _shell_text(body: str) -> str:
    """Inline code, shell blocks and prompt lines: the places where a word is a command."""
    found, shell = [], None
    for line in body.split("\n"):
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            language = (stripped[3:].split() or [""])[0].lower()
            shell = None if shell is not None else language in _SHELLS
        elif shell:
            found.append(line)
        elif shell is None and stripped.startswith("$ "):
            found.append(stripped[2:])
        elif shell is None:
            found.extend(re.findall(r"`+([^`\n]+)`+", line))
    return _NOT_COMMANDS.sub(" ", "\n".join(found))


def introduced_terms(old_body: str, new_body: str) -> list[str]:
    """Commands, flags, versions and the like that the old text did not have."""
    old_body, new_body = _plain_numbers(old_body), _plain_numbers(new_body)
    old_terms = set(_TERM.findall(old_body))
    # A command is new if it was not a command before, even if the word was in a sentence.
    old_commands = {w.rstrip(".:,") for w in _SHELL_WORD.findall(_shell_text(old_body))}
    prose = re.sub(r"(?m)^\s*(```|~~~).*$", "", new_body)  # a fence's own label is not a claim
    outside = _URL.sub(" ", _NOT_COMMANDS.sub(" ", prose) if prose != new_body else prose)
    technical = [
        term for term in _TERM.findall(outside)
        if (term.startswith("--") or any(c.isdigit() or c in "@._:/=" for c in term)) and term not in old_terms
    ]
    commands = [w for w in _SHELL_WORD.findall(_URL.sub(" ", _shell_text(new_body))) if w.rstrip(".:,") not in old_commands]
    found: dict[str, None] = {}
    for term in [*technical, *commands]:
        term = term.rstrip(".:,")
        date = re.fullmatch(r"(19|20)\d{2}(-\d{2}){0,2}", term)
        if term and not date and term.lower() not in _PROSE:
            found[term] = None
    return list(found)


def _on_page(piece: str, page: str) -> bool:
    """As a whole word: "--force" is not on a page that only has "--force-if-safe"."""
    piece = re.sub(r"^v(?=\d)", "", piece)
    zeros = ""
    if re.fullmatch(r"\d+(\.\d+)+", piece):  # 4.0 and 4.0.0 are one version
        piece, zeros = re.sub(r"(\.0)+$", "", piece), r"(?:\.0)*"
    pattern = re.sub(r"(?<=\d)\\-(?=[a-z])", "[- ]", re.escape(piece))  # "32-bit" and "32 bit"
    return re.search(rf"(?<![\w@/-])(?<!\d\.)v?{pattern}{zeros}(?![\w@/-]|\.\w)", page) is not None


def check(terms: list[str], urls: list[str], reader) -> tuple[str, list[str]]:
    """("confirmed" | "missing" | "unreadable" | "nothing", the terms found on no page)."""
    if not terms:
        return "nothing", []
    pages = [_plain_numbers(text.lower()) for text in (reader(url) for url in urls[:5]) if text]
    if not pages:
        return "unreadable", []
    missing = []
    for term in terms:
        # "name>=4.0" is written many ways, so its parts may appear separately.
        pieces = [p for p in re.split(r"==|>=|~=|=", term.lower()) if p]
        if not any(all(_on_page(piece, page) for piece in pieces) for page in pages):
            missing.append(term)
    return ("missing" if missing else "confirmed"), missing
