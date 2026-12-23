#!/usr/bin/env python3
"""Resolve one commit's CI-built images to digests, verified, for compose.

Every image Sentinel runs is built once, by `.github/workflows/images.yml`,
from a commit pushed to this repository. It is tagged `sha-<commit>` in GHCR
and carries signed SLSA provenance. `resolve` turns each tag into a digest and
refuses the release unless `gh attestation verify` proves that digest was built
by that workflow, on a GitHub-hosted runner, from exactly that commit. Its
output pins every service by digest, so what runs is what CI built, and moving
a tag later changes nothing that is already deployed.

`verify-running` then checks that every Sentinel container was created from its
pinned reference and is running, which is what catches a container patched or
recreated by hand.

    release.py resolve <commit> --out .sentinel-release.env
    release.py verify-running .sentinel-release.env

Standard library only: it runs on a laptop or a bare Codespace.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import (
    Callable,
    Dict,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
)

def _repository() -> str:
    """The GitHub `owner/name` this checkout was cloned from."""
    set_by_hand = os.environ.get("SENTINEL_RELEASE_REPO", "").strip()
    if set_by_hand:
        return set_by_hand
    origin = subprocess.run(
        ["git", "-C", os.path.dirname(os.path.abspath(__file__)), "remote", "get-url", "origin"],
        capture_output=True, text=True, check=False,
    ).stdout.strip()
    found = re.search(r"[:/]([^/:]+/[^/]+?)(?:\.git)?/?$", origin)
    return found.group(1) if found else ""


REPO = _repository()
WORKFLOW = ".github/workflows/images.yml"
REGISTRY = "ghcr.io"


@dataclass(frozen=True)
class Image:
    """One image `images.yml` publishes, and the containers that run it.

    An optional container belongs to a compose profile that may be off; when
    it exists it must run the release like any other.
    """

    name: str
    containers: Tuple[str, ...]
    optional: Tuple[str, ...] = ()

    @property
    def env(self) -> str:
        """The compose variable that pins it, e.g. SENTINEL_EDGE_K8S_REAL_IMAGE."""
        return "SENTINEL_" + re.sub(r"[^A-Z0-9]", "_", self.name.upper()) + "_IMAGE"

    def repository(self, repo: str = REPO) -> str:
        if "/" not in repo:
            raise ValueError(
                "The GitHub repository is unknown: pass --repo owner/name or set "
                "SENTINEL_RELEASE_REPO."
            )
        return f"{repo.split('/')[0].lower()}/sentinel-{self.name}"


IMAGES: Tuple[Image, ...] = (
    # The API and the Temporal worker (profile local-temporal) share one image.
    Image("api", ("sre-agent-api",), optional=("sre-temporal-worker",)),
    Image("web", ("sre-dashboard",)),
    Image("edge-executor_real", ("mcp-executor",)),
    Image("edge-github_exec", ("mcp-github-exec",)),
    Image("edge-github_real", ("mcp-github",)),
    Image("edge-k8s_real", ("mcp-k8s",)),
    Image("edge-loki_real", ("mcp-loki",)),
    Image("edge-prometheus_real", ("mcp-prometheus",)),
    Image("edge-runbooks_notion", ("mcp-runbooks",)),
    Image("edge-sandbox_real", ("mcp-sandbox",)),
)

_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
# What a release file may contain. The Codespace boot script sources it, so a
# value is a plain reference and never anything a shell would expand.
_LINE = re.compile(r"^(SENTINEL_[A-Z0-9_]+)=([A-Za-z0-9._/:@-]+)$")
_ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)

Response = Tuple[int, Mapping[str, str], bytes]
Transport = Callable[[str, str, Mapping[str, str]], Response]
Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class ReleaseError(RuntimeError):
    """The release cannot be resolved, or is not what CI built."""


def _http(method: str, url: str, headers: Mapping[str, str]) -> Response:
    request = urllib.request.Request(url, method=method, headers=dict(headers))
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers or {}), error.read() or b""


def _credential() -> Optional[str]:
    """A token for private packages. Public ones are pulled anonymously."""
    for name in ("GHCR_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        if os.environ.get(name):
            return os.environ[name]
    if shutil.which("gh"):
        completed = subprocess.run(
            ["gh", "auth", "token"], capture_output=True, text=True, check=False
        )
        if completed.returncode == 0 and completed.stdout.strip():
            return completed.stdout.strip()
    return None


def _pull_token(
    repository: str, transport: Transport, credential: Optional[str]
) -> str:
    headers = {}
    if credential:
        user = (
            os.environ.get("GHCR_USER") or os.environ.get("GITHUB_USER") or "sentinel"
        )
        basic = base64.b64encode(f"{user}:{credential}".encode()).decode()
        headers["Authorization"] = f"Basic {basic}"
    status, _, body = transport(
        "GET",
        f"https://{REGISTRY}/token?scope=repository:{repository}:pull&service={REGISTRY}",
        headers,
    )
    if status != 200:
        raise ReleaseError(
            f"{REGISTRY} refused a pull token for {repository} ({status})"
        )
    try:
        token = json.loads(body).get("token")
    except (ValueError, AttributeError):
        token = None
    if not isinstance(token, str) or not token:
        raise ReleaseError(f"{REGISTRY} returned no pull token for {repository}")
    return token


def resolve_digest(
    repository: str,
    tag: str,
    *,
    transport: Transport = _http,
    credential: Callable[[], Optional[str]] = _credential,
) -> str:
    """The digest a tag points at now. Retries with a token if it is private."""
    url = f"https://{REGISTRY}/v2/{repository}/manifests/{tag}"

    def head(secret: Optional[str]) -> Tuple[int, Mapping[str, str]]:
        try:
            token = _pull_token(repository, transport, secret)
        except ReleaseError:
            if secret is None:
                return 401, {}
            raise
        status, headers, _ = transport(
            "HEAD", url, {"Authorization": f"Bearer {token}", "Accept": _ACCEPT}
        )
        return status, headers

    status, headers = head(None)
    # A private package can answer an anonymous reader with any of these.
    if status in (401, 403, 404):
        secret = credential()
        if secret:
            status, headers = head(secret)
    if status == 404:
        raise ReleaseError(
            f"no image {REGISTRY}/{repository}:{tag}. Has {WORKFLOW} "
            "finished for this commit?"
        )
    if status in (401, 403):
        raise ReleaseError(
            f"{REGISTRY}/{repository} is private and no token can read it: make "
            "the package public, or set GHCR_TOKEN to a token with read:packages"
        )
    if status != 200:
        raise ReleaseError(f"{REGISTRY} answered {status} for {repository}:{tag}")
    digest = {key.lower(): value for key, value in headers.items()}.get(
        "docker-content-digest", ""
    )
    if not _DIGEST.match(digest):
        raise ReleaseError(f"{repository}:{tag} has no valid digest: {digest!r}")
    return digest


def verify_provenance(
    reference: str, *, commit: str, repo: str = REPO, run: Runner = subprocess.run
) -> str:
    """Refuse unless CI built this digest from this commit. Returns the run URL."""
    command = [
        "gh",
        "attestation",
        "verify",
        f"oci://{reference}",
        "--repo",
        repo,
        "--signer-workflow",
        f"{repo}/{WORKFLOW}",
        "--source-digest",
        commit,
        "--deny-self-hosted-runners",
        "--format",
        "json",
    ]
    try:
        completed = run(command, capture_output=True, text=True, check=False)
    except FileNotFoundError as error:
        raise ReleaseError(
            "the GitHub CLI (gh) is required to verify provenance"
        ) from error
    if completed.returncode:
        detail = (completed.stderr or completed.stdout).strip()[-600:]
        raise ReleaseError(f"{reference}: provenance did not verify: {detail}")
    try:
        results = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise ReleaseError(f"{reference}: unreadable verification result") from error
    if not isinstance(results, list) or not results:
        raise ReleaseError(f"{reference}: no verified attestation")
    run_url = ""
    for result in results:
        certificate = (
            result.get("verificationResult", {})
            .get("signature", {})
            .get("certificate", {})
        )
        source = certificate.get("sourceRepositoryDigest")
        # gh enforced this already; a second reading costs nothing.
        if source and source != commit:
            raise ReleaseError(f"{reference} was built from {source}, not {commit}")
        run_url = run_url or certificate.get("runInvocationURI", "")
    return str(run_url)


def resolve_release(
    commit: str,
    *,
    repo: str = REPO,
    transport: Transport = _http,
    credential: Callable[[], Optional[str]] = _credential,
    run: Runner = subprocess.run,
) -> Dict[str, str]:
    """Every image for `commit`, pinned by verified digest, keyed by compose variable."""
    if not _COMMIT.match(commit):
        raise ReleaseError(
            f"{commit!r} is not a full commit SHA. A branch or tag can move; "
            "resolve it first (git rev-parse <ref>)"
        )
    pinned: Dict[str, str] = {}
    for image in IMAGES:
        repository = image.repository(repo)
        digest = resolve_digest(
            repository, f"sha-{commit}", transport=transport, credential=credential
        )
        reference = f"{REGISTRY}/{repository}@{digest}"
        verify_provenance(reference, commit=commit, repo=repo, run=run)
        pinned[image.env] = reference
    return pinned


def render_env(
    commit: str, pinned: Mapping[str, str], *, repo: str = REPO, now: datetime
) -> str:
    lines = [
        f"# Sentinel release {commit}. Written by scripts/deploy/release.py; do not edit.",
        f"# Resolved {now.astimezone(timezone.utc).isoformat(timespec='seconds')}. Each image",
        f"# was verified as built from this commit by {repo}/{WORKFLOW}",
        "# on a GitHub-hosted runner.",
        f"SENTINEL_CODE_SHA={commit}",
    ]
    lines += [f"{image.env}={pinned[image.env]}" for image in IMAGES]
    text = "\n".join(lines) + "\n"
    parse_env(text)
    return text


def parse_env(text: str) -> Dict[str, str]:
    """A release file's assignments. Anything a shell could expand is refused."""
    values: Dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        match = _LINE.match(line)
        if not match:
            raise ReleaseError(f"release file line {number} is not a plain assignment")
        values[match.group(1)] = match.group(2)
    missing = [image.env for image in IMAGES if image.env not in values]
    if missing or "SENTINEL_CODE_SHA" not in values:
        raise ReleaseError(
            f"release file is missing {missing or ['SENTINEL_CODE_SHA']}"
        )
    return values


