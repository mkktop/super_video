"""TRT 可选运行时组件：导入重定向 / 兼容性判据 / 安装状态机守卫。

承重机制（frozen exe 真会话已在 BENCH.md 实测验证）此处单测覆盖判据分支：
组件目录合法性、ABI 不兼容拒绝、激活过晚拒绝、finder 只接管 onnxruntime*。
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

import sv.engines.trt_runtime as trt
import sv.server.trt_component as tc


def _make_component(root: Path, abi: str | None = "cp314") -> Path:
    """组装一个最小合法组件目录（python/onnxruntime + dlls + manifest）。"""
    (root / "python" / "onnxruntime").mkdir(parents=True, exist_ok=True)
    (root / "python" / "onnxruntime" / "__init__.py").write_text("")
    (root / "dlls").mkdir(exist_ok=True)
    (root / "dlls" / "nvinfer_10.dll").write_bytes(b"\0" * 8)
    m = {"component": "trt", "version": 1, "python": abi or "", "ort": "x", "trt": "y"}
    (root / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
    return root


# ---- trt_runtime ----

def test_find_component_ok(tmp_path, monkeypatch):
    comp = _make_component(tmp_path / "trt-runtime")
    monkeypatch.setattr(trt, "COMPONENT_DIR", comp)
    assert trt.find_component() == comp


def test_find_component_rejects(tmp_path, monkeypatch):
    base = tmp_path
    monkeypatch.setattr(trt, "COMPONENT_DIR", base / "trt-runtime")
    # 目录不存在
    assert trt.find_component() is None
    # manifest 缺失（目录空）
    comp = _make_component(base / "trt-runtime")
    (comp / "manifest.json").unlink()
    assert trt.find_component() is None
    # ABI 不匹配
    _make_component(comp, abi="cp39")
    assert trt.find_component() is None
    # 缺 python/onnxruntime
    _make_component(comp)
    shutil.rmtree(comp / "python")
    assert trt.find_component() is None
    # manifest 非法 JSON
    comp2 = _make_component(base / "trt-runtime2")
    monkeypatch.setattr(trt, "COMPONENT_DIR", comp2)
    (comp2 / "manifest.json").write_text("{broken", encoding="utf-8")
    assert trt.find_component() is None
    assert trt.read_manifest() is None


def test_activate_late_or_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(trt, "COMPONENT_DIR", tmp_path / "none")
    assert trt.activate_component() is False  # 组件缺失
    # 已 import 过 onnxruntime 的进程：重定向已不可能，必须拒绝
    _make_component(tmp_path / "trt-runtime")
    monkeypatch.setattr(trt, "COMPONENT_DIR", tmp_path / "trt-runtime")
    fake = object()
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    assert trt.activate_component() is False


def test_component_finder_only_takes_onnxruntime(tmp_path):
    finder = trt._ComponentFinder(tmp_path)
    # 非 onnxruntime 前缀直接谢绝（不进 PathFinder）
    assert finder.find_spec("numpy") is None
    assert finder.find_spec("onnxruntime_foo") is None
    pkg = tmp_path / "onnxruntime"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    spec = finder.find_spec("onnxruntime")
    assert spec is not None and spec.origin is not None
    assert str(tmp_path) in spec.origin


def test_prepare_for_gpu_chain_dev_mode(tmp_path, monkeypatch):
    # dev 模式（.venv-cuda 解释器）原生具备 GPU 版 onnxruntime，不看引擎设置与组件
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(trt, "COMPONENT_DIR", tmp_path / "none")
    assert trt.prepare_for_gpu_chain("auto") == (True, "")


def test_prepare_for_gpu_chain_frozen(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(trt, "_activated", False)
    # activate_component 会改 meta_path / PATH：快照后由 monkeypatch 还原
    monkeypatch.setattr(sys, "meta_path", list(sys.meta_path))
    monkeypatch.setenv("PATH", __import__("os").environ["PATH"])
    # 引擎未设 TensorRT：先拒，不碰组件
    assert trt.prepare_for_gpu_chain("auto") == (False, "安装版需将推理引擎设为 TensorRT")
    # 引擎是 TensorRT 但组件未安装
    monkeypatch.setattr(trt, "COMPONENT_DIR", tmp_path / "none")
    ok, reason = trt.prepare_for_gpu_chain("trt")
    assert ok is False and "加速组件" in reason
    # 组件在，但 onnxruntime 已被加载（激活过晚）
    _make_component(tmp_path / "trt-runtime")
    monkeypatch.setattr(trt, "COMPONENT_DIR", tmp_path / "trt-runtime")
    monkeypatch.setitem(sys.modules, "onnxruntime", object())
    ok, reason = trt.prepare_for_gpu_chain("trt")
    assert ok is False and "激活失败" in reason
    # 条件齐备：激活组件供直连链使用
    monkeypatch.delitem(sys.modules, "onnxruntime")
    assert trt.prepare_for_gpu_chain("trt") == (True, "")


# ---- trt_component（状态/守卫） ----

def test_detect_gpu_arch_format():
    arch = tc.detect_gpu_arch()
    assert arch is None or (isinstance(arch, str) and arch.startswith("sm"))


def test_status_with_fake_component(tmp_path, monkeypatch):
    comp = _make_component(tmp_path / "trt-runtime")
    # 两个模块各持一份 COMPONENT_DIR 副本（Path 不可变），都要替换才不读真目录
    monkeypatch.setattr(tc, "COMPONENT_DIR", comp)
    monkeypatch.setattr(trt, "COMPONENT_DIR", comp)
    st = tc.status()
    assert st["installed"] is True
    assert st["version"] == 1
    expected = sum(f.stat().st_size for f in comp.rglob("*") if f.is_file())
    assert st["size_bytes"] == expected
    assert st["installing"] is False


def test_start_install_guard_busy(monkeypatch):
    # busy 检查在 runner 导入之前，可直接验证拒绝分支
    monkeypatch.setattr(tc, "_state", {"installing": True, "phase": "download",
                                       "file": "", "done": 0, "total": 0, "error": None})
    ok, msg = tc.start_install(bus=None)
    assert ok is False
    assert "正在安装" in msg


def test_uninstall_missing_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(tc, "COMPONENT_DIR", tmp_path / "none")
    ok, msg = tc.uninstall()
    assert ok is True and msg == ""


def test_load_assets_invalid(tmp_path, monkeypatch):
    import sv.server.trt_component as mod

    monkeypatch.setattr(mod, "_ASSET_FILE", tmp_path / "nope.json")
    assert mod.load_assets() == {}
    (tmp_path / "nope.json").write_text("{bad", encoding="utf-8")
    assert mod.load_assets() == {}


# ---- _download_asset：镜像回退 + 渠道回调 ----

def _sha(b: bytes) -> str:
    import hashlib

    return hashlib.sha256(b).hexdigest()


def test_download_asset_mirror_fallback(tmp_path):
    """主源挂 → 逐镜像重试落盘；source_cb 按实际发起顺序回调（TRT 加速的主路径）。"""
    good = b"trt-mirror-content"
    dead = tmp_path / "missing.7z"
    mirror = tmp_path / "mirror.7z"
    mirror.write_bytes(good)
    part = {
        "url": dead.as_uri(),
        "size": len(good),
        "sha256": _sha(good),
        "mirror_urls": [dead.as_uri(), mirror.as_uri()],  # 第一个镜像也挂，验证逐个尝试
    }
    dest = tmp_path / "out.7z"
    seen: list[str] = []
    tc._download_asset(part, dest, lambda *a: None,
                       source_cb=lambda url, name: seen.append(url))
    assert dest.read_bytes() == good
    assert seen == [dead.as_uri(), dead.as_uri(), mirror.as_uri()]


def test_download_asset_primary_hit(tmp_path):
    """主源一次成功：source_cb 恰好一次、带主源 URL。"""
    content = b"primary"
    src = tmp_path / "core.7z"
    src.write_bytes(content)
    part = {"url": src.as_uri(), "size": len(content), "sha256": _sha(content)}
    dest = tmp_path / "out.7z"
    seen: list[str] = []
    tc._download_asset(part, dest, lambda *a: None,
                       source_cb=lambda url, name: seen.append(url))
    assert dest.read_bytes() == content
    assert seen == [src.as_uri()]


def test_download_asset_all_sources_dead(tmp_path):
    """主源与镜像全挂：报「下载失败（含镜像）」，不留半成品。"""
    dead = tmp_path / "nope.7z"
    part = {"url": dead.as_uri(), "mirror_urls": [dead.as_uri()]}
    dest = tmp_path / "out.7z"
    with pytest.raises(RuntimeError, match="镜像"):
        tc._download_asset(part, dest, lambda *a: None)
    assert not dest.exists()
