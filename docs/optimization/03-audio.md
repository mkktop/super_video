# 03　把必要的音频转码与视频超分重叠执行

> **用户硬性限制：不允许精简所用超分模型，不允许牺牲超分效果提升速度。**
> 保留用户选择的完整网络、权重、精度、分辨率及画质设置。仅做等价优化。未证明等价的方案不得推荐、合并或上线，任何性能目标均不得覆盖该限制。
> 只优化音频处理的调度和重叠。保持视频推理、编码设置、音轨质量和时间轴不变。执行[共用硬性验收](00-validation.md)。

## 接手目标与边界

先用配对实验回答两个问题。当前成片收尾花了多少时间做音频转码？把这些工作移到视频处理期间，用户实际能提前多少秒拿到成片？没有可重复的收益就只提交基准和结论。有收益时，再按下述顺序接入实验分支。本文是待执行的方案，提到的新模块、脚本、开关和阈值均为建议。

第一轮只覆盖 **GPU 直连、单路、定帧率、单条 FLAC 音轨、无时间偏移、MP4 输出、按原策略应转 AAC**。选择这个组合是为了复现已有测量。先保持标准链、扩散、图片、无音轨、直接复制、双路和多音轨路径的行为。不要改动模型、颜色、帧率、编码质量或 600 帧分段上限来换取收益。

交付物分为三个层级。

1. 诊断报告。提供环境、可复跑命令、原始逐轮数据、串行和重叠耗时、正确性证据。未过性能门槛也要交付。
2. 通过诊断后再增加受控实验入口、自动回退和回归测试。不默认改变现有任务。
3. 单路通过后独立评估双路、多音轨和其他格式。明确本次已支持哪些组合，其余继续走原路径。

## 1. 先核对工作树与调用链

从仓库根目录运行。保留其他 agent 的未提交改动，尤其是 P0 的视频时间戳修复。测试工作目录必须唯一，不能复用用户正在跑的 task_id。一次只让一个视频任务占用 GPU，与推理基准错峰进行。

```powershell
Set-Location D:\super_video
git status --short
git rev-parse --short HEAD
git diff --stat
rg -n 'def (audio_args|subtitle_args)|_MP4_AUDIO_COPY_OK|class EncodeOpts' backend/sv/pipeline/stream.py
rg -n 'concat_segments|with_audio=False|_save_ckpt|read_eof_marker|sharded' backend/sv/pipeline/segmented.py
rg -n 'def _main_once|def _encode_opts|_spawn_shard_child|my_shard|concat_segments|kill_tree' backend/sv/server/worker.py
rg -n 'kill_tree|_cleanup_partial|owner.pid' backend/sv/server/runner.py
$ff = (Resolve-Path bin/ffmpeg.exe).Path
$fp = (Resolve-Path bin/ffprobe.exe).Path
& $ff -version | Select-Object -First 1
& $fp -version | Select-Object -First 1
nvidia-smi --query-gpu=name,driver_version,utilization.gpu,memory.free --format=csv
```

| 先读的文件与函数 | 目前行为 | 需要保持的约定 |
|---|---|---|
| `backend/sv/server/worker.py` 的 `_main_once`、`_encode_opts` | 读取任务、构造编码参数、决定 GPU 直连与双路 | 启动音频工作前完成输入验证、路径选择和任务资格判断。进程带 `--serve` 时可复用，每个任务隔离 |
| `backend/sv/pipeline/stream.py` 的 `audio_args` | `none` 不映射，`copy` 全复制，`aac` 全轨 192k，`flac` 全轨无损，`auto` 在 MKV 全复制，MP4/MOV 按轨决定 | 当前 MP4 复制白名单为 aac、mp3、ac3、eac3、alac。实现中复用现有决策，不再维护第二份白名单 |
| 同文件 `subtitle_args` | 固定把输入 1 当源片，按容器与字幕模式处理字幕和字体 | 不能让中间音频占用输入 1 |
| `backend/sv/pipeline/probe.py` 的 `MediaInfo.audio` | `AudioStream` 只有 codec、channels、sample_rate | PTS、轨道标签、默认轨、声道布局等需额外探测，不可凭缺省值猜测 |
| `backend/sv/pipeline/segmented.py` 的 `SegmentedPipeline.run` | 每段 `with_audio=False`，按段写 checkpoint，单路完成后在线程池调用 `concat_segments`，再按 cleanup 删除工作目录 | 不要为每段启动一次音频编码，不改变已完成段集合、真实 EOF 标记和续跑检查 |
| 同文件 `concat_segments(work, info, enc, output_path)` | 输入 0 为 `segments.txt` 列出的 `seg_*.mp4`，输入 1 为源片，视频复制，音频按原规则处理，MP4 家族启用 faststart | 旧四参数调用继续有效。中间产物不能匹配 `seg_*.mp4` |
| `backend/sv/server/worker.py` 的双路分支 | 入口 `shard is None` 为协调者，并行时本地 `my_shard=0`。两个分片均跳过合成，协调者等待子进程成功后另调 `concat_segments` | 两处合成入口都要考虑。双路子进程绝不重复启动全片音频 |
| `backend/sv/server/runner.py`、`backend/sv/utils/process.py` | 取消时对 worker 树使用 `kill_tree`，清理用户输出；硬杀不保证执行 Python finally | 子进程必须属于原进程树，临时文件只放任务目录，重启后忽略半成品 |

