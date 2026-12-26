"""GpuStreamPipeline + SegmentedPipeline 工厂注入测试。

CPU 环境可跑防御性拒绝；全链 e2e 需 PyNvVideoCodec + GPU（跳过门与
test_gpu_codec 相同）。toy 2x 模型（最近邻上采样）当「SR 权重」，
产物应 == 源 YUV 转 RGB 后的 2x 最近邻放大（NV12 量化域内）。
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sv.paths import TEMP_DIR, ffmpeg_bin  # noqa: E402
from sv.pipeline.probe import probe  # noqa: E402
from sv.pipeline.segmented import SegmentedPipeline  # noqa: E402
from sv.pipeline.stream import EncodeOpts, PipelineError, TaskCanceled  # noqa: E402
from sv.pipeline import stream_gpu as gpu  # noqa: E402
from sv.pipeline.stream_gpu import GpuStreamPipeline  # noqa: E402
from sv.utils.process import WINDOWS_CREATE_FLAGS  # noqa: E402

from test_gpu_codec import _make_src, nvcodec_available  # noqa: E402


def _toy_weight() -> Path:
    from test_gpu_graph import _toy_model

    return _toy_model()


@pytest.fixture
def fake_gpu(tmp_path, monkeypatch):
    """打桩编解码，保留真实切段决策、重试、预览调度和进度回调。"""
    from sv.pipeline.probe import MediaInfo

    info = MediaInfo(tmp_path / "in.mkv", "matroska", 100, 512, 288, 24, "24/1",
                     False, "hevc", "yuv420p10le", 10, "bt709", total_frames=48)
    gi = SimpleNamespace(w=512, h=288, w2=1024, h2=576, bit_depth=10,
                         run=lambda y, uv: (y, uv))
    state = SimpleNamespace(info=info, gi=gi, cuts=[], counts=[], attempts=[])

    def cut(src, dst, start, duration):
        state.cuts.append((start, duration))
        dst.touch()

    class Decoder:
        def __init__(self, path):
            assert path.exists()

        def frames(self, start, n):
            count = state.counts.pop(0) if state.counts else n
            for i in range(count):
                yield None, i, i, start + i * 1000 / 24

        def sync(self):
            pass

        def close(self):
            pass

    class Encoder:
        def __init__(self, *args, **kwargs):
            self.n = 0

        def encode(self, *args):
            self.n += 1

        def close(self, *, discard):
            state.attempts.append((self.n, discard))

    monkeypatch.setattr(gpu, "cut_segment", cut)
    monkeypatch.setattr(gpu, "GpuSegmentDecoder", Decoder)
    monkeypatch.setattr(gpu, "GpuSegmentEncoder", Encoder)
    monkeypatch.setattr("sv.pipeline.segmented.TEMP_DIR", tmp_path)
    state.pipe = GpuStreamPipeline(info, tmp_path / "out.mp4", None,
                                   EncodeOpts(codec="hevc_nvenc"), gpu_infer=gi,
                                   max_frames=24, seek_s=10)
    return state


def test_short_cut_retry_shard_checkpoint(fake_gpu, tmp_path, monkeypatch):
    from sv.pipeline.segmented import read_eof_marker

    s = fake_gpu
    s.counts = [7, 24]
    progress = []
    monkeypatch.setattr(gpu, "PROGRESS_INTERVAL_S", 0)

    def run(shard):
        pipe = SegmentedPipeline(
            s.info, tmp_path / "final.mp4", None, s.pipe.enc, seg_frames=24,
            task_id="retry", shard=shard, nshards=2, cleanup=False,
            progress_cb=lambda n, *_: progress.append(n),
            pipeline_factory=lambda *a, **kw: GpuStreamPipeline(*a, gpu_infer=s.gi, **kw))
        return asyncio.run(pipe.run()).frames

    assert run(1) == 24
    assert s.cuts == [(1, 6), (1, None)]
    assert s.attempts == [(7, True), (24, False)]
    assert progress == list(range(1, 25))
    assert run(0) == 24
    assert run(1) == 0  # 续跑不重做
    work = tmp_path / "segmented" / "retry"
    assert json.loads((work / "checkpoint.json").read_text())["done"] == [0, 24]
    assert read_eof_marker(work) is None
    assert not list(work.glob("*.cut.mkv"))


@pytest.mark.parametrize("first,actual", [(0, 0), (3, 9), (9, 9)])
def test_bounded_eof_requires_unbounded_confirmation(fake_gpu, first, actual):
    s = fake_gpu
    s.counts = [first, actual]
    assert asyncio.run(s.pipe.run()).frames == actual
    assert s.cuts == [(10, 6), (10, None)]
    assert s.pipe.stage_stats["decode_eof"] == 1
    assert s.pipe.stage_stats["frames"] == actual


def test_cut_duration_guards(fake_gpu):
    p = fake_gpu.pipe
    p.max_frames = 600
    p.info.fps = 24000 / 1001
    assert p._cut_duration() == pytest.approx(30.025)
    p.info.vfr = True
    assert p._cut_duration() is None
    p.info.vfr = False
    p.seek_s = 90
    assert p._cut_duration() is None
    p.seek_s = 0
    p.max_frames = None
    assert p._cut_duration() is None


def test_cancel_discards_partial_segment(fake_gpu, tmp_path):
    p = fake_gpu.pipe
    p.cancel_event = threading.Event()
    p.seg_total = 48
    p.progress_cb = lambda *_: p.cancel_event.set()
    with pytest.raises(TaskCanceled):
        asyncio.run(p.run())
    assert fake_gpu.attempts == [(1, True)]
    assert len(fake_gpu.cuts) == 1
    assert not list(tmp_path.glob("*.cut.mkv"))


def test_preview_single_flight_and_join(fake_gpu, tmp_path, monkeypatch):
    s = fake_gpu
    p = s.pipe
    p.preview_path, p.src_preview_path = tmp_path / "a.jpg", tmp_path / "b.jpg"
    monkeypatch.setattr(gpu, "PREVIEW_INTERVAL_S", 0)
    main = threading.get_ident()
    started, release = threading.Event(), threading.Event()
    captures, rendered = [], []

    def snapshot():
        captures.append(threading.get_ident())
        return np.zeros((1, 1, 2, 2))

    def render(out, src, depth, path, src_path):
        started.set()
        if release.wait(5):
            rendered.append((threading.get_ident(), path, src_path))

    def infer(y, uv):
        if y == 1:
            assert started.wait(5)
        return y, uv

    for attr in ("ov_y", "ov_uv", "ov_y_out", "ov_uv_out"):
        setattr(s.gi, attr, SimpleNamespace(numpy=snapshot))
    s.gi.run = infer
    monkeypatch.setattr(gpu, "_render_previews", render)
    p.seg_total = 24
    p.progress_cb = lambda n, *_: release.set() if n == 24 else None
    assert asyncio.run(p.run()).frames == 24
    assert captures == [main] * 4
    assert len(rendered) == 1 and rendered[0][0] != main
    assert rendered[0][1:] == (p.preview_path, p.src_preview_path)


def test_rejects_unsupported_features(tmp_path):
    """门控漏判时防御性拒绝（不静默走样）。"""
    from sv.pipeline.probe import MediaInfo

    info = MediaInfo(path=tmp_path / "x.mkv", container="matroska", duration_s=1.0,
                     width=320, height=180, fps=24.0, fps_str="24/1", vfr=False,
                     video_codec="h264", pix_fmt="yuv420p", bit_depth=8,
                     color_transfer="gamma22")

    class _Gi:
        w, h = 320, 180

    for kw in ({"interp": object()}, {"decode_vf": "bwdif=mode=send_frame"},
               {"target_size": (640, 360)}):
        with pytest.raises(PipelineError):
            GpuStreamPipeline(info, tmp_path / "o.mp4", None,
                              EncodeOpts(codec="h264_nvenc"), gpu_infer=_Gi(), **kw)
    enc = EncodeOpts(codec="libx264")
    with pytest.raises(PipelineError):
        GpuStreamPipeline(info, tmp_path / "o.mp4", None, enc, gpu_infer=_Gi())
    # av1_nvenc 在门控即被拒（NVENC_CODECS 无此映射）：防御性检查与门控用同一张表
    with pytest.raises(PipelineError):
        GpuStreamPipeline(info, tmp_path / "o.mp4", None,
                          EncodeOpts(codec="av1_nvenc"), gpu_infer=_Gi())
    with pytest.raises(PipelineError):
        GpuStreamPipeline(info, tmp_path / "o.mp4", None,
                          EncodeOpts(codec="h264_nvenc"))


@pytest.mark.skipif(not nvcodec_available(), reason="需要 PyNvVideoCodec 环境")
def test_gpu_truncated_cut_recovers_identical_video(tmp_path, monkeypatch):
    """强制截断第一段，在实际 NVDEC/NVENC 上验证重新编码和预览落盘。"""
    info = probe(_make_src(tmp_path, "hevc10", n=72))
    gi = gpu.GpuInfer(_toy_weight(), info.height, info.width, 10)
    out = tmp_path / "seg.mp4"
    pipe = GpuStreamPipeline(info, out, None, EncodeOpts(codec="h264_nvenc"),
                             gpu_infer=gi, seek_s=12 / 24, max_frames=36,
                             preview_path=tmp_path / "out.jpg",
                             src_preview_path=tmp_path / "src.jpg")
    assert asyncio.run(pipe.run()).frames == 36
    reference = out.read_bytes()
    pipe.preview_path.unlink()
    pipe.src_preview_path.unlink()
    monkeypatch.setattr(pipe, "_cut_duration", lambda: 0.25)
    cuts = []
    original = gpu.cut_segment

    def cut(src, dst, start, duration):
        cuts.append(duration)
        original(src, dst, start, duration)

    monkeypatch.setattr(gpu, "cut_segment", cut)
    assert asyncio.run(pipe.run()).frames == 36
    assert cuts == [0.25, None]
    assert pipe.stage_stats["decode_eof"] == 0
    assert out.read_bytes() == reference
    assert pipe.preview_path.stat().st_size and pipe.src_preview_path.stat().st_size
    assert not list(tmp_path.glob("*.cut.mkv")) and not list(tmp_path.glob("*.es"))


@pytest.mark.skipif(not nvcodec_available(), reason="需要 PyNvVideoCodec 环境")
def test_e2e_segmented_gpu_chain(tmp_path, monkeypatch):
    """切段→NVDEC→图手术 toy 2x→NVENC→seg mp4→concat 全链（含续跑）。"""
    from sv.pipeline.stream_gpu import GpuInfer

    monkeypatch.setattr("sv.pipeline.segmented.TEMP_DIR", tmp_path)
    src = _make_src(tmp_path, "hevc10", n=48)  # GPU 直连链门控 10bit 源
    info = probe(src)
    gi = GpuInfer(_toy_weight(), info.height, info.width, 10, scale=2)
    out = tmp_path / "out.mp4"

    async def run_once(seg_frames):
        sp = SegmentedPipeline(
            info, out, None, EncodeOpts(codec="h264_nvenc", crf=18),
            task_id="gpu_e2e", seg_frames=seg_frames, cleanup=False,
            pipeline_factory=lambda *a, **k: GpuStreamPipeline(
                *a, gpu_infer=gi, **k))
        return await sp.run()

    stats = asyncio.run(run_once(20))  # 48 帧 → 3 段
    assert stats.frames == 48, stats.frames
    r = subprocess.run(
        [str(ffmpeg_bin()).replace("ffmpeg.exe", "ffprobe.exe"), "-v", "error",
         "-count_frames", "-select_streams", "v:0",
         "-show_entries", "stream=nb_read_frames,width,height", "-of", "csv",
         str(out)], capture_output=True, text=True,
        creationflags=WINDOWS_CREATE_FLAGS)
    assert "1024" in r.stdout and "576" in r.stdout and "48" in r.stdout, r.stdout

    # 内容 sanity：输出首帧 ≈ 源首帧 2x 最近邻（NV12 量化域 PSNR）
    raw_src = subprocess.run(
        [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", str(src),
         "-map", "0:v:0", "-frames:v", "1", "-f", "rawvideo",
         "-pix_fmt", "yuv420p10le", "-"], capture_output=True,
        creationflags=WINDOWS_CREATE_FLAGS).stdout
    s16 = np.frombuffer(raw_src, "<u2").reshape(432, 512)
    from sv.engines.gpu_graph import np_rgb_to_nv12, np_yuv_to_rgb, psnr_u8

    # ffmpeg 裸解 10bit 值 → MSB 对齐槽（与解码表面同口径）+ riffle 排列
    # （注意先 ravel：2-D 切片会变成行级交错，与表面的元素级 riffle 不符）
    y_sh = (s16[:288] << 6).astype(np.uint16)
    flat = (s16[288:].ravel() << 6).astype(np.uint16)
    n = len(flat)
    slots = np.empty_like(flat)
    slots[0::2] = flat[:n // 2]
    slots[1::2] = flat[n // 2:]
    src_rgb = np_yuv_to_rgb(y_sh, slots, 10)
    sr = np.repeat(np.repeat(src_rgb, 2, 0), 2, 1)
    ref_nv12 = np_rgb_to_nv12(sr.astype(np.float32) / 255.0)
    raw_out = subprocess.run(
        [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", str(out),
         "-map", "0:v:0", "-frames:v", "1", "-f", "rawvideo",
         "-pix_fmt", "yuv420p", "-"], capture_output=True,
        creationflags=WINDOWS_CREATE_FLAGS).stdout
    o = np.frombuffer(raw_out, np.uint8).reshape(864, 1024)
    psnr = psnr_u8(o[:576], ref_nv12[:576])
    # testsrc2 硬彩条边 + toy 最近邻 2x 的插值口径差基线 ~39dB（实测 39.2）
    assert psnr >= 35.0, f"首帧 Y PSNR={psnr:.1f}"

    # 续跑：删掉末段产物 + checkpoint 保留前两段 → 重跑只补末段
    work = tmp_path / "segmented" / "gpu_e2e"
    ck = json.loads((work / "checkpoint.json").read_text())
    ck["done"] = [s_ for s_ in ck["done"] if s_ < 40]
    (work / "checkpoint.json").write_text(json.dumps(ck))
    for p in work.glob("seg_000040*.mp4"):
        p.unlink()
    stats2 = asyncio.run(run_once(20))
    assert stats2.frames == 48
    r2 = subprocess.run(
        [str(ffmpeg_bin()).replace("ffmpeg.exe", "ffprobe.exe"), "-v", "error",
         "-count_frames", "-select_streams", "v:0",
         "-show_entries", "stream=nb_read_frames", "-of", "csv", str(out)],
        capture_output=True, text=True, creationflags=WINDOWS_CREATE_FLAGS)
    assert "48" in r2.stdout, r2.stdout
