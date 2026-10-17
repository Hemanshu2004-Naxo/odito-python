"""
Images SEO Rules
Rules for image optimization, alt text, and performance.
"""

from ..base_seo_rule import BaseSEORuleV2
from scraper.shared.image_classifier import classify_image_record, decorative_reason_for_record


class BrokenImagesRule(BaseSEORuleV2):
    rule_id = "broken_images"
    rule_no = 79
    category = "Images"
    severity = "medium"
    description = "Broken images degrade UX, waste page requests, and leave alt text orphaned"

    def evaluate(self, normalized, job_id, project_id, url):
        issues = []
        images = normalized.get("images", [])

        for image in images:
            status = image.get("status")
            if status and status >= 400:
                issues.append(self.create_issue(
                    job_id, project_id, url,
                    "Broken Image",
                    f"Image {image.get('src')} returns {status}",
                    "200 OK status for all images",
                    data_key="images",
                    data_path=f"images.{image.get('src')}"
                ))
        
        return issues


class ImageFileSizeRule(BaseSEORuleV2):
    rule_id = "image_file_size"
    rule_no = 80
    category = "Images"
    severity = "medium"
    description = "Oversized images are the biggest contributor to slow page load times"

    def evaluate(self, normalized, job_id, project_id, url):
        issues = []
        images = normalized.get("images", [])
        
        for image in images:
            size = image.get("size")
            if size and size > 100 * 1024:  # 100KB in bytes
                size_kb = size / 1024
                issues.append(self.create_issue(
                    job_id, project_id, url,
                    "Large Image File",
                    f"Image size: {size_kb:.1f}KB for {image.get('src')}",
                    "Image < 100KB (hero images < 200KB)",
                    data_key="images",
                    data_path=f"images.{image.get('src')}.size"
                ))
        
        return issues


class ImagesMissingAltTextRule(BaseSEORuleV2):
    rule_id = "images_missing_alt_text"
    rule_no = 81
    category = "Images"
    severity = "high"
    description = "Missing alt text loses accessibility compliance, image search ranking, and AEO signals"

    def evaluate(self, normalized, job_id, project_id, url):
        issues = []
        images = normalized.get("images", [])

        # The SAME image file can be used more than once on a page (a header logo and a footer logo), each with its own alt. A finding is
        # per image file, so record how its uses split: "1 of 2 uses has no alt" is a different statement from "the image has no alt".
        uses = {}
        for image in images:
            u = uses.setdefault(image.get("src") or "", {"total": 0, "withAlt": 0})
            u["total"] += 1
            if (image.get("alt") or "").strip():
                u["withAlt"] += 1

        for image in images:
            # A tracking endpoint or declared 1x1 measurement pixel (e.g. the Facebook Pixel <noscript> fallback) is not a content
            # image: nothing to describe, no media-library file to fix. Classified from the stored record itself, so a crawl
            # that predates the extraction hints is judged the same way. Every other resource kind is reported as before.
            resource = classify_image_record(image, page_url=url)
            if not resource["actionable"]:
                continue
            # A decorative image is not a finding: its author removed it from the accessibility tree (role/aria-hidden), or it sits in a
            # link that already has a name. An empty alt ALONE is not proof (a builder prints alt="" when its field is blank), so those
            # stay findings and are reviewed. An image that is the only content of an unnamed link is never decorative.
            if decorative_reason_for_record(image):
                continue
            alt = image.get("alt")
            if alt is None or alt == "":
                src = image.get("src") or ""
                issues.append(self.create_issue(
                    job_id, project_id, url,
                    "Images Missing Alt Text",
                    src,
                    "Descriptive alt text for all content images",
                    data_key="images",
                    data_path=f"images.{src}.alt",
                    # The identity facts a later fix needs (all additive; detection above is unchanged):
                    # altState tells a MISSING attribute from an intentionally EMPTY alt=""; the rest identify the exact
                    # image without guessing (see shared/image_identity.py). "unknown" = crawled before these existed.
                    before_snapshot={
                        "type": "image_alt", "src": src, "imageUrl": src, "alt": None,
                        "altState": image.get("alt_state") or "unknown",
                        "resourceKind": resource["kind"],
                        "inNoscript": bool(image.get("in_noscript")),
                        "wpAttachmentId": image.get("wp_attachment_id"),
                        "srcsetUrls": image.get("srcset_urls") or [],
                        "lazySrc": image.get("lazy_src"),
                        "role": image.get("role"),
                        "ariaHidden": bool(image.get("aria_hidden")),
                        "inLink": bool(image.get("in_link")),
                        "figcaption": image.get("figcaption"),
                        "linkText": image.get("link_text"),
                        "linkTitle": image.get("link_title"),
                        "linkLabel": image.get("link_label"),
                        # How this image file's uses on the page split: the finding is about the uses WITHOUT alt text.
                        "occurrences": {"total": uses[src]["total"], "withAlt": uses[src]["withAlt"], "withoutAlt": uses[src]["total"] - uses[src]["withAlt"]},
                    }
                ))

        return issues


