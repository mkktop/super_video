# 00　共用预检、实测和验收

> **用户硬性限制：不允许精简所用超分模型，不允许牺牲超分效果提升速度。**
> 保留用户选择的完整网络、权重、精度、分辨率及画质设置。仅做等价优化。未证明等价的方案不得推荐、合并或上线，任何性能目标均不得覆盖该限制。

## 0. 画质优先，先判定资格

1. **锁定模型。** 本次基线为 AnimeJaNai V3 HD L2 的原始 FP16 权重文件，SHA-256 为 `cd25aaca0684c0f546cc9b7b13a3b026ed8dab20076ac6a48de0ce46189d653a`。基线工具会校验该文件。候选也必须记录并核验同一源文件，审查构图过程，防止加载后删层、减少通道、换权重、跳过网络分支或降低精度。对其他用户选择的模型同样固定各自原版，不能统一换成本样片模型。
2. **锁定输出。** 禁止先缩小再放大、减少有效处理区域、牺牲边缘、丢帧补帧、相似帧复用、降低位深、色度或编码质量。不得把近似模式藏在自动策略、实验开关、资源不足回退或特定场景中。资源不够时回到原有等价路径，必要时明确报错。
3. **按零画面差异验收。** 对本轮等价优化，使用相同输入和相同参数，另开质量验证轮次。涉及推理或像素处理时，在编码前按帧号和 PTS 对齐，逐帧比对有效 Y、UV 平面，忽略行尾未使用的填充字节。记录首个差异的帧号、坐标、通道和最大差值。现有两个工具不自动导出编码前平面，此项由候选实验脚本为 A/B 双方增加独立校验入口，不能用抽样替代。纯音频调度变更须证明沿用同一视频路径。
4. **验证成片。** 所有方向都用第 3 节工具核对全段解码画面、帧序、颜色标签与时间轴。覆盖运动、细线、暗部、渐变、片头、段接缝、片尾及续跑。任一画面差异即不通过，时间戳容差不能用于像素。文件封装哈希不同应查明原因，禁止只靠肉眼、PSNR、SSIM 或少量帧宣称等价。
5. **判定。** 模型不一致或画面有差异记为“不通过”，缺证据记为“未验证”。两者均不得进入提速排名。保留失败记录、撤销导致差异的实现并复测。历史 L3C、L4C 即使只差 1 级也排除。无法在约束内提速时，结论写“保持原方案”。

[返回任务分配](README.md) · [重复帧](01-duplicate-frames.md) · [推理与 CUDA](02-native-trt.md) · [音频](03-audio.md)

本页从上到下使用同一个 PowerShell 会话。各专项手册可另开会话执行，单独初始化变量。所有命令均从仓库根目录开始。带“候选”的操作要等实验实现后执行。共用工具仅依赖现有环境，不接入用户任务数据库。

## 1. 先核对代码和环境

```powershell
Set-Location -LiteralPath 'D:\super_video'
$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
$root = (Get-Location).Path
$cpu = Join-Path $root '.venv/Scripts/python.exe'
$gpu = Join-Path $root '.venv-cuda/Scripts/python.exe'
$src = Join-Path $root '.tmp/ab_clip3min.mkv'
$weight = Join-Path $root 'models_store/animejanai-v3-hd-l2/2x_AnimeJaNai_HD_V3_UltraCompact_fp16.onnx'
$refTool = Join-Path $root 'docs/optimization/run_reference.py'
$checkTool = Join-Path $root 'docs/optimization/verify_pair.py'
$work = Join-Path $root ('.tmp/opt_' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $work | Out-Null
$work
git rev-parse HEAD
git status --short
git diff --stat
Get-ChildItem Env:SV* | Select-Object Name
foreach ($path in @($cpu,$gpu,$src,$weight,$refTool,$checkTool,'bin/ffmpeg.exe','bin/ffprobe.exe')) {
    if (!(Test-Path -LiteralPath $path -PathType Leaf)) { Write-Warning "缺少 $path" }
}
Get-FileHash -LiteralPath $weight,$src -Algorithm SHA256
& $cpu --version
& $gpu -c "import onnxruntime as o, PyNvVideoCodec, cuda.bindings;print(o.__version__,o.get_available_providers())"
if ($LASTEXITCODE) { throw 'GPU 环境不完整' }
& bin/ffmpeg.exe -version | Select-Object -First 1
& bin/ffprobe.exe -v error -show_entries 'stream=index,codec_type,codec_name,width,height,pix_fmt,color_transfer,r_frame_rate,avg_frame_rate,nb_frames:format=duration' -of json $src
if ($LASTEXITCODE) { throw '读样片失败' }
nvidia-smi --query-gpu=name,driver_version,memory.free,utilization.gpu,power.draw,temperature.gpu --format=csv
Get-PSDrive -Name (Get-Item -LiteralPath $work).PSDrive.Name
```

