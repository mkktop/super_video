"""Compare two bf=0 CFR outputs. Video only. Exit 1 on any mismatch.

Runs software decode outside performance timing. Does not write frames to disk.
"""
from __future__ import annotations

import argparse
import json
import subprocess
from fractions import Fraction
from pathlib import Path

BIN = Path(__file__).resolve().parents[2] / "bin"
FIELDS = ("width", "height", "pix_fmt", "color_range", "color_space", "color_transfer",
          "color_primaries", "r_frame_rate", "codec_name")


def metadata(path):
    data = json.loads(subprocess.check_output([
        BIN / "ffprobe.exe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=" + ",".join(FIELDS) + ",time_base,duration,has_b_frames"
        ":packet=pts,dts", "-of", "json", path]))
    stream = data["streams"][0]
    if stream.get("has_b_frames", 0):
        raise ValueError("Only the GPU chain's bf=0 output is supported")
    tb = Fraction(stream["time_base"])
    packets = data["packets"]
    if not packets:
        raise ValueError("Empty video")
    pts = [float(int(p["pts"]) * tb) for p in packets]
    dts = [int(p["dts"]) for p in packets]
    if any(b <= a for seq in (pts, dts) for a, b in zip(seq, seq[1:])):
        raise ValueError(f"Non-monotonic timestamps: {path}")
    return stream, pts


def frame_hashes(path):
    raw = subprocess.check_output([
        BIN / "ffmpeg.exe", "-nostdin", "-v", "error", "-xerror", "-i", path,
        "-map", "0:v:0", "-fps_mode", "passthrough", "-f", "framehash",
        "-hash", "sha256", "pipe:1"], text=True)
    return [s.rsplit(",", 1)[-1].strip() for s in raw.splitlines() if s and not s.startswith("#")]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("reference", type=Path)
    p.add_argument("candidate", type=Path)
    p.add_argument("--fps", type=Fraction, help="Expected source rate, e.g. 24000/1001")
    p.add_argument("--frames", type=int)
    p.add_argument("--tolerance-ms", type=float, default=1.0)
    a = p.parse_args()
    ref, t0 = metadata(a.reference)
    new, t1 = metadata(a.candidate)
    for field in FIELDS:
        if ref.get(field) != new.get(field):
            raise ValueError(f"{field} differs: {ref.get(field)} vs {new.get(field)}")
    n = a.frames if a.frames is not None else len(t0)
    if len(t0) != n or len(t1) != n:
        raise ValueError(f"Expected {n} packets, got {len(t0)} and {len(t1)}")
    fps = a.fps or Fraction(ref["r_frame_rate"])
    if fps <= 0 or Fraction(ref["r_frame_rate"]) != fps:
        raise ValueError(f"Unexpected stream rate {ref['r_frame_rate']}, expected {fps}")
    period = 1 / float(fps)
    drift = max(abs(x - y) for x, y in zip(t0, t1))
    grid = max(abs(t - i * period) for seq in (t0, t1) for i, t in enumerate(seq))
    duration = max(abs(float(s["duration"]) - n * period) for s in (ref, new))
    print(f"{n} packets, {fps} fps, max pair/grid/duration error ms: "
          f"{drift*1000:.5f}/{grid*1000:.5f}/{duration*1000:.5f}")
    if max(drift, grid, duration) * 1000 > a.tolerance_ms:
        raise ValueError("Timestamp or duration mismatch")
    left, right = frame_hashes(a.reference), frame_hashes(a.candidate)
    if len(left) != n or len(right) != n:
        raise ValueError(f"Expected {n} decoded frames, got {len(left)} and {len(right)}")
    bad = [i for i, (x, y) in enumerate(zip(left, right)) if x != y]
    if bad:
        raise ValueError(f"{len(bad)} different decoded frames, first indices {bad[:10]}")
    print(f"PASS: all {n} decoded video frames match. Audio/subtitles not checked.")


if __name__ == "__main__":
    main()