## 2. 准备可复现实验

历史 4431 帧样片的一次带音轨测试，视频分段累计 66.703 秒，整段任务 75.605 秒，两者差 8.902 秒。其中包括段间隙、合成、音频处理和其他开销，不能把全部差额算成音频收益。两次历史运行的条件也不完全相同。

本机只读探测确认 `.tmp/ab_clip3min.mkv` 时长 184.809 秒，仅有 1080p HEVC 视频。不能直接用它证明音频优化。旧 `.tmp/ab3_gpu.mp4` 的 4431 帧只播放 147.699 秒，带有已知的旧时间轴问题。若要快速拆解收尾，可使用核对过时间轴的 `.tmp/ab3_std.mp4` 作为固定视频输入，本机探测为 3840×2160、24000/1001、4431 帧、184.809625 秒。正式端到端验证请重新跑已修正时间戳的 GPU 管线。

以下命令生成**实验用**单轨样片。使用 48 kHz 双声道 FLAC，每 5 秒短响一次，可检查音频前、中、尾的相对漂移。若缺少本机片段，替换成有足够时长的 10bit CFR 片段，先确认起点和视频实际时长，再调整音频长度。不要使用全片有音轨的容器总长度替代视频长度。

```powershell
$run = Join-Path (Get-Location).Path (".tmp/audio-exp-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $run | Out-Null
$clip = (Resolve-Path .tmp/ab_clip3min.mkv).Path
$video = (Resolve-Path .tmp/ab3_std.mp4).Path
$src = Join-Path $run "av.mkv"
& $fp -v error -show_entries stream=index,codec_type,codec_name,pix_fmt,start_time,r_frame_rate,avg_frame_rate,duration,nb_frames:format=duration -of json $clip
& $fp -v error -show_entries stream=index,codec_type,codec_name,start_time,r_frame_rate,avg_frame_rate,duration,nb_frames -of json $video
& $ff -nostdin -hide_banner -v error -n -i $clip -f lavfi -i "sine=frequency=880:sample_rate=48000:duration=184.809" -map 0:v:0 -map 1:a:0 -c:v copy -af "volume='if(lt(mod(t,5),0.15),1,0)':eval=frame" -ac 2 -c:a flac -metadata:s:a:0 language=jpn -metadata:s:a:0 title=TestTone -disposition:a:0 default $src
if ($LASTEXITCODE -ne 0) { throw "生成音轨样片失败" }
& $fp -v error -show_streams -show_chapters -show_format -of json $src
```

固定同一组电源、显卡、模型、编码器和源文件。记下驱动、FFmpeg 版本、是否 GPU 直连、预览开关、存储设备及空闲容量。至少再找一段真实 FLAC 立体声素材验证，合成纯音比复杂配乐容易编码。多声道另测，结果不能互相代用。

## 3. 第一关，拆开收尾成本

先用同一个预制视频跑下列分项。每次调用使用新路径。保留原有 `-movflags +faststart`，避免将输出重排成本误当成 AAC。下面只适用于上一步无字幕、单轨、零起点样片。全部命令均为实验命令，暂不修改产品。

