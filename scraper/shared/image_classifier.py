"""What KIND of resource an <img> URL is — so the alt-text audit only reports images a person can actually describe.

The crawler collects every <img>, and a page carries more than content images: measurement pixels (the Facebook Pixel's
<noscript> fallback, LinkedIn/Google Ads/Bing beacons), theme and plugin assets, data: URIs, images hosted on another site. Reporting
a tracker as "missing alt text" is a false positive, and offering it to the WordPress media-library fix is worse.

Evidence used, in order (all of it from the page itself — nothing is fetched):
  1. a data: URI;
  2. a KNOWN tracking endpoint — host AND path, never a host alone (facebook.com/tr is a pixel, facebook.com/<anything else> is not);
  3. a 1x1 size the page itself declares (width AND height <= 1);
  4. the URL path: /wp-content/uploads/ (media library), /wp-content/themes/, /wp-content/plugins/, /wp-includes/;
  5. the host: another site's image is `external_image`.

Only `tracking_endpoint` is excluded from the findings. Every other kind stays reported exactly as before; the kind is recorded so
the fix workflow can explain precisely why an image cannot be edited through the media library.

The backend mirrors the URL rules in odito_backend/.../mediaFix/imageResource.js; both are tested against
shared/fixtures/image_resource_cases.json so they cannot drift apart.
"""

import re
from urllib.parse import urlsplit

TRACKING = "tracking_endpoint"
DATA_URL = "data_url"
WP_MEDIA = "wp_media"
THEME_ASSET = "theme_asset"
PLUGIN_ASSET = "plugin_asset"
CORE_ASSET = "core_asset"
EXTERNAL = "external_image"
CONTENT = "content_image"

# (host, path regex): a host matches itself and any subdomain. The PATH is part of the evidence on purpose.
TRACKING_ENDPOINTS = (
    ("facebook.com", r"^/tr/?$"),
    ("ads.linkedin.com", r"^/collect"),
    ("doubleclick.net", r"^/(pagead|activity|ddm)/|^/(r/)?collect"),
    ("googleadservices.com", r"^/pagead/"),
    ("google.com", r"^/(pagead/|ads/ga-audiences)"),
    ("google-analytics.com", r"^/(r/|j/|g/)?collect|^/__utm\.gif"),
    ("analytics.twitter.com", r"^/i/adsct"),
    ("t.co", r"^/i/adsct"),
    ("bat.bing.com", r"^/action/"),
    ("ct.pinterest.com", r"^/v3/"),
    ("analytics.tiktok.com", r"^/api/v2/pixel"),
    ("tr.snapchat.com", r"^/(p|tr)"),
    ("q.quora.com", r"^/_/ad/"),
)
_COMPILED = tuple((host, re.compile(pattern, re.I)) for host, pattern in TRACKING_ENDPOINTS)


def _host(netloc: str) -> str:
    host = (netloc or "").lower().rsplit("@", 1)[-1].split(":")[0]
    return host[4:] if host.startswith("www.") else host


def _parts(url):
    try:
        u = urlsplit(url if not str(url).startswith("//") else "https:" + str(url))
    except ValueError:
        return "", ""
    return _host(u.netloc), u.path or ""


def is_tracking_endpoint(url) -> bool:
    host, path = _parts(url)
    if not host:
        return False
    return any((host == h or host.endswith("." + h)) and rx.search(path) for h, rx in _COMPILED)


def _declared_px(value):
    m = re.fullmatch(r"\s*(\d+)\s*(?:px)?\s*", str(value)) if value is not None else None
    return int(m.group(1)) if m else None


def has_pixel_dimensions(width, height) -> bool:
    """The page itself declares the image as 1x1 (or smaller): width AND height must both be plain pixel sizes <= 1."""
    w, h = _declared_px(width), _declared_px(height)
    return w is not None and h is not None and w <= 1 and h <= 1


