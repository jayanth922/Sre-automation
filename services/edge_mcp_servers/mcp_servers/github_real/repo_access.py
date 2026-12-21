#!/usr/bin/env python3
"""Which GitHub repository a request may read, and why not when it can't.

Dependency-free like ``payload.py``, so tests can import it without PyGithub.

Three rules, each from a failure the old lookup allowed:

- A cluster with a repository and no token still names a repository. It used
  to be treated as naming none, so a public repo the dashboard called
  accessible answered "client not initialized" for a whole investigation. It
  is now read anonymously.
- Anonymous means anonymous. The host's own token is never spent on a
  repository a tenant named, or naming someone else's private repository would
  be enough to read it. The one exception is the host's own configured repo,
  which is what a single-tenant deployment is.
- A repository that can't be read is an error, never a different repository.
  The old fallback answered with the host's static repo, so a typo or an
  expired token returned another codebase's commits as evidence.
"""

from typing import Any, Callable, Dict, Optional


class RepositoryUnavailable(Exception):
    """No repository to read. The message is written for the model and the
    operator, and never starts with a bare HTTP status: the control plane reads
    a leading 404 as "no such commit", which is a finding, not an outage."""


class RepositoryResolver:
    def __init__(
        self,
        *,
        open_repo: Callable[[Optional[str], str], Any],
        static_repo: Any = None,
        static_repo_name: str = "",
        max_cached: int = 8,
    ) -> None:
        self._open_repo = open_repo
        self._static_repo = static_repo
        self._static_repo_name = static_repo_name
        self._max_cached = max_cached
        self._cache: Dict[tuple, Any] = {}

    def resolve(self, token: Optional[str], repo_name: Optional[str]) -> Any:
        if not repo_name:
            if self._static_repo is None:
                raise RepositoryUnavailable(
                    "GitHub client not initialized: no repository is set for this "
                    "cluster, and this server has no working GITHUB_TOKEN and GITHUB_REPO."
                )
            return self._static_repo
        if (
            not token
            and self._static_repo is not None
            and repo_name.lower() == self._static_repo_name.lower()
        ):
            return self._static_repo

        key = (token, repo_name)
        if key in self._cache:
            return self._cache[key]
        try:
            repo = self._open_repo(token, repo_name)
        except Exception as exc:
            raise RepositoryUnavailable(self._reason(token, repo_name, exc)) from exc
        if len(self._cache) >= self._max_cached:
            self._cache.pop(next(iter(self._cache)))
        self._cache[key] = repo
        return repo

    @staticmethod
    def _reason(token: Optional[str], repo_name: str, exc: Exception) -> str:
        status = getattr(exc, "status", None)
        if status == 401:
            why = "GitHub rejected this cluster's token as invalid or expired"
        elif status == 404 and token:
            why = "it does not exist, or this cluster's token cannot see it"
        elif status == 404:
            why = "it does not exist, or it is private and no token is saved for this cluster"
        elif status in (403, 429) and not token:
            why = "GitHub's limit on reads without a token is used up, and no token is saved"
        elif status:
            why = f"GitHub answered with status {status}"
        else:
            why = f"GitHub could not be reached ({type(exc).__name__})"
        return f"GitHub repository {repo_name} cannot be read: {why}."
