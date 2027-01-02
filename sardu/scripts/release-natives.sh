#!/usr/bin/env bash
# Take the native tools of a release-android.yml run for a sardu release, together
# with their source, and pack this version's GPLv3 source archive.
#
#   scripts/release-natives.sh <run id>
#
# 1. downloads the run's natives-<abi> and natives-src-<abi> artifacts (kept 7 days),
#    so the tools and the source that goes with them come from the same build;
# 2. fills app/src/main/jniLibs/ (install-natives-unstripped.sh);
# 3. packs build/source-archive/: the app at HEAD, those upstreams, and the
#    dictionaries named in pair-sources.json. Commit everything first, the version
#    bump included: it packs what is committed.
#
# Then build and test the AAB, and BEFORE uploading it to Play publish the source
# (needs gcloud as robert.m.theis@gmail.com or the source-bucket key):
#
#   python3 ../scripts/source_archive.py publish build/source-archive
set -euo pipefail
RUN="${1:?usage: $0 <release-android.yml run id>}"
cd "$(dirname "$0")/.."
REPO=rmtheis/translate

if ! git diff --quiet HEAD -- . ../scripts ../third_party ../android/native; then
  echo "commit your changes first: the archive holds what is committed" >&2
  exit 1
fi
gradle=app/build.gradle
version=$(sed -nE "s/^ *versionName = '([^']+)'.*/\1/p" "$gradle")
build=$(sed -nE 's/^ *versionCode = ([0-9]+).*/\1/p' "$gradle")
echo "sardu $version ($build), natives of run $RUN"

in="$PWD/build/natives-$RUN"
for abi in arm64-v8a armeabi-v7a; do
  for name in natives natives-src; do
    [ -d "$in/$name-$abi" ] || gh run download "$RUN" -R "$REPO" -n "$name-$abi" -D "$in/$name-$abi"
  done
  chmod +x "$in/natives-$abi/bin/"*
  scripts/install-natives-unstripped.sh "$abi" "$in/natives-$abi"
done
python3 ../scripts/source_archive.py assemble sardu --version "$version" --build "$build" \
  --natives "$in/natives-src-arm64-v8a" "$in/natives-src-armeabi-v7a" \
  --pairs pair-sources.json --out build/source-archive
