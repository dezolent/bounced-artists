"""Website paths are independent of the stable slugs in the published catalog."""

from django.core.exceptions import ValidationError
from django.core.validators import DomainNameValidator, RegexValidator


validate_path = RegexValidator(
    r"\A/(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+/?\Z",
    "Enter a path such as /stream/do-u-feel-it without a domain, query or fragment.",
)
validate_domain = DomainNameValidator(accept_idna=False)


def default_path(domain, slug, *, release):
    # The Dezolent importer namespaces its API identifiers by target type.
    if domain.lower() == "dezolent.com":
        if release and slug.startswith("album-") and slug != "album-":
            return "/stream/albums/" + slug.removeprefix("album-")
        if not release and slug.startswith("track-") and slug != "track-":
            return "/stream/" + slug.removeprefix("track-")
    return "/stream/" + slug


def website_url(domain, path):
    # Older Website records store free text. Never turn credentials or a URL
    # entered as a domain into a clickable link.
    try:
        validate_domain(domain)
        validate_path(path)
    except ValidationError:
        return ""
    if domain.lower().rstrip(".").endswith((".internal", ".local", ".localhost")):
        return ""
    return f"https://{domain}{path}"


def possible_slugs(path):
    """Limit checks for collisions with older records that have no override."""
    leaf = path.rsplit("/", 1)[-1]
    return (leaf, "track-" + leaf, "album-" + leaf)