class ContainerState(NamedTuple):
    reference: str
    running: bool
    # "healthy", "starting", "unhealthy", or "none" without a healthcheck.
    health: str


def _inspect(container: str) -> Optional[ContainerState]:
    completed = subprocess.run(
        [
            "docker",
            "inspect",
            "--format",
            "{{.Config.Image}} {{.State.Running}} "
            "{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}",
            container,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode:
        return None
    reference, running, health = completed.stdout.split()
    return ContainerState(reference, running == "true", health)


def verify_running(
    pinned: Mapping[str, str],
    *,
    inspect: Callable[[str], Optional[ContainerState]] = _inspect,
) -> List[str]:
    """Every Sentinel container that is missing, down, or not its pinned image."""
    problems = []
    for image in IMAGES:
        expected = pinned[image.env]
        for container in image.containers + image.optional:
            state = inspect(container)
            if state is None:
                if container not in image.optional:
                    problems.append(f"{container}: not found")
            elif state.reference != expected:
                problems.append(f"{container}: runs {state.reference}, not {expected}")
            elif not state.running:
                problems.append(f"{container}: not running")
            elif state.health not in ("healthy", "none"):
                problems.append(f"{container}: {state.health}")
    return problems


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    resolve = commands.add_parser("resolve", help="pin and verify a commit's images")
    resolve.add_argument("commit")
    resolve.add_argument("--out", required=True)
    resolve.add_argument("--repo", default=REPO)
    running = commands.add_parser("verify-running", help="check what is running")
    running.add_argument("release_file")
    args = parser.parse_args(argv)

    try:
        if args.command == "resolve":
            pinned = resolve_release(args.commit, repo=args.repo)
            text = render_env(
                args.commit, pinned, repo=args.repo, now=datetime.now(timezone.utc)
            )
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(text)
            print(f"release {args.commit}: {len(pinned)} images pinned and verified")
            return 0
        with open(args.release_file, encoding="utf-8") as handle:
            pinned = parse_env(handle.read())
        problems = verify_running(pinned)
        for problem in problems:
            print(problem, file=sys.stderr)
        if problems:
            return 1
        print(
            f"release {pinned['SENTINEL_CODE_SHA']}: every container runs its pinned image"
        )
        return 0
    except ReleaseError as error:
        print(f"release refused: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
