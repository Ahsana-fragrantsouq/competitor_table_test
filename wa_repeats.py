"""
Repeated chats in the WhatsApp "All time summary"               TEST SITE, 2026-12-21
============================================================================
User (2026-12-21, screenshot with the same chat five times): "delete duplicates".

Until 21 Dec 2026 the WhatsApp bot summarized a whole chat again at every save, so one chat stands there several times in
other words. without_repeats(text) takes an entry out only when a LATER entry of the SAME day
  a) says nearly the same (SAME = part of the words that are equal, in the same order), and
  b) has every number (price, size, phone ...), name and quoted text of it, and every word of IMPORTANT.
So the most complete entry stays, and nothing with its own price, product or name is lost. The latest entry always stays.
Fixed rules, no AI. Airtable is not changed.

Used by whatsapp.py (a chat from the bot) and newdb.py SECTION 3n (/newdb-leads/run, which also cleans the old cards).
"""

import re
from difflib import SequenceMatcher

SAME = 0.6
ENTRY = re.compile(r"\n\s*(?=\[\d{1,2}/\d{1,2}/\d{4}\])")
DAY = re.compile(r"\[(\d{1,2}/\d{1,2}/\d{4})\]")
IMPORTANT = re.compile(r"\b(cancel|refund|return|complain|exchang|damag|broken|fake|wrong|missing|late\b|delay|paid|authentic|original"
                       r"|wholesale|invoice|replac)", re.I)
# words with a capital letter that are not a name; the same currency is written in several ways
NOT_NAMES = {"customer", "agent", "aed", "dirham", "dirhams", "dhs", "whatsapp", "no", "the", "ml", "edp", "edt", "i", "url", "business"}


def entries(all_time):
    """The chats of an all time summary, oldest first. Each starts on a new line with [day/month/year]."""
    return [e.strip() for e in ENTRY.split((all_time or "").strip()) if e.strip()]


def facts(text):
    """Numbers, names (capital letter inside a sentence), quoted texts and important words of one entry."""
    found = {n.replace(",", "").rstrip(".") for n in re.findall(r"\d[\d,.]*", text)}
    found |= {w.lower() for w in re.findall(r"(?<![.!?:] )(?<!^)\b[A-Z][\w-]*", text) if w.lower() not in NOT_NAMES}
    found |= {q.lower().strip(" .,") for q in re.findall(r"(?<!\w)['\"‘“](.+?)['\"’”](?!\w)", text)}
    return found | {m.lower() for m in IMPORTANT.findall(text)}


def without_repeats(all_time):
    """The all time summary without the repeated chats; None / '' stay as they are."""
    if not all_time:
        return all_time
    kept = []                                                # latest first: (text, day, words, facts, all words)
    for e in reversed(entries(all_time)):
        m = DAY.match(e)
        body = e[m.end():].strip() if m else e
        words, own = re.findall(r"\w+", body.lower()), facts(body)
        for _, day, words2, facts2, body2 in kept:
            if m and day == m.group(1) and all(f in facts2 or f in body2 for f in own):
                s = SequenceMatcher(None, words, words2, autojunk=False)
                if s.quick_ratio() >= SAME and s.ratio() >= SAME:
                    break                                    # a later entry says the same -> not kept
        else:
            kept.append((e, m.group(1) if m else None, words, own, body.lower().replace(",", "")))
    return "\n\n".join(k[0] for k in reversed(kept))
