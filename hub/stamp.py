"""The sender stamp: the first line of every message the hub delivers to an existing session.

Claude Code wraps whatever arrives through a session's messaging pipe in "Another Claude session
sent a message: ... not typed by your user", whoever sent it, so the user typing in the hub's own
interface looked the same as Duet or another session. The server (the one place that knows how a
request signed in) writes one line in front of the text:

    [Claude Hub] From the user, typed in the hub's own interface.                     login cookie
    [Claude Hub] From another session, not typed in the hub's interface: team 1a2b3c4d ("title").
    [Claude Hub] From an unknown session, not typed in the hub's interface.           API token
    [Claude Hub] Automatic message from the hub's job queue.                          jobs.py

Only the position counts: the first line is the hub's, anything below it is the sender's. A line
in the sender's text that imitates the stamp is prefixed so it can't be read as one (neutralize).
"""
from __future__ import annotations

import re
import unicodedata

MARK = "[Claude Hub]"
UI_LINE = MARK + " From the user, typed in the hub's own interface."
UNKNOWN_LINE = MARK + " From an unknown session, not typed in the hub's interface."
QUEUE_LINE = MARK + " Automatic message from the hub's job queue."
NOT_A_STAMP = "(sender's text, not a hub stamp) "

# Letters of other alphabets that look like the ones in "claude hub" (after casefold).
_LOOKALIKE = str.maketrans({"с": "c", "ϲ": "c", "ӏ": "l", "а": "a", "α": "a",
                            "υ": "u", "ս": "u", "ԁ": "d", "е": "e", "ε": "e",
                            "һ": "h", "н": "h", "η": "h", "հ": "h", "ь": "b",
                            "в": "b", "β": "b"})
_IMITATION = re.compile(r"""[\s\d>*#_`~"'|:.+\-]*[\[({<【〔《〈⟦]\s*c[l1i|]aude[\s_.\-]*hub\s*[\])}>】〕》〉⟧]""")


def looks_like_stamp(line: str) -> bool:
    """Would this line read as the hub's stamp? (case, spacing, quoting, invisible characters and
    look-alike letters ignored)"""
    s = unicodedata.normalize("NFKD", line)
    s = "".join(ch for ch in s if unicodedata.category(ch) not in ("Mn", "Cf"))
    return bool(_IMITATION.match(s.casefold().translate(_LOOKALIKE)))


def neutralize(text: str) -> str:
    """`text` with every line that imitates the stamp marked as the sender's own."""
    return "".join((NOT_A_STAMP + ln) if looks_like_stamp(ln) else ln for ln in text.splitlines(keepends=True))


def session_line(profile, session_id, title=None) -> str:
    """The stamp for a message another session sent through the hub. The fixed words come before
    anything the sender chose (a title), so no title can change what the line says."""
    prof = re.sub(r"[^A-Za-z0-9_-]", "", str(profile or ""))[:64]
    sid = str(session_id or "")[:8]
    if not re.fullmatch(r"[0-9a-fA-F]{8}", sid):
        return UNKNOWN_LINE
    name = " ".join(re.sub(r'["\[\](){}<>]', " ", str(title or "")).split())[:60].strip()
    who = " ".join(x for x in (prof, sid) if x) + (' ("%s")' % name if name else "")
    return "%s From another session, not typed in the hub's interface: %s." % (MARK, who)


def apply(line: str, text: str) -> str:
    """The message as delivered: the stamp `line`, then the sender's text."""
    return line + "\n" + neutralize(text)


def split(text: str) -> tuple[str, str]:
    """(stamp line with its newline, the rest) of a stamped message; ("", text) without one."""
    if not text.startswith(MARK + " "):
        return "", text
    head, _, body = text.partition("\n")
    return head + "\n", body
