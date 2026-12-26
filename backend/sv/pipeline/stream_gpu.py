"""GPU 直连流式管线：切段 MKV → NVDEC → 图内转换+SR（TRT/CUDA）→ NVENC 段 MP4。

构造签名与 StreamPipeline 兼容（SegmentedPipeline 经 pipeline_factory 注入），
不支持的能力（补帧/字幕烧录/水印/预滤镜/target 缩放/tile/批处理）由 worker
门控排除——这里对不支持参数直接拒绝，防止静默走样。

段产出契约与 StreamPipeline 对齐：stage_stats["frames"] 帧数、干净 EOF 短产
置 decode_eof、进度/预览回调同款节流。帧数据全程显存（D2D 进 ORT IOBinding、
输出平面指针直喂 NVENC），仅预览帧下载 CPU 快照。
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import numpy as np

from ..engines.gpu_graph import np_nv12_to_rgb, np_yuv_to_rgb
from .gpu_codec import GpuSegmentDecoder, GpuSegmentEncoder, cut_segment, ensure_ctx
from .probe import MediaInfo
from .stream import EncodeOpts, PipelineError, RunStats, TaskCanceled

CUT_MARGIN_S = 5.0
PREVIEW_INTERVAL_S = 5.0
PROGRESS_INTERVAL_S = 0.5

# GPU 直连链入口条件（全部满足才启用；不满足走标准管线并记一条日志）
_GPU_SRC_CODECS = {"h264", "hevc", "av1"}
_GPU_CODECS = {"h264_nvenc", "hevc_nvenc"}


def gpu_chain_gate(*, setting: bool, spec_engine: str, interp, out_kind: str,
                   codec: str, decode_vf, burn_subtitle, watermark,
                   target_size, tile: int, batch: int, src_codec: str,
                   bit_depth: int, width: int, height: int,
                   io: dict | None) -> tuple[bool, str]:
    """纯逻辑判定（可 CPU 单测）。worker 调用；导入可用性由 GpuInfer 构造兜底。"""
    io = io or {}
    if not setting:
        return False, "设置未开启 GPU 直连链（gpu_direct_chain）"
    if spec_engine != "onnx":
        return False, f"引擎 {spec_engine} 非直连对象"
    if interp is not None:
        return False, "补帧任务不支持"
    if out_kind != "video":
        return False, "图片序列输出不支持"
    if codec not in _GPU_CODECS:
        return False, f"编码 {codec} 非 h264/hevc_nvenc"
    if decode_vf:
        return False, "预处理滤镜（反交错/去色带）不支持"
    if burn_subtitle or watermark:
        return False, "字幕烧录/水印不支持"
    if target_size is not None:
        return False, "精确目标尺寸不支持"
    if tile:
        return False, "分块 tile 不支持"
    if batch != 1:
        return False, "批处理不支持"
    if src_codec not in _GPU_SRC_CODECS:
        return False, f"源编码 {src_codec} 不在 NVDEC 支持集"
    if bit_depth != 10:
        return False, f"{bit_depth}bit 源不支持（8bit NV12 表面布局异常，仅 10bit P016）"
    if width % 2 or height % 2:
        return False, f"奇数尺寸 {width}x{height} 不支持"
    if io.get("color") == "y" or io.get("affine") or io.get("fixed_hw"):
        return False, "模型 IO 约定不兼容（Y 通道/仿射/定长）"
    return True, ""


class GpuInfer:
    """wrapped 图会话：NV12/P016 平面 → 模型 → NV12 平面（IOBinding 全显存）。

    一个任务一个实例（TRT 引擎缓存跨任务复用）；双路并行各自实例。
    """

    def __init__(self, weight: Path, h: int, w: int, bit_depth: int, scale: int = 2):
        import onnxruntime as ort
        # 包缺失、驱动/NVENC 不支持都在 import 这一步暴露（__init__ 里查驱动版本），
        # 由 worker 的 try/except 接住回落标准链；不留到首个分段才让任务失败
        import PyNvVideoCodec  # noqa: F401

        from ..engines.gpu_graph import ensure_wrapped
        from ..engines.nvidia_dlls import register_nvidia_dlls

        if bit_depth != 10:
            # 8bit NV12 表面的 riffle 在字节粒度（u8），图内反洗牌按 u16 槽
            # 实现——暂不支持；10bit P016（u16 槽）已多文件位级验证
            raise PipelineError(
                f"GPU 直连链当前仅支持 10bit 源（收到 {bit_depth}bit），8bit 请使用标准管线")
        ensure_ctx()
        register_nvidia_dlls()
        from ..engines.onnx_engine import _trt_provider_options

        path = ensure_wrapped(Path(weight), h, w, bit_depth, "709", scale)
        providers: list = _trt_provider_options(True)  # 返回 [(TRT, opts)] 形态
        providers += ["CUDAExecutionProvider", "CPUExecutionProvider"]
        self.session = ort.InferenceSession(str(path), providers=providers)
        self.h, self.w, self.scale, self.bit_depth = h, w, scale, bit_depth
        self.h2, self.w2 = h * scale, w * scale
        np_dt = np.uint16 if bit_depth == 10 else np.uint8
        self._elem = np_dt().itemsize
        self.ov_y = ort.OrtValue.ortvalue_from_shape_and_type(
            [1, h, w], np_dt, "cuda", 0)
        self.ov_uv = ort.OrtValue.ortvalue_from_shape_and_type(
            [1, h // 2, w // 2, 2], np_dt, "cuda", 0)
        self.ov_y_out = ort.OrtValue.ortvalue_from_shape_and_type(
            [1, 1, self.h2, self.w2], np.uint8, "cuda", 0)
        self.ov_uv_out = ort.OrtValue.ortvalue_from_shape_and_type(
            [1, self.h2 // 2, self.w2 // 2, 2], np.uint8, "cuda", 0)
        self.bind = self.session.io_binding()
        self.bind.bind_ortvalue_input("y_in", self.ov_y)
        self.bind.bind_ortvalue_input("uv_in", self.ov_uv)
        self.bind.bind_ortvalue_output("out_y", self.ov_y_out)
        self.bind.bind_ortvalue_output("out_uv", self.ov_uv_out)
        self.provider_used = self.session.get_providers()

    def run(self, y_cai, uv_cai) -> tuple[int, int]:
        """平面 CAI → D2D 进绑定输入 → 推理；返回输出双平面设备指针。"""
        from cuda.bindings import runtime as cudart

        pitch = self.w * self._elem
        yv = y_cai.__cuda_array_interface__
        uvv = uv_cai.__cuda_array_interface__
        cudart.cudaMemcpy2DAsync(
            self.ov_y.data_ptr(), pitch, yv["data"][0], yv["strides"][0] * self._elem,
            pitch, self.h, cudart.cudaMemcpyKind.cudaMemcpyDeviceToDevice, 0)
        cudart.cudaMemcpy2DAsync(
            self.ov_uv.data_ptr(), pitch, uvv["data"][0],
            uvv["strides"][0] * self._elem,
            pitch, self.h // 2, cudart.cudaMemcpyKind.cudaMemcpyDeviceToDevice, 0)
        cudart.cudaStreamSynchronize(0)
        self.session.run_with_iobinding(self.bind)
        return self.ov_y_out.data_ptr(), self.ov_uv_out.data_ptr()


def _render_previews(out: tuple[np.ndarray, np.ndarray] | None,
                     src: tuple[np.ndarray, np.ndarray] | None, bit_depth: int,
                     path: Path | None, src_path: Path | None) -> None:
    try:
        if out is not None and path is not None:
            _save_jpg(np_nv12_to_rgb(*out), path)
        if src is not None and src_path is not None:
            _save_jpg(np_yuv_to_rgb(*src, bit_depth), src_path)
    except Exception:  # noqa: BLE001 — 预览失败不影响任务
        pass


def _save_jpg(arr: np.ndarray, path: Path) -> None:
    from PIL import Image

    img = Image.fromarray(arr)
    img.thumbnail((960, 960))
    tmp = path.with_suffix(".tmp.jpg")
    img.save(tmp, "JPEG", quality=88)
    tmp.replace(path)


def _parse_fps(fps_str: str) -> tuple[int, int]:
    try:
        if "/" in fps_str:
            n, d = fps_str.split("/")
            return int(n), int(d)
        return int(float(fps_str) * 1000 + 0.5), 1000
    except ValueError:
        return 24000, 1000


class GpuStreamPipeline:
    """单段 GPU 直连管线（SegmentedPipeline 的 pipeline_factory 注入形态）。"""

    def __init__(self, info: MediaInfo, out_path: Path, tx, enc: EncodeOpts, *,
                 progress_cb=None, cancel_event=None, preview_path=None,
                 src_preview_path=None, target_scale=None, target_size=None,
                 interp=None, seek_s=None, max_frames=None, with_audio=True,
                 seg_start=0, seg_total=0, frame_start=1, decode_hwaccel=None,
                 decode_vf=None, gpu_infer: GpuInfer | None = None):
        # 与 StreamPipeline 同签名；GPU 链不支持的能力在工厂层门控，
        # 此处防御性拒绝（防未来调用点漏判静默走样）
        for name, val in (("interp", interp), ("target_size", target_size),
                          ("decode_vf", decode_vf)):
            if val not in (None, False, ""):
                raise PipelineError(f"GPU 直连管线不支持 {name}={val!r}")
        if enc.burn_subtitle or enc.watermark:
            raise PipelineError("GPU 直连管线不支持字幕烧录/水印")
        if gpu_infer is None:
            raise PipelineError("gpu_infer 未提供")
        if enc.codec not in _GPU_CODECS:
            raise PipelineError(f"GPU 直连管线仅支持 h264/hevc_nvenc 编码，收到 {enc.codec}")
        self.info, self.out_path, self.enc = info, Path(out_path), enc
        self.progress_cb = progress_cb
        self.cancel_event = cancel_event
        self.preview_path = Path(preview_path) if preview_path else None
        self.src_preview_path = Path(src_preview_path) if src_preview_path else None
        self.seek_s = seek_s or 0.0
        self.max_frames = max_frames
        self.seg_start, self.seg_total = seg_start, (seg_total or 0)
        self.gi = gpu_infer
        self.stage_stats: dict[str, float] = {}

    def _cut_duration(self) -> float | None:
        # 预留关键帧回退和解码重排余量。临近片尾直接读到底，避免真尾段重跑。
        if not self.max_frames or self.info.vfr or self.info.fps <= 0:
            return None
        duration = self.max_frames / self.info.fps + CUT_MARGIN_S
        if 0 < self.info.duration_s <= self.seek_s + duration:
            return None
        return duration

    def _check_cancel(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise TaskCanceled()

    async def run(self) -> RunStats:
        info, gi = self.info, self.gi
        if (info.width, info.height) != (gi.w, gi.h):
            raise PipelineError(
                f"gpu_infer 尺寸 {gi.w}x{gi.h} 与源 {info.width}x{info.height} 不符")
        self.stage_stats = {}
        t0 = time.perf_counter()
        last_prog = last_prev = float("-inf")
        reported = 0
        preview_job = None

        def on_frame(n: int) -> None:
            nonlocal last_prog, last_prev, reported, preview_job
            now = time.perf_counter()
            if ((self.preview_path or self.src_preview_path)
                    and now - last_prev >= PREVIEW_INTERVAL_S
                    and (preview_job is None or preview_job.done())):
                last_prev = now
                preview_job = self._submit_preview(pool)
                self._record("preview", now)
            # 重试从同一帧开始，已上报的帧不重复累计。
            if (self.progress_cb and self.seg_total and n > reported
                    and (now - last_prog >= PROGRESS_INTERVAL_S or n == self.max_frames)):
                reported, last_prog = n, now
                fps = n / max(now - t0, 1e-6)
                self.progress_cb(self.seg_start + n, self.seg_total, fps,
                                 (self.seg_total - self.seg_start - n) / fps)

        # 线程按需启动。段结束前等最后一对 JPEG 写完，避免覆盖后续段或成片预览。
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="sr-preview") as pool:
            limit = self._cut_duration()
            frames = await self._attempt(limit, on_frame)
            if limit is not None and frames < (self.max_frames or 0):
                # 限时切片的 EOF 不能成为全片 EOF，也不能写进 checkpoint。
                # 重切时保留原始 PTS，完整重编，避免在截断的 GOP 上拼接。
                first = frames
                frames = await self._attempt(None, on_frame)
                if frames < first:
                    raise PipelineError(f"完整切段重试帧数异常：{frames} < {first}")
        self._check_cancel()
        wall = time.perf_counter() - t0
        fps = frames / wall if wall else 0.0
        if self.progress_cb and self.seg_total and frames > reported:
            self.progress_cb(self.seg_start + frames, self.seg_total, fps, 0.0)
        self.stage_stats.update(frames=float(frames), wall=wall,
                                decode_eof=float(frames < (self.max_frames or 0)))
        return RunStats(frames=frames, elapsed_s=wall, fps=fps, out_path=self.out_path,
                        out_bytes=self.out_path.stat().st_size
                        if self.out_path.exists() else 0)

    def _record(self, stage: str, start: float) -> None:
        self.stage_stats[stage] = self.stage_stats.get(stage, 0.0) + (time.perf_counter() - start)

    async def _attempt(self, limit: float | None, on_frame: Callable[[int], None]) -> int:
        self._check_cancel()
        cut = self.out_path.with_suffix(".cut.mkv" if limit is None else ".bounded.cut.mkv")
        try:
            t = time.perf_counter()
            await asyncio.to_thread(cut_segment, self.info.path, cut, self.seek_s, limit)
            self._record("cut", t)
            self._check_cancel()
            with closing(GpuSegmentDecoder(cut)) as dec:
                return self._encode(dec, limit is not None, on_frame)
        finally:
            # Windows 上解码帧可能延迟释放文件句柄。
            import gc

            gc.collect()
            for _ in range(10):
                try:
                    cut.unlink(missing_ok=True)
                    break
                except PermissionError:
                    time.sleep(0.1)

    def _encode(self, dec: GpuSegmentDecoder, bounded: bool,
                on_frame: Callable[[int], None]) -> int:
        gi = self.gi
        fps_n, fps_d = _parse_fps(self.info.fps_str)
        encoder = GpuSegmentEncoder(self.out_path, gi.w2, gi.h2, fps_n, fps_d,
                                    self.enc.codec, cq=self.enc.crf)
        frames = 0
        discard = True
        try:
            for f, yv, uvv, pts in dec.frames(self.seek_s * 1000.0,
                                              self.max_frames or 10 ** 9):
                self._check_cancel()
                t = time.perf_counter()
                dec.sync()
                y_ptr, uv_ptr = gi.run(yv, uvv)
                self._record("infer", t)
                t = time.perf_counter()
                encoder.encode(y_ptr, uv_ptr)
                self._record("write", t)
                frames += 1
                on_frame(frames)
            self._check_cancel()
            discard = bounded and frames < (self.max_frames or 0)
            return frames
        finally:
            encoder.close(discard=discard)

    def _submit_preview(self, pool: ThreadPoolExecutor) -> Future[None] | None:
        try:
            # ORT 的 CUDA OrtValue.numpy() 产生独立 CPU 快照。后台不持有解码表面、
            # GPU 指针或会在下一帧覆盖的绑定缓冲区。
            gi = self.gi
            out = (gi.ov_y_out.numpy()[0, 0], gi.ov_uv_out.numpy()[0]) if self.preview_path else None
            src = (gi.ov_y.numpy()[0], gi.ov_uv.numpy()[0]) if self.src_preview_path else None
            return pool.submit(_render_previews, out, src, gi.bit_depth,
                               self.preview_path, self.src_preview_path)
        except Exception:  # noqa: BLE001 — 预览失败不影响任务
            return None