- 检查 `AGENTS.md` 和 `BENCH.md`。主环境用于 CPU 测试，GPU 环境需要 TRT、CUDA EP 和 PyNvVideoCodec。只看到 provider 名称还不能证明主网络实际跑在 TRT。
- 本机检测为 Python 3.14.2、驱动 610.88、ORT GPU 1.24.4、TensorRT 库 10.16.1.11。此次 `bin/ffmpeg.exe -version` 返回 8.0.1，项目文档推荐 8.1 正式版。复验用同一套二进制，换版本请重新建立对照。不要为了复现实验替换用户二进制。
- `.tmp`、权重、DLL、虚拟环境及片源都可能不随 Git 转移。缺样片时使用已获授权的 SDR HEVC 10bit 4:2:0 CFR 1920×1080 文件；至少足够覆盖起点和待处理帧数。可将 `$src` 指向新路径，记录来源、哈希、帧率和时长。缺权重时先读 `backend/cli.py models --help` 和 README 中模型下载说明。环境不齐时继续 CPU 统计、单测和代码检查，明确列出未执行的 GPU 项。
- 保证其他 GPU 测试未在运行，不要终止用户进程。测量前记录 GPU 功耗及温度。不要改功耗墙、时钟、驱动或系统电源策略。每次使用新输出目录；工具会拒绝覆写已有目录。整片模式同时保留段文件和成片，另有引擎副本，先检查可用空间。
- 若 `SV_DATA` 等变量指向安装版数据目录，先弄清实际目录。共用基线脚本在子进程内显式选择本仓库二进制和独立数据目录，其他命令不一定如此。不要清理既有缓存、成片或中断任务。

## 2. 直接生成基线，检查工具能识别错误

```powershell
function Invoke-SrReference([string]$Label,[int]$Frames,[double]$StartSec) {
    $dest = Join-Path $work $Label
    & $gpu $refTool $src --out $dest --start $StartSec --frames $Frames
    if ($LASTEXITCODE) { throw "基线失败 $Label" }
    Get-Content -LiteralPath (Join-Path $dest 'report.json') -Raw | ConvertFrom-Json |
        Select-Object frames,wall_s,fps,mp4_sha256
}
Invoke-SrReference 'shortA' 48 0
Invoke-SrReference 'shortB' 48 0
& $cpu $checkTool "$work/shortA/output.mp4" "$work/shortB/output.mp4" --fps 24000/1001 --frames 48
if ($LASTEXITCODE) { throw '基线自身不稳定，先定位' }
Invoke-SrReference 'A1' 600 30
```

若源帧率不同需相应修改 `--fps`。两次短测用于排错，不用作性能成绩。当前工具已实际通过 48 帧双跑，48 对 50 帧的负例被正确拒绝。

