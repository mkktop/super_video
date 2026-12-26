# 02　原生 TensorRT 性能对照与 CUDA 融合实验

> **用户硬性限制：不允许精简所用超分模型，不允许牺牲超分效果提升速度。**
> 保留用户选择的完整网络、权重、精度、分辨率及画质设置。仅做等价优化。未证明等价的方案不得推荐、合并或上线，任何性能目标均不得覆盖该限制。
> 禁止轻量替代、剪枝、蒸馏、跳层、降精度、近似算子和近似颜色转换。融合必须保持完整数学语义。执行[共用硬性验收](00-validation.md)。

适用对象为接手 GPU 推理的 agent。先读[总入口](README.md)和[共同验证规范](00-validation.md)。本文可以独立执行环境检查。第一轮只交付离线脚本、质量数据和结论，保留现有产品默认值。并行开发时，与其他 agent 约定独占显卡测量的时段。

## 1. 先明确要回答的问题

1. 相同的纯 RGB ONNX、固定形状、固定精度和显存输入输出，直接调用 TensorRT 相比 ORT 的 TensorRT EP 能省多少毫秒？
2. 去掉包装图之后，自己实现 P016 → RGB 和 RGB → NV12 能否抵消转换、额外显存读写与同步开销？保留 ORT 纯模型能否取得同样收益？
3. 原生路径启用 CUDA Graph 后，真实变化的帧能否正确更新，收益能否传递到带预览和编码的完整分段？

