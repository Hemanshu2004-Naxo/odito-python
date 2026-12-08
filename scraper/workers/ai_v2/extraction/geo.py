"""
Extraction: GEO signals.

Reads the clinic (LocalBusiness) entities from schema extraction, the page's
own HTML and text, and optional customer-confirmed business facts, and
produces the GEO sub-document for ai_pages.

All output stored under ai_pages["geo"]. Keys that existed before are kept
with the same meaning (target_city, city_in_h1, city_in_first_100,
maps_embed_present, hreflang, schema_nap, visible_nap, nap_consistent,
same_as_links, geocoords, opening_hours); the new keys (city, opening,
maps, nap, entities) carry the evidence the GEO rules now evaluate.

Each signal is computed from its own evidence:
  - city:  confirmed business city first, else the clinic schema city with
           neighbourhoods dropped; checked in the H1 OR the opening main
           content (site header/nav/footer chrome excluded).
  - maps:  any Google Maps embed (src / data-src / data-lazy-src, https or
           protocol-relative) — independent of LocalBusiness detection; a
           directions link or schema hasMap counts when it points at a
           clinic entity's location.
  - nap:   each clinic entity's own telephone against the phone numbers
           visible on the page; absent evidence is "insufficient", never a
           mismatch.
"""

import re
from typing import Any
from urllib.parse import unquote_plus, urlparse


# ── Maps ──────────────────────────────────────────────────────────────────────

# Google Maps embed URL: https://www.google.com/maps/embed?..., //www.google.com/maps/embed?...,
# https://maps.google.com/maps?...&output=embed, https://www.google.com/maps/d/embed?mid=... (My Maps).
_MAPS_EMBED_URL = re.compile(
    r"^(?:https?:)?//(?:www\.|maps\.)?google\.[a-z.]{2,8}/maps(?:/d)?/embed\b"
    r"|^(?:https?:)?//(?:www\.|maps\.)?google\.[a-z.]{2,8}/maps\b[^\"'\s]*[?&]output=embed\b",
    re.IGNORECASE,
)
# Fallback for when the HTML cannot be parsed: any src-like attribute holding an embed URL.
_MAPS_EMBED_ATTR = re.compile(
    r"""(?:\bsrc|\bdata-[\w-]*src)\s*=\s*["']\s*(?:https?:)?//(?:www\.|maps\.)?google\.[a-z.]{2,8}/maps(?:/d)?/embed""",
    re.IGNORECASE,
)
# Directions / place links a visitor can follow to the clinic.
_DIRECTIONS_URL = re.compile(
    r"^(?:https?:)?//(?:"
    r"(?:www\.|maps\.)?google\.[a-z.]{2,8}/maps(?:/|\?|$)"
    r"|maps\.google\.[a-z.]{2,8}/"
    r"|maps\.apple\.com/"
    r")",
    re.IGNORECASE,
)
# Short links cannot be checked for which place they open — reported, never accepted.
_SHORT_MAPS_URL = re.compile(r"^(?:https?:)?//(?:maps\.app\.goo\.gl|goo\.gl/maps)/", re.IGNORECASE)
_COORD_PAIR = re.compile(r"(-?\d{1,2}\.\d{3,})\s*,\s*(-?\d{1,3}\.\d{3,})")
_COORD_TOLERANCE_DEG = 0.01  # ~1 km

from .locale import hreflang_signals  # noqa: E402  (hreflang parsing lives with the other locale signals)

# ── Phones ────────────────────────────────────────────────────────────────────

_PHONE_PATTERN = re.compile(r"(?<![\w/.:-])(\+?\d[\d\s\-().]{6,}\d)(?![\w/])")
_DATE_LIKE = re.compile(r"^\d{4}[-./]\d{1,2}[-./]\d{1,2}$|^\d{1,2}[-./]\d{1,2}[-./]\d{2,4}$")

# ── Opening content ───────────────────────────────────────────────────────────

_CHROME_TAGS = ("script", "style", "noscript", "template", "header", "nav", "footer", "aside", "form", "iframe", "svg")
_CHROME_ROLES = {"banner", "navigation", "contentinfo", "complementary", "search"}
# Class / id tokens of site-wide chrome blocks (top bars with phone + timings, menus, breadcrumbs, cookie bars, popups).
_CHROME_TOKEN = re.compile(
    r"(?:^|[-_])(?:top[-_]?bar|topbar|top[-_]?header|site[-_]?header|masthead|navbar|nav|menu|breadcrumbs?|"
    r"breadcrumbrow|cookie|modal|popup|sidebar|widget|footer)(?:$|[-_])",
    re.IGNORECASE,
)
_OPENING_WORDS = 100


