"""
What does a service page say about its service? Facts for the Service schema node, read from the page and nothing else.

Every value is text that stands on the page: nothing is written, translated or completed here. A value that cannot be
read with certainty is left out, and `question` says what the owner has to answer:

  name          the service as the page names it: its H1 label, with the service word that follows it in a title or
                heading ("Seo" + "7 SEO Services for Business Growth" -> "SEO Services")
  service_type  the same name without "Services" / "Solutions"
  description   the page's meta description, or its first full paragraph when that one is missing or cut off
  area_served   only from a sentence that says who is served where ("services for businesses throughout Houston and
                across the United States"). An office address is not an area served.

Prices, offers, ratings, phone numbers and email addresses are never returned, and a description that holds one is not used.
Page text is untrusted: it is only pattern-matched. It is shown to the owner in the preview, never given to the AI agent.
"""

import re
from typing import Any, Dict, List, Optional

from bs4 import BeautifulSoup

from shared.page_schema_type import _CHROME, _CHROME_CSS, _text

NAME_MAX = 90
DESCRIPTION_MIN, DESCRIPTION_MAX = 50, 400

_SERVICE_NOUN = r"(?:services?|solutions?|consult(?:ing|ancy)|development|management|marketing|advertising|seo|repairs?|installation|maintenance|treatments?|training|automation|design|optimi[sz]ation|cleaning|support|therapy)"
_NOUN = re.compile(rf"^{_SERVICE_NOUN}$", re.I)
_GENERIC_TAIL = re.compile(r"\s+(services?|solutions?)$", re.I)
_TOKEN = re.compile(r"[^\W_]+(?:[.'’+-][^\W_]+)*|&", re.U)
_NOT_DESCRIPTION = re.compile(r"[$€£₹]\s?\d|\d\s?%|\b(usd|inr|eur|gbp)\b|[\w.+-]+@[\w-]+\.\w|\+?\d[\d ().-]{7,}\d|\b\d(\.\d)?\s*(stars?|/\s*5)\b|\brated\b|\breviews?\b|[<>]", re.I)
_SENTENCE_END = re.compile(r"[.!?][\"'”’)]?$")

_COUNTRIES = (
    "United States|United Kingdom|United Arab Emirates|Canada|Australia|New Zealand|India|Ireland|Germany|France|Spain|Italy|Portugal|Netherlands|Belgium|"
    "Switzerland|Austria|Sweden|Norway|Denmark|Finland|Poland|Singapore|Malaysia|Indonesia|Philippines|Thailand|Vietnam|Japan|South Korea|Hong Kong|"
    "Saudi Arabia|Qatar|Kuwait|Bahrain|Oman|Israel|Turkey|Egypt|South Africa|Nigeria|Kenya|Mexico|Brazil|Argentina|Chile|Colombia|Pakistan|Bangladesh|"
    "Sri Lanka|Nepal").split("|")
_REGIONS = (
    "Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|Florida|Hawaii|Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|"
    "Maryland|Massachusetts|Michigan|Minnesota|Mississippi|Missouri|Montana|Nebraska|Nevada|New Hampshire|New Jersey|New Mexico|New York|North Carolina|"
    "North Dakota|Ohio|Oklahoma|Oregon|Pennsylvania|Rhode Island|South Carolina|South Dakota|Tennessee|Texas|Utah|Vermont|Virginia|Washington|"
    "West Virginia|Wisconsin|Wyoming|England|Scotland|Wales|Northern Ireland|Ontario|Quebec|British Columbia|Alberta|Queensland|Victoria|New South Wales|"
    "Maharashtra|Karnataka|Gujarat|Tamil Nadu|Kerala|Rajasthan|Telangana|Punjab|Haryana").split("|")
_KNOWN_PLACES = {p.lower(): p for p in _COUNTRIES + _REGIONS}
# who is served ("services for businesses", "serving homeowners", "helps clients") ... where ("throughout X", "across the X")
_SERVES = re.compile(r"\b(serv(?:e|es|ing)|services? (?:for|to)|helps?|helping|works? with|working with|available)\b", re.I)
_WHERE = re.compile(r"\b(?:throughout|across|in|serving|serves?|and|,)\s+(?:the\s+)?((?:[A-Z][\w’'-]+)(?:\s+[A-Z][\w’'-]+){0,2})")


def _tokens(s: str) -> List[re.Match]:
    return list(_TOKEN.finditer(s or ''))


def _key(word: str) -> str:
    w = word.lower()
    return w[:-1] if len(w) > 4 and w.endswith('s') and not w.endswith('ss') else w


def _clean(s: str) -> str:
    return re.sub(r'\s+', ' ', s or '').strip()


