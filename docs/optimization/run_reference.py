"""Run the existing single-lane 1080p10 -> UHD GPU pipeline outside the task DB."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[2]
WEIGHT = ROOT / "models_store/animejanai-v3-hd-l2/2x_AnimeJaNai_HD_V3_UltraCompact_fp16.onnx"
EXPECTED_SHA256 = "cd25aaca0684c0f546cc9b7b13a3b026ed8dab20076ac6a48de0ce46189d653a"


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("input", type=Path)
    p.add_argument("--out", type=Path, required=True, help="New directory, must not already exist")
    p.add_argument("--start", type=float, help="Seconds, default 30 in segment mode")
    p.add_argument("--frames", type=int, help="Default 600 in segment mode")
    p.add_argument("--full", action="store_true", help="Segment + concatenate + mux audio")
    p.add_argument("--cold", action="store_true", help="Do not seed from this checkout's TRT cache")
    a = p.parse_args()
    if a.full and (a.frames is not None or a.start is not None):
        p.error("--full cannot be combined with --start or --frames")
    start = 0 if a.full else (30 if a.start is None else a.start)
    count = None if a.full else (600 if a.frames is None else a.frames)
    if start < 0 or (count is not None and count < 1):
        p.error("Invalid range")
    src = a.input.resolve(strict=True)
    out = a.out.resolve()
    if out.exists() or out.is_relative_to((ROOT / ".tmp/trt_cache").resolve()):
        p.error("Select a fresh output directory outside the TRT cache")
    # sv.paths reads these at import time. Only this child process uses the private data directory.
    os.environ.update(SV_ROOT=str(ROOT), SV_DATA=str(out),
                      SV_FFMPEG=str(ROOT / "bin/ffmpeg.exe"), SV_FFPROBE=str(ROOT / "bin/ffprobe.exe"))
    sys.path.insert(0, str(ROOT / "backend"))
    from sv.pipeline.probe import probe
    from sv.pipeline.segmented import SegmentedPipeline
    from sv.pipeline.stream import EncodeOpts
    from sv.pipeline.stream_gpu import GpuInfer, GpuStreamPipeline

    info = probe(src, exact_frames=a.full)
    if ((info.width, info.height, info.bit_depth, info.vfr) != (1920, 1080, 10, False)
            or info.video_codec != "hevc" or info.pix_fmt != "yuv420p10le"
            or info.color_transfer in ("smpte2084", "arib-std-b67")):
        p.error("Use a 1920x1080 HEVC 10-bit 4:2:0 SDR CFR test clip")
    if not WEIGHT.is_file():
        p.error(f"Missing {WEIGHT}")
    weight_sha256 = hashlib.sha256(WEIGHT.read_bytes()).hexdigest()
    if weight_sha256 != EXPECTED_SHA256:
        p.error("Model differs from the approved reference. Do not substitute or simplify it.")
    out.mkdir(parents=True, exist_ok=False)
    cache = out / ".tmp/trt_cache"
    if not a.cold and (ROOT / ".tmp/trt_cache").is_dir():
        shutil.copytree(ROOT / ".tmp/trt_cache", cache)
    t0 = perf_counter()
    gi = GpuInfer(WEIGHT, 1080, 1920, 10, scale=2)
    load_s = perf_counter() - t0
    providers = gi.session.get_provider_options()
    trt = providers.get("TensorrtExecutionProvider", {})
    if trt.get("trt_fp16_enable") != "1" or Path(trt.get("trt_engine_cache_path", "")) != cache:
        raise RuntimeError("TRT FP16 or private cache not active")
    gi.session.disable_fallback()
    dst = out / "output.mp4"
    enc = EncodeOpts(codec="hevc_nvenc", crf=18, audio_mode="auto", subtitle_mode="none")
    previews = dict(preview_path=out / "sr.jpg", src_preview_path=out / "source.jpg")
    if a.full:
        pipe = SegmentedPipeline(
            info, dst, None, enc, task_id="reference", cleanup=False, **previews,
            pipeline_factory=lambda *args, **kw: GpuStreamPipeline(*args, gpu_infer=gi, **kw))
    else:
        pipe = GpuStreamPipeline(info, dst, None, enc, gpu_infer=gi, seek_s=start,
                                 max_frames=count, **previews)
    t = perf_counter()
    result = asyncio.run(pipe.run())
    wall = perf_counter() - t
    if not result.frames or (count is not None and result.frames != count):
        raise RuntimeError(f"Unexpected frame count {result.frames}, requested {count}")
    if not all(path.is_file() for path in previews.values()):
        raise RuntimeError("Missing previews")
    with dst.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    report = dict(source=str(src), source_mtime_ns=src.stat().st_mtime_ns, source_fps=info.fps_str,
                  source_audio_tracks=len(info.audio), start=start, requested=count, full=a.full,
                  weight_sha256=weight_sha256,
                  frames=result.frames, load_s=load_s, wall_s=wall, fps=result.frames / wall,
                  output_bytes=dst.stat().st_size, mp4_sha256=digest, providers=gi.provider_used,
                  trt_options={k: trt.get(k) for k in ("trt_builder_optimization_level",
                               "trt_max_workspace_size", "trt_auxiliary_streams", "trt_fp16_enable")},
                  stages=getattr(pipe, "stage_stats", None))
    if a.full:
        log = out / ".tmp/segmented/reference/perf_stages.jsonl"
        rows = [json.loads(s) for s in log.read_text(encoding="utf8").splitlines()]
        report["segments"] = [r for r in rows if "seg" in r]
        report["outside_segments_s"] = wall - sum(r["wall"] for r in report["segments"])
    (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    print(f"{result.frames} frames / {wall:.3f}s = {result.frames / wall:.2f} fps, {out}")


if __name__ == "__main__":
    main()
