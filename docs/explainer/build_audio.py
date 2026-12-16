"""Record the narration with the macOS `say` voice and write the timings the scenes are cued from."""

import json
import subprocess
import sys
import wave
from pathlib import Path

OUT = Path(sys.argv[1])  # working folder for the audio
# The video's folder: narration.json is read from it and timings.js written to it.
HERE = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(__file__).parent
RATE, LEAD, GAP, TAIL = 44100, 0.8, 0.38, 0.9


def speak(text: str, path: Path) -> bytes:
    subprocess.run(
        ["say", "-v", "Samantha", "-r", "168", f"--data-format=LEI16@{RATE}", "-o", str(path), text],
        check=True,
    )
    with wave.open(str(path)) as w:
        return w.readframes(w.getnframes())


def quiet(seconds: float) -> bytes:
    return b"\0\0" * round(seconds * RATE)


OUT.mkdir(parents=True, exist_ok=True)
track, scenes = b"", []
for scene in json.loads((HERE / "narration.json").read_text()):
    start, lines = len(track) / 2 / RATE, []
    track += quiet(LEAD)
    for i, line in enumerate(scene["lines"]):
        say, show = (line, line) if isinstance(line, str) else line
        pcm = speak(say, OUT / "line.wav")
        at = len(track) / 2 / RATE - start
        track += pcm + quiet(GAP)
        lines.append({"t": round(at, 3), "d": round(len(pcm) / 2 / RATE, 3), "show": show})
    track += quiet(TAIL)
    scenes.append(
        {
            "id": scene["id"],
            "t0": round(start, 3),
            "dur": round(len(track) / 2 / RATE - start, 3),
            "lines": lines,
        }
    )

with wave.open(str(OUT / "narration.wav"), "wb") as w:
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(RATE)
    w.writeframes(track)
total = round(len(track) / 2 / RATE, 3)
(HERE / "timings.js").write_text(
    "window.T = " + json.dumps({"total": total, "scenes": scenes}, indent=1) + ";\n"
)
print(f"{total:.1f} s in {len(scenes)} scenes")
for s in scenes:
    print(f"  {s['id']:<7} {s['t0']:7.1f}  {s['dur']:5.1f}")
