"""GPU 直连链段 remux 的时间戳回归（不依赖 GPU，CI 用与安装包相同的 ffmpeg 跑）。

n8.1.3-20261010 实测：FFmpeg 8.1 的 setts 默认按滤镜输入时间基求值，原写法
`ts=N*d`（以为单位是 1/fps）被当成 1/1200000 秒再换算，每帧 PTS 舍入成 0，
封装器逐帧 +1 tick 硬撑——20 帧 0.833s 被压成 0.042s，ffmpeg 仍返回 0。
NVENC 往返用例要 GPU（test_gpu_codec.py），这里用软编裸流钉住时间戳契约。
"""
from __future__ import annotations

import json
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sv.paths import ffmpeg_bin, ffprobe_bin  # noqa: E402
from sv.utils.process import WINDOWS_CREATE_FLAGS  # noqa: E402
from sv.pipeline.gpu_codec import remux_es  # noqa: E402

pytestmark = pytest.mark.skipif(
    not (Path(ffmpeg_bin()).exists() and Path(ffprobe_bin()).exists()),
    reason="需要 ffmpeg/ffprobe")

TIMESCALE = 1200000  # remux_es 写死的段 mp4 timescale


def _make_es(tmp_path: Path, encoder: str, fmt: str, num: int, den: int,
             n: int = 20) -> Path:
    es = tmp_path / f"src.{fmt}"
    r = subprocess.run(
        [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
         "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate={num}/{den}",
         "-frames:v", str(n), "-pix_fmt", "yuv420p", "-c:v", encoder, "-bf", "0",
         "-f", fmt, str(es)],
        capture_output=True, creationflags=WINDOWS_CREATE_FLAGS)
    if r.returncode != 0:
        pytest.skip(f"当前 ffmpeg 无法用 {encoder} 生成裸流: "
                    f"{r.stderr.decode(errors='replace')[-200:]}")
    return es


def _probe(mp4: Path) -> tuple[Fraction, float, list[int]]:
    r = subprocess.run(
        [ffprobe_bin(), "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=avg_frame_rate,duration:frame=pts",
         "-of", "json", str(mp4)],
        capture_output=True, text=True, creationflags=WINDOWS_CREATE_FLAGS)
    assert r.returncode == 0, r.stderr[-300:]
    out = json.loads(r.stdout)
    stream, frames = out["streams"][0], out["frames"]
    return (Fraction(stream["avg_frame_rate"]), float(stream["duration"]),
            [int(f["pts"]) for f in frames])


@pytest.mark.parametrize("encoder,fmt,num,den", [
    ("libx264", "h264", 24, 1), ("libx265", "hevc", 24000, 1001),
    ("libx264", "h264", 30000, 1001), ("libx265", "hevc", 25, 1),
])
def test_remux_es_rebuilds_exact_cfr_timestamps(tmp_path, encoder, fmt, num, den):
    """第 i 帧 pts == i*den*1200000/num，末帧时长补齐 → 段长含末帧，无逐帧取整漂移。"""
    n = 20
    es = _make_es(tmp_path, encoder, fmt, num, den, n)
    out = tmp_path / "seg.mp4"
    remux_es(es, out, fmt, num, den)

    fps, duration, pts = _probe(out)
    tick, rem = divmod(TIMESCALE * den, num)
    assert rem == 0, f"fps {num}/{den} 在 timescale {TIMESCALE} 下不是整 tick"
    assert len(pts) == n
    assert pts == [i * tick for i in range(n)], f"pts 非 CFR: {pts[:6]}…"
    assert fps == Fraction(num, den)
    assert duration == pytest.approx(n * den / num, abs=1e-6)


def test_remux_es_fails_loudly_on_broken_stream(tmp_path):
    """封装失败必须抛出来——不能悄悄落一个时间轴坏掉的段。"""
    es = tmp_path / "bad.h264"
    es.write_bytes(b"\x00\x00\x00\x01not-h264" * 8)
    with pytest.raises(RuntimeError, match="段 remux 失败"):
        remux_es(es, tmp_path / "seg.mp4", "h264", 24, 1)