- `run_reference.py` 直接调用工作树里的 GPU 实现。默认复制本仓库已有 TRT 缓存，在独立子目录初始化。`--cold` 表示不复制；冷启动只和冷启动比。不要在改完代码后又把同一份候选叫作 A。修改前先保存 A 的目录与源码快照。正式交错测试优先使用同一实验脚本在进程启动时选择参考或候选工厂。
- 单段模式输出无音轨的 `output.mp4`，两张预览 `source.jpg`、`sr.jpg` 和 `report.json`。`load_s` 为 GpuInfer 初始化，`wall_s` 从启动管线至完成，包含第一次运行、切段、推理、预览、编码和封装，不含复制缓存、探测、加载和事后哈希。与 `bench_trt_scan.py` 预热后数据分开报告。
- 样片的第 30 秒和长电影第 69600 帧是不同测试。所有 A/B 对固定同一路径、起点、帧数、模型、引擎缓存来源、批大小、输出尺寸、颜色、编码器、QP、预览和并行模式。试验单次只改一个因素。新增热身也要两边一致。
- 对照脚本直接指定 GPU 管线，不测试门控、数据库、任务队列、双路协调、worker 最终预览重写和进程树。接入产品前另外跑 worker 层测试。

## 3. 整片与时间轴

```powershell
& $gpu $refTool $src --out "$work/fullA" --full
if ($LASTEXITCODE) { throw '多段基线失败' }
Get-Content -LiteralPath "$work/fullA/.tmp/segmented/reference/perf_stages.jsonl" -Encoding UTF8
& bin/ffprobe.exe -v error -count_frames -show_entries 'stream=codec_type,codec_name,r_frame_rate,start_time,duration,nb_read_frames:format=duration' -of json "$work/fullA/output.mp4"
```

`--full` 会处理整个文件。默认样片约 184.809 秒、4431 帧，无音轨，按现有公式分为 8×553 + 7 共 9 段。片尾、重试和合并都应核查。若改成 97 分钟电影，先做小窗口再跑长测。音频实验先按 [03](03-audio.md) 制作带音轨夹具。`outside_segments_s` 为总耗时减去四舍五入后的段计时，包含段间工作与收尾，不能全部归入音频。

```powershell
# B1 为接手者的候选程序输出目录，需先生成。
& $cpu $checkTool "$work/A1/output.mp4" "$work/B1/output.mp4" --fps 24000/1001 --frames 600
if ($LASTEXITCODE) { throw '候选视频与基线不等价，保留两份产物排查' }
```

1. `verify_pair.py` 适用于从 0 开始、无 B 帧、恒帧率、每帧对应一个视频包的本项目 MP4。对照尺寸、格式、颜色标签、码率无关的流属性、帧数、PTS 单调性、DTS 单调性、时间网格和时长。默认误差限 1 ms。再用 FFmpeg 软件解码，按显示顺序比较 SHA-256。长片可先比较片段。不要将校验耗时算进性能。
2. 时间轴失败优先查是否错误回到 30 fps、VUI、setts 或段边界。600 帧应为 25.025 秒。内容失败先按报出的从 0 开始的帧号定位段起点，再区分解码输入、模型浮点输出、NV12、编码后输出。两份成片相同也可能同时存在同一种错误，始终对照源帧率和源内容。
3. 工具只检查视频，不能证明音轨、字幕、章节、附件或感知质量合格。音频另执行 03。发现精度或输出差异时按第 0 节判定不通过。

## 4. 如何比较并决定是否继续

- 小规模试跑先做 A/B/B/A。若有信号，至少再加一组反向 B/A/A/B；独立进程串行运行，记录每轮顺序、缓存是否命中、温度、功耗、并发负载、首帧时间和退出码。遇到其他负载保留记录并整组重测，禁止只挑最快一次。
- 每组帧数相同，吞吐用 `Σ有效输出帧 ÷ Σ墙钟秒`，提速用 `fps_B / fps_A - 1`，节时用 `1 - wall_B / wall_A`。同时报告配对收益、中位数、最慢一轮及范围。双路按共同墙钟和实际输出帧算，不能把两个局部帧率当作整片速度。
- 内核时间、推理调用、600 帧分段、含合成整任务这四种口径分表。CUDA 异步提交需等待相应事件完成，不能用 CPU 发起调用耗时代替 GPU 完成时间。音频重叠按关键路径净节时衡量。
- 建议先判断是否超过 A 自身波动。低于波动时增加对照，仍不稳定则停止。专项手册的数字是工程筛选建议，不是用户设定的硬指标。任何漏帧、重复、异常变色、音轨丢失、不可恢复或残留子进程都必须先处理。