最近的[扫描结果](../../BENCH.md#rtx-5070-ti-的-tensorrt-fp16-参数扫描)中，GPU 直连 live 推理平均 73.76 fps，分段 67.25 fps。后者约 14.87 ms/帧。达到 75 fps 至少需从每帧总耗时省下 1.54 ms，达到 80 fps 需省下 2.37 ms。这些是预算，并非保证。把新实验的实测基线代入 `1000 / fps_base - 1000 / fps_target` 重新计算。

**第一处退出点**：即使完全省掉现有模型外开销，若实测纯模型耗时已超过目标帧预算，当前模型和精度下该方案的目标需要下调。保留有价值的小幅优化材料，避免在无证据时重写整条管线。

| 代号 | 一帧的输入 → 输出 | 计时用途 |
|---|---|---|
| A | 当前 `GpuInfer.run`，解码器双平面 → NV12 双平面 | 真实 GPU 包装图基线，含两次输入 D2D 和同步 |
| B | ORT TensorRT EP，固定 RGB 显存 → RGB 显存 | 纯模型对照，记录 CUDA/CPU EP 节点分配 |
| C | 原生 TensorRT，同一 RGB 和输出格式 | 纯模型候选，直接和 B 对照 |
| D | C 的同一个 engine、context、固定地址，启用 CUDA Graph | 单独判断捕获收益 |
| E | 自定义前处理 → B 或 C → 自定义后处理 | 计时边界与 A 对齐 |
| F | 把 A 和最佳 E 分别送入 `GpuStreamPipeline` | 两者均启用预览、HEVC 和分段封装 |

必须独立报告 A、B、C、D、E、F。B/C/D 不含格式转换。A 减 C 只能作为潜在预算估计，不能把差值归因给 ORT，因为 TensorRT 的子图划分、算法和精度都可能变化。

## 2. 可直接执行的预检

在仓库根目录使用同一 PowerShell 会话。路径缺失时先从总入口恢复样片、模型和环境。每次实验使用新目录。不要清理用户的 `.tmp/trt_cache`、`.tmp/gpu_wrap` 或正在等待续跑的段目录。

```powershell
Set-Location -LiteralPath 'D:\super_video'
$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
$Py = (Resolve-Path -LiteralPath '.venv-cuda/Scripts/python.exe').Path
$InputVideo = (Resolve-Path -LiteralPath '.tmp/ab_clip3min.mkv').Path
$Weight = (Resolve-Path -LiteralPath 'models_store/animejanai-v3-hd-l2/2x_AnimeJaNai_HD_V3_UltraCompact_fp16.onnx').Path
$Run = Join-Path (Get-Location).Path ('.tmp/native_trt_' + (Get-Date -Format 'yyyyMMdd_HHmmss'))
New-Item -ItemType Directory -Path $Run | Out-Null
$Bench = 'backend/scripts/bench_native_trt.py'
$Bindings = Join-Path $Run 'bindings'
git rev-parse HEAD
git status --short
Get-FileHash -Algorithm SHA256 -LiteralPath $Weight
Get-Command trtexec,nvcc,nsys,ncu,cl.exe -ErrorAction SilentlyContinue | Select-Object Name,Source
nvidia-smi --query-gpu=name,driver_version,temperature.gpu,memory.free,utilization.gpu,power.draw --format=csv
& 'bin/ffprobe.exe' -v error -select_streams v:0 -show_entries 'stream=codec_name,width,height,pix_fmt,r_frame_rate,avg_frame_rate:format=duration' $InputVideo
if ($LASTEXITCODE -ne 0) { throw 'ffprobe 失败' }
@'
import importlib.metadata as meta, importlib.util as util, sys
from pathlib import Path
import onnx, onnxruntime as ort
print(sys.version, ort.get_available_providers())
for name in ("onnxruntime-gpu","tensorrt-cu12-libs","tensorrt-cu12-bindings",
             "cuda-bindings","nvidia-cuda-runtime-cu12","nvidia-cuda-nvrtc-cu12","PyNvVideoCodec"):
    try:
        print(name, meta.version(name))
    except meta.PackageNotFoundError:
        print(name, "MISSING")
for name in ("tensorrt", "tensorrt_bindings", "cuda.bindings.nvrtc"):
    try:
        print(name, util.find_spec(name))
    except ModuleNotFoundError:
        print(name, "MISSING")
model = onnx.load(str(Path(sys.argv[1])))
for x in [*model.graph.input, *model.graph.output]:
    t = x.type.tensor_type
    print(x.name, onnx.TensorProto.DataType.Name(t.elem_type),
          [d.dim_value or d.dim_param for d in t.shape.dim])
'@ | & $Py - $Weight
if ($LASTEXITCODE -ne 0) { throw '模型或 Python 环境异常' }
```

本机撰写时核对过以下事实。换机后以实际输出为准。

- Python 3.14.2 x64，ORT GPU 1.24.4，TensorRT CUDA 12 DLL 包 10.16.1.11，cuda-bindings 13.4.4，CUDA Runtime 12.9.79，NVRTC 12.9.86，PyNvVideoCodec 2.2.3。运行库、驱动和 Python 包的版本号含义不同。
- 当前环境中 `tensorrt` 和 `tensorrt_bindings` 均找不到，PATH 也未找到 `trtexec`、`nvcc`、`nsys` 或 `ncu`。有 `nvinfer_10.dll`、`nvonnxparser_10.dll` 可以让 ORT 工作，直接调用 TensorRT Python API 仍需另外提供绑定。
- 权重 SHA-256 为 `cd25aaca0684c0f546cc9b7b13a3b026ed8dab20076ac6a48de0ce46189d653a`。文件名带 fp16，**实际输入 input 为 FLOAT，输出 output 为 FLOAT16**。两端动态维符号都标成 height、width。固定为 1920×1080 输入后必须实测输出尺寸，避免按旧符号少分配四倍空间。
- 样片为约 184.8 秒的 10bit HEVC CFR，24000/1001 fps。若输入检查不符，记录新样本，不沿用旧数据做结论。

### 2.1 可直接执行的生产基线

下面的现有脚本会使用显卡，需在空闲时串行运行。它把现有 engine 复制到独立目录，写出 `results.jsonl` 和 6 帧参考数组。它的临时 MP4 在脚本结束时自动清理，如需保留成片需在后面的独立脚本中实现。

```powershell
& $Py backend/scripts/bench_trt_scan.py $InputVideo --weight $Weight --out "$Run/live" --cases live --start 30 --frames 180 --e2e 600
if ($LASTEXITCODE -ne 0) { throw '请先排除现有 GPU 直连基线失败' }
Get-Content -LiteralPath "$Run/live/results.jsonl" -Encoding UTF8 | ConvertFrom-Json | Format-List
```

验证 `unique`、可用引擎、预览和实际输出帧数。采样帧应有不同内容，避免整段黑帧掩盖通道错位。基线偏离历史结果时先查功耗、后台负载和缓存是否重建。

### 2.2 可选的隔离安装流程，须由执行 agent 在需要时操作

仅为离线实验建立局部包目录。此文未执行安装。先确认有没有可用的匹配绑定，有则跳过下载。只尝试与现有 CUDA 12 DLL **同一版本**、当前 Python ABI 和 Windows x64 兼容的官方 wheel。不要在 `.venv`、`.venv-cuda`、`trt-runtime` 或全局环境升级依赖。可核对 [NVIDIA Python 包拆分说明](https://docs.nvidia.com/deeplearning/tensorrt/latest/installing-tensorrt/install-pip.html) 和 [PyPI 绑定发布页](https://pypi.org/project/tensorrt-cu12-bindings/)。

```powershell
$Version = (& $Py -c "from importlib.metadata import version; print(version('tensorrt-cu12-libs'))").Trim()
$Wheels = Join-Path $Run 'wheels'
New-Item -ItemType Directory -Path $Wheels | Out-Null
& $Py -m pip download --only-binary=:all: --no-deps --dest $Wheels "tensorrt-cu12-bindings==$Version"
if ($LASTEXITCODE -ne 0) { throw '本 ABI 未取到匹配 wheel，转下文备用路线' }
Get-ChildItem -LiteralPath $Wheels -Filter '*.whl' | Get-FileHash -Algorithm SHA256
& $Py -m pip install --no-index --find-links $Wheels --no-deps --target $Bindings "tensorrt-cu12-bindings==$Version"
if ($LASTEXITCODE -ne 0) { throw '局部安装失败' }
@'
import sys
sys.path[:0] = [sys.argv[1], "backend"]
from sv.engines.nvidia_dlls import register_nvidia_dlls
register_nvidia_dlls()
import tensorrt as trt
print(trt.__file__, trt.__version__)
for name in ("Builder","Runtime","OnnxParser","BuilderFlag","MemoryPoolType"):
    assert hasattr(trt, name), name
'@ | & $Py - $Bindings
if ($LASTEXITCODE -ne 0) { throw '原生绑定未验证，禁止把 ORT 回落结果写成原生实测' }
```

- 若 wheel 只暴露 `tensorrt_bindings`，检查实际导入路径和 API 集合。优先使用该版本官方提供的 Python 包入口。通过 `--bindings` 将该路径只插入实验进程的 `sys.path`，不要设置永久环境变量。
- 若当前 ABI 无匹配包，可用已安装的兼容 Python 另建 `$Run/venv`，安装同版 CUDA 12 运行库和匹配绑定。在新环境重跑 A/B，对比要注明 Python、包和驱动差异。若有对应版本官方 Windows SDK，可用其中的 `trtexec.exe --help` 确认可用选项后，先以固定 shape、FP16、关闭传输做单独的模型吞吐参考。保留本机帮助输出和完整命令。不能把它混入同一 Python 调用路径的毫秒差值。
- 无法取得绑定时照常完成 A、B、图拆分、质量基线与时间预算。C/D 记录为未运行。若只有 NVRTC 绑定可用，单独验证能否加载 NVRTC DLL 并编译最小测试内核，再决定是否试 E 的 ORT 分支。没有原生证据时不改生产引擎。

## 3. 创建独立实验脚本

以下是**待开发接口**。先新建 `backend/scripts/bench_native_trt.py`，不要在 worker 主流程里试错。参考 `bench_trt_scan.py` 的进程隔离和日志，但为纯模型和包装图分开建目录。让命令行支持以下用法，所有路径都以第 2 节变量为准。

```powershell
# 仅脚本实现后运行。每种模式使用独立进程，引用同一组输入。
$common = @('--input',$InputVideo,'--weight',$Weight,'--run',$Run,'--start','30',
            '--warmup','48','--frames','180','--bindings',$Bindings)
foreach ($mode in 'capture','ort-rgb','native-rgb','native-graph','fused','segment') {
    & $Py $Bench @common --mode $mode
    if ($LASTEXITCODE) { throw "阶段失败 $mode，先看该阶段日志" }
}
```

按实际具备的依赖分批运行。模式未实现时明确报错。每轮写一个独立目录，至少包含 `config.json`、`timings.jsonl`、`quality.json` 和完整 stderr。记录实际后端、构建参数、输入输出名与形状、dtype、有效帧数、显存峰值、冷构建秒数、缓存加载秒数、推理毫秒、总秒数。不要让预热、校验下载和每帧日志落盘进入耗时窗口。

### 3.1 capture，固定输入并建立 A

1. 参考 `sv/pipeline/stream_gpu.py` 的 `GpuInfer.run` 和 `sv/pipeline/gpu_codec.py` 的 `GpuSegmentDecoder.frames`。先在主线程调用 `ensure_ctx()`，按 30 秒切片并保留原始 PTS。解码后先同步，再在解码表面仍有效时复制所需平面。按实际 pitch 取有效行，禁止将带 padding 的面直接展平。
2. 至少保存第 2、9、18、27、36、45 帧的 PTS、原始 Y/UV、现有包装图 NV12 结果。在片头、运动、渐变、暗场各另选样本。对完全黑屏另标标签。核对同一批输入包含多个不同内容帧，才能检测重放旧帧的错误。
3. 以 `sv/engines/gpu_graph.py` 的 `np_yuv_to_rgb` 和图中实际节点为参照。检查参考函数是否先量化为 uint8；若有量化，不把它当作未量化浮点模型输入。可复制包装图，在原模型入口张量处增加诊断输出，并截去不需要的后继，单独运行获取真实 NCHW。不要覆盖原缓存。诊断图不计入 A 的性能。
4. B、C、D 喂同一批连续 FP32 RGB。每次以一小组显存环形缓冲预载数据，批次之间复用；别把 180 张 4K 输出全部留在显存。记录输入内容校验值和帧序。精度检查、固定输入速度测试、逐帧变动速度测试分别运行。
5. A 对应原始 `gi.run`，包含输入 D2D 和同步。另存一次实际输出指针对应的主机快照验证比较器。校验读取时间放在计时外。遇到硬件不支持时输出清晰的 SKIP 原因，不能用 CPU 结果参与排名。

### 3.2 ort-rgb，建立 B

1. 从原始权重创建临时模型副本，固定输入 `[1,3,1080,1920]`。输出的动态符号与输入同名，先用独立会话实际取出输出形状并验证 2×，再写成 `[1,3,2160,3840]`。必要时清除副本中失效的中间 value_info，运行 ONNX checker，并比对副本与原模型输出。保持算子、精度、像素排列不变。
2. 以现有 `_trt_provider_options(True)` 为起点，覆盖 engine 和 timing 两个目录。设备 0、Builder 3、10 GiB 上限、辅助流自动。用固定 GPU OrtValue 双向绑定，排除 CPU 上传下载；输入和输出张量生命周期覆盖整个会话。
3. 单独开一次 ORT profiling，列出节点到 EP 的分配，确认主网络由 TRT 执行。关闭 profiling 后再测。若现有会话回退，单独报告回退路径，不用它声称原生提升。
4. 预热后分别测单次同步延迟和连续提交的稳态吞吐。在计时前排空队列，计时结束前等待相应流工作完成。未知 ORT 自有流时采用设备同步包围整轮墙钟；不要用另一个空流的 Event 伪造时长。输出每帧延迟 p50、p95 和总帧数除以整轮秒数。

### 3.3 native-rgb，建立 C

1. 调用前检查当前绑定上是否存在下列接口并打印版本。版本有差异时参照本机帮助调整，保留差异记录。加载与 B 相同的 ONNX 字节，构造 logger、builder、network、parser。解析失败列出 parser 全部错误及节点名，禁止吞掉错误重试成别的精度。
2. 建 builder config。对支持的弱类型网络启用 FP16，workspace 上限 `10 << 30`，优化等级 3。固定形状无需另设动态范围。若保持动态输入，将 min/opt/max 都设为本次形状。禁止改用 INT8、FP8 或降低内部尺寸来制造提升。
3. 用 `build_serialized_network` 生成 plan，写入私有目录。缓存键含模型内容哈希、实际 I/O、形状、Builder 配置、TRT 版本、驱动和 GPU。只加载此实验自己构建的 plan。冷构建和反序列化分别计时，加载失败隔离缓存并输出日志。
4. 用 `Runtime.deserialize_cuda_engine` 和 `create_execution_context` 创建执行环境。通过 `num_io_tensors` 和 `get_tensor_name` 枚举真实名称，逐个检查模式及 dtype。动态输入先 `set_input_shape`，再 `get_tensor_shape`。存在 -1、零维、未解析形状或非线性格式时先停止，不能猜内存大小。
5. 线性输出按维度乘积 × 实际元素字节数分配。FP32 输入应为 24,883,200 字节，FP16 输出应为 49,766,400 字节。将分配对象保存在长生命周期结构内，以 `set_tensor_address` 绑定地址，在同一条非默认流 `execute_async_v3`。逐项检查 CUDA 返回码和 TRT 的布尔返回值。
6. 输入就绪、推理完成、回读或编码消费完分别建立依赖。主机读取前等完成事件。异常路径先等待已提交操作结束，再释放图、context 及显存和流；不要销毁应用共享主上下文。每个并发执行流使用自己独立的执行上下文。
7. 按 B/C/C/B 重复，均使用同一份输入和计时边界。对每帧计算最大绝对误差、均方误差和非有限数计数。发现 NaN、Inf、异常黑帧、错位或重放上一帧立刻停下。纯模型稍快时先量化收益上界，再决定是否投入融合。

### 3.4 native-graph，建立 D

使用 C 的同一 plan，不重新挑选 tactic。固定 shape、地址和 context，先做一次完整推理和同步，排除首次分配。对专用非默认流开始捕获，只录入可捕获工作，结束捕获、实例化、重放。地址变化、模型切换、分辨率改变和 context 重建时销毁旧图。捕获失败时直接恢复 C 并记明原因，不计入 D 的成绩。

- 首先连续喂 A 图、B 图、A 图，保持指针固定但更新内容，比较三次结果与普通执行逐一对应。再测固定地址循环与真实帧序列，逐帧比较。
- 每次重放前用事件保证本帧输入已覆盖旧内容。图内不得执行分配、CPU 等待、网络加载、文件写入或预览。双缓冲开发时每组固定地址独立捕获。
- 当前产品整图包含 CUDA EP 节点，强开 TRT CUDA Graph 曾被拒绝。这里仅探索已独立构建的纯模型原生执行。

## 4. E，满足收益条件才写 CUDA 前后处理

先把 `gpu_graph.py` 的常量、运算顺序和布局整理成单测。每次只换一侧。先让候选前处理喂现有 B，再让既有浮点输出经过候选后处理，最后才连成一条链。不要同时更换权重、编码参数和转换矩阵。

| 环节 | 必须逐项复现 | 常见错误 |
|---|---|---|
| 输入 | P016 有效位、Y/UV pitch、取值范围、源面使用时限 | 将 pitch 当有效宽度，或错误地再左移一次 |
| 色度 | 与 `np_unriffle` 相同的槽位还原、half_pixel 双线性、边界钳制 | 单色帧掩盖 UV 交换或错行 |
| RGB | BT.709 limited、归一化、clip 顺序、NCHW、实际模型输入 dtype | 额外转一次 uint8，或改变舍入 |
| 输出 | 4K RGB → Y 和色度，按现有 clip 与 2×2 平均规则，最终转 uint8 NV12 | 先量化再平均，或采用与 ONNX Cast 不同的舍入 |
| 编码 | 与原 NVENC 入口保持一致，确认 Y/UV 连续性和异步读取完成 | 编码仍在读取就重用同一块显存 |

第一版使用独立缓冲并保留明确同步。先用带 stride 的小色条、单像素彩色边界、黑白极值、横竖渐变、非对齐宽度测试，再测真实 1080p。先用 CPU 参考做数学对拍，再针对现有生产图做逐平面差分。针对每一处差异记录帧、坐标、通道、输入值、参考值和候选值。所有平面完全一致才可声明无损等价。任一输出平面出现非零差异即判失败，停止推进，修正后重新验收。

只有当前后处理都正确时，再测试移除中间拷贝或同步。每次只移除一个等待点，并给出替代的事件依赖。先记录单流 E 的总耗时，再测两套缓冲的稳态吞吐与峰值显存。出现闪烁、重复旧输出、显存持续增长或取消卡死时，回退到最后通过验证的同步版本。

## 5. F，真实分段验收与交接

1. 实验脚本提供与 `GpuInfer` 相同的适配层，检查 `w/h/w2/h2`、`bit_depth`、`run`、GPU 输出指针和 `_submit_preview` 所需的四个 OrtValue 快照接口。原生实现若没有这些属性，要显式实现等价预览快照。当前预览异常可能被捕获，必须验证两张 JPEG 真正生成，不能靠少做预览获胜。
2. 用工厂注入独立 `GpuStreamPipeline`，沿用现有 `cut_segment`、编码器和时间戳重建逻辑。每段 600 帧，至少三组交错运行，对照 [00-validation.md](00-validation.md) 做内容、帧序和时间轴验收。另跑完整 4431 帧和片尾短段。失败只放弃该实验输出，不写入现有用户任务。
3. 若 B 与 C 差异落在重复波动内，停止原生运行时迁移，把可能的剩余收益单独归入前后处理。若 E 的速度不及 A，停止产品接入。只有 F 有稳定收益、通过内容和恢复测试时再给出独立接入建议。未获明确授权时保留现有默认链。
4. 输出 `native-report.md`。汇总 A 到 F 各行的实际执行方式、冷热启动、p50/p95、每秒帧数、显存峰值和质量；列出未运行阶段和技术原因。附完整命令、失败日志、原始 JSONL 路径、回退路径。回退方式是停止使用实验工厂，使用原有 `GpuInfer`，无需改注册表或生产缓存。
