# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec: sidecar（FastAPI+onnxruntime-directml，onedir）
# 用法: cd backend && ../.venv/Scripts/pyinstaller.exe sidecar.spec
#       正式安装包另需先装 requirements-gpu-chain.txt（release.yml 已带），见下方收集逻辑
import sys
import sysconfig
from importlib.util import find_spec
from pathlib import Path

HERE = Path(SPECPATH)

_datas = [
    # 注册表 manifest 与 bundled 模型权重随包分发
    (str(HERE / "sv" / "models" / "registry_json"), "sv/models/registry_json"),
    (str(HERE / "sv" / "models" / "bundled"), "sv/models/bundled"),
    (str(HERE / "sv" / "server" / "presets.json"), "sv/server"),
    (str(HERE / "sv" / "server" / "trt_component_assets.json"), "sv/server"),
]
_binaries: list = []
_hiddenimports = [
    "uvicorn.logging", "uvicorn.loops.auto", "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto", "uvicorn.lifespan.on",
    "py7zr", "py7zr.callbacks", "py7zr.py7zr",
    "sv.engines.rife", "sv.engines.torch_engine",
    # u8 图手术 / fp16 转换是惰性 import，静态分析可能漏收
    "onnx", "onnxconverter_common",
    "cv2",  # 图片去水印的 CPU 局部修补，使用 PyInstaller 的 OpenCV hook 收集 DLL
]


def _ext_modules(pkg: str) -> list[str]:
    """包目录下一层的扩展模块名——按文件名得出，不 import 包。"""
    try:
        spec = find_spec(pkg)
    except ImportError:
        return []
    if spec is None or not spec.origin:
        return []
    d = Path(spec.origin).parent
    return [f"{pkg}.{f.name.split('.')[0]}" for f in sorted(d.glob("*.pyd"))]


# GPU 直连链运行库（PyNvVideoCodec / cuda-bindings）随基础安装包分发。只在构建环境
# 装了 requirements-gpu-chain.txt 时收集——release.yml 打包前安装；开发 .venv 没装
# 照常出包。静态分析收不全，必须整包收：
#   - PyNvVideoCodec 用 importlib 按文件路径加载 pyd，依赖的 cudart/avformat 也随包目录；
#   - cuda 是无 __init__ 的命名空间包；其 __init__ 里的 delvewheel 补丁按
#     <包目录>/../../cuda_bindings.libs 找带哈希名的 msvcp140——该目录在
#     site-packages 根下、不属于任何包，得显式带进 _internal 根
#   - 扩展模块另行按文件名登记（_ext_modules）：PyNvVideoCodec 的主模块由 __init__
#     按路径加载，静态分析看不见，全靠 collect_all 登记进 hiddenimports；而 collect_all
#     要先 import 包，没有显卡/NVENC 的构建机（CI）import 即抛 RuntimeError、
#     collect_submodules 返回空，主模块 pyd 就漏收。有卡的机器看不出来：包目录、DLL、
#     VersionCheck 都在、find_spec 也为 True，运行时才 Module not found → 直连链静默
#     回落标准链（v0.8.7 事故）
for _pkg in ("PyNvVideoCodec", "cuda.bindings", "cuda.pathfinder"):
    try:
        if find_spec(_pkg) is None:
            continue
    except ImportError:
        continue
    from PyInstaller.utils.hooks import collect_all

    _d, _b, _h = collect_all(_pkg)
    _datas += _d
    _binaries += _b
    _hiddenimports += _h
    _hiddenimports += [m for m in _ext_modules(_pkg) if m not in _hiddenimports]
_libs = Path(sysconfig.get_paths()["purelib"]) / "cuda_bindings.libs"
if _libs.is_dir():
    _binaries += [(str(f), "cuda_bindings.libs") for f in sorted(_libs.glob("*.dll"))]

a = Analysis(
    ["cli.py"],
    pathex=[str(HERE)],
    binaries=_binaries,
    datas=_datas,
    hiddenimports=_hiddenimports,
    hookspath=[],
    excludes=["tkinter", "matplotlib", "torch", "IPython", "jedi"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="sidecar",
    debug=False,
    console=True,
    disable_windowed_traceback=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="sidecar",
)