def _extended(label: str, places: List[str]) -> Optional[str]:
    """The label as a title or heading prints it, with the service word(s) that follow it there. None = nowhere."""
    want = [_key(m.group()) for m in _tokens(label) if m.group() != '&']
    # a label that already names a service only takes the words directly behind it; "Blockchain" may need a few more
    named = any(_NOUN.match(m.group()) for m in _tokens(label))
    best = None
    for text in places:
        toks = _tokens(text)
        words = [t for t in toks if t.group() != '&']
        for i in range(len(words) - len(want) + 1):
            if [_key(w.group()) for w in words[i:i + len(want)]] != want:
                continue
            start, last = words[i].start(), words[i + len(want) - 1]
            rest = [t for t in toks if t.start() > last.start()]
            end, gap, prev = last.end(), 0, last.end()
            for t in rest:
                between = text[prev:t.start()]
                if between.strip() or gap > (0 if named else 3):
                    break  # punctuation, or too far away
                if _NOUN.match(t.group()):
                    end, gap = t.end(), 0
                elif named or end != last.end():
                    break
                else:
                    gap += 1
                prev = t.end()
            found = _clean(text[start:end])
            if len(found) <= NAME_MAX and (best is None or len(found) > len(best)):
                best = found
        if best and _GENERIC_TAIL.search(best):
            return best
    return best


def _title_case(name: str) -> str:
    """Only the first letters: "mobile app development services" -> "Mobile App Development Services"."""
    return re.sub(r"(^|\s)([a-z])", lambda m: m.group(1) + m.group(2).upper(), name)


def _description(soup: BeautifulSoup, root) -> Optional[str]:
    tag = soup.find('meta', attrs={'name': re.compile(r'^description$', re.I)})
    meta = _clean(tag.get('content') if tag else '')
    if DESCRIPTION_MIN <= len(meta) <= DESCRIPTION_MAX and _SENTENCE_END.search(meta) and not _NOT_DESCRIPTION.search(meta):
        return meta
    for p in root.find_all('p'):
        text = _text(p)
        if len(text) < DESCRIPTION_MIN:
            continue
        kept = ''
        for sentence in re.split(r'(?<=[.!?])\s+', text):
            if len(kept) + len(sentence) + 1 > DESCRIPTION_MAX or not _SENTENCE_END.search(sentence):
                break
            kept = f'{kept} {sentence}'.strip()
            if len(kept) >= 160:
                break
        if len(kept) >= DESCRIPTION_MIN and not _NOT_DESCRIPTION.search(kept):
            return kept
    return None


def _area_served(text: str, headline: str) -> List[str]:
    out: List[str] = []
    for sentence in re.split(r'(?<=[.!?])\s+', text):
        at = _SERVES.search(sentence)
        if not at:
            continue
        for m in _WHERE.finditer(sentence, at.start()):
            words = m.group(1).split()
            for n in range(len(words), 0, -1):
                place = ' '.join(words[:n]).rstrip("’'-")
                known = _KNOWN_PLACES.get(place.lower())
                # a city counts only when the page is about it (its heading or title names it) and it is said to be served
                city = re.search(r'\b(throughout|across|serving|serves?)\s+(the\s+)?$', sentence[:m.start(1)], re.I) and re.search(rf'\b{re.escape(place)}\b', headline) and not any(_NOUN.match(w) for w in place.split())
                if known or city:
                    if (known or place) not in out:
                        out.append(known or place)
                    break
    return out[:10]


def service_facts(html: str) -> Dict[str, Any]:
    """{name, service_type, description, area_served[], question}. `question` is None when nothing is unclear."""
    soup = BeautifulSoup(html or '', 'lxml')
    title = _clean(soup.title.get_text(' ', strip=True)) if soup.title else ''
    root = soup.body or soup
    for el in root.select(_CHROME_CSS):
        if not el.decomposed:
            el.decompose()
    h1s = [t for t in (_text(h) for h in root.find_all('h1')) if t]
    for el in root.find_all(_CHROME):
        if not el.decomposed:
            el.decompose()
    heads = [t for t in (_text(h) for h in root.find_all(['h1', 'h2', 'h3'])) if t]
    segments = [s.strip() for s in re.split(r'\s+[-–—|»]\s+|\s*\|\s*', title) if s.strip()]
    description = _description(soup, root)

    label = h1s[0] if h1s and len(h1s[0].split()) <= 6 else (segments[0] if segments and len(segments[0].split()) <= 6 else '')
    name = (_extended(label, segments[:1] + heads[:12] + [description or '']) or label) if label else ''
    name = _title_case(name)
    names_service = any(_NOUN.match(m.group()) for m in _tokens(name))

    question = None
    body = ' '.join(t for t in (_text(p) for p in root.find_all(['p', 'li'])) if t)
    if not name or not names_service or len(name) > NAME_MAX or re.search(r'[<>]', name):
        name, question = '', 'name'
    else:
        # The text must talk about the service the heading names: a "Local SEO" heading over a text about software is unclear.
        stop = {'service', 'solution', 'and'} | {_key(w) for p in _KNOWN_PLACES for w in p.split()}
        own = [_key(m.group()) for m in _tokens(name) if m.group() != '&']
        own = [w for w in own if w not in stop]
        said = {_key(m.group()) for m in _tokens(f'{description or ""} {body}')}
        nouns = [w for w in own if _NOUN.match(w)] or own
        if own and not any(w in said for w in nouns):
            question = 'name'
    if not description:
        question = question or 'description'
    return {
        'name': name or None,
        'service_type': _GENERIC_TAIL.sub('', name).strip() or None if name else None,
        'description': description,
        'area_served': _area_served(_text(root), f'{" ".join(h1s)} {title}'),
        'question': question,
    }
