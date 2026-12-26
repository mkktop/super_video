# 01　相邻重复帧的推理复用

> **用户硬性限制：不允许精简所用超分模型，不允许牺牲超分效果提升速度。**
> 保留用户选择的完整网络、权重、精度、分辨率及画质设置。仅做等价优化。未证明等价的方案不得推荐、合并或上线，任何性能目标均不得覆盖该限制。
> 只允许无时序状态且上下文一致的完全相同输入复用。任一有效像素或色度分量不同、条件不明确时，整帧运行原模型。执行[共用硬性验收](00-validation.md)。

适用对象为下一位负责重复帧实验的 agent。先阅读 [交接入口](README.md) 和 [公用验收流程](00-validation.md)。本任务可以只交付测量结论。当前证据支持**保留生产管线原样，先扩大抽样**。本手册附可直接运行的 CPU 统计程序，后半部分是收益足够时的实现计划。

## 1. 要回答的问题和已有证据

同一段内，连续两张送进模型的完整图像完全相同时，能否保留上一张超分结果，省一次推理，同时保留这张画面的显示时间？限定逐帧、无时序状态的 AnimeJaNai V3 HD L2 FP16、GPU 直连、Batch 1、2×、1080p HEVC 10bit CFR。扩散、插帧、跨帧模型、VFR、8bit、标准管线和其他权重都不在第一版范围内。

已用第 2 节的 CPU 软解流程检查。逐字节比较全部 10bit Y/U/V 平面，按每个分段的首帧强制不命中计算。最长连续长度含首帧。

| 样本 | 起点（秒） | 实际帧 | 段长（帧） | 可复用帧 | 命中率 | 最长连续长度 |
|---|---:|---:|---:|---:|---:|---:|
| `.tmp/ab_clip3min.mkv` 全段 | 0 | 4431 | 553 | 1 | 0.0226% | 2 |
| 5,449,260,616 字节的电影原片 | 0 | 600 | 600 | 127 | 21.17% | 71 |
| 同一原片，五个窗口分别测量 | 600.6、1501.5、2902.9、4504.5、5705.7 | 每窗 600 | 600 | 每窗 0 | 0% | 每窗 1 |

已选的六个电影窗口合计 127/3600，全部来自片头。片头、片尾、黑场和运动镜头要分别列出。两个本地文件可能来自同一部作品，不能作为两个独立题材。CPU 统计只估算可利用程度，不能代替生产 NVDEC 的内容和 PTS 对拍。

## 2. 现在可执行的统计流程

### 2.1 准备单个 1080p 样本

在同一个 PowerShell 会话从头运行。样片不入库。换机器时将 `$src` 换为可访问的本地片源。当前样片的帧率为 24000/1001，定帧率。先检查源编码、色深与尺寸。若为其他格式，停止套用这个专用帧大小，另做适配。

```powershell
Set-Location -LiteralPath 'D:\super_video'
$py = '.venv/Scripts/python.exe'
$src = '.tmp/ab_clip3min.mkv'
$seek = 0
$count = 10000
$seg = 553
& .\bin\ffprobe.exe -v error -select_streams v:0 -show_entries stream=codec_name,width,height,pix_fmt,r_frame_rate,avg_frame_rate:format=duration -of json $src
if ($LASTEXITCODE -ne 0) { throw 'Probe failed' }
```

预期 1920×1080、`yuv420p10le`，无额外滤镜或帧率转换。`$count` 是最多解码帧数，结束时按实得帧数统计。该样片探测 4431 帧时，`min(600, max(60, 4431 // 8)) = 553`，所以有 8 个完整段及末段 7 帧。

### 2.2 直接运行双缓冲统计器

只用 FFmpeg 和 Python 标准库。解码后每帧字节数为 `1920 × 1080 × 1.5 × 2 = 6,220,800`。两块缓冲区循环使用，无需将原始视频写盘。用 Python 子进程读取二进制，PowerShell 只传递脚本文本和 JSON。全量扫描 97 分钟电影仍需在本机管道传输数百 GB 的未压缩像素，先跑窗口。

