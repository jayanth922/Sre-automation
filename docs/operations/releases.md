# Releases

A live environment runs only images CI built from a commit on this
repository, pinned by digest. Nothing is built on the host and nothing is
copied into a running container.

## How an image is made

Every push to any branch runs `.github/workflows/images.yml`. It builds the API,
the console and the eight edge MCP servers once each and pushes them as
`ghcr.io/<owner>/sentinel-<image>:sha-<commit>`. Each image has an SBOM, and
signed SLSA build provenance for its digest. Pull requests run the same builds
in `ci.yml` without publishing anything: a pull request's commit is a synthetic
merge, and provenance for it would name a commit no branch contains.

## Deploying

```bash
scripts/deploy/deploy_release.sh <commit-or-ref>
```

1. **Resolve.** `scripts/deploy/release.py` looks up each image's digest for
   that commit. It runs `gh attestation verify` on each digest and refuses the
   release unless the provenance names `images.yml`, a GitHub-hosted runner and
   exactly that commit.
2. **Recreate.** Both compose stacks are recreated from those digests, with
   `--no-build`. The release's `SENTINEL_*_IMAGE` variables override every
   `.env` file.
3. **Verify.** Every container must be running its pinned reference, and be
   healthy where it has a healthcheck. If the Temporal worker runs (profile
   `local-temporal`), its runtime fingerprint must match the API's, and both
   must report the released commit.
4. **Record.** Only then is the release written to `.sentinel-release.env`.
   The Codespace boot script restarts that release, again with `--no-build`.
   A failed deploy leaves the previous record in place and prints the command
   that restores it.

`deploy_release.sh` needs `docker` and an authenticated `gh`; the devcontainer
installs `gh`. Check what is running against the record at any time:

```bash
python3 scripts/deploy/release.py verify-running .sentinel-release.env
```

## Package access

The repository is public, so its packages can be public and pull anonymously.
GHCR may create a package published from Actions as private. If a deploy says
a package is private, do one of the following:

- Make each `sentinel-*` package public: on the package page, open *Package
  settings* and change the visibility. This is a one-time step per package.
- Export `GHCR_TOKEN`, a token with `read:packages` scope, before deploying.
  Never commit it.

## Local development

`scripts/dev/start.sh` and `scripts/deploy/deploy_agent_runtimes.sh` still build
`sentinel/*:local` images from the working tree. Those images are for
development and are never a release.
