#!/usr/bin/env bash
# Point the Homebrew formula at a release: scripts/pin-formula.sh v1.2.3 <40-hex commit> [formula file]
# Used by .github/workflows/release.yml after the tests pass. Changes only the tag and revision lines.
set -euo pipefail
tag=${1:-} rev=${2:-} file=${3:-Formula/awake.rb}
[[ $tag =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "pin-formula: bad tag '$tag' (want vX.Y.Z)" >&2; exit 1; }
[[ $rev =~ ^[0-9a-f]{40}$ ]] || { echo "pin-formula: bad revision '$rev' (want a full commit hash)" >&2; exit 1; }
grep -Eq '^ +tag: +"v[0-9.]+",$' "$file" && grep -Eq '^ +revision: +"[0-9a-f]{40}"$' "$file" ||
  { echo "pin-formula: $file has no tag/revision lines in the expected form" >&2; exit 1; }
sed -i.bak -E -e "s|^( +tag: +)\"v[0-9.]+\",\$|\1\"$tag\",|" -e "s|^( +revision: +)\"[0-9a-f]{40}\"\$|\1\"$rev\"|" "$file"
rm -f "$file.bak"