def classify_image(src, page_url=None, width=None, height=None, in_noscript=False, lazy_src=None) -> dict:
    """{"kind", "actionable", "evidence"} for one image. `actionable` is False only for a tracking endpoint."""
    url = str(src or "").strip()
    # A lazy-load placeholder is a data: URI; the image the reader gets is the real URL behind it.
    if url.startswith("data:") and lazy_src and not str(lazy_src).startswith("data:"):
        url = str(lazy_src).strip()

    if url.startswith("data:"):
        return _result(DATA_URL, ["The image is an inline data: URI, not a file."])
    if is_tracking_endpoint(url):
        return _result(TRACKING, ["The URL is a known analytics/advertising tracking endpoint."])
    if has_pixel_dimensions(width, height):
        ev = ["The page declares the image as 1x1 pixels."]
        if in_noscript:
            ev.append("It sits inside <noscript>, the usual place for a pixel's no-JavaScript fallback.")
        return _result(TRACKING, ev)

    host, path = _parts(url)
    lowered = path.lower()
    if "/wp-content/uploads/" in lowered:
        return _result(WP_MEDIA, ["The path is inside the WordPress uploads (media library) folder."])
    if "/wp-content/themes/" in lowered:
        return _result(THEME_ASSET, ["The path is inside a WordPress theme folder."])
    if "/wp-content/plugins/" in lowered:
        return _result(PLUGIN_ASSET, ["The path is inside a WordPress plugin folder."])
    if "/wp-includes/" in lowered:
        return _result(CORE_ASSET, ["The path is a WordPress core file."])

    page_host, _ = _parts(page_url) if page_url else ("", "")
    if host and page_host and host != page_host:
        return _result(EXTERNAL, ["The image is served from a different host than the page."])
    return _result(CONTENT, [])


def decorative_by_evidence(role=None, aria_hidden=False, alt_state=None, in_link=False, link_name=None):
    """Why an image is DECORATIVE on the evidence of its own markup — or None when nothing says so.

    An empty alt on its own is NOT evidence: a theme or page builder outputs alt="" whenever its field is blank, which is a missing
    description, not an author's choice. Only these count:
      explicit   role="presentation"/"none" or aria-hidden="true": the author removed it from the accessibility tree
      link_name  alt="" on an image inside a link that already has its own name (text, title or aria-label) — the standard pattern
    Either way, an image that is the ONLY content of an unnamed link is never decorative: removing its alt leaves the link nameless.
    """
    if in_link and not (link_name or "").strip():
        return None
    if str(role or "").strip().lower() in ("presentation", "none") or aria_hidden:
        return "explicit_decorative"
    if alt_state == "empty" and in_link:
        return "named_link"
    return None


def decorative_reason_for_record(image: dict):
    """decorative_by_evidence for a stored crawl image record (snake_case keys)."""
    return decorative_by_evidence(
        role=image.get("role"), aria_hidden=bool(image.get("aria_hidden")), alt_state=image.get("alt_state"),
        in_link=bool(image.get("in_link")), link_name=image.get("link_label") or image.get("link_title") or image.get("link_text"),
    )


def decorative_reason_for_snapshot(snapshot: dict):
    """decorative_by_evidence for a persisted finding's before_snapshot (camelCase keys)."""
    s = snapshot or {}
    return decorative_by_evidence(
        role=s.get("role"), aria_hidden=bool(s.get("ariaHidden")), alt_state=s.get("altState"),
        in_link=bool(s.get("inLink")), link_name=s.get("linkLabel") or s.get("linkTitle") or s.get("linkText"),
    )


def classify_image_record(image: dict, page_url=None) -> dict:
    """Classify a stored crawl image record (src, width, height, lazy_src ...). Works on crawls that predate the hints."""
    return classify_image(
        image.get("src"), page_url=page_url, width=image.get("width"), height=image.get("height"),
        in_noscript=bool(image.get("in_noscript")), lazy_src=image.get("lazy_src"),
    )


def _result(kind, evidence):
    return {"kind": kind, "actionable": kind != TRACKING, "evidence": evidence}
