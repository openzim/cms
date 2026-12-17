from urllib.parse import urlsplit, urlunsplit

from cms_backend.context import Context


def to_internal_url(url: str) -> str:
    """
    Rewrite a public-facing URL hostname to the internal service address, if mapped.
    """
    parts = urlsplit(url)
    internal_host = Context.internal_host_mapping.get(parts.hostname or "")
    if internal_host is None:
        return url
    return urlunsplit(parts._replace(scheme="http", netloc=internal_host))