def _normalize_str(value: Any) -> str | None:
    if not value:
        return None
    return str(value).strip().lower()


def _soup(raw_html: str):
    if not raw_html:
        return None
    try:
        from bs4 import BeautifulSoup
        return BeautifulSoup(raw_html, "lxml")
    except Exception:
        return None


def _is_chrome(el) -> bool:
    if getattr(el, "attrs", None) is None:
        return False
    if (el.get("role") or "").lower() in _CHROME_ROLES:
        return True
    tokens = list(el.get("class") or []) + ([el.get("id")] if el.get("id") else [])
    return any(_CHROME_TOKEN.search(str(t)) for t in tokens)


def _visible_soup(raw_html: str):
    """A parsed copy of the page with scripts/styles (incl. JSON-LD) removed: what a visitor can read."""
    soup = _soup(raw_html)
    if soup is None:
        return None
    for el in soup.find_all(["script", "style", "noscript", "template"]):
        el.decompose()
    return soup


def opening_main_text(raw_html: str, words: int = _OPENING_WORDS) -> tuple[str, str]:
    """
    The opening copy of the page's main content: the first `words` words after
    the main H1 (or from the start of the content when there is no H1), with
    site-wide chrome (header/nav/footer/aside, top bars, menus, breadcrumbs,
    popups) removed. Returns (text, source).
    """
    soup = _soup(raw_html)
    if soup is None:
        return "", "unavailable"
    for el in soup.find_all(_CHROME_TAGS):
        el.decompose()
    # Never strip the document/content roots or anything that holds the H1
    # (body classes like "et_secondary_nav_enabled" would otherwise read as chrome).
    protected = {id(p) for h in soup.find_all("h1") for p in h.parents}
    protected |= {id(h) for h in soup.find_all("h1")}
    for el in [e for e in soup.find_all(True) if e.name not in ("html", "body", "main", "article") and id(e) not in protected and _is_chrome(e)]:
        if not getattr(el, "decomposed", False):
            el.decompose()
    root = soup.find("main") or soup.find(attrs={"role": "main"}) or soup.find("article") or soup.body or soup
    h1 = root.find("h1") if root else None
    if h1 is not None:
        parts = []
        for s in h1.find_all_next(string=True):
            if h1 in s.parents:
                continue
            parts.append(s)
            if sum(len(p.split()) for p in parts) >= words:
                break
        text = " ".join(" ".join(parts).split()[:words])
        return text, "after_h1"
    text = " ".join(root.get_text(" ", strip=True).split()[:words]) if root else ""
    return text, "main_content_start"


# ── City ──────────────────────────────────────────────────────────────────────

def _contains_word(haystack: str, needle: str) -> bool:
    if not haystack or not needle:
        return False
    return re.search(r"(?<!\w)" + re.escape(needle.lower()) + r"(?!\w)", haystack.lower()) is not None


def resolve_city(business_context: dict | None, entities: list[dict]) -> dict:
    """
    The city GEO-063 checks for.

    1. A customer-confirmed city (business_context.verified_city).
    2. Otherwise the clinic schema's addressLocality values, dropping any
       locality that another entity places inside a broader locality it also
       names (an entity with addressLocality "Parel" and addressRegion
       "Mumbai", next to an entity whose addressLocality is "Mumbai", makes
       Parel the neighbourhood and Mumbai the city).
    3. Otherwise None (the rule skips).
    """
    ctx = business_context or {}
    if ctx.get("verified_city"):
        return {"city": ctx["verified_city"], "candidates": [ctx["verified_city"]], "source": ctx.get("verified_city_source") or "business_context"}

    pairs = [((e.get("address") or {}).get("city"), (e.get("address") or {}).get("region")) for e in entities]
    localities: list[str] = []
    for loc, _ in pairs:
        if isinstance(loc, str) and loc.strip() and loc.strip().lower() not in [l.lower() for l in localities]:
            localities.append(loc.strip())
    lower = {l.lower() for l in localities}
    neighbourhoods = {
        loc.strip().lower() for loc, region in pairs
        if isinstance(loc, str) and isinstance(region, str)
        and region.strip().lower() in lower and region.strip().lower() != loc.strip().lower()
    }
    cities = [l for l in localities if l.lower() not in neighbourhoods]
    if not cities:
        return {"city": None, "candidates": [], "source": None}
    return {"city": cities[0], "candidates": cities, "source": "schema.addressLocality", "neighbourhoods_ignored": sorted(neighbourhoods)}


