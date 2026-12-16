#!/bin/sh
# Rebuild an explainer video (macOS). Edit narration.json for the words and explainer.html for the picture.
#   sh make.sh [long] [work dir]      no argument: the four-minute video; long: the in-depth one in long/
# Needs playwright where node finds it (npm install playwright, here or above), and CHROME set to a
# Chromium binary if playwright's own browser is not installed. The narration uses the `say` voice Samantha.
set -e
here=$(cd "$(dirname "$0")" && pwd)
src=$here out=$here/agent-swarm-explainer.mp4
if [ "$1" = long ]; then src=$here/long out=$here/long/agent-swarm-in-depth.mp4; shift; fi
work=${1:-${TMPDIR:-/tmp}/swarm-explainer}

python3 "$here/build_audio.py" "$work" "$src"    # narration.wav and timings.js
afconvert -f m4af -d aac -b 128000 "$work/narration.wav" "$work/narration.m4a"
rm -rf "$work/frames"
PAGE="$src/explainer.html" node "$here/render.mjs" "$work/frames" 30        # one picture per frame
swift "$here/encode.swift" "$work/frames" 30 "$work/narration.m4a" "$out"
