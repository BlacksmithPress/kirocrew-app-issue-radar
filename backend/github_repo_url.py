"""Parse a full ``https://github.com/<owner>/<repo>`` link into its two segments.

Restated from Kiro Crew's ``github_runner.parse_github_repo_url``, which an
installed app cannot import: a pure parser with no host policy in it. It is the
first guard in front of every ``gh`` argv this app builds, so it is strict:

* a full URL only (no bare ``owner/repo`` shorthand, a product decision);
* the host must be ``github.com`` or ``www.github.com`` (an SSRF guard: the link
  never chooses which server the person's ``gh`` login talks to);
* each segment is held to GitHub's own charset and width (an account login is 1 to
  39 characters, a repository name at most 100) before it reaches an argv.

``\\Z`` and not ``$`` in the segment patterns: ``$`` also matches before a final
newline, which would admit one character past the bound.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from .errors import RepoUrlError

__all__ = [
    "GITHUB_MAX_OWNER_CHARS",
    "GITHUB_MAX_REPO_CHARS",
    "GITHUB_OWNER_SEGMENT_RE",
    "GITHUB_REPO_SEGMENT_RE",
    "parse_github_repo_url",
]

GITHUB_MAX_OWNER_CHARS = 39
GITHUB_MAX_REPO_CHARS = 100
GITHUB_OWNER_SEGMENT_RE = re.compile(rf"^[A-Za-z0-9._-]{{1,{GITHUB_MAX_OWNER_CHARS}}}\Z")
GITHUB_REPO_SEGMENT_RE = re.compile(rf"^[A-Za-z0-9._-]{{1,{GITHUB_MAX_REPO_CHARS}}}\Z")

_GITHUB_HOSTS = frozenset({"github.com", "www.github.com"})


def parse_github_repo_url(link: str) -> tuple[str, str]:
    """``(owner, repo)`` from a full GitHub repository URL; :class:`RepoUrlError` otherwise."""
    if not link or not isinstance(link, str):
        raise RepoUrlError("repo link is empty")
    parsed = urlparse(link.strip())
    host = (parsed.hostname or "").lower()
    if host not in _GITHUB_HOSTS:
        raise RepoUrlError(
            f"not a github.com URL: {link!r} (expected https://github.com/<owner>/<repo>)"
        )
    parts = [p for p in (parsed.path or "").split("/") if p]
    if len(parts) < 2:
        raise RepoUrlError(f"not a full repo URL: {link!r} (expected .../<owner>/<repo>)")
    owner, repo = parts[0], re.sub(r"\.git$", "", parts[1])
    if (
        owner in (".", "..")
        or repo in (".", "..")
        or not GITHUB_OWNER_SEGMENT_RE.match(owner)
        or not GITHUB_REPO_SEGMENT_RE.match(repo)
    ):
        raise RepoUrlError(f"invalid owner/repo segment in {link!r}")
    return owner, repo