```powershell
function Invoke-SvAudioMeasure {
    param([string]$Label, [string[]]$FfmpegArgs)
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    & $ff -nostdin -hide_banner -v error -n @FfmpegArgs
    $rc = $LASTEXITCODE
    $watch.Stop()
    if ($rc -ne 0) { throw "$Label failed, rc=$rc" }
    [pscustomobject]@{ Stage=$Label; Seconds=$watch.Elapsed.TotalSeconds }
}
$old = Join-Path $run "serial.mp4"
$bare = Join-Path $run "video-only.mp4"
$prepared = Join-Path $run "ready.m4a"
$merged = Join-Path $run "prepared.mp4"
Invoke-SvAudioMeasure -Label "serial" -FfmpegArgs @("-i",$video,"-i",$src,"-map","0:v:0","-map","1:a:0","-map_chapters","1","-c:v","copy","-c:a","aac","-b:a","192k","-movflags","+faststart",$old)
Invoke-SvAudioMeasure -Label "video-only" -FfmpegArgs @("-i",$video,"-map","0:v:0","-c:v","copy","-movflags","+faststart",$bare)
Invoke-SvAudioMeasure -Label "audio-only" -FfmpegArgs @("-i",$src,"-map","0:a:0","-map_chapters","-1","-vn","-sn","-dn","-c:a","aac","-b:a","192k",$prepared)
Invoke-SvAudioMeasure -Label "ready-mux" -FfmpegArgs @("-i",$video,"-i",$src,"-i",$prepared,"-map","0:v:0","-map","2:a:0","-map_chapters","1","-c:v","copy","-c:a","copy","-movflags","+faststart",$merged)
```

- 上面是定位成本的微基准。正式 A/B 必须使用真实 concat 清单和相同超分任务。源文件每次多读一次、AAC 中间文件两次 I/O、与视频预览争抢 CPU 都要计入总耗时。
- 重复实验时更换 `$run` 或四个输出文件名。先预热一轮，再至少两组正反顺序，按相同样本比较中位数和范围。`ready-mux` 需要已完成的 `ready.m4a`，应先准备好，再排列各测项顺序。
- 可隐藏时间的乐观估计为 `serial - ready_mux`。若这个差额小于整任务测量噪声，或大部分耗时来自 `video-only`，结束并报告。不要因此取消 faststart 或改变用户容器。
- 在 A/B 开始前先运行第 6 节的轨道和时间轴检查。若中间容器额外引入 AAC 编码器预延迟、时长变化或起始时间漂移，先解决再进入后台并行。

## 4. 第二关，接入最小可控实验

### 4.1 建议改动顺序

以下文件、类和参数是**待实现设计**。先用测试夹具驱动，不依赖新 UI。开关默认关。每完成一步都能独立撤回。

