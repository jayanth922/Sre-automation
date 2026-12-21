#!/usr/bin/env bash
# Render every docs/architecture/*.mmd source to images/<name>.svg.
#
# Mermaid CLI drives a headless Chromium, so it runs through npx on demand
# rather than sitting in the dashboard's dependencies, where every install
# (and the dashboard image build) would download a browser.
#
# If the browser Puppeteer downloads cannot launch (an x86 build on an arm64
# Mac fails with "spawn Unknown system error -88"), point it at an installed
# Chrome:  PUPPETEER_CONFIG=/path/to/puppeteer.json, where the file holds
#   {"executablePath": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"}

set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
architecture="$repo_root/docs/architecture"
mermaid_cli="@mermaid-js/mermaid-cli@10.9.1"

shopt -s nullglob
sources=("$architecture"/*.mmd)
if [ "${#sources[@]}" -eq 0 ]; then
  echo "no Mermaid sources under $architecture" >&2
  exit 1
fi

for source in "${sources[@]}"; do
  name="$(basename "$source" .mmd)"
  echo "rendering $name"
  npx --yes "$mermaid_cli" ${PUPPETEER_CONFIG:+-p "$PUPPETEER_CONFIG"} \
    -i "$source" -o "$architecture/images/$name.svg" -t dark
done