# ── Maps ──────────────────────────────────────────────────────────────────────

def _coords_in(url: str) -> list[tuple[float, float]]:
    out = []
    for lat, lng in _COORD_PAIR.findall(unquote_plus(url or "")):
        try:
            out.append((float(lat), float(lng)))
        except ValueError:
            pass
    return out


def _points_at_entity(url: str, entities: list[dict]) -> bool:
    """A maps URL points at a clinic when it carries that clinic's coordinates, name or postal code."""
    text = unquote_plus(url or "").lower()
    for lat, lng in _coords_in(url):
        for e in entities:
            g = e.get("geo") or {}
            if g.get("present") and abs(g["latitude"] - lat) <= _COORD_TOLERANCE_DEG and abs(g["longitude"] - lng) <= _COORD_TOLERANCE_DEG:
                return True
    for e in entities:
        name = _normalize_str(e.get("name"))
        postal = _normalize_str((e.get("address") or {}).get("postal"))
        if name and len(name) >= 4 and name in text.replace("+", " "):
            return True
        if postal and len(postal.replace(" ", "")) >= 4 and postal.replace(" ", "") in text.replace(" ", ""):
            return True
    return False


def detect_maps(raw_html: str, entities: list[dict]) -> dict:
    soup = _soup(raw_html)
    embeds: list[str] = []
    links_relevant: list[str] = []
    links_unverified: list[str] = []
    if soup is not None:
        for frame in soup.find_all("iframe"):
            for attr, value in frame.attrs.items():
                if isinstance(value, str) and _MAPS_EMBED_URL.search(value.strip()):
                    embeds.append(value.strip())
                    break
        # lxml keeps <noscript> content as text; look inside it too (lazy-load plugins duplicate the iframe there).
        for ns in soup.find_all("noscript"):
            inner = _soup(ns.decode_contents()) if ns.string is None else _soup(ns.string)
            if inner is None:
                continue
            for frame in inner.find_all("iframe"):
                for value in frame.attrs.values():
                    if isinstance(value, str) and _MAPS_EMBED_URL.search(value.strip()):
                        embeds.append(value.strip())
                        break
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if _SHORT_MAPS_URL.search(href):
                links_unverified.append(href)
            elif _DIRECTIONS_URL.search(href) and not _MAPS_EMBED_URL.search(href):
                (links_relevant if _points_at_entity(href, entities) else links_unverified).append(href)
    elif raw_html and _MAPS_EMBED_ATTR.search(raw_html):
        embeds.append("(embed found in raw HTML)")

    has_map_relevant, has_map_other = [], []
    for e in entities:
        for url in e.get("has_map") or []:
            coords = _coords_in(url)
            # hasMap declared ON the clinic entity is that clinic's map, unless its own coordinates say otherwise.
            if not coords or _points_at_entity(url, [e]):
                has_map_relevant.append(url)
            else:
                has_map_other.append(url)

    embeds = list(dict.fromkeys(embeds))
    return {
        "embed_present":       bool(embeds),
        "embed_count":         len(embeds),
        "embeds":              embeds[:3],
        "directions_links":    list(dict.fromkeys(links_relevant))[:5],
        "has_map":             list(dict.fromkeys(has_map_relevant))[:5],
        "directions_present":  bool(links_relevant or has_map_relevant),
        "unverified_links":    list(dict.fromkeys(links_unverified + has_map_other))[:5],
    }


# ── Phones / NAP ──────────────────────────────────────────────────────────────

def phone_digits(value: Any) -> str:
    s = str(value or "").strip()
    d = re.sub(r"\D", "", s)
    if s.startswith("00"):
        d = d[2:]
    return d


def phones_equivalent(a: Any, b: Any) -> bool:
    """
    True when two phone strings are the same number written differently:
    "+91 84476 37606" == "8447637606" == "084476-37606". Different subscriber
    numbers never match ("0674 617 2561" != "8447637606"); a prefix is only
    absorbed when it is a 1-3 digit country code or a single trunk 0.
    """
    x, y = phone_digits(a), phone_digits(b)
    if len(x) < 7 or len(y) < 7:
        return False
    if x == y:
        return True
    # A single leading trunk "0" ("08447637606") is not part of the number.
    x0 = x[1:] if x.startswith("0") and len(x) > 8 else x
    y0 = y[1:] if y.startswith("0") and len(y) > 8 else y
    if x0 == y0:
        return True
    long_, short = (x0, y0) if len(x0) >= len(y0) else (y0, x0)
    return len(short) >= 8 and long_.endswith(short) and 1 <= len(long_) - len(short) <= 3


