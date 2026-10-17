"""Facts about an <img> that let a later step identify the EXACT image — and tell a missing alt from an intentionally empty one.

Why this exists: the crawler used to store `alt = img.get("alt", "")`, which makes a missing alt attribute and a deliberate
`alt=""` (the correct treatment of a decorative image) the same value, and kept nothing that links the rendered <img> to the
WordPress attachment behind it. A fix that writes alt text to the media library needs both: it must not "fix" a decorative
image, and it must never guess which attachment a page image is.

Everything here is read from the markup; nothing is inferred from file names, array positions or similarity.
Additive only: no existing key of the stored image record is changed.
"""

import re
from urllib.parse import urljoin

from .image_classifier import TRACKING, classify_image, has_pixel_dimensions

_WP_IMAGE_CLASS = re.compile(r"^wp-image-(\d+)$")
MAX_SRCSET_URLS = 12
MAX_TEXT = 200


def alt_state(img) -> str:
    """'missing' (no alt attribute), 'empty' (alt="" — decorative by the author's choice), 'present' (non-blank alt),
    'blank' (alt that is only whitespace — treated as empty by assistive tech but not an author's clean empty)."""
    if not img.has_attr("alt"):
        return "missing"
    value = img.get("alt")
    if value is None or value == "":
        return "empty"
    return "present" if str(value).strip() else "blank"


def is_tracking_pixel(img) -> bool:
    """True for an <img> the page itself declares as 1x1 (width AND height <= 1). Dimensions only — the full decision (known
    tracking endpoints, theme/plugin/external kinds) is image_classifier.classify_image, which `image_identity_hints` applies."""
    return has_pixel_dimensions(img.get("width"), img.get("height"))


def wp_attachment_id(img):
    """The WordPress attachment id WordPress itself adds to inserted images as the class `wp-image-<id>`, or None.
    Only a HINT: the backend confirms it against the media library before relying on it."""
    classes = img.get("class") or []
    if isinstance(classes, str):
        classes = classes.split()
    found = {int(m.group(1)) for c in classes if (m := _WP_IMAGE_CLASS.match(c))}
    return found.pop() if len(found) == 1 else None  # two different ids on one tag is ambiguous: no hint


def srcset_urls(img, base_url: str) -> list:
    """Absolute candidate URLs from srcset / data-srcset (responsive and lazy-loaded variants of the same image)."""
    out = []
    for attr in ("srcset", "data-srcset", "data-lazy-srcset"):
        raw = img.get(attr)
        if not raw:
            continue
        # A data: URI contains a comma, which would break the split — drop those entries (and their descriptor) first.
        cleaned = re.sub(r"data:[^\s]+(?:\s+\d+(?:\.\d+)?[wx])?", "", str(raw))
        for part in cleaned.split(","):
            token = part.strip().split(" ")[0].strip()
            if not token or token.startswith("data:"):
                continue
            url = urljoin(base_url, token)
            if url not in out:
                out.append(url)
            if len(out) >= MAX_SRCSET_URLS:
                return out
    return out


def lazy_src(img, base_url: str):
    """The real URL of a lazy-loaded image (data-src / data-lazy-src / data-original), absolute, or None."""
    for attr in ("data-src", "data-lazy-src", "data-original"):
        raw = img.get(attr)
        if raw and not str(raw).startswith("data:"):
            return urljoin(base_url, str(raw).strip())
    return None


def _text(node, limit=MAX_TEXT):
    if node is None:
        return None
    text = " ".join(node.get_text(" ", strip=True).split())
    return text[:limit] or None


def image_identity_hints(img, base_url: str) -> dict:
    """Everything additive the stored image record gains."""
    figure = img.find_parent("figure")
    link = img.find_parent("a")
    role = (img.get("role") or "").strip().lower() or None
    in_noscript = img.find_parent("noscript") is not None
    resource = classify_image(
        urljoin(base_url, str(img.get("src") or "")), page_url=base_url, width=img.get("width"), height=img.get("height"),
        in_noscript=in_noscript, lazy_src=lazy_src(img, base_url),
    )
    return {
        "alt_state": alt_state(img),
        # What kind of resource this is (image_classifier). Only a tracking endpoint is withheld from the findings.
        "resource_kind": resource["kind"],
        "tracking_pixel": resource["kind"] == TRACKING,
        "in_noscript": in_noscript,
        "wp_attachment_id": wp_attachment_id(img),
        "srcset_urls": srcset_urls(img, base_url),
        "lazy_src": lazy_src(img, base_url),
        "role": role,
        "aria_hidden": str(img.get("aria-hidden", "")).strip().lower() == "true",
        "in_link": link is not None,
        # Context a person (or a later, evidence-based suggestion) can use — never used to IDENTIFY the image.
        "figcaption": _text(figure.find("figcaption")) if figure is not None else None,
        "link_text": _text(link) if link is not None else None,
        "link_title": (link.get("title") or "").strip()[:MAX_TEXT] or None if link is not None else None,
        # The link's own accessible name when it is given as an attribute (aria-label), so an image with alt="" inside such a link is
        # recognised as correctly decorative and is not mistaken for a missing description.
        "link_label": (link.get("aria-label") or "").strip()[:MAX_TEXT] or None if link is not None else None,
    }