```powershell
function Measure-ExactVideoDuplicates {
    param([string]$Source, [double]$StartSeconds, [int]$FrameLimit, [int]$SegmentFrames)
    $src = $Source
    $seek = $StartSeconds.ToString('R', [Globalization.CultureInfo]::InvariantCulture)
    $count = $FrameLimit
    $seg = $SegmentFrames
@'
import json, subprocess, sys, time
from pathlib import Path

source, seek, count, seg = sys.argv[1], float(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
assert seg > 0 and count > 0
cmd = ["bin/ffmpeg.exe", "-hide_banner", "-v", "error", "-nostdin",
       "-ss", str(seek), "-i", source, "-map", "0:v:0", "-an", "-sn", "-dn",
       "-frames:v", str(count), "-fps_mode", "passthrough", "-pix_fmt", "yuv420p10le",
       "-c:v", "rawvideo", "-f", "rawvideo", "pipe:1"]
size = 1920 * 1080 * 3
prev, cur = bytearray(size), bytearray(size)
n = equal = eligible = run = longest = 0
t = time.perf_counter()
with subprocess.Popen(cmd, stdout=subprocess.PIPE, bufsize=0) as p:
    try:
        while True:
            v = memoryview(cur)
            while v:
                got = p.stdout.readinto(v)
                if not got:
                    break
                v = v[got:]
            if len(v) == size:
                break
            if v:
                raise RuntimeError("incomplete frame")
            same = n > 0 and cur == prev
            equal += same
            hit = same and n % seg != 0
            eligible += hit
            run = run + 1 if hit else 1
            longest = max(longest, run)
            prev, cur = cur, prev
            n += 1
    except BaseException:
        p.kill()
        raise
    if p.wait() or not n:
        raise RuntimeError("decode failed or no frames")
print(json.dumps(dict(source=Path(source).name, seek=seek, frames=n, seg=seg,
                      equal=equal, eligible=eligible, fraction=eligible/n,
                      longest=longest, wall_s=round(time.perf_counter()-t, 3))))
'@ | & $py -B - $src $seek $count $seg
if ($LASTEXITCODE -ne 0) { throw 'Scan failed' }
}
Measure-ExactVideoDuplicates $src $seek $count $seg
```

字段含义如下。

- `equal` 计相邻完全相同的帧，包含跨段比较。`eligible` 排除段首命中。`fraction = eligible / frames`，含首帧在内的所有输出帧作分母。
- `longest` 是段内最长连续相同画面长度，单帧视为 1。`wall_s` 是 CPU 调查成本，不能用作 GPU 速度。
- 如果用非段首起点，统计器会把该窗口首帧当作新段。为模拟产品用 `seek = 起始帧 / fps`，起始帧取实际段长的整数倍。精确对照还需核对生产链的首尾 PTS。
- 允许把该段保存为后续脚本 `backend/scripts/bench_exact_duplicates.py`，新增测试后再提交。当前代码库尚无这个脚本。

### 2.3 复核电影窗口并扩展样本

以下命令依赖 2.2 中的函数。路径选择器仅适配已知本机原片，缺失时换用相同规格的实际文件。不要盲选文件夹里最大的 MKV，那里还有 4K 输出。

```powershell
$movie = (Get-ChildItem -Directory | Where-Object Name -Like '*DBD*' |
    Get-ChildItem -Recurse -File -Filter *.mkv | Where-Object Length -eq 5449260616 |
    Select-Object -First 1).FullName
if (-not $movie) { throw 'Source not found' }
& .\bin\ffprobe.exe -v error -select_streams v:0 -show_entries stream=codec_name,width,height,pix_fmt,r_frame_rate,avg_frame_rate:format=duration -of json $movie
if ($LASTEXITCODE -ne 0) { throw 'Probe failed' }
$rows = foreach ($start in 0, 600.6, 1501.5, 2902.9, 4504.5, 5705.7) {
    Measure-ExactVideoDuplicates $movie $start 600 600 | ConvertFrom-Json
}
$rows | Format-Table seek,frames,equal,eligible,fraction,longest,wall_s
$hits = ($rows | Measure-Object -Property eligible -Sum).Sum
$total = ($rows | Measure-Object -Property frames -Sum).Sum
if ($total -gt 0) { Write-Output "Weighted hit rate $($hits / $total)" }
```

扩样时先选至少三种独立来源，例如另一部动画、低运动讲解、静帧很多的演示录屏。每部先选片头、片中静止对白、片中移动镜头、片尾和若干按时间均匀采样的窗口。单独记录内容类型、是否有内嵌字幕、片头占比和每窗起止帧。判定整片收益时只用全片扫描或按实际时长加权的均匀样本，挑选的高命中片段只用于功能验证。样片不足就注明结论覆盖范围。