## 5. 接入前的回归清单

使用独立开发环境，先确认没有指向真实用户数据的 `SV_DATA`。以下命令会运行测试、生成临时视频和测试权重。不同 agent 不要同时运行共用文件名的测试。只有写了实际变更才需要跑完整套件；仅写文档的结果不要冒充产品回归通过。

```powershell
Push-Location -LiteralPath (Join-Path $root 'backend')
try {
    & $cpu -m pytest -q tests/test_stream_gpu.py tests/test_segmented.py tests/test_parallel.py tests/test_tail_eof.py tests/test_preview_final.py tests/test_gpu_worker_prof.py
    if ($LASTEXITCODE) { throw '基础回归失败' }
    & $gpu -m pytest -q -rs tests/test_gpu_codec.py tests/test_stream_gpu.py tests/test_gpu_graph.py tests/test_gpu_chain_gate.py
    if ($LASTEXITCODE) { throw 'GPU 回归失败' }
    & $cpu -m pytest tests/ -q -rs
    if ($LASTEXITCODE) { throw '后端全量回归失败' }
    & $cpu cli.py selftest
    if ($LASTEXITCODE) { throw '惰性导入自检失败' }
} finally { Pop-Location }
git -c core.whitespace=cr-at-eol diff --check
git status --short
```

记录跳过原因。CI 没有 GPU 时保留打桩测试，GPU 验证在真机补齐。产品新增依赖要检查 `backend/requirements.txt`、`sidecar.spec`、可选组件和打包自检；离线实验依赖放独立环境。没有发布要求时不打包发布。

| 故障注入或操作 | 观察位置 | 通过条件 |
|---|---|---|
| 把限时切片缩短到明显不足 | `_attempt`、`_encode`、段文件 | 首次码流丢弃，重试只提交一次，局部进度不回退 |
| 探测总帧偏大，尾段不足或为空 | `eof.json`、`checkpoint.json` | 仅无限时读取确认真实结尾；空段不入断点 |
| 中途取消，重新启动同一实验任务 | 已完成段哈希、子进程 PID、进度 | 旧段不重做，当前半段不被复用，无遗留进程 |
| 双路交错分片，先后完成或一路失败 | `shard_starts`、`_save_ckpt`、`worker.py` | 两路完成集合取并集，失败带走另一进程，跨段局部进度正确 |
| 预览慢、预览异常、末帧刚提交预览 | JPEG、任务状态、最终预览 | 无堆积，推理可继续，最终定版不被旧任务覆盖 |
| 连续两任务、切换片源、切换权重或形状 | GPU 内存、输入帧及子进程 | 上一任务的内容、CUDA 地址、音轨和取消状态不串到下一任务 |
| 关闭开关、缺少可选库、8bit、字幕烧录或水印 | 门控日志和原路径结果 | 保持原有回退能力，不能跳过用户功能换取提速 |

## 6. 交付一份可复核的记录

把下面模板填入该方向报告。失败和未执行分开写。临时文件保留到复核完成；只清理本轮创建且已确认归属的目录。

```text
负责人 / 方向 / 实验日期 / 基线 HEAD / 未提交基线清单
样片路径或代号 / SHA256 / fps / 窗口 / 帧数 / 音轨 / 模型号与哈希
GPU / 驱动 / ORT / TRT / FFmpeg / 实际 EP / 构建和运行缓存
模型与计算路径核验 / 编码前差异帧数 / 成片差异帧数 / 资格结论
唯一实验变量 / 参考工厂 / 候选工厂 / 回退入口
复跑命令与工作目录 / 日志、报告、成片路径
轮次 | A或B | 帧数 | 初始化秒 | 分段秒 | 整任务秒 | fps | 温度 | 显存峰值
配对收益、运行波动和未覆盖场景
视频帧数、帧率、最大时差、哈希差帧、音轨与元数据
取消、失败、续跑、双路、回退、连续任务测试及跳过原因
结论 / 是否值得继续 / 下一个最小实验 / 如何撤销本轮变化
```
