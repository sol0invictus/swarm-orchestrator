#!/bin/sh
# Rebuild the explainer video (macOS). Edit narration.json for the words and explainer.html for the picture.
#   sh make.sh [work dir]
# Needs playwright where node finds it (npm install playwright, here or above), and CHROME set to a
# Chromium binary if playwright's own browser is not installed. The narration uses the `say` voice Samantha.
set -e
here=$(cd "$(dirname "$0")" && pwd)
work=${1:-${TMPDIR:-/tmp}/swarm-explainer}

python3 "$here/build_audio.py" "$work"           # narration.wav and timings.js
afconvert -f m4af -d aac -b 128000 "$work/narration.wav" "$work/narration.m4a"
rm -rf "$work/frames"
node "$here/render.mjs" "$work/frames" 30        # one picture per frame
swift "$here/encode.swift" "$work/frames" 30 "$work/narration.m4a" "$here/agent-swarm-explainer.mp4"
