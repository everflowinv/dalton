"""What a crawler backend returns."""

from dataclasses import dataclass
from typing import Literal, Optional


FailureKind = Literal[
    "blocked",          # 401/451 — host permanently rejects us (403 falls through to Tier 2/3 because some Cloudflare configs return 403 to curl_cffi but 200 to Camoufox)
    "stealth_failed",   # Tier 3 reached but came back with no usable content
    "rate_limited",     # 429
    "infra_error",      # the host did not resolve or refused the connection at Tier 1
]


@dataclass
class CrawlOutput:
    """Raw output from a crawler backend."""

    title: str
    html: str
    markdown: str
    status: Optional[int] = None
    failure_kind: Optional[FailureKind] = None
    # DALTON-HOOK(fetch-binary-route): set when the final response payload is a
    # non-HTML binary (PDF/image reached via an extension-less redirect), so the
    # router can dispatch it to the right consumer instead of handing the model
    # binary bytes decoded into replacement-character soup.
    binary_mime: Optional[str] = None
    content_bytes: Optional[bytes] = None
    final_url: Optional[str] = None
    # DALTON-HOOK(heavy-compute-isolation): a parse TERMINATED at its budget
    # still carries its timeout wording as `markdown` — shorter than the
    # empty-page threshold downstream, so this flag tells web_fetch to pass
    # the wording through instead of "the page appears to be empty".
    parse_timeout: Optional[bool] = None