1. 在 `backend/tests/test_audio_prepare.py` 增加计划决策和参数测试。把生产音频选择封装成纯函数，例如 `plan_audio(info, enc, …)`。内部调用 `audio_args` 验证将得到统一 AAC 192k，第一版只接受单条 48 kHz 立体声 FLAC 输入、MP4、`audio_mode=auto` 或 `aac`、CFR、源视频及音轨从零开始、无未验证的编辑列表或偏移。遇到未知字段、音轨起点不明、多轨、强制复制、无音轨、字幕附件尚未验证的组合，走现有合成路径并记录原因。AV 起点接近零只是筛选条件，仍须检查解码后时序。
2. 新建 `backend/sv/pipeline/audio_prepare.py`，建议定义任务级 `AudioPreparation`，只暴露启动、等待并取已验收文件、中止并回收。使用项目的 `ffmpeg_bin()`、`ffprobe_bin()`、`WINDOWS_CREATE_FLAGS`，不依赖命令行 PATH，不通过 shell 拼接。每任务只允许一个音频子进程，不改变视频队列。
3. 音频进程只跑一次全片。输入文件用 `info.path`。参数参照上面 `audio-only`，将目标改为任务目录下的 `audio/<attempt>.part.m4a`。使用容器化 M4A 保留 AAC 时序信息。避免裸 ADTS。所有路径用列表传参，`stdin=DEVNULL`、`stdout=DEVNULL`，错误输出写入独立任务日志或持续消费管道。不要把未读取的 stderr 管道放到视频结束后再排空。
4. 子进程退出码为零后检查文件非空、ffprobe 可读、恰好一条 AAC、采样率/通道数及时间范围合格，再在同一目录用 `Path.replace` 原子发布到 `<attempt>.ready.m4a`。建议文件名带随机本次尝试 ID。若只在本次进程内使用，不需要跨重启保存 ready 标志。记录起止时间和子进程 PID。
5. 在 `concat_segments` 末尾加仅关键字可选参数，例如 `prepared_audio=None`。默认分支保留原有参数和读取逻辑。实验分支始终保留原始视频分段输入 0、源片输入 1，再追加已验证的音频输入 2，所有输入参数均在输出参数之前。视频映射 `0:v:0`，音频明确 `2:a:0`，保留 `subtitle_args(enc, subs)` 和 `-map_chapters 1`。音频用 `-c:a copy`，不再执行原 AAC 编码参数。缺失轨道须报错进入回退，因此这里不用可选的问号映射。根据原路径的实际结果保留语言、标题、默认轨和其他 disposition。
6. 在 `SegmentedPipeline` 以可选参数接收音频计划或工厂。在视频检查、断点与素材指纹验证通过，确认至少有一个待处理段后，由单路在首个未完成段开始时非阻塞启动。最后一段成功后再等待音频，之后才调合成。现有 GPU 直连逐帧循环会长时间占用事件循环，所以建议直接启动 `subprocess.Popen`，避免依赖一个尚未获调度的 asyncio task；在需要等待时使用 `asyncio.to_thread` 或有期限的轮询。Windows 上不得让 FFmpeg 继承 worker 的 stdin，否则可能消费复用进程的下一条任务命令。
7. 在 `worker._main_once` 仅为符合条件的 `gpu_ok` 视频开启实验。第一轮增加 `not sharded` 限制。直接运行管线的验证脚本要显式传同一实验参数；若开关只存在于 worker，直接管线基准不会命中。让日志包含 `eligible`、`started`、`used`、`fallback_reason`，每个值都可核实。串行控制组必须显示关闭；候选组要求 `used=true`。
8. 计时使用 `time.perf_counter()`。在统一的任务时钟记录启动首段、音频开始和退出、最后视频段完成、等待音频、最终封装、回退、成片验证与任务完成。若主线程只在末尾发现子进程已退出，此时只能报告观测上界；要精确计音频耗时，可让单独线程等待并记录结束时间。避免把并行耗时相加。音频日志使用单独的记录，不要污染现有 `perf_stages.jsonl` 的按帧平均。

### 4.2 必须先处理的失败路径

| 事件 | 实施动作 | 验收证据 |
|---|---|---|
| 创建音频进程失败、退出码异常、音频缺轨、损坏或超时 | 停止子树并等待回收。未取消且源片可用时原路径串行合成一次 | 日志有原因、回退次数为 1、音轨未丢失 |
| 使用预制音轨合成失败 | 只清理本任务拥有的尝试产物。若用户未取消，使用原参数再试一次。两次都失败则抛出 `PipelineError` | 保留两次错误摘要，视频断点完整，无假成功 |
| 视频异常、取消、分片失败 | 停止音频，不执行回退。保留既有 `TaskCanceled` / 错误语义 | 取消后无新 ffmpeg，无残留进程，未产出最终成片 |
| 用户在合成时取消或 worker 被硬杀 | 维持 runner 树杀。重启时忽略旧 `.part` 和 `.ready`，按任务目录边界清理 | 不读旧半成品、不覆盖新任务文件，仍能从视频段续跑 |
| 缓存空间不足、无法写入 | 启动前检查临时空间，第一版可直接走原路径。不要关闭已有磁盘检查 | 无孤儿文件，无视频段丢失 |
| 音频快于视频结束 | 及时回收 FFmpeg 和日志句柄，保留已验证结果供最终使用 | 子进程不泄漏，ready 不会被过早删掉 |
| 音频慢于视频结束 | 只等待剩余时间。设置超时并可取消，不同片长使用合理预算 | 日志区分音频总时长和视频结束后的净等待 |

使用 `try/finally` 或上下文管理器覆盖创建、等待和清理的全部路径。进程仍在运行时调用 `kill_tree(proc.pid)`，然后 `wait` 回收并关闭文件。硬杀没有 finally 保证。将音频产物放入 `TEMP_DIR / "segmented" / task_id / "audio"`，不要放用户输出目录，不要全局清扫其他任务。封装尝试若需要原子发布，临时文件须与最终文件在同一卷、保留容器扩展名，并接入 runner 的失败清理和启动残留清理。

