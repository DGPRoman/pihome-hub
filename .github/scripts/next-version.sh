#!/bin/sh
#
# The version the commits since the last release call for, from their
# Conventional Commits types; nothing when none of them changes the app.
#
#     next-version.sh [last-tag] [head]
#
# A breaking change (type! or a BREAKING CHANGE footer) raises the major
# version, feat the minor, fix and perf the patch. Everything else - docs, ci,
# tests, refactors, dependency bumps - waits for the next release that has one
# of those, so a week of Dependabot does not restart the hub each time.
#
# Prints vMAJOR.MINOR.PATCH, or nothing. Merge commits are skipped: their
# subjects are GitHub's, and the commits they bring in are read instead.

set -eu

last="${1:-$(git describe --tags --abbrev=0 --match 'v[0-9]*' 2>/dev/null || true)}"
head="${2:-HEAD}"

if [ -z "$last" ]; then
    echo "next-version: no v* tag to count from; tag the first release by hand" >&2
    exit 1
fi

version="${last#v}"
major="${version%%.*}"
rest="${version#*.}"
minor="${rest%%.*}"
patch="${rest#*.}"

bump=0 # 0 none, 1 patch, 2 minor, 3 major
for sha in $(git rev-list --no-merges "$last..$head"); do
    subject="$(git log -1 --format=%s "$sha")"
    body="$(git log -1 --format=%b "$sha")"
    level=0
    case "$subject" in
        *'!:'*) level=3 ;;
        feat:* | feat\(*) level=2 ;;
        fix:* | fix\(* | perf:* | perf\(*) level=1 ;;
    esac
    if printf '%s\n' "$body" | grep -q '^BREAKING[ -]CHANGE:'; then
        level=3
    fi
    [ "$level" -gt "$bump" ] && bump="$level"
done

case "$bump" in
    3) echo "v$((major + 1)).0.0" ;;
    2) echo "v$major.$((minor + 1)).0" ;;
    1) echo "v$major.$minor.$((patch + 1))" ;;
esac