## 3. 先算是否值得继续

设 `T` 为基线整段每帧总耗时，`I` 为每次命中真正能省下的推理耗时，`D` 为检测造成的平均新增开销，包含同步、额外复制和 CPU 等待。用同一轮数据取值，单位 ms。设 `r = eligible / frames`。

```text
平均耗时下界估计     T' = T - r × I + D
预计吞吐增幅         T / T' - 1
盈亏平衡命中率       D / I
达到目标增幅 g 的命中率  (T × g / (1 + g) + D) / I
```

举例取 `T = 14.9`，`I = 13.6`，假设 `D = 0.1`。回本需约 0.74%，提高 3% 吞吐需约 3.93%。若仍需保留输入复制，实际 `I` 更小。已测 4431 帧样片即使 `D = 0`，总共最多省约 13.6 ms。此时不要提交生产代码。

建议用 3% 作为本实验的投入判断值，若公用验收要求更高则按更高者执行。先把 `D` 取零算乐观上界。达不到就交付统计器、数据及停止理由。达到才考虑以下 GPU 原型。只在少量片头成立时，单列其上限，避免影响日常影片。

## 4. 达到判断值后再实现 GPU 实验

以下是后续改动规范。首次实验独立于生产设置，默认禁用。先与其他负责重写 `GpuInfer` 的 agent 协调，不要同时修改同一方法。

### 4.1 接入点与生命周期

1. 从 [stream_gpu.py](../../backend/sv/pipeline/stream_gpu.py) 的 `GpuStreamPipeline._encode` 进入。当前顺序是检查取消 → `dec.sync()` → `gi.run(yv, uvv)` → `encoder.encode` → 帧数累加 → `on_frame`。只在 `dec.sync()` 后、`gi.run` 覆盖上一帧绑定输入前插入判定。
2. [gpu_codec.py](../../backend/sv/pipeline/gpu_codec.py) 的 `GpuSegmentDecoder.frames` 已完成 PTS 丢弃和 EOF 冲刷。解码表面会被复用，禁止保存上一帧 `f`、CAI 对象或其设备地址作为长期缓存。比较用上一轮推理成功留在 `gi.ov_y`、`gi.ov_uv` 的紧致设备缓冲。命中直接取得 `gi.ov_y_out.data_ptr()` 和 `gi.ov_uv_out.data_ptr()`。原版本输入输出均为固定绑定；若另一个实验改成多缓冲，必须先重新定义所有权和完成事件。
3. 比较器模块、4 字节标记和主机标记分配可在同一 CUDA 主上下文内按任务复用。命中状态、前一输出是否有效、局部计数每次调用 `_encode` 都清零。第一帧必推理，模型或上下文变化后强制重新初始化。首次实现禁止跨段、跨任务、跨进程、跨重试共享任何帧。
4. 判定逻辑必须支持关闭分支原样走 `gi.run`。建议先在独立实验脚本注入可选比较器工厂，不新增用户设置。确认只有上述已验证的无状态模型、固定尺寸、指定像素布局和帧率满足时启用。原 `gpu_chain_gate` 的所有限制继续生效。
5. 不改 FFmpeg 切段时长、VFR 分支、色彩、预览策略、编码参数、重封装时间基和音轨。相同画面有多个不同的显示时刻，每个时刻都要编码一次。

### 4.2 GPU 上严格相等比较

