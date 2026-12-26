"""音频转码与视频超分重叠执行的受控实验（docs/optimization/03-audio.md 第一轮）。

参数与计时口径沿用 docs/optimization/run_reference.py：同一权重校验、同一 TRT 缓存
种子、同一单路 GPU 直连管线与编码参数。只跑单路管线，不经过 worker、任务库和双路。
  不加开关         参考（A）：分段完成后串行合成，音轨在最终合成时才转码（生产行为）
  --prepare-audio  候选（B）：视频分段开始前启动一次全片音频转码，最终合成只复制已验收
                   的 AAC；预制失败时退回串行合成一次并记录原因
候选只替换最终合成这一个函数（本进程内的 segmented.concat_segments），视频分段路径
原样不动。仓库根目录运行（.venv-cuda），每轮使用新的 --out 目录：
  python backend/scripts/bench_audio_prepare.py clip.mkv --out DIR --full [--prepare-audio]
输出 report.json（含 audio 段的启动/结束/等待/合成/回退计时）与 output.mp4。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[2]
WEIGHT = ROOT / "models_store/animejanai-v3-hd-l2/2x_AnimeJaNai_HD_V3_UltraCompact_fp16.onnx"
EXPECTED_SHA256 = "cd25aaca0684c0f546cc9b7b13a3b026ed8dab20076ac6a48de0ce46189d653a"
TASK_ID = "reference"
DISPOSITION_FLAGS = ("default", "dub", "original", "comment", "lyrics", "karaoke", "forced",
                     "hearing_impaired", "visual_impaired", "clean_effects", "attached_pic")


def ffprobe_json(args: list[str]) -> dict:
    from sv.paths import ffprobe_bin
    from sv.utils.process import WINDOWS_CREATE_FLAGS

    r = subprocess.run([ffprobe_bin(), "-v", "error", *args, "-of", "json"], capture_output=True,
                       text=True, encoding="utf-8", creationflags=WINDOWS_CREATE_FLAGS)
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe 失败: {r.stderr[-300:]}")
    return json.loads(r.stdout)


def track_policies(args: list[str], n: int) -> list[str]:
    """audio_args 的结果 → 逐轨编码（aac / copy / 其他）。"""
    if args[:2] in (["-c:a", "copy"], ["-c:a", "aac"], ["-c:a", "flac"]):
        return [args[1]] * n
    return [args[args.index(f"-c:a:{i}") + 1] for i in range(n)]


def stream_meta_args(streams: list[dict]) -> list[str]:
    """串行合成从源轨继承语言/标题/标记；改为从预制文件取流后须显式补回。"""
    args: list[str] = []
    for i, s in enumerate(streams):
        for key in ("language", "title"):
            value = s.get("tags", {}).get(key)
            if value is not None:
                args += [f"-metadata:s:a:{i}", f"{key}={value}"]
        flags = [k for k in DISPOSITION_FLAGS if s.get("disposition", {}).get(k)]
        args += [f"-disposition:a:{i}", "+".join(flags) if flags else "0"]
    return args


class AudioPreparation:
    """任务级音频预转码：一个 ffmpeg 子进程把全部音轨按生产策略转码到 M4A。"""

    def __init__(self, src: Path, audio_args: list[str], expect: list[tuple], work: Path,
                 extra: list[str] | None = None):
        from sv.paths import ffmpeg_bin
        from sv.utils.process import WINDOWS_CREATE_FLAGS

        work.mkdir(parents=True, exist_ok=False)
        self.part, self.ready = work / "audio.part.m4a", work / "audio.ready.m4a"
        self.expect, self.t_start, self.t_end, self.rc = expect, perf_counter(), None, None
        self._log = (work / "ffmpeg.log").open("wb")
        self.proc = subprocess.Popen(
            [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(src),
             "-map", "0:a?", "-vn", "-sn", "-dn", *audio_args, *(extra or []), str(self.part)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=self._log,
            creationflags=WINDOWS_CREATE_FLAGS)
        # 单独线程等退出，才能在主线程末尾发现之前记下精确的音频结束时刻
        self._watcher = threading.Thread(target=self._watch, daemon=True)
        self._watcher.start()

    def _watch(self) -> None:
        self.rc = self.proc.wait()
        self.t_end = perf_counter()

    def wait(self):
        self._watcher.join()
        return self.rc

    def problem(self) -> str | None:
        """退出码、产物可读性、轨数/编码/声道/采样率逐项核对；返回不合格原因。"""
        if self.rc != 0:
            return f"ffmpeg rc={self.rc}"
        if not self.part.is_file() or self.part.stat().st_size == 0:
            return "空产物"
        try:
            streams = ffprobe_json(["-select_streams", "a", "-show_streams", str(self.part)])["streams"]
        except Exception as e:  # noqa: BLE001 — 探测失败一律按不合格处理
            return f"ffprobe 失败: {e}"
        if len(streams) != len(self.expect):
            return f"轨数 {len(streams)} ≠ {len(self.expect)}"
        for i, (s, (codec, ch, sr)) in enumerate(zip(streams, self.expect)):
            if s["codec_name"] != codec:
                return f"轨 {i} 编码 {s['codec_name']} ≠ {codec}"
            if s.get("channels") != ch or int(s.get("sample_rate", 0)) != sr:
                return f"轨 {i} 声道/采样率 {s.get('channels')}/{s.get('sample_rate')} ≠ {ch}/{sr}"
        return None

    def publish(self) -> None:
        self.part.replace(self.ready)

    def close(self) -> None:
        """任务结束/取消/失败：子进程仍在跑就杀掉并回收（音频快于视频结束时已自然退出）。"""
        if self.proc.poll() is None:
            self.proc.kill()
        self.wait()
        self._log.close()


def make_prepared_concat(prep: AudioPreparation, meta_args: list[str], original, rec: dict,
                         t_wall0: float, pipeline_error):
    """候选的最终合成：等音频 → 验收 → 原子发布 → 视频段 + 预制音轨（copy）+ faststart。"""
    from sv.paths import ffmpeg_bin
    from sv.pipeline.segmented import _concat_line
    from sv.pipeline.stream import subtitle_args
    from sv.utils.process import WINDOWS_CREATE_FLAGS

    def concat(work, info, enc, output_path) -> None:
        rec["concat_begin_s"] = perf_counter() - t_wall0
        prep.wait()
        rec["wait_s"] = perf_counter() - t_wall0 - rec["concat_begin_s"]
        reason = prep.problem()
        if reason is not None:
            rec["fallback_reason"] = reason  # 未取消且源片可用：原路径串行合成一次
            return original(work, info, enc, output_path)
        prep.publish()
        seglist = work / "segments.txt"
        seglist.write_text(
            "\n".join(_concat_line(p) for p in sorted(work.glob("seg_*.mp4"))), encoding="utf-8")
        cmd = [
            ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-f", "concat", "-safe", "0", "-i", str(seglist),
            "-i", str(info.path),  # 章节/字幕来源与串行一致
            "-i", str(prep.ready),
            "-map", "0:v:0",
            *[x for i in range(len(prep.expect)) for x in ("-map", f"2:a:{i}")],
            *subtitle_args(enc, list(getattr(info, "subtitles", []) or [])),
            "-map_chapters", "1", "-c:v", "copy", "-c:a", "copy", *meta_args,
            "-movflags", "+faststart", str(output_path),
        ]
        t = perf_counter()
        r = subprocess.run(cmd, capture_output=True, text=True, creationflags=WINDOWS_CREATE_FLAGS)
        rec["mux_s"] = perf_counter() - t
        if r.returncode != 0:
            raise pipeline_error(f"预制音轨合成失败(rc={r.returncode}): {(r.stderr or '')[-500:]}")

    return concat


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", type=Path)
    ap.add_argument("--out", type=Path, required=True, help="新目录，不得已存在")
    ap.add_argument("--full", action="store_true", help="整段样片（本实验只支持此模式）")
    ap.add_argument("--cold", action="store_true", help="不复制本 checkout 的 TRT 缓存")
    ap.add_argument("--prepare-audio", action="store_true", help="候选：音频转码与视频分段重叠")
    ap.add_argument("--inject-audio", default="", metavar="ARGS",
                    help="测试用：追加到音频预转码命令的参数，逗号分隔（如 --inject-audio=-ar,44100，制造验收不通过）")
    ap.add_argument("--cancel-after-frames", type=int, default=0,
                    help="测试用：处理到指定全局帧数后取消，验证音频子进程被回收")
    a = ap.parse_args()
    if not a.full:
        ap.error("本实验只支持 --full")
    src = a.input.resolve(strict=True)
    out = a.out.resolve()
    if out.exists() or out.is_relative_to((ROOT / ".tmp/trt_cache").resolve()):
        ap.error("Select a fresh output directory outside the TRT cache")
    # sv.paths 在导入时读取这些变量。只影响本子进程。
    os.environ.update(SV_ROOT=str(ROOT), SV_DATA=str(out),
                      SV_FFMPEG=str(ROOT / "bin/ffmpeg.exe"), SV_FFPROBE=str(ROOT / "bin/ffprobe.exe"))
    sys.path.insert(0, str(ROOT / "backend"))
    from sv.paths import TEMP_DIR
    from sv.pipeline import segmented as seg
    from sv.pipeline.probe import probe
    from sv.pipeline.stream import EncodeOpts, PipelineError, TaskCanceled, audio_args
    from sv.pipeline.stream_gpu import GpuInfer, GpuStreamPipeline

    info = probe(src, exact_frames=True)
    if ((info.width, info.height, info.bit_depth, info.vfr) != (1920, 1080, 10, False)
            or info.video_codec != "hevc" or info.pix_fmt != "yuv420p10le"
            or info.color_transfer in ("smpte2084", "arib-std-b67")):
        ap.error("Use a 1920x1080 HEVC 10-bit 4:2:0 SDR CFR test clip")
    if not WEIGHT.is_file():
        ap.error(f"Missing {WEIGHT}")
    weight_sha256 = hashlib.sha256(WEIGHT.read_bytes()).hexdigest()
    if weight_sha256 != EXPECTED_SHA256:
        ap.error("Model differs from the approved reference. Do not substitute or simplify it.")
    out.mkdir(parents=True, exist_ok=False)
    cache = out / ".tmp/trt_cache"
    if not a.cold and (ROOT / ".tmp/trt_cache").is_dir():
        shutil.copytree(ROOT / ".tmp/trt_cache", cache)
    t0 = perf_counter()
    gi = GpuInfer(WEIGHT, 1080, 1920, 10, scale=2)
    load_s = perf_counter() - t0
    trt = gi.session.get_provider_options().get("TensorrtExecutionProvider", {})
    if trt.get("trt_fp16_enable") != "1" or Path(trt.get("trt_engine_cache_path", "")) != cache:
        raise RuntimeError("TRT FP16 or private cache not active")
    gi.session.disable_fallback()
    dst = out / "output.mp4"
    enc = EncodeOpts(codec="hevc_nvenc", crf=18, audio_mode="auto", subtitle_mode="none")
    previews = dict(preview_path=out / "sr.jpg", src_preview_path=out / "source.jpg")

    # ---- 音频计划：沿用生产 audio_args 的逐轨判定；全部可复制则无需预转码 ----
    audio: dict = dict(eligible=False, source_tracks=len(info.audio))
    prep, original_concat = None, seg.concat_segments
    if a.prepare_audio and info.has_audio:
        args = audio_args(enc, enc.mp4_family, [x.codec for x in info.audio])
        policies = track_policies(args, len(info.audio))
        audio.update(args=args, policies=policies)
        if any(p != "copy" for p in policies):
            expect = [("aac" if p == "aac" else info.audio[i].codec, info.audio[i].channels,
                       info.audio[i].sample_rate) for i, p in enumerate(policies)]
            prep = AudioPreparation(src, args, expect, TEMP_DIR / "segmented" / TASK_ID / "audio",
                                    extra=[x for x in a.inject_audio.split(",") if x])
            audio.update(eligible=True, pid=prep.proc.pid, expect=expect,
                         meta_args=stream_meta_args(
                             ffprobe_json(["-select_streams", "a", "-show_streams", str(src)])["streams"]))

    cancel_event = asyncio.Event() if a.cancel_after_frames else None

    def on_progress(frames, total, fps, eta):
        if frames >= a.cancel_after_frames:
            cancel_event.set()

    status = "ok"
    t_wall0 = perf_counter()
    try:
        if prep is not None:
            audio["start_s"] = round(prep.t_start - t_wall0, 4)  # 负值：计时窗口开始前启动
            seg.concat_segments = make_prepared_concat(prep, audio["meta_args"], original_concat,
                                                       audio, t_wall0, PipelineError)
        pipe = seg.SegmentedPipeline(
            info, dst, None, enc, task_id=TASK_ID, cleanup=False,
            progress_cb=on_progress if cancel_event is not None else None, cancel_event=cancel_event,
            **previews, pipeline_factory=lambda *args, **kw: GpuStreamPipeline(*args, gpu_infer=gi, **kw))
        result = asyncio.run(pipe.run())
        wall = perf_counter() - t_wall0
    except TaskCanceled:
        status, wall = "canceled", perf_counter() - t_wall0
    finally:
        seg.concat_segments = original_concat
        if prep is not None:
            audio["ended_s"] = round(prep.t_end - t_wall0, 4) if prep.t_end is not None else None
            audio["rc"] = prep.rc
            audio["still_running_at_exit"] = prep.proc.poll() is None
            prep.close()
    tail = {k: audio.get(k) for k in ("start_s", "ended_s", "wait_s", "mux_s", "fallback_reason", "rc",
                                      "still_running_at_exit")}
    if status == "canceled":
        report = dict(status=status, prepare_audio=a.prepare_audio, cancel_after_frames=a.cancel_after_frames,
                      wall_s=wall, audio=audio)
        (out / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf8")
        print(f"canceled after {wall:.3f}s | {'prepare-audio' if a.prepare_audio else 'serial'} {tail} | {out}")
        return
    if not result.frames:
        raise RuntimeError("No frames produced")
    with dst.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    log = out / ".tmp/segmented" / TASK_ID / "perf_stages.jsonl"
    rows = [json.loads(s) for s in log.read_text(encoding="utf8").splitlines()]
    segments = [r for r in rows if "seg" in r]
    report = dict(
        source=str(src), source_mtime_ns=src.stat().st_mtime_ns, source_fps=info.fps_str,
        source_audio=[x.__dict__ for x in info.audio], full=True, prepare_audio=a.prepare_audio, status=status,
        weight_sha256=weight_sha256, frames=result.frames, load_s=load_s, wall_s=wall,
        fps=result.frames / wall, output_bytes=dst.stat().st_size, mp4_sha256=digest,
        providers=gi.provider_used,
        trt_options={k: trt.get(k) for k in ("trt_builder_optimization_level", "trt_max_workspace_size",
                                             "trt_auxiliary_streams", "trt_fp16_enable")},
        segments=segments, outside_segments_s=wall - sum(r["wall"] for r in segments), audio=audio)
    (out / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf8")
    print(f"{result.frames} frames / {wall:.3f}s = {result.frames / wall:.2f} fps | "
          f"segments={len(segments)} outside={report['outside_segments_s']:.3f}s | "
          f"{'prepare-audio' if a.prepare_audio else 'serial'} {tail} | {out}")


if __name__ == "__main__":
    main()
