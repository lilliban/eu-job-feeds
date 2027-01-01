"""Tell a Telegram chat about new Swiss postings that match the job search.

Same contract as `notify.py`: inert unless configured, and a failure is logged
and swallowed, because a courtesy message must never fail a run that produced
good data.

Configuration comes only from the environment (GitHub Actions secrets):

- `TELEGRAM_BOT_TOKEN`: the token BotFather gave the bot. It is part of the
  request URL, so it is a secret and never appears in a log line.
- `TELEGRAM_CHAT_ID`: the chat that receives the messages.

What is sent is a *shortlist*, not every new posting: Switzerland only, and only
adverts whose title matches the roles being searched for, or internships, and
that do not ask for good German. The
title patterns are deliberately plain; the real scoring lives in `job_matcher`.
"""

from __future__ import annotations

import html
import logging
import os
import re
from urllib.parse import urlsplit

from .http import RateLimitedClient
from .models import JobPosting

log = logging.getLogger(__name__)

TOKEN_ENV = "TELEGRAM_BOT_TOKEN"
CHAT_ENV = "TELEGRAM_CHAT_ID"

API_HOST = "api.telegram.org"

#: Telegram caps one message at 4096 characters.
MESSAGE_LIMIT = 3800
#: Most postings listed per run. A first run on a fresh database could otherwise
#: send hundreds of lines; the rest is summarised in one closing line.
MAX_LISTED = 40

# Titles in English, German, Italian and French. Word starts only, so "data"
# does not fire inside "metadata" and "BI" does not fire inside "ability".
_ROLE = re.compile(
    r"""
    \b(?:
        data | daten\w* | dati | donn[eé]es | analytics? | \w*analyst\w* | analista | analyste
      | business\s+intelligence | bi | reporting | insights?
      | machine\s+learning | ml | ai | ki | artificial\s+intelligence | intelligenza\s+artificiale
      | supply\s*chain | lieferkette\w* | catena\s+di\s+fornitura | cha[iî]ne\s+d.approvisionnement
      | demand | s&op | sop | planner | planning | \w*planer | \w*planung | disposition | disponent\w*
      | pianificazione | pianificatore | planificat\w+ | inventory | bestandsman\w* | bestandsplan\w* | scorte | stock
      | logisti\w+ | procurement | einkauf | acquisti | achats | sourcing | forecast\w*
    )\b
    """,
    re.I | re.X,
)

_JUNIOR = re.compile(
    r"\b(?:junior|entry[\s-]?level|graduate|trainee|werkstudent|praktik\w+|"
    r"intern(?:ship)?|stage|stagiaire|tirocin\w+|apprenti\w*|lehrling\w*|lernende\w*)\b",
    re.I,
)


# Adverts that ask for good German are left out: the candidate is a beginner, so
# they would only be noise. Same idea as `fit.py` in job_matcher, kept short.
_GERMAN = re.compile(r"\b(?:german|deutsch(?!land)\w*|tedesco|allemand)\b", re.I)
_OPTIONAL = re.compile(
    r"\b(?:plus|advantage\w*|nice[- ]to[- ]have|preferred|asset|bonus|von\s+vorteil|"
    r"wünschenswert|idealerweise|a1|a2|basic|grundkenntnisse)\b|"
    r"\b(?:english|englisch)\b[^.;]{0,20}\b(?:or|oder)\b|"
    r"\b(?:or|oder)\b[^.;]{0,20}\b(?:english|englisch)\b",
    re.I,
)
_STRONG = re.compile(
    r"\b(?:fluen\w+|native|business[- ]?(?:level|fluent)|proficien\w+|excellent|very\s+good|"
    r"required|must|(?:sehr\s+)?gute[rns]?|fliessend\w*|fließend\w*|verhandlungssicher\w*|"
    r"muttersprach\w*|stilsicher\w*|b2|c1|c2)\b",
    re.I,
)
_CLAUSE = re.compile(r"(?<=[.!?;])\s+|[\n\r•]+|,\s+|\s+(?:but|aber)\s+")


def requires_german(p: JobPosting) -> bool:
    text = p.requirements_raw or p.description or ""
    return any(
        _GERMAN.search(c) and _STRONG.search(c) and not _OPTIONAL.search(c)
        for c in _CLAUSE.split(text)
    )


def _is_junior(p: JobPosting) -> bool:
    return (
        p.contract_type_norm == "internship"
        or bool(p.seniority and _JUNIOR.search(p.seniority))
        or bool(_JUNIOR.search(p.title))
    )


def is_interesting(p: JobPosting) -> bool:
    """Swiss, still open, and a role or an internship the search is after."""
    if p.is_closed or p.country_code != "CH":
        return False
    if requires_german(p):
        return False
    return bool(_ROLE.search(p.title)) or _is_junior(p)


def shortlist(postings: list[JobPosting]) -> list[JobPosting]:
    """The interesting ones, juniors and internships first, then by company."""
    kept = [p for p in postings if is_interesting(p)]
    kept.sort(key=lambda p: (not _is_junior(p), p.company_name.lower(), p.title.lower()))
    return kept


def _line(p: JobPosting) -> str:
    tag = " 🎓" if _is_junior(p) else ""
    where = f" · {html.escape(p.city)}" if p.city else ""
    title = html.escape(p.title)
    company = html.escape(p.company_name)
    url = html.escape(p.source_url, quote=True)
    return f'• <a href="{url}">{title}</a>{tag}\n  {company}{where}'


def build_messages(postings: list[JobPosting]) -> list[str]:
    """Split the shortlist into messages that fit Telegram's size limit."""
    listed = postings[:MAX_LISTED]
    extra = len(postings) - len(listed)
    header = f"<b>Nuovi annunci in Svizzera: {len(postings)}</b>"

    messages: list[str] = []
    current = header
    for p in listed:
        line = _line(p)
        if len(current) + len(line) + 2 > MESSAGE_LIMIT:
            messages.append(current)
            current = line
        else:
            current = f"{current}\n\n{line}"
    if extra > 0:
        tail = f"…e altri {extra} nel dataset."
        if len(current) + len(tail) + 2 > MESSAGE_LIMIT:
            messages.append(current)
            current = tail
        else:
            current = f"{current}\n\n{tail}"
    messages.append(current)
    return messages


async def notify_telegram(
    client: RateLimitedClient,
    postings: list[JobPosting],
    *,
    token: str | None = None,
    chat_id: str | None = None,
) -> bool:
    """Send the shortlist of `postings` to Telegram, if configured.

    True only when something was sent and every message got a 2xx. Nothing
    configured, nothing interesting, a transport error and a rejected message
    all return False without raising.
    """
    token = token if token is not None else os.environ.get(TOKEN_ENV)
    chat_id = chat_id if chat_id is not None else os.environ.get(CHAT_ENV)
    if not token or not chat_id:
        return False

    chosen = shortlist(postings)
    if not chosen:
        return False

    url = f"https://{API_HOST}/bot{token}/sendMessage"
    # The token is in the URL: log the host, never the address.
    host = urlsplit(url).hostname or "telegram"

    for text in build_messages(chosen):
        body = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            status, _ = await client.post_json(url, body)
        except Exception as exc:  # a notification failure must not sink the run
            log.warning("telegram POST to %s failed: %s", host, type(exc).__name__)
            return False
        if not 200 <= status < 300:
            log.warning("telegram POST to %s answered http %s", host, status)
            return False

    log.info("telegram: sent %d posting(s)", len(chosen))
    return True
