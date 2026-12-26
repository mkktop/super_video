"""cli.py selftest 的 gpu_chain 字段：按文件检查 GPU 直连链的原生模块是否随包。

v0.8.7 事故：CI 构建机没有显卡，PyInstaller collect_all 收不到按路径加载的主模块
pyd；当时 selftest 只用 find_spec 看包目录在不在，包目录齐全于是假绿，装到用户
机器上 Module not found、直连链静默回落标准链。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cli  # noqa: E402


def _mk(root: Path, files: dict[str, list[str]]) -> dict[str, Path]:
    for d, names in files.items():
        (root / d).mkdir(parents=True)
        for n in names:
            (root / d / n).write_bytes(b"x")
    return {d: root / d for d in files}


def test_complete_bundle_is_true(tmp_path):
    d = _mk(tmp_path, {
        "PyNvVideoCodec": ["__init__.py", "PyNvVideoCodec_121.cp314-win_amd64.pyd",
                           "PyNvVideoCodec_130.cp314-win_amd64.pyd",
                           "VersionCheck.cp314-win_amd64.pyd", "cudart64_12.dll"],
        "cuda/bindings": ["__init__.py", "runtime.cp314-win_amd64.pyd",
                          "driver.cp314-win_amd64.pyd"],
    })
    assert cli.gpu_chain_bundle_status(d["PyNvVideoCodec"], d["cuda/bindings"]) == {
        "PyNvVideoCodec": True, "cuda.bindings": True}


def test_v087_ci_shape_package_dir_present_without_main_modules(tmp_path):
    """v0.8.7 的 CI 产物形态：目录、DLL、VersionCheck 都在，只缺主模块——必须判 False。"""
    d = _mk(tmp_path, {
        "PyNvVideoCodec": ["__init__.py", "VersionCheck.cp314-win_amd64.pyd",
                           "cudart64_12.dll", "avformat-63.dll"],
        "cuda/bindings": ["__init__.py", "runtime.cp314-win_amd64.pyd",
                          "driver.cp314-win_amd64.pyd"],
    })
    got = cli.gpu_chain_bundle_status(d["PyNvVideoCodec"], d["cuda/bindings"])
    assert got == {"PyNvVideoCodec": False, "cuda.bindings": True}


def test_missing_packages_report_false_not_error(tmp_path):
    """开发 .venv 没装这两个包：find_spec 为 None → 目录传 None，两项都 False。"""
    assert cli.gpu_chain_bundle_status(None, None) == {
        "PyNvVideoCodec": False, "cuda.bindings": False}


def test_cuda_bindings_needs_both_entry_modules(tmp_path):
    d = _mk(tmp_path, {"cuda/bindings": ["__init__.py", "runtime.cp314-win_amd64.pyd"]})
    assert cli.gpu_chain_bundle_status(None, d["cuda/bindings"])["cuda.bindings"] is False


def test_selftest_reports_gpu_chain_without_affecting_ok(capsys):
    rc = cli.cmd_selftest(None)
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert set(out) == {"ok", "missing", "gpu_chain"}
    assert set(out["gpu_chain"]) == {"PyNvVideoCodec", "cuda.bindings"}
    assert all(isinstance(v, bool) for v in out["gpu_chain"].values())
    # gpu_chain 只是随包上报，不改变自检结论
    assert rc == (0 if out["ok"] else 1)
