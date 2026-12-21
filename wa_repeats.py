"""
Repeated chats in the WhatsApp "All time summary"               TEST SITE, 2026-12-21
============================================================================
User (2026-12-21, screenshot with the same chat five times): "delete duplicates". Then, screenshot with one chat repeated
from 15 to 21 Dec in other words: "still duplicates".

Until 21 Dec 2026 the WhatsApp bot summarized a whole chat again at every save, also on later days, so one chat stands
there several times in other words. without_repeats(text) takes an entry out only when a LATER entry
  a) says nearly the same (share of equal words in the same order: SAME on one day, SAME_LATER on another day), and
  b) has every number (price, size, phone ...), name and product of it, and every word of IMPORTANT.
     Small quoted talk ('Ok', 'Pls fast') does not count.
Another day counts only up to LAST_REPEAT (the bot is fixed since then) and DAYS apart: a customer who asks the same
again next month is a new chat. "Later entry" may be one that was itself taken out: the wording changes a little each time.
The latest entry always stays. Fixed rules, no AI. Airtable is not changed.

Used by whatsapp.py (a chat from the bot) and newdb.py SECTION 3n (/newdb-leads/run, which also cleans the old cards).
"""

import re
from datetime import date
from difflib import SequenceMatcher

from wa_products import SAYS_PRODUCT

SAME = 0.5
SAME_LATER = 0.55
DAYS = 7
LAST_REPEAT = date(2026, 12, 21)
ENTRY = re.compile(r"\n\s*(?=\[\d{1,2}/\d{1,2}/\d{4}\])")
DAY = re.compile(r"\[(\d{1,2})/(\d{1,2})/(\d{4})\]")
QUOTE = re.compile(r"(?<!\w)['\"‘“](.+?)['\"’”](?!\w)")
IMPORTANT = re.compile(r"\b(cancel|refund|return|complain|exchang|damag|broken|fake|wrong|missing|late\b|delay|paid|authentic|original"
                       r"|wholesale|invoice|replac)", re.I)
# words with a capital letter that are not a name; the same currency is written in several ways
NOT_NAMES = {"customer", "agent", "aed", "dirham", "dirhams", "dhs", "whatsapp", "no", "the", "ml", "edp", "edt", "i", "url", "business",
             "uae", "vcard", "pdf", "ok", "okay", "yes", "hi", "hello", "thanks"}


def entries(all_time):
    """The chats of an all time summary, oldest first. Each starts on a new line with [day/month/year]."""
    return [e.strip() for e in ENTRY.split((all_time or "").strip()) if e.strip()]


def facts(text):
    """Numbers, names (capital letter inside a sentence), quoted products and important words of one entry."""
    found = {n.replace(",", "").rstrip(".") for n in re.findall(r"\d[\d,.]*", text)}

    def quoted(m):
        q = m.group(1)
        if SAYS_PRODUCT.search(text[:m.start()]):            # a perfume called 'Marriage'
            found.add(q.lower().strip(" .,"))
        return q if len(q.split()) > 1 and all(w[:1].isupper() for w in q.split()) else " "     # 'Hammali Office' is a name
    plain = QUOTE.sub(quoted, text)
    found |= {w.lower() for w in re.findall(r"(?<![.!?:] )(?<!^)\b[A-Z][\w-]*", plain) if w.lower() not in NOT_NAMES}
    return found | {m.lower() for m in IMPORTANT.findall(text)}


def without_repeats(all_time):
    """The all time summary without the repeated chats; None / '' stay as they are."""
    if not all_time:
        return all_time
    kept, seen = [], []                                      # latest first; seen: (day, words, the entry that stays for it)
    for e in reversed(entries(all_time)):
        m = DAY.match(e)
        body, day = e[m.end():].strip() if m else e, None
        try:
            day = date(int(m.group(3)), int(m.group(2)), int(m.group(1))) if m else None
        except ValueError:
            pass
        words, own, stays = re.findall(r"\w+", body.lower()), facts(body), None
        for day2, words2, k in seen:
            if not day or not day2 or day2 < day or (day != day2 and (day2 > LAST_REPEAT or (day2 - day).days > DAYS)):
                continue
            if not all(f in k["facts"] or f in k["text"] for f in own):
                continue
            need = SAME if day == day2 else SAME_LATER
            s = SequenceMatcher(None, words, words2, autojunk=False)
            if s.quick_ratio() >= need and s.ratio() >= need:
                stays = k                                    # a later entry says the same -> not kept
                break
        if not stays:
            stays = {"entry": e, "facts": own, "text": body.lower().replace(",", "")}
            kept.append(stays)
        seen.append((day, words, stays))
    return "\n\n".join(k["entry"] for k in reversed(kept))
