#!/usr/bin/env bash
# fetch.sh <name>: print the path of a verified copy of a library in pinned.tsv.
#
# A tarball lying next to this script (OpenFST is committed here; the released
# source archives say which others to put here) is used as it is. Anything else is
# downloaded once into third_party/downloads/, from upstream or else from the
# public store of the released sources. The sha256 is checked every time, so a
# build can't pick up an error page or a changed file.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MIRROR="https://storage.googleapis.com/qvyshift-translate-source/shared"
NAME="${1:?usage: $0 <name in pinned.tsv>}"

line="$(awk -F'\t' -v n="$NAME" '!/^#/ && $1 == n' "$HERE/pinned.tsv")"
[ -n "$line" ] || { echo "fetch.sh: $NAME is not in pinned.tsv" >&2; exit 1; }
IFS=$'\t' read -r _ file sha url <<<"$line"

verify() {
  local got
  got="$( (sha256sum "$1" 2>/dev/null || shasum -a 256 "$1") | awk '{print $1}')"
  [ "$got" = "$sha" ]
}

for have in "$HERE/$file" "$HERE/downloads/$file"; do
  [ -f "$have" ] || continue
  if verify "$have"; then echo "$have"; exit 0; fi
  case "$have" in
    */downloads/*) rm -f "$have" ;;
    *) echo "fetch.sh: $have does not match the sha256 in pinned.tsv" >&2; exit 1 ;;
  esac
done

mkdir -p "$HERE/downloads"
part="$HERE/downloads/$file.$$.part"
trap 'rm -f "$part"' EXIT
for from in "$url" "$MIRROR/$file"; do
  if curl -fsSL --retry 3 --retry-delay 5 --retry-all-errors --max-redirs 10 -o "$part" "$from" \
       && verify "$part"; then
    mv "$part" "$HERE/downloads/$file"
    echo "fetch.sh: $file from $from" >&2
    echo "$HERE/downloads/$file"
    exit 0
  fi
  echo "fetch.sh: no good copy of $file at $from" >&2
done
echo "fetch.sh: could not get $file" >&2
exit 1