def visible_phones(raw_html: str, fallback_text: str = "") -> list[str]:
    """Phone numbers a visitor can see or tap: tel: links, then number-like text runs (dates and decimals excluded)."""
    found: list[str] = []
    soup = _visible_soup(raw_html)
    text = fallback_text or ""
    if soup is not None:
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if href.lower().startswith("tel:"):
                found.append(unquote_plus(href[4:]).strip())
        text = soup.get_text(" ", strip=True)
    for cand in _PHONE_PATTERN.findall(text):
        c = cand.strip()
        digits = phone_digits(c)
        if not 9 <= len(digits) <= 13 or _DATE_LIKE.match(c) or re.fullmatch(r"\d+\.\d+", c):
            continue
        found.append(c)
    out: list[str] = []
    for p in found:
        if phone_digits(p) and not any(phones_equivalent(p, q) for q in out):
            out.append(p)
    return out


def compare_nap(entities: list[dict], phones_seen: list[str], visible_text: str) -> dict:
    """
    Compare each clinic entity's main telephone with the phones visible on the page.

    status:
      consistent   - at least one entity's telephone is shown on the page and no
                     shown number contradicts a single-entity site
      mismatch     - the page shows phone numbers, none of which is any clinic
                     entity's telephone (both sides present and different)
      insufficient - a side is missing (no entity telephone, or no visible phone)
    contactPoint numbers (e.g. "customer support") are a different contact
    role: reported, never compared against the main number.
    """
    comparisons = []
    schema_phones = []
    for e in entities:
        tel = e.get("telephone")
        if not tel:
            continue
        schema_phones.append(tel)
        match = next((p for p in phones_seen if phones_equivalent(tel, p)), None)
        comparisons.append({
            "entity":       e.get("name") or e.get("id") or "/".join(e.get("types") or []),
            "entity_id":    e.get("id"),
            "role":         "telephone",
            "schema_value": tel,
            "visible_match": match,
            "shown":        match is not None,
        })
    contact_points = [
        {"entity": e.get("name") or e.get("id"), "role": cp.get("contact_type") or "contactPoint", "schema_value": cp["telephone"],
         "shown": any(phones_equivalent(cp["telephone"], p) for p in phones_seen)}
        for e in entities for cp in (e.get("contact_points") or [])
    ]
    names = [e.get("name") for e in entities if e.get("name")]
    name_shown = any(_contains_word(visible_text, n) for n in names) if names else None

    if not comparisons or not phones_seen:
        status = "insufficient"
    elif any(c["shown"] for c in comparisons):
        status = "consistent"
    else:
        status = "mismatch"
    return {
        "status":         status,
        "comparisons":    comparisons,
        "contact_points": contact_points,
        "schema_phones":  schema_phones,
        "visible_phones": phones_seen[:10],
        "name_shown":     name_shown,
    }


