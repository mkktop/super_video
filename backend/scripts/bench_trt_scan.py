"""离线扫描 GPU 直连管线的 TensorRT FP16 参数。每个配置独立进程、独立缓存。

仓库根目录运行（.venv-cuda），首次使用全新 --out 目录：
  python backend/scripts/bench_trt_scan.py clip.mkv --out .tmp/scan
  python backend/scripts/bench_trt_scan.py clip.mkv --out .tmp/scan --cases live L3C L5C live --e2e 600
  python backend/scripts/bench_trt_scan.py clip.mkv --out .tmp/scan --batch-test

live 复制当前引擎。L3/L4/L5 分别重建，A 指辅助流数量，W 指 GiB，G 用同一
引擎开 CUDA Graph，C 表示首次构建不借用已有 timing cache。
扫描结果不写入生产配置。输入为 1080p 10bit CFR 视频。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
DEFAULTS = "live L3 L4 L5 L3A0 L3A1 L3A2 L3A4 L3W2 L3W4 L3W8 liveG L3C L4C L5C live".split()
TRT = "TensorrtExecutionProvider"
SAMPLES = (2, 9, 18, 27, 36, 45)


def parameters(name):
    m = re.fullmatch(r"(?:live|L([345])(?:A([0124]))?(?:W([248]))?C?)(G)?", name)
    if not m:
        raise ValueError(f"未知配置 {name}")
    level, aux, workspace, graph = m.groups()
    return dict(trt_builder_optimization_level=int(level or 3),
                trt_auxiliary_streams=int(aux or -1),
                trt_max_workspace_size=int(workspace or 10) << 30,
                trt_cuda_graph_enable=bool(graph), trt_fp16_enable=True)


def session(args, name):
    import onnxruntime as ort
    from unittest.mock import patch
    from sv.engines import onnx_engine
    from sv.pipeline.stream_gpu import GpuInfer

    ort.set_default_logger_severity(4)
    requested = parameters(name)
    provider, opts = onnx_engine._trt_provider_options(True)[0]
    cache = args.out / name
    if not cache.exists():
        # Graph 是执行开关，复制未开 Graph 的同一组引擎，避免 tactic 选择噪声。
        src = Path(opts["trt_engine_cache_path"])
        if name.endswith("G"):
            src = args.out / name[:-1]
            if not list(src.glob("*.engine")):
                raise ValueError(f"请先运行 {name[:-1]}")
        cache.mkdir()
        suffixes = set() if name.endswith("C") else {".timing"}
        if name == "live" or name.endswith("G"):
            suffixes.update((".engine", ".profile"))
        for f in src.iterdir():
            if f.suffix in suffixes:
                shutil.copy2(f, cache)
    opts.update(requested, trt_engine_cache_path=str(cache), trt_timing_cache_path=str(cache))
    t = perf_counter()
    with patch.object(onnx_engine, "_trt_provider_options", return_value=[(provider, opts)]):
        gi = GpuInfer(args.weight, 1080, 1920, 10)
    elapsed = perf_counter() - t
    actual = gi.session.get_provider_options().get(TRT, {})
    for key, value in requested.items():
        if actual.get(key) != str(int(value)):
            raise RuntimeError(f"{key} 期望 {value}，实际 {actual.get(key)}")
    if (Path(actual["trt_engine_cache_path"]) != cache
            or Path(actual["trt_timing_cache_path"]) != cache or not list(cache.glob("*.engine"))):
        raise RuntimeError("未命中独立 TensorRT 引擎")
    gi.session.disable_fallback()
    return gi, dict(case=name, load_s=round(elapsed, 3), options=requested)


def check_input(path):
    from sv.pipeline.probe import probe

    info = probe(path, exact_frames=False)
    if (info.width, info.height, info.bit_depth, info.vfr) != (1920, 1080, 10, False):
        raise ValueError("需要 1920×1080 10bit CFR")
    return info


def measure(args, name):
    import numpy as np
    from sv.pipeline.gpu_codec import GpuSegmentDecoder, cut_segment
    from sv.pipeline.stream import EncodeOpts
    from sv.pipeline.stream_gpu import GpuStreamPipeline

    info = check_input(args.input)
    gi, row = session(args, name)
    start = args.start
    with tempfile.TemporaryDirectory(dir=args.out) as tmp:
        base = Path(tmp)
        cut = base / "in.mkv"
        count = args.frames + 48
        cut_segment(info.path, cut, start, count / info.fps + 5)
        ms = []
        snapshots = []
        with closing(GpuSegmentDecoder(cut)) as dec:
            for i, (frame, y, uv, pts) in enumerate(dec.frames(start * 1000, count)):
                dec.sync()
                t = perf_counter()
                gi.run(y, uv)
                elapsed = (perf_counter() - t) * 1000
                if i >= 48:
                    ms.append(elapsed)
                elif i in SAMPLES:
                    snapshots.append((pts, gi.ov_y_out.numpy(), gi.ov_uv_out.numpy()))
            if len(ms) != args.frames:
                raise ValueError("样片不足，缩短 --frames 或提前 --start")
            del frame, y, uv
        row.update(frames=len(ms), mean_ms=float(np.mean(ms)), p50_ms=float(np.median(ms)),
                   p95_ms=float(np.percentile(ms, 95)), infer_fps=float(1000 / np.mean(ms)))
        if args.e2e:
            out = base / "v.mp4"
            pipe = GpuStreamPipeline(info, out, None, EncodeOpts(codec="hevc_nvenc", crf=18),
                                     gpu_infer=gi, seek_s=start, max_frames=args.e2e,
                                     preview_path=base / "sr.jpg", src_preview_path=base / "src.jpg")
            stats = asyncio.run(pipe.run())
            if stats.frames != args.e2e or not all((base / p).exists() for p in ("sr.jpg", "src.jpg")):
                raise RuntimeError("分段帧数或预览异常")
            with out.open("rb") as stream:
                row.update(e2e_fps=stats.fps, stages=pipe.stage_stats,
                           mp4_sha256=hashlib.file_digest(stream, "sha256").hexdigest())

    # 在计时窗口外比较完整 4K NV12 平面。不能只检查首帧，图捕获可能重放旧输出。
    maximum = changed = total = 0
    squared = 0.0
    hashes = []
    for idx, (pts, *planes) in enumerate(snapshots):
        pixels = np.concatenate([p.reshape(-1) for p in planes])
        hashes.append(hashlib.sha256(pixels).hexdigest())
        path = args.out / f"ref_{idx}_{pts}.npy"
        if name == "live" and not path.exists():
            np.save(path, pixels)
        reference = np.load(path, allow_pickle=False)
        diff = pixels.astype(np.int16) - reference
        maximum = max(maximum, int(np.abs(diff).max()))
        changed += int(np.count_nonzero(diff))
        squared += float(np.square(diff, dtype=np.float32).sum(dtype=np.float64))
        total += diff.size
    row.update(max_diff=maximum, changed_pct=changed * 100 / total,
               unique=len(set(hashes)), sample_hashes=hashes,
               psnr_db=float(10 * np.log10(255**2 * total / squared)) if squared else None)
    return row


def compare_batch(args):
    """仅测固定显存输入的包装图，单帧和双帧均不计解码、D2D、编码及预览。"""
    import numpy as np
    import onnx
    import onnxruntime as ort
    from sv.engines.gpu_graph import ensure_wrapped
    from sv.engines.onnx_engine import _trt_provider_options
    from sv.pipeline.gpu_codec import GpuSegmentDecoder, cut_segment

    check_input(args.input)
    gi, _ = session(args, "live")
    graph = onnx.load(ensure_wrapped(args.weight, 1080, 1920, 10, "709", 2))
    # 此实验只适用于动态 batch 的 UltraCompact。包装图的 reshape、slice
    # 都必须保留每帧自己的色度排列，不能直接沿高度拼接。
    for io in [*graph.graph.input, *graph.graph.output]:
        io.type.tensor_type.shape.dim[0].dim_value = 2
    del graph.graph.value_info[:]
    dims = {"uvpair_d", "uv_d4", "ev_e", "od_e", "su1", "sv1", "or1", "og1",
            "ob1", "cbs_d5", "cbs_d2", "crs_d5", "crs_d2"}
    for item in graph.graph.initializer:
        if item.name in dims:
            arr = onnx.numpy_helper.to_array(item).copy()
            arr[0] = 2
            dims.remove(item.name)
            item.CopyFrom(onnx.numpy_helper.from_array(arr, item.name))
    if dims:
        raise ValueError(f"包装图结构不兼容 {dims}")
    onnx.checker.check_model(graph)
    cache = args.out / "batch2"
    cache.mkdir(exist_ok=True)
    key, opts = _trt_provider_options(True)[0]
    opts.update(trt_engine_cache_path=str(cache), trt_timing_cache_path=str(cache))
    print("Building batch 2", flush=True)
    two = ort.InferenceSession(graph.SerializeToString(),
                               providers=[(key, opts), "CUDAExecutionProvider", "CPUExecutionProvider"])
    if two.get_providers()[0] != TRT or not list(cache.glob("*.engine")):
        raise RuntimeError("双帧图未生成 TRT 引擎")
    two.disable_fallback()
    inputs, refs = [], []
    with tempfile.TemporaryDirectory(dir=args.out) as tmp:
        cut = Path(tmp) / "test.mkv"
        cut_segment(args.input, cut, args.start, 8)
        with closing(GpuSegmentDecoder(cut)) as dec:
            for i, (frame, y, uv, _) in enumerate(dec.frames(args.start * 1000, max(SAMPLES) + 1)):
                if i not in SAMPLES:
                    continue
                dec.sync()
                gi.run(y, uv)
                inputs.append((gi.ov_y.numpy(), gi.ov_uv.numpy()))
                refs.append((gi.ov_y_out.numpy(), gi.ov_uv_out.numpy()))
            if len(inputs) != len(SAMPLES):
                raise ValueError("样本不足")
            del frame, y, uv
    binding = two.io_binding()
    outputs = [ort.OrtValue.ortvalue_from_shape_and_type([2, *a.shape[1:]], np.uint8, "cuda", 0)
               for a in refs[0]]
    for name, out in zip(("out_y", "out_uv"), outputs):
        binding.bind_ortvalue_output(name, out)
    diffs = []
    for offset in range(0, len(inputs), 2):
        arrays = [ort.OrtValue.ortvalue_from_numpy(np.concatenate(a), "cuda", 0)
                  for a in zip(*inputs[offset:offset + 2])]
        for name, array in zip(("y_in", "uv_in"), arrays):
            binding.bind_ortvalue_input(name, array)
        two.run_with_iobinding(binding)
        for out, ref in zip(outputs, zip(*refs[offset:offset + 2])):
            diff = out.numpy().astype(np.int16) - np.concatenate(ref)
            diffs.append(int(np.max(np.abs(diff))))
    result = {"max_diff": max(diffs), "fps": {"1": [], "2": []}}
    for batch in (1, 2, 2, 1):
        sess, io = (gi.session, gi.bind) if batch == 1 else (two, binding)
        for _ in range(24):
            sess.run_with_iobinding(io)
        t = perf_counter()
        for _ in range(240 // batch):
            sess.run_with_iobinding(io)
        result["fps"][str(batch)].append(240 / (perf_counter() - t))
        print(result, flush=True)
    (args.out / "batch.json").write_text(json.dumps(result), encoding="utf8")


def main():
    import importlib.metadata

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("input", type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--weight", type=Path, default=ROOT / "models_store/animejanai-v3-hd-l2"
                    / "2x_AnimeJaNai_HD_V3_UltraCompact_fp16.onnx")
    ap.add_argument("--cases", nargs="+", default=DEFAULTS)
    ap.add_argument("--start", type=float, default=30)
    ap.add_argument("--frames", type=int, default=180)
    ap.add_argument("--e2e", type=int, default=0)
    ap.add_argument("--batch-test", action="store_true", help="单独测试双帧固定显存推理")
    ap.add_argument("--one", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.frames < 1 or args.e2e < 0 or args.start < 0:
        ap.error("无效帧数或起点")
    args.input = args.input.resolve(strict=True)
    args.weight = args.weight.resolve(strict=True)
    args.out = args.out.resolve()
    if args.one:
        print("RESULT " + json.dumps(measure(args, args.one)), flush=True)
        return
    for case in args.cases:
        parameters(case)
    args.out.mkdir(parents=True, exist_ok=True)
    meta = args.out / "manifest.json"
    info = dict(src=str(args.input), modified=args.input.stat().st_mtime_ns,
                start=args.start, weight=hashlib.sha256(args.weight.read_bytes()).hexdigest(),
                gpu=subprocess.check_output(["nvidia-smi", "--id=0",
                    "--query-gpu=name,driver_version", "--format=csv,noheader"], text=True).strip(),
                ort=importlib.metadata.version("onnxruntime-gpu"),
                trt=importlib.metadata.version("tensorrt-cu12-libs"))
    if meta.exists() and json.loads(meta.read_text(encoding="utf8")) != info:
        raise ValueError("硬件、版本、权重、输入或起点已变化，请改用新目录")
    meta.write_text(json.dumps(info, indent=2), encoding="utf8")
    print(info, flush=True)
    if args.batch_test:
        return compare_batch(args)
    if args.cases[0] != "live" and len(list(args.out.glob("ref_*.npy"))) != len(SAMPLES):
        args.cases.insert(0, "live")
    failed = []
    for name in args.cases:
        try:
            proc = subprocess.run([sys.executable, "-u", __file__, *sys.argv[1:], "--one", name],
                                  capture_output=True, timeout=600)
        except subprocess.TimeoutExpired:
            failed.append(name)
            print(name, "TIMEOUT", flush=True)
            continue
        stdout = proc.stdout.decode("utf8", errors="replace")
        lines = [s for s in stdout.splitlines() if s.startswith("RESULT ")]
        if proc.returncode or not lines:
            (args.out / f"{name}.log").write_bytes(proc.stdout + proc.stderr)
            if name.endswith("G") and b"cannot use the CUDA Graph feature" in proc.stderr:
                print(name, "SKIP: mixed execution providers", flush=True)
                continue
            failed.append(name)
            print(name, "FAILED", proc.returncode, flush=True)
            continue
        result = json.loads(lines[-1][7:])
        with (args.out / "results.jsonl").open("a", encoding="utf8") as f:
            f.write(json.dumps(result) + "\n")
        print(name, {k: round(v, 4) if isinstance(v, float) else v for k, v in result.items()
                     if k not in ("case", "options", "stages", "sample_hashes")}, flush=True)
    if failed:
        raise SystemExit(f"测试失败，请检查日志 {failed}")


if __name__ == "__main__":
    main()
