#!/usr/bin/env bash
# Publish a workshop wiki: build the reader's edition, copy it to the server.
#
# The build runs where the vault lives, because it needs the transcripts'
# durations to date its session citations; the transcripts themselves never
# leave this machine. The server only receives the finished bundle, and the
# backend picks it up on the next request (it re-reads the file on change).
#
#   app/scripts/wiki/publish.sh                      # 2026Workshop
#   app/scripts/wiki/publish.sh 2026OsijekWorkshop
#
# The workshop names the wiki's address in the app (/2026OsijekWorkshop) and
# picks the defaults below. Settings, from the environment, override them:
#   WIKI_VAULT        the Obsidian vault
#   WIKI_EN           the English mirror
#   WIKI_EDITS        reader edits, YAML
#   WIKI_HOST         ssh host of the server        (adeb)
#   WIKI_REMOTE_PATH  bundle path there, relative to its home; must match the
#                     backend's setting for this workshop (app/core/config.py:
#                     WIKI_BUNDLE_PATH, WIKI_OSIJEK_BUNDLE_PATH)
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
workshop=${1:-2026Workshop}
case "$workshop" in
  2026Workshop)
    root=$HOME/AdvanDEBradionica
    d_vault=$root/Workshop
    d_en=$root/wiki-en
    d_edits=$root/wiki-reader-edits.yaml
    d_remote=advandeb-data/wiki/wiki-bundle.json
    ;;
  2026OsijekWorkshop)
    root=$HOME/Documents/WorkshopOsijek2026
    d_vault=$root/WorkshopOsijek2026
    d_en=$root/wiki-en
    d_edits=$root/wiki-reader-edits.yaml
    d_remote=advandeb-data/wiki/osijek-2026/wiki-bundle.json
    ;;
  *)
    echo "unknown workshop '$workshop' (2026Workshop or 2026OsijekWorkshop)" >&2
    exit 2
    ;;
esac
vault=${WIKI_VAULT:-$d_vault}
en=${WIKI_EN:-$d_en}
edits=${WIKI_EDITS:-$d_edits}
host=${WIKI_HOST:-adeb}
remote=${WIKI_REMOTE_PATH:-$d_remote}

out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT

# --strict refuses broken links, stale edits and any line that still talks
# about recordings or transcripts.
python3 "$here/build_wiki.py" --vault "$vault" --en "$en" --edits "$edits" \
  --base "/$workshop" --json "$out/wiki-bundle.json" --strict

ssh "$host" "mkdir -p \"\$(dirname '$remote')\""
rsync -a --chmod=F640 "$out/wiki-bundle.json" "$host:$remote.tmp"
# Same filesystem, so the swap is atomic: the backend never reads half a file.
ssh "$host" "mv '$remote.tmp' '$remote'"
echo "published $workshop to $host:$remote"