- 本机 `.venv-cuda` 已验证 `from cuda.bindings import nvrtc` 和 `nvrtc.nvrtcVersion()` 可用，报告 12.9。实际编译和执行仍需验证。惰性导入，确保无 GPU 的 `.venv` 可导入并跑 CPU 测试。先用现有依赖构建小型实验，新增运行库前按 AGENTS.md 处理依赖和自检。
- 同时比较当前 P016 的整张 Y 面与整张 UV 面。可见行长均为 `width * 2` 字节，Y 有 `height` 行，UV 有 `height / 2` 行。只读可见区域，不比行尾填充。当前 PyNvVideoCodec 表面行距转换按现有 `GpuInfer.run` 的 `strides[0] * gi._elem` 口径核对，在小图上与逐行复制后的数组验证；不要把该约定套到其他 CAI 实现。上次输入按紧致行距读取。两个输入都是进入同一图前的原始槽排列，无需单侧反洗牌或转成 RGB。
- 可用并行 kernel 比较 16 位槽位，对每个线程块先归约差异，任一槽不同就将设备端 `changed` 标为 1。每帧开始先清零，检查所有 CUDA 返回码。同一流内完成比较、回传单个标记及必要同步，在主机读标记前确认该流已完成。编译、分配、释放不放入逐帧循环。只在正确性验证模式下载完整图像。
- 只要有一处不同就重新推理。缩略图、亮度均值、稀疏采样、哈希相同、相似度阈值都不足以证明可复用。即使引入快速排除，也仅允许提前认定“不同”。不要用相同 PTS 或重复压缩包替代像素比较。
- 首版保持现有同步策略。若比较器初始化不支持或显存不足，在未提交异常设备工作的前提下禁用比较，记录一次原因后走普通推理。运行期 CUDA 报错或状态不可确认，立即放弃本次尝试并沿用失败清理路径，不能把错误当作命中。若已经破坏 CUDA 上下文，不要在同一上下文内继续推理。
- 验证 `GpuSegmentEncoder.encode` 仍能在下一次覆盖前完成打包读取。预览线程只用主线程生成的 CPU 快照。相同输入下上一轮绑定的输入、输出正好是当前帧所需的快照。关闭、异常和取消时按所有权释放所有标记和 CUDA 资源，不能释放 ORT 拥有的缓冲。

伪代码仅展示控制流，`compare_exact` 尚未实现。

```python
valid = False
for frame, yv, uvv, pts in dec.frames(...):
    self._check_cancel()
    dec.sync()
    hit = enabled and valid and compare_exact(yv, uvv, gi.ov_y, gi.ov_uv)
    if hit:
        y_ptr, uv_ptr = gi.ov_y_out.data_ptr(), gi.ov_uv_out.data_ptr()
    else:
        y_ptr, uv_ptr = gi.run(yv, uvv)
        valid = True
    encoder.encode(y_ptr, uv_ptr)
    frames += 1
    on_frame(frames)
```

### 4.3 断点、并行和统计

- 限时短产会丢弃 ES、重切并再次进入 `_encode`。新尝试的第一帧不可命中。两次尝试的耗时均归入总成本，只有成功那次的帧和命中计入有效统计。保留 `reported` 高水位，只有不限时确认的 EOF 才能影响真实片尾。
- [segmented.py](../../backend/sv/pipeline/segmented.py) 保存的是已完成段起点。保留双路 checkpoint 并集、分片局部进度和每段原输出帧数。两路各有自己的比较器，使用现有 worker 取消及失败时的 `kill_tree`，不新建后台推理进程。
- `stage_stats` 当前会把大部分数字当秒数生成 `ms_per_frame`。在此只加时间项 `compare`，将其从 `infer` 计时窗口分离，明确新旧口径。实验中的 `input_frames`、`eligible`、`hit`、`infer_calls`、`encoded_frames`、`attempt`、`discarded`、`shard` 单独写入每路独立 JSONL，不混入时间项。确认有效尝试 `hit + infer_calls == encoded_frames == input_frames`。
- 对数百帧逐帧同步会影响测量。比较开销要包含判定、同步、回传和控制流。若已有耗时统计重叠，不能直接相加；最后以 `总有效输出帧 / 总墙钟时间` 裁决。

## 5. 测试与交付

### 5.1 现在可执行的回归和基线

在仓库根目录执行。以下测试会创建测试产物，GPU 基准与其他 agent 串行使用同一张卡。每次选择全新输出目录。公用脚本以 [00-validation.md](00-validation.md) 中的实际接口为准。

```powershell
Set-Location -LiteralPath 'D:\super_video'
$cudaPy = '.venv-cuda/Scripts/python.exe'
$src = '.tmp/ab_clip3min.mkv'
$run = Join-Path '.tmp' ('repeat_' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $run | Out-Null
$base = Join-Path $run 'base'
& $cudaPy docs/optimization/run_reference.py $src --out $base --start 30 --frames 600
if ($LASTEXITCODE -ne 0) { throw 'Baseline failed' }
Push-Location backend
try {
    & ../.venv/Scripts/python.exe -m pytest tests/test_stream_gpu.py tests/test_segmented.py tests/test_tail_eof.py tests/test_parallel.py -q
    if ($LASTEXITCODE -ne 0) { throw 'CPU tests failed' }
    & ../.venv-cuda/Scripts/python.exe -m pytest tests/test_gpu_codec.py tests/test_gpu_graph.py tests/test_stream_gpu.py tests/test_gpu_chain_gate.py -q
    if ($LASTEXITCODE -ne 0) { throw 'GPU tests failed' }
} finally { Pop-Location }
```