def extract_geo(
    page_data: dict[str, Any],
    schema: dict[str, Any],
    raw_html: str = "",
    content_sig: dict[str, Any] | None = None,
    business_context: dict[str, Any] | None = None,
    site_locale: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Extract GEO signals.

    Args:
        page_data:   document from seo_page_data / seo_ai_visibility.
        schema:      already-extracted schema sub-document (from schema.py).
        raw_html:    raw HTML string (Maps, opening content, visible phones, hreflang).
        content_sig: output of extract_content() — provides the h1 list and the
                     first_100_words fallback used when there is no raw HTML.
        business_context: optional {"verified_city", "verified_city_source"}.
        site_locale: optional site-wide language / hreflang use (locale.build_site_locale_context).

    Returns:
        GEO sub-document for ai_pages.
    """
    lb = schema.get("local_business") or {}
    entities: list[dict] = list(schema.get("local_businesses") or ([lb] if lb.get("present") else []))
    lb_addr = lb.get("address", {}) or {}
    geo_coords = lb.get("geo", {}) or {}
    hours = lb.get("opening_hours", {}) or {}

    # ── H1 list / fallback opening text ──────────────────────────────────────
    if content_sig:
        h1_list: list = content_sig.get("h1", []) or []
        first_100_fallback: str = content_sig.get("first_100_words", "") or ""
    else:
        heading_metrics: dict = page_data.get("heading_metrics", {}) or {}
        h1_list = heading_metrics.get("h1", []) or []
        body_text_raw: str = (
            (page_data.get("main_content", {}) or {}).get("text", "")
            or page_data.get("body_text", "")
            or ""
        )
        first_100_fallback = " ".join(body_text_raw.split()[:100])

    opening_text, opening_source = opening_main_text(raw_html) if raw_html else ("", "unavailable")
    if not opening_text:
        opening_text, opening_source = first_100_fallback, "content_first_100"

    # ── City in H1 OR opening main content ───────────────────────────────────
    city_info = resolve_city(business_context, entities)
    candidates = city_info["candidates"]
    city_in_h1 = next((c for c in candidates if any(_contains_word(h, c) for h in h1_list if isinstance(h, str))), None)
    city_in_opening = next((c for c in candidates if _contains_word(opening_text, c)), None)

    # ── Maps ──────────────────────────────────────────────────────────────────
    maps = detect_maps(raw_html, entities) if raw_html else {
        "embed_present": False, "embed_count": 0, "embeds": [], "directions_links": [], "has_map": [],
        "directions_present": False, "unverified_links": [],
    }
    if not raw_html:
        rel = [u for e in entities for u in (e.get("has_map") or []) if not _coords_in(u) or _points_at_entity(u, [e])]
        maps["has_map"], maps["directions_present"] = rel[:5], bool(rel)

    # ── Hreflang (with the site's own language use — see extraction/locale.py) ─
    hreflang = hreflang_signals(raw_html, page_data.get("url", "") or "", page_data, site_locale)

    # ── Visible NAP ───────────────────────────────────────────────────────────
    body_text: str = (
        (page_data.get("main_content", {}) or {}).get("text", "")
        or page_data.get("body_text", "")
        or ""
    )
    vsoup = _visible_soup(raw_html) if raw_html else None
    visible_text = vsoup.get_text(" ", strip=True) if vsoup is not None else body_text
    phones_seen = visible_phones(raw_html, body_text) if raw_html else visible_phones("", body_text)
    nap = compare_nap(entities, phones_seen, visible_text)

    schema_phone = lb.get("telephone")
    schema_name  = lb.get("name")
    schema_city  = lb_addr.get("city")
    name_match  = bool(schema_name and _contains_word(visible_text, schema_name))
    city_match  = bool(schema_city and _contains_word(visible_text, schema_city))
    phone_match = bool(schema_phone and any(phones_equivalent(schema_phone, p) for p in phones_seen))

    # ── SameAs links (every clinic entity, de-duplicated) ────────────────────
    same_as: list = list(dict.fromkeys(s for e in entities for s in (e.get("same_as") or [])))

    return {
        "target_city":           city_info["city"],
        "city":                  city_info,
        "city_in_h1":            bool(city_in_h1),
        "city_in_first_100":     bool(city_in_opening),   # now: the opening MAIN content, chrome excluded
        "opening": {
            "source":  opening_source,
            "preview": opening_text[:300],
        },
        "maps_embed_present":    maps["embed_present"],
        "maps":                  maps,
        "hreflang":       hreflang,
        "schema_nap": {
            "name":      schema_name,
            "address":   lb_addr.get("street"),
            "city":      schema_city,
            "phone":     schema_phone,
            "complete":  bool(schema_name and lb_addr.get("street") and schema_phone),
        },
        "visible_nap": {
            "phone_found":   phones_seen[0] if phones_seen else None,
            "phones":        phones_seen[:10],
            "name_in_text":  name_match,
            "city_in_text":  city_match,
            "phone_in_text": phone_match,
        },
        # True / False only when both sides were comparable; None = insufficient evidence.
        "nap_consistent": {"consistent": True, "mismatch": False}.get(nap["status"]),
        "nap":            nap,
        "same_as_links":  same_as,
        "geocoords": {
            "present":   geo_coords.get("present", False),
            "latitude":  geo_coords.get("latitude"),
            "longitude": geo_coords.get("longitude"),
        },
        "opening_hours": {
            "present": hours.get("present", False),
            "count":   hours.get("count", 0),
        },
        "entities": [
            {
                "id": e.get("id"), "types": e.get("types"), "name": e.get("name"),
                "geocoords_present": bool((e.get("geo") or {}).get("present")),
                "geocoords_source":  (e.get("geo") or {}).get("source"),
                "hours_present":     bool((e.get("opening_hours") or {}).get("present")),
                "hours_source":      (e.get("opening_hours") or {}).get("source"),
            }
            for e in entities
        ],
    }