### 4.3 单路通过后再扩展

- 双路由 `_main_once` 的协调者独占音频对象。用入口 `shard is None` 区分协调者；运行中的 `my_shard=0` 仍可能是协调者。子进程 `--shard 1 2` 不创建音频对象，不等待音轨，不参与清理。协调者等视频两路全部成功后才消费音频并合成。保留原 `kill_tree(child.pid)` 以及对音频进程的独立清理。
- 不修改启用双路的至少 8 段条件、交错分片、各路局部进度、checkpoint 的 done 并集或 `eof.json`。音频进度只增加独立日志，不计入视频帧数。录像段全完成而音频未完成的续跑，首版直接串行合成。若要跨重启复用音频，另做带源文件标识、文件大小、修改时间、裁剪区间、轨道顺序、音频策略和版本的指纹，并重新探测 ready 文件。
- 多轨扩展先用目的流序号建立映射表。例：输入 AAC + FLAC，MP4 auto 时按序 `-map 1:a:0 -map 2:a:0`，第一轨原样复制，第二轨使用预转码的 AAC；不可把全部音轨再转一遍。若预制文件含多个轨道，分别保留源音轨相对序号、预制音轨序号和全局流下标。不得把 FFprobe 全局 index 当作 `a:N`。
- 原片字幕和章节仍来自输入 1。MP4/MOV 按旧逻辑处理文本字幕与混合图形字幕；MKV 的 ASS、PGS、字体附件沿用原规则。字幕烧录、水印、插帧、裁剪、非零起点和 VFR 在逐项通过前继续走原路径。不要用 `-shortest`、强行补静音、统一清零所有音轨 PTS 或改帧率掩盖错误。

## 5. 运行 A/B 与回归测试

先读 [共用验收规则](00-validation.md)。下面第一组使用仓库交接工具，在第 2 节已创建 `$src`、`$run` 后执行。它只测单路管线，不能替代真实 worker 复用和取消测试。先检查脚本帮助和工作树，保留基线报告。

```powershell
$cuda = (Resolve-Path .venv-cuda/Scripts/python.exe).Path
$py = (Resolve-Path .venv/Scripts/python.exe).Path
$base = Join-Path $run "base-01"
& $cuda docs/optimization/run_reference.py $src --out $base --full
if ($LASTEXITCODE -ne 0) { throw "基线失败" }
Get-Content -Encoding UTF8 (Join-Path $base "report.json")
```

下一组须先实现实验入口。建议复制参考脚本的参数与计时口径到新文件 `backend/scripts/bench_audio_prepare.py`，添加 `--prepare-audio`，不改公共脚本的默认行为。每轮使用不同的空目录，不能复用上一轮的分段和音频。两组都复制相同的 TRT 缓存种子，避免把建引擎耗时算成优化。

```powershell
$candidate = Join-Path $run "candidate-01"
& $cuda backend/scripts/bench_audio_prepare.py $src --out $candidate --full --prepare-audio
if ($LASTEXITCODE -ne 0) { throw "候选失败" }
$old = Join-Path $base "output.mp4"
$merged = Join-Path $candidate "output.mp4"
& $cuda docs/optimization/verify_pair.py $old $merged
if ($LASTEXITCODE -ne 0) { throw "视频比对失败" }
```

既有回归用例可直接运行。涉及真实用户任务、取消或清理的新增用例，务必使用隔离的测试数据库和临时目录，参照现有 fixture。

```powershell
Push-Location backend
try {
    & $py -m pytest tests/test_encode_opts.py tests/test_segmented.py tests/test_tail_eof.py tests/test_parallel.py tests/test_worker_reuse.py tests/test_sr_profiling.py -q
    if ($LASTEXITCODE -ne 0) { throw "既有回归失败" }
    & $cuda -m pytest tests/test_gpu_codec.py tests/test_stream_gpu.py -q
    if ($LASTEXITCODE -ne 0) { throw "GPU 回归失败" }
} finally {
    Pop-Location
}
```

新增用例完成后在 backend 下跑 `../.venv/Scripts/python.exe -m pytest tests/test_audio_prepare.py -q` 及后端全量测试。保留跳过原因，GPU 用例必须在装有相应依赖的环境实际通过。重点补以下断言。