class ImagesNotWebPFormatRule(BaseSEORuleV2):
    rule_id = "images_not_webp_format"
    rule_no = 82
    category = "Images"
    severity = "medium"
    description = "JPEG/PNG files are 25–50% larger than WebP — switching is a free performance win"

    def evaluate(self, normalized, job_id, project_id, url):
        issues = []
        images = normalized.get("images", [])
        
        for image in images:
            src = image.get("src", "")
            mime_type = image.get("type", "")
            
            # Check file extension or MIME type
            is_jpeg_png = any(src.lower().endswith(ext) for ext in ['.jpg', '.jpeg', '.png'])
            is_webp_avif = src.lower().endswith(('.webp', '.avif')) or mime_type.lower() in ['image/webp', 'image/avif']
            
            if is_jpeg_png and not is_webp_avif:
                issues.append(self.create_issue(
                    job_id, project_id, url,
                    "Images Not in Modern Format",
                    f"Format: {src.split('.')[-1] if '.' in src else 'unknown'} for {image.get('src')}",
                    "WebP or AVIF format",
                    data_key="images",
                    data_path=f"images.{image.get('src')}.format"
                ))
        
        return issues


class ImagesMissingDimensionsRule(BaseSEORuleV2):
    rule_id = "images_missing_dimensions"
    rule_no = 83
    category = "Images"
    severity = "medium"
    description = "Missing dimensions cause layout shift (CLS) as page loads — direct CWV impact"

    def evaluate(self, normalized, job_id, project_id, url):
        issues = []
        images = normalized.get("images", [])
        
        for image in images:
            width = image.get("width")
            height = image.get("height")
            
            if not width or not height:
                issues.append(self.create_issue(
                    job_id, project_id, url,
                    "Images Missing Dimensions",
                    f"Width: {width}, Height: {height} for {image.get('src')}",
                    "Explicit width and height attributes",
                    data_key="images",
                    data_path=f"images.{image.get('src')}.dimensions"
                ))
        
        return issues


class ImagesWithoutLazyLoadingRule(BaseSEORuleV2):
    rule_id = "images_without_lazy_loading"
    rule_no = 84
    category = "Images"
    severity = "medium"
    description = "Loading all images on page load wastes bandwidth and delays above-fold rendering"

    def evaluate(self, normalized, job_id, project_id, url):
        issues = []
        images = normalized.get("images", [])
        
        for i, image in enumerate(images):
            loading = image.get("loading")
            
            # Skip first few images (likely above-fold)
            if i < 3:
                continue
                
            if loading != "lazy":
                issues.append(self.create_issue(
                    job_id, project_id, url,
                    "Below-fold Images Without Lazy Loading",
                    f"Loading attribute: {loading} for {image.get('src')}",
                    "loading='lazy' for non-critical images",
                    data_key="images",
                    data_path=f"images.{image.get('src')}.loading"
                ))
        
        return issues


def register_image_rules(registry):
    """Register all image rules with the registry."""
    registry.register(BrokenImagesRule())
    registry.register(ImageFileSizeRule())
    registry.register(ImagesMissingAltTextRule())
    # DISABLED: Image not in modern format (rule_no: 82)
    # registry.register(ImagesNotWebPFormatRule())
    # DISABLED: Image missing dimensions (rule_no: 83)
    # registry.register(ImagesMissingDimensionsRule())
    # DISABLED: Below-fold image not lazy loaded (rule_no: 84)
    # registry.register(ImagesWithoutLazyLoadingRule())