### 5.2 原型实现后才执行

建议新增 `backend/tests/test_gpu_exact_duplicates.py`，以及只在实验脚本中启用比较器的 `backend/scripts/bench_gpu_exact_duplicates.py`。该脚本接受和基线相同的输入及计时范围，输出 `output.mp4`、`report.json` 和每路计数。下方命令依赖新增的文件，沿用上节变量。若第 3 节未通过，在报告中明确跳过原型，切勿声称测试通过。

```powershell
$candidate = Join-Path $run 'candidate'
& $cudaPy backend/scripts/bench_gpu_exact_duplicates.py $src --out $candidate --start 30 --frames 600
if ($LASTEXITCODE -ne 0) { throw 'Candidate failed' }
& $cudaPy docs/optimization/verify_pair.py (Join-Path $base 'output.mp4') (Join-Path $candidate 'output.mp4')
if ($LASTEXITCODE -ne 0) { throw 'Comparison failed' }
Push-Location backend
try {
    & ../.venv/Scripts/python.exe -m pytest tests/test_gpu_exact_duplicates.py -q
    if ($LASTEXITCODE -ne 0) { throw 'CPU tests failed' }
    & ../.venv-cuda/Scripts/python.exe -m pytest tests/test_gpu_exact_duplicates.py -q
    if ($LASTEXITCODE -ne 0) { throw 'GPU tests failed' }
} finally { Pop-Location }
```

| 用例 | 必须验证 |
|---|---|
| 单帧、全不同、全相同、A A A B B A | 每次尝试首帧推理。最后一种序列共 3 次推理、3 次命中、6 次编码 |
| 只变一个 Y、U 或 V 的最低有效位，右下角、行边界、色度平面尾部 | 均不能命中。P016 使用有效位的实际移位，按测试源构造 |
| 不同 pitch、行尾填充随机、同一表面地址下一帧覆写 | 填充不影响判定，覆写后的有效像素逐个检测 |
| 连续静帧跨段、片尾 7 帧、一次限时短产后重试 | 每个新段及重试强制首帧推理，帧数和 EOF 正确，无临时 ES 残留 |
| 中途取消、续跑、双路交错、某一路失败 | 未完成段不入断点，已完成段保留，进度不超总数，无遗留子进程 |
| 预览触发恰逢命中，CUDA 初始化失败，运行期比较出错 | 两张预览可读且无悬空地址，安全回退或失败，不能复用脏结果 |

每个候选先以验证模式对比 GPU 命中决策和逐帧 CPU 参考，使用同一批 NVDEC 原始槽，记录假阳性和假阴性。再核对基线与候选所有输出帧、帧数、PTS、时长和音轨。任意误命中、内容变化或时间轴变化均不接入。速度测试关闭逐帧下载，保持权重、TRT 引擎、片段、编码参数及预览一致，按公用顺序复测；至少包括零命中窗口、正常内容和高重复窗口。建议额外限制零命中场景减速不超过 1%，超过即关闭或退回实验，不能用黑场收益掩盖普通片段退化。

### 5.3 交接报告模板

```text
基线提交和未提交变更、显卡和驱动、ORT/TRT 版本、引擎与权重标识
片源代号、分辨率/帧率、每窗起点、实际帧数、段长和样本选择方式
每窗 equal / eligible / fraction / longest、按帧数加权汇总、未覆盖的题材
T / I / D 及测量来源、理想上限、是否值得实现 GPU 原型
若已实现，报告每轮有效帧/总耗时/吞吐、检测耗时、命中次数、推理次数、显存峰值
逐帧比较结果、误命中/漏命中、PTS 与音轨、取消/重试/双路/续跑测试记录
结论选一项：停止、仅保留实验、提出独立改动供审查
产物目录、复跑命令、关闭方法、已知不足和未运行项
```

回退时停止使用实验脚本或禁用比较器工厂，继续使用当前包装图和原 `gi.run`。不触碰已有任务、用户输出和生产 TRT 缓存。