1. 正常单路只启动一次音频任务，预制音轨与视频时间区间相交，最终合成只复制 AAC。
2. 无音轨、纯 copy、MKV auto、audio_mode=none、VFR、含偏移音轨时没有音频子进程。多音轨和图形字幕未支持前回退且原有输出一致。
3. 人工让音频进程在启动、编码、验证、最终封装四处失败。各自最多回退一次，双重失败保留错误和视频 checkpoint。
4. 音频进行中、视频最后一段、等待音频、合成中四处分别取消。按 PID 验证子进程退出，确认没有误删已完成的段。续跑后视频帧和音轨均与不中断的结果一致。
5. 同一 worker 顺序做 A 任务再做 B 任务，使用不同频率音轨和不同音频模式。检查 `--serve` 复用不携带旧路径、状态、PID 或 future。
6. 扩展双路时复制 `test_parallel.py` 的成功与取消场景，加上音频 PID 计数、一路异常时的清理、分片进度和 checkpoint 并集检查。扩展多音轨时复用 `test_encode_opts.py` 的 `multi_av`，验证 AAC + FLAC、章节、字幕和字体附件。

## 6. 音画验收与决策

以下命令可分别用于第 3 节和第 5 节定义的 `$old`、`$merged`。先比较基线和候选，再按源片原始偏移解释差别。

```powershell
foreach ($file in @($src, $old, $merged)) {
    Write-Output $file
    & $fp -v error -show_streams -show_chapters -show_format -of json $file
    & $fp -v error -select_streams a:0 -read_intervals "%+#4" -show_packets -of json $file
    & $ff -nostdin -v error -i $file -map 0:a:0 -c:a pcm_s32le -f hash -hash sha256 -
    if ($LASTEXITCODE -ne 0) { throw "音频解码失败" }
}
```

- 视频比较检查帧总数、画面哈希、显示时间戳、时长和首尾帧。音频优化不应改变任何视频帧。检查起点、段接缝和尾部；已知夹具应输出 4431 帧、24000/1001，视频约 184.810 秒。
- 逐轨比较编码、顺序、采样率、声道数/布局、语言、标题、默认/强制标记，检查字幕、章节起止和附件。对 copy 轨再比较包的大小及数据哈希。只处理自动 AAC 的首版，候选解码 PCM 对比串行 AAC 应一致；源 FLAC 与有损 AAC 不能用哈希相等作判据。
- 读取 AAC 包的 PTS、duration、skip_samples、discard_padding 或编辑列表影响。比较首个有效音频样本、最后有效样本相对视频的时间差。解出 PCM 后以相同窗口检查第 0、90、180 秒附近脉冲的位置，保留起点偏移一起计算。零偏移夹具优先要求与串行基线逐样本对齐，容器时间一律按各自 time_base 换算。超过一个容器时间刻度或出现累积漂移时停止接入并定位。对真实偏移素材保留其相对时差。
- 以整任务配对耗时为主，记录视频吞吐是否下降。建议先用至少三对正式样本交替 A/B、B/A，比较每对 `(A秒-B秒)/A秒` 的中位数。若中位改善不足 3%、未超过同配置抖动、存在帧/音轨差异或取消行为回归，不默认启用。该数值是实验决策建议，不是当前产品限制。
- 回退时关闭实验开关、确认未起音频进程、按原路径重跑同一夹具。不要清空模型缓存或视频断点。不要发布安装包或提交素材。

## 7. 提交给协调 agent 的记录模板

```text
基线版本及工作树差异 =
机器、驱动、FFmpeg、源片摘要、输出参数 =
串行合成 / 纯视频封装 / 独立 AAC / 预制音轨合成秒数 =
实验命令与开关状态 =
每轮任务 ID / 视频帧数 / 视频墙钟秒 / 音频起止 / 净等待 / 合成秒 / 总秒 =
并发实际重叠证据 / 进程数 / 临时文件峰值 =
整任务收益中位数与范围 / 串行波动 =
逐帧校验、轨道顺序、PCM 哈希、前中尾偏差、章节附件 =
成功 / 主动取消 / 硬杀 / 失败回退 / 续跑 / worker 复用 / 双路 =
已通过组合 / 仍走原路径的组合 / 风险 =
测试命令、通过和跳过数、报告目录 =
结论（仅实验、扩大验证或停止）及回滚方法 =
```
