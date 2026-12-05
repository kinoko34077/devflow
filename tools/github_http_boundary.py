"""Shared GitHub HTTP send boundary (stdlib only).

No credentials, network at import, retries, or domain response interpretation.
The caller owns the request and timeout. Never follow redirects.
"""
from __future__ import annotations

import urllib.parse
import urllib.request


class RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_no_redirect(request: urllib.request.Request, *, timeout: float):
    """Return the native response or HTTPError without a second request."""
    return urllib.request.build_opener(RejectRedirects()).open(request, timeout=timeout)


def require_github_api_url(url: str) -> str:
    """Admit only the canonical HTTPS GitHub REST/GraphQL origin.

    No caller data or URL is included in rejection diagnostics. The explicit
    default HTTPS port is equivalent; alternate hosts, userinfo and fragments
    are not. Endpoint/operation identity remains the adapter's responsibility.
    """
    if (not isinstance(url, str) or not url
            or any(ord(ch) <= 32 or ord(ch) == 127 or ch.isspace() for ch in url)
            or "\\" in url or "#" in url):
        raise ValueError("GitHub API destination rejected")
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        raise ValueError("GitHub API destination rejected") from None
    if (parts.scheme != "https"
            or parts.netloc.lower() not in ("api.github.com", "api.github.com:443")):
        raise ValueError("GitHub API destination rejected")
    return url
