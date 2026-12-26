# 雨帧 backend（RainFrame）

视频超分核心管线：ffmpeg 流式管道 + ONNX Runtime / PyTorch / TensorRT 推理 + FastAPI sidecar + CLI。里程碑范围见根目录 `PLAN.md`。

## 环境

```bash
cd D:\work\super_video
python -m venv .venv            # 已就绪则跳过
.venv\Scripts\python -m pip install -r backend\requirements.txt
```

ffmpeg/ffprobe 不入版本库，首次搭建时下载（**BtbN 8.1 正式版**，勿用 master 版——master 的 NVENC 要求驱动 ≥610，正式版兼容性好）：

```bash
curl -L -o ffmpeg.zip https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-n8.1-latest-win64-gpl-8.1.zip
unzip ffmpeg.zip -d ffmpeg_tmp && cp ffmpeg_tmp/ffmpeg-n8.1-latest-win64-gpl-8.1/bin/*.exe ../bin/ && rm -rf ffmpeg_tmp ffmpeg.zip
```

模型权重在 `models_store/`（同样不入库，用 `cli.py models download` 获取）。

### .venv-cuda（CUDA/TRT 开发环境，重装系统后按此重建）

主 `.venv` 是 DML 环境（requirements.txt）；CUDA/TRT/torch 栈只在 `.venv-cuda`，
**不进 requirements.txt**（CI 无 GPU）。2026-10-19 快照的实际构成：

```bash
python -m venv .venv-cuda          # Python 3.14
.venv-cuda\Scripts\python -m pip install -r backend\requirements.txt
.venv-cuda\Scripts\python -m pip install onnxruntime-gpu==1.24.4 tensorrt_cu12_libs==10.16.1.11 torch==2.11.0+cu128 torchvision==0.26.0+cu128 py7zr --extra-index-url https://download.pytorch.org/whl/cu128
```

- `nvidia-cuda-nvrtc/runtime-cu12` 是 torch 的传递依赖，自动带入；
- GPU 直连链额外依赖 PyNvVideoCodec/cuda-bindings：`pip install -r backend\requirements-gpu-chain.txt`
  （版本已钉死）。装进 `.venv-cuda` 并在设置页打开「GPU 直连链」开关后，10bit+NVENC
  任务才走直连链——默认关闭。安装包打包与本机验证见下文「GPU 直连链」一节；
- 用途：engine=trt/cuda 真机会话探测、GPU-gated 测试（`.venv-cuda -m pytest`）、
  torch 引擎（RIFE/M3 扩散候选）；无此环境时产品自动回退 DML，全功能可用（除 TRT）。

### GPU 直连链（打包与本机验证）

- **默认关闭**：设置页「处理引擎 → GPU 直连链」（`gpu_direct_chain`）。安装版生效前提：
  装了 TensorRT 加速组件 + 推理引擎设为 TensorRT（GPU 版 onnxruntime 与 CUDA 运行库在
  组件里），且任务是 10bit 源 + H.264/HEVC NVENC 输出；不满足时自动走标准链并写任务日志。
  旧键 `gpu_zero_copy` 已作废（`settings._REMOVED_KEYS`）——它当年默认 True 且被 `save()`
  整体回写固化进老用户的 settings.json，不换键就做不到「默认关」。
- **随包依赖**：`requirements-gpu-chain.txt` 由 `release.yml` 的依赖步一并安装，
  `sidecar.spec` 用 `collect_all` 收 `PyNvVideoCodec` / `cuda.bindings` / `cuda.pathfinder`
  外加 `cuda_bindings.libs\*.dll`（delvewheel 的 msvcp140 补丁）。**不要**把它们写进
  `requirements.txt`——GPU 门控测试按「能否 import」决定跳不跳过，进了 CI 测试环境会从
  跳过变失败。`sidecar.exe selftest` 的输出带 `gpu_chain` 字段，`release.yml` 断言两项
  都随包。
- 本地验证打包（一次性环境，验证完删掉，别动 `.venv`）：

  ```bash
  cd D:\work\super_video
  python -m venv .venv-sidecar
  .venv-sidecar\Scripts\python -m pip install -r backend\requirements.txt -r backend\requirements-gpu-chain.txt pyinstaller
  cd backend && ..\.venv-sidecar\Scripts\pyinstaller.exe sidecar.spec --noconfirm
  dist\sidecar\sidecar.exe selftest    # 期望 "ok": true 且 gpu_chain 两项都是 true
  ```

- **打包结果不能取决于构建机有没有显卡（v0.8.7 事故）**：PyNvVideoCodec 的主模块由
  `__init__` 按文件路径加载，静态分析看不见；`collect_all` 要先 import 包才能把扩展模块
  登记进 hiddenimports，而 CI 没有显卡驱动，import 即抛 `RuntimeError`、
  `collect_submodules` 返回空，两个主模块 pyd 就漏收了。有卡的机器上看不出来：目录、DLL、
  `VersionCheck` 齐全，`find_spec` 也为 True，运行时才 Module not found → 直连链静默回落
  标准链。现在 `sidecar.spec` 另按文件名登记扩展模块（`_ext_modules`），`selftest` 的
  `gpu_chain` 按文件检查原生模块而不只看 `find_spec`（v0.8.7 形态的包判 false）。改动
  收集逻辑后想在本机复现 CI 条件：在 `PYTHONPATH` 指向的目录放一个 `sitecustomize.py`，
  用 meta path finder 让 `find_spec("PyNvVideoCodec")` 照常返回真实路径、`import` 抛
  `RuntimeError`，再打一次包，产物文件清单应与有卡时逐项一致。

- 真机跑 GPU 用例不必另下组件：借用本机已装组件的运行库（数据目录下
  `trt-runtime\python` 与 `trt-runtime\dlls`，下称 `%DATA_ROOT%`）：

  ```bash
  cd backend
  PATH="/d/%DATA_ROOT%/trt-runtime/dlls:$PATH" PYTHONPATH="%DATA_ROOT%/trt-runtime/python" \
    ../.venv-sidecar/Scripts/python.exe -m pytest tests/test_gpu_codec.py tests/test_stream_gpu.py tests/test_gpu_worker_prof.py -q
  ```

- **段封装时间戳坑（v0.8.7 修复）**：`remux_es()` 用 `setts` 按帧号重建 PTS。FFmpeg 8.1 的
  `setts` 默认（`prescale=0`）是"表达式按滤镜**输入**时间基求值，结果再换算到
  `time_base=`"，而输入时间基随 ffmpeg 构建而变。安装包里的 ffmpeg（实测 n8.1.3-20261010
  与 n8.1.4-20261225）输入时基是 1/1200000：`ts=N*d` 被当成 1/1200000 秒再换算，每帧 PTS
  舍入成 0，封装器逐帧 +1 tick 硬撑——20 帧 0.833s 被压成 0.042s，**ffmpeg 仍返回 0**。
  旧写法只在较旧的 8.1 构建（作者开发机）上碰巧正确，所以真机测试全绿、装到用户机器上
  却是快放成片。现在用
  `prescale=1`（表达式直接在 `time_base=1/fps` 里取值，与输入时基无关；8.1 首版即有）
  并加 `-xerror`（时间戳非单调即整段失败）。`tests/test_gpu_remux.py` 不依赖 GPU、用软编
  裸流钉住「第 i 帧 pts == i·d·1200000/n」，CI 用与安装包相同的 ffmpeg 跑它——涉及时间戳
  的滤镜链改动，务必保留这条不依赖 GPU 的回归。

## CLI 用法

```bash
cd backend
py=../.venv/Scripts/python.exe

# 探测媒体信息（SDR 8/10bit，可变帧率处理时转固定帧率）
$py cli.py probe ../samples/xxx.mp4

# 生成合成测试视频
$py cli.py gen ../.tmp/test.mp4 -w 854 -h 480 --duration 10

# 模型管理
$py cli.py models list
$py cli.py models download realesr-animevideov3

# 超分（默认输出到输入同目录 *_4x.mp4）
$py cli.py run ../.tmp/test.mp4 -m realesr-animevideov3
$py cli.py run xxx.mp4 -m realesrgan-x4plus --tile 64 --crf 17

# 启动 sidecar 服务（Electron 会自动拉起；手动调试用）
$py cli.py serve --port 8730
```

其余子命令 `worker` / `ort-check` / `selftest` 为打包链路与自检内部使用，日常开发不需直接调用；`mcp` 见下节。

## MCP 接入（AI 客户端调用超分和去水印）

`sv/mcp_server.py` 是一个 stdio MCP server，把运行中 sidecar 的能力暴露给 Claude Desktop / ZCode / Cursor 等 AI 客户端——对话式完成「探测 → 选模型 → 建任务 → 轮询进度」。

**前置条件：雨帧须在运行**。bridge 只代理不拉起（自拉 headless sidecar 会与 Electron 版形成双 runner 抢 GPU 队列与 SQLite）。发现逻辑与 Electron 主进程同款：扫描 127.0.0.1:8730-8739、`/api/health` 健康标记校验、版本一致者优先；鉴权令牌自动从 SV_TOKEN / 数据根 token 文件候选逐个试探（frozen 态从 exe 位置复刻 `resolveDataRoot` 候选序列），UI 重启轮换令牌时自动重读重试一次。

**准入总闸**：settings `mcp_enabled`（默认开）——sidecar 中间件对 bridge UA（`rainframe-mcp/*`）在关闭时返回 403，文案自解释由 bridge 转告；`/api/health` 豁免（bridge 靠它发现 sidecar 才能报出「去开闸」而非表现为连不上）；普通 UI 流量不受闸门影响（仅 bridge UA 才读设置文件）。侧栏「AI 接入」页（日志下方）提供状态、开关与三段预填本机路径的客户端配置片段（`backend:info` 的 `mcpCommand`：安装版 `sidecar.exe mcp`、dev 为仓库 venv python 跑 `cli.py mcp`），另附「其他支持 MCP 的客户端」指令块——跨客户端无统一深链标准，通用路径是把接入指令（命令行+验证步骤+两种报错指引）发给 AI，由它写自己宿主的配置并自行验证。

客户端配置示例（stdio；下例适用于使用 mcpServers 字段的客户端，其他客户端按各自格式配置）：

```jsonc
{
  "mcpServers": {
    "rainframe": {
      "command": "C:\\...\\RainFrame\\resources\\sidecar\\sidecar.exe",  // 安装版
      "args": ["mcp"]
    }
  }
}
// 开发版请复制「AI 接入」页生成的配置：command 为 venv python，args 含 cli.py 的绝对路径与 "mcp"。
```

工具面 25 个（`rf_` 前缀）：

| 功能 | 工具 |
|---|---|
| 状态、媒体探测、模型 | `rf_status`、`rf_probe`、`rf_models`、`rf_model_download` |
| 超分任务 | `rf_task_create`、`rf_tasks`、`rf_task`、`rf_task_cancel`、`rf_task_resume`、`rf_scan_folder` |
| 诊断与结果预览 | `rf_diagnostics`、`rf_task_preview` |
| 视频字幕和片头水印预览 | `rf_subtitle_preview`、`rf_video_watermark_preview` |
| 图片去水印 | `rf_watermark_preview`、`rf_watermark_batch`、`rf_watermark_job`、`rf_watermark_cancel` |
| 模型对比 | `rf_compare_create`、`rf_compare_job`、`rf_compare_cancel`、`rf_compare_preview` |
| 视频剪切 | `rf_trim_create`、`rf_trim_job`、`rf_trim_cancel` |

超分任务创建立即返回任务 id，客户端轮询 `rf_task` 直到终态。整夹超分使用 `input_folder`，bridge 自动设置 `folder_src`，保留章节目录结构；显式 `extra_params.folder_src` 优先。`rf_tasks` 默认每页 30 条，`limit` 为 1~100，使用 `next_offset` 继续读取，保持 status/q 不变；列表变化时 offset 分页位置可能变化。

视频任务可以直接传 `subtitle_mode`、`subtitle`、`watermark`，也兼容 `extra_params` 中的同名参数（后者显式值优先）。`subtitle_mode=burn` 烧录字幕，`burn_keep` 同时保留容器兼容的原字幕轨。字幕支持外部 SRT/ASS/SSA、内封文本轨和同名外挂匹配；PGS 等位图字幕暂不支持烧录。ASS/SSA 默认 `style_mode=preserve`，改为 `custom` 可覆盖字体、颜色、字号、描边、阴影和底部边距，行内标签和事件位置仍优先。字号和边距按 1080p 基准随输出缩放。

`rf_subtitle_preview` 和 `rf_video_watermark_preview` 都传 `input`、最终 `width/height`；前者必传 `subtitle`，后者必传 `watermark`，均可同时传两者。返回实际 `time_s`、字体警告及 MCP 原生 PNG（最长边 1200 像素），只缩放源画面，不运行 AI 超分。省略 `time_s` 时，字幕预览取首条字幕附近，水印预览取水印开始后 0.2 秒（时长不足则取区间中点）；超过显示区间时水印不会出现。片头水印默认右上角、开始 0 秒、持续 5 秒，文字支持实际换行符，图片支持 PNG/JPG/WebP、透明度和宽度比例。`rf_watermark_preview` 仍是图片去水印工具。

例如先调用 `rf_video_watermark_preview` 检查字幕和水印同时显示：

```json
{
  "input": "D:/video.mkv",
  "width": 3840,
  "height": 2160,
  "time_s": 2,
  "subtitle": {"source": "embedded", "stream": 0, "style_mode": "custom", "outline": 3},
  "watermark": {"kind": "text", "text": "雨帧制作\n超分修复", "position": "top-right", "duration_s": 5}
}
```

确认后用相同 `subtitle` 和 `watermark` 调用 `rf_task_create`，设置 `subtitle_mode=burn`，并指定模型和 MP4 输出路径。重启或重新连接 MCP 客户端以刷新工具列表；这些工具要求支持新功能的后端运行，旧安装版须更新后使用。

工具在请求后端前校验声明的参数类型、枚举、范围和必填项，不进行类型转换；例如 `overwrite="false"` 会返回协议错误 -32602，不会创建任务。编码枚举与后端共用常量，软件 H.265 为 `h265`，硬件编码需对应硬件能力；分块 `tile` 越小越省显存。

`rf_diagnostics` 返回队列闸门、最近性能样本及日志尾；可选 task_id 附带该任务详情和性能日志尾。log_lines 默认 80、上限 200，perf_limit 默认 20、上限 60，单行日志限制 2000 字符。性能日志 API 的可选 `n` 参数从文件尾读取，上限 500 行、最多读取 1 MiB；不传 n 保持原有完整日志接口。

`rf_task_preview` 返回源图/结果的 MCP 原生 PNG，最长边 1200 像素；提供 sample_index 则读取同时间的静帧，初次可能返回 building，需要稍后重试，unsupported 时省略索引回落普通预览。模型对比使用 `rf_compare_create` 创建 2~6 个不同模型的短片段或图片对比（共同支持的倍率，torch 暂不参与），查询用 `rf_compare_job`，结果图用 `rf_compare_preview`；视频索引需小于 still_count，单片段最长 20 秒。视频剪切用 `rf_trim_create`，查询用 `rf_trim_job`，完成后的 output 可作为超分输入。对比、剪切和去水印作业 id 均与超分任务分开使用；各自的 cancel 工具遵循后端取消粒度，不提供断点续跑。

去水印工具复用界面同一套后端：`mode=fixed|smart`、`removal=auto|repair|white`、右下角区域 `mask`（`unit=px|percent`，`width/height/right/bottom`）、`sample={path,mask}` 和 `threshold` 均可传入。默认 `fixed+auto`；smart 必须提供纯色页边上的同款水印样本，fixed+repair 可选样本以按文字形状生成遮罩，没样本时修补整个框。repair 可能留下模糊，不可靠的智能匹配仍会跳过。

先调用 `rf_watermark_preview` 检查：默认返回定位/清除方式等文字信息及原图、处理后两张 MCP 原生 PNG 图像；`include_images=false` 只返回信息，不把 base64 塞入文本。再用相同参数调用 `rf_watermark_batch`，传 `paths` 或 `folder`（未传 paths 时自动递归扫描，清单不经过 AI 上下文）；可指定 `output_dir` 作为输出父目录。结果保留原图、尺寸和相对目录结构，另存 PNG，同名目录自动避让。

去水印作业独立于超分队列：用返回的 `id` 作为 `job_id` 调用 `rf_watermark_job`，轮询到 `done/cancelled`，并检查 `succeeded/skipped/failed`。用 `rf_watermark_cancel` 请求停止，当前图片处理完后退出，已有结果保留；此 id 不能传给 `rf_task`，也不支持 `rf_task_resume`。错误最多回前 20 条，并返回总数；智能定位或增强清除的完整记录见结果目录中的 `watermark-report.json`。

协议层使用 Python stdlib 实现（initialize / tools/list / tools/call / ping 的逐行 JSON-RPC），图像预览惰性使用项目已有 Pillow，不引入官方 mcp SDK。PyInstaller 经 cli.py 惰性 import 自动发现。安全边界：不暴露 delete_model / remove_task / reorder / settings 写等端点；输出纪律：任务列表每页最多 100 条、扫描预览最多 20 文件、images 清单超过 20 条只回计数+样例，图片最长边 1200 像素，单次原始预览/日志读取上限 32 MiB。

## 桌面端（app/）

```bash
cd app && pnpm install && pnpm build && npx electron .   # 或 pnpm dev
```

## 代码结构

```
sv/
├─ paths.py            项目路径 / ffmpeg 定位 / 数据目录迁移
├─ mcp_server.py       MCP stdio bridge（AI 客户端接入：发现/鉴权/协议层零依赖手写）
├─ pdfmerge.py         批量图片 → 单份 PDF 无损封装（Flate+PNG 预测器 / JPEG 直嵌，零依赖手写 PDF 对象）
├─ pipeline/
│  ├─ probe.py         ffprobe 封装 + 探测缓存（接受 10bit/VFR→CFR 化，拒绝 HDR）
│  ├─ stream.py        核心流式管线（解码→逐帧/批量推理→编码，管道不落盘）
│  ├─ segmented.py     分段流式管线（checkpoint 断点续跑 + 双路分片）
│  ├─ chunked.py       torch 引擎的分块 checkpoint 管线
│  ├─ tile.py          大图分块（重叠切分 + 无缝拼合）
│  └─ trim.py          视频剪切（smart/fast/exact 三模式，可取消）
├─ engines/
│  ├─ base.py          引擎接口 + 分块调度
│  ├─ onnx_engine.py   ONNX 引擎（EP 回退链、u8 图手术、批量、io 仿射/pad 分档）
│  ├─ torch_engine.py  PyTorch 引擎（CUDA 环境，fp16 autocast）
│  ├─ trt_runtime.py   TensorRT 可选组件的发现/激活
│  ├─ nvidia_dlls.py   NVIDIA DLL 目录注册（CUDA/TRT 运行库定位）
│  ├─ u8_wrap.py       uint8 直进直出图手术（前后处理 GPU 化）
│  └─ rife.py          RIFE 补帧（RGB uint8 契约）
├─ server/
│  ├─ app.py           FastAPI 装配（lifespan/token 鉴权/WS）；路由在 routes/ 按域拆分
│  ├─ routes/          system / models / tasks / trim / compare 五域路由
│  ├─ state.py         进程级单例（bus/runner/perf/下载锁/硬件缓存）
│  ├─ consts.py        任务与预设校验共用常量
│  ├─ gpu_lease.py     GPU 租约：队列任务与对比/剪切作业显存互斥（辅助作业插队）
│  ├─ runner.py        串行任务调度（取消杀树、退出语义、孤儿清杀）
│  ├─ worker.py        任务 worker 进程入口（视频路径+双路编排）
│  ├─ worker_common.py worker 事件输出 + 性能日志
│  ├─ worker_engine.py onnx 引擎装配（fp16/TRT 激活/降档重试）
│  ├─ worker_image.py  图片作业（单张/批量）
│  ├─ db.py            SQLite 任务表（WAL）
│  ├─ settings.py      应用设置持久化与校验（含默认输出目录）
│  ├─ hardware.py      GPU/CPU 硬件检测
│  ├─ compare.py       模型对比作业（独立线程：切段/静帧 × 多模型，不占任务队列）
│  ├─ task_stills.py   任务对比页多帧静帧（懒构建缓存：源/输出同时间戳成对抽帧）
│  ├─ engine_select.py 解释器/后端选择（CUDA/TRT/DML 探测）
│  ├─ trt_component.py TRT 组件安装/卸载/状态
│  ├─ perf.py          性能采样（CPU/GPU/任务资源）
│  └─ events.py        WS 广播总线（线程安全发布）
├─ models/
│  ├─ registry.py      manifest 注册表
│  ├─ manager.py       下载 / sha256 校验 / 7z 成员提取
│  ├─ fp16.py          fp16 变体转换（原子写）
│  ├─ ASSETS.md        models-v1 资产页说明（Release body 的事实源）
│  └─ registry_json/   内置模型 manifest
└─ utils/process.py    进程树终止（取消/清理）
scripts/               calibrate_color.py（IO 校准）、convert_fp16.py / export_onnx_x4plus.py、build_trt_component.py、bench_*.py（基准）
tests/                 测试文件（管线/引擎/服务层/并行/组件/下载器/图片超分/模型对比/PDF 合并/新模型/GPU 租约/DB 迁移/回归/MCP bridge）
```

## HTTP API 一览

sidecar 仅监听 localhost（本地 token 鉴权），完整定义见 `server/app.py`：

| 分组 | 端点 | 说明 |
|---|---|---|
| 系统 | GET `/api/health` `/api/engine` `/api/hardware` `/api/perf/history` `/api/presets` | 版本 / 引擎后端选择 / GPU·CPU 检测 / 性能采样 / 输出预设 |
| 设置 | GET · PUT `/api/settings` | fp16/tile/双路并行/默认输出目录等 |
| 探测 | POST `/api/probe` · GET `/api/log-tail` | 媒体信息（带探测缓存）/ 日志尾部 |
| 模型 | GET `/api/models` · POST `/api/models/{id}/download` · DELETE `/api/models/{id}` · POST `/api/models/import` | 清单与适配性 / 下载（sha256）/ 删除 / 自定义导入 |
| 任务 | POST `/api/tasks` · GET `/api/tasks` · GET `/api/stats` · POST `/api/tasks/reorder` · `{id}/cancel` · `{id}/resume` · DELETE `{id}` · GET `{id}/preview` | 视频（单个或 inputs 批量）与图片（inputs 清单合并一任务）创建；串行队列 / 断点续跑 / 结果预览 |
| 剪切 | POST `/api/trim` · GET `/api/trim/{job_id}` · POST `…/cancel` | smart / fast / exact 三模式后台作业 |
| 对比 | POST `/api/compare` · GET `/api/compare/{job_id}` · POST `…/cancel` · GET `…/asset/{key:path}` | 多模型对比作业（素材切割 × 各模型处理）/ 白名单资产读取 |
| TRT | GET `/api/trt-component` · POST `…/install` · DELETE | TensorRT 组件状态 / 安装 / 卸载 |
| 事件 | WS `/ws` | 见下「WS 事件契约」 |

## WS 事件契约（`/ws`）

连接带本地令牌（`ws://127.0.0.1:<port>/ws?token=…`，与 HTTP 同源鉴权）。每条事件是
一个 JSON dict，`type` 取值如下（发布点：`server/events.py` 总线；任务 worker 事件由
`runner.py` 转发并附加 `task_id`；后台线程一律走 `publish_threadsafe`）：

| type | 载荷（除 type 外的字段） | 说明 |
|---|---|---|
| `task_status` | `task_id`，`status`（queued/running/done/failed/canceled），失败附 `error` | 任务状态变更的唯一权威信号（创建/入队/开跑/终态/取消） |
| `started` | `task_id`，`total_frames`，`output` | worker 开跑（runner 转发） |
| `progress` | `task_id`，`frames`，`total`，`fps`，`eta_sec` | worker 进度（转发同时落库） |
| `log` | `task_id`，`line` | 任务日志行（一行一条） |
| `task_deleted` | `task_id` | 任务被删除 |
| `recovered` | `count` | sidecar 启动时恢复的孤儿任务数 |
| `queue_gate` | `active`，`reason` | 队列处理时机门控（立即/时段/空闲）的启停与原因 |
| `queue_done` | `action`，`grace_s` | 队列完成后动作（通知/关机/休眠）进入反悔倒计时 |
| `queue_done_fired` | `action`，`ok` | 倒计时结束动作实际执行 |
| `queue_done_canceled` | — | 反悔窗口内被用户取消 |
| `model_download` | `model_id` + `progress`（0~1）/ `source`（modelscope\|github）/ `done` / `failed` | 下载进度（先发一条 `progress:0` 让 UI 立刻出进度条）、实际命中的下载源、完成/失败 |
| `trim` | `job_id`，`state`（当前仅 canceled） | 剪切作业只有取消走 WS；进度与结果轮询 `GET /api/trim/{job_id}` |
| `compare` | `id`，`status`（running/canceled/failed/entry_done/entry_failed…），运行中附 `model_id` | 模型对比作业状态机（每个候选模型开始/完成/失败各一条） |
| `compare_log` | `id`，`line` | 对比作业日志行 |
| `trt_component` | `phase`（download/extract/done/error）；download 附 `file`/`done`/`total`/`source`，extract 附 `file`，error 附 `error` | TensorRT 组件安装进度 |
| `perf` | `t`，`cpu`，`mem_pct`，`mem_used_gb`，`gpus`，`task` | 性能采样推送（与 `GET /api/perf/history` 同构） |

worker 的 `done`/`failed`/`canceled` 终态事件不直接上 WS——runner 消化后统一发
`task_status`。前端消费方式见 `app/src/renderer/src/store.ts`。

## 模型 IO 约定（manifest `io` 字段；结论均为真机实测）

| 字段 | 取值 | 说明 |
|---|---|---|
| color | `rgb` / `bgr` | 训练通道序（AnimeVideo 系是 BGR 特例，其余均 RGB） |
| range | `0-1` / `0-255` | 数值范围；现役模型全部 0-1 归一化 |
| pad | 整数，或 `{"2":2,"3":4}` 按倍率分档 | 输入边长最小倍数；同族不同倍率需求可不同（CUGAN up2x 只需偶数、up3x 需 4 的倍数——pad 按 3 对齐曾致 45/51/63 高度崩溃） |
| affine | `[a, b]` | 0-1 域入图 `x*a+b`、出图 `(y-b)/a`；CUGAN Pro 动态范围压缩缺它输出直接爆炸，带仿射模型自动跳过 u8 包装 |
| graph_opt | `basic` / `disable` | DML 图优化降档（CUGAN 系 Add 算子全量优化崩溃） |
| batch_hint | 整数 | 批帧建议（动态 batch 模型单 run 多帧） |

通道序用红绿分屏法实测、范围用 0-255 喂入爆炸对照、pad 用 8..64 全尺寸扫描——完整口径与踩坑见根目录 `BENCH.md`（脚本历史参考 `scripts/calibrate_color.py`）。新模型入库流程：核实上游许可 → 逐项实测 IO → 上传 models-v1（平铺引用，`ASSETS.md` 同步维护资产页说明）→ 写 manifest（sha256 + size；`url` 指 ModelScope 主源、`mirror_urls` 列 models-v1 备用，发版时自动对账同步镜像）→ 真实权重端到端验证。

## 已知取舍（2026-08-26 审查拍板，勿顺手"修复"）

- **前端 `webSecurity: false`**：为 `<video>` 直读 file://（Chromium 原生加载器带 Range/moov
  尾部探测）。自定义协议方案有 moov 在尾 MP4 黑屏的历史坑，在 CSP 收敛 + 本地 token 鉴权下
  保持现状（`app/src/main/index.ts` 有同款注释）。
- **ONNX 路径量化用截断**（`astype(uint8)`）而非 round：与 u8 包装图内 Cast 一致是刻意的，
  两路径靠 ≤1/255 逐位 A/B 校验把关；torch 路径用 round，两引擎 ≤1/255 系统性差异不可感知。

## 测试与基准

视频任务可通过 `params.watermark`（MCP 使用 `extra_params.watermark`）设置片头顶部水印：

```json
{"watermark":{"kind":"text","text":"频道名 · 制作","position":"top-right","start_s":0,"duration_s":5,"opacity":0.85,"font_size":48,"font_name":"Microsoft YaHei","font_color":"#FFFFFF","margin":40}}
```

图片 Logo 使用 `kind: "image", path: "D:/logo.png", width_pct: 12`，支持 PNG/JPG/WebP，透明 PNG 保留透明区域、按比例缩放，高度最多占画面 40%。位置支持 `top-left/top-center/top-right`。字号和边距采用 1080p 设计基准随最终尺寸缩放；开始时间和时长使用全片时间轴，分段不会重复显示。未提供 watermark 时保持原行为。字幕与水印在最终编码滤镜中一起绘制，concat 仍复制视频；取消时保留 `.tmp/watermarks/<task_id>`，成功或删除任务后清理，续跑拒绝复用改变了水印的旧编码分段。预设保存同一品牌图片路径或文字设置；图片被移动后需重新选择。

`POST /api/subtitles/preview` 也接受 `watermark`，可单独预览水印或与 `subtitle` 一起预览。没有字幕时省略 subtitle 即可。图片 Logo 第一版使用静态首帧，不播放动图。

视频字幕烧录由 `sv/pipeline/subtitle.py` 负责准备、字体预检、任务快照与后置滤镜；三条视频管线复用，在最终尺寸上渲染后编码。任务创建参数示例（HTTP `params` 或 MCP `extra_params`）：

```json
{
  "subtitle_mode": "burn",
  "subtitle": {
    "source": "external",
    "path": "D:/videos/episode.srt",
    "encoding": "utf-8-sig",
    "delay_s": 0,
    "font_name": "Microsoft YaHei",
    "font_size": 48,
    "font_color": "#FFFFFF",
    "outline": 2,
    "shadow": 1,
    "margin_v": 50
  }
}
```

`subtitle_mode` 支持 `none/auto/burn/burn_keep`：最后一种烧录后同时保留源视频的软字幕，MKV 原样复制，MP4/MOV 沿用现有文本字幕兼容策略。播放时再次启用同一条软字幕可能重复显示。

内嵌字幕使用 `source: "embedded", stream: 0`（字幕相对序号）；批量推荐 `source: "embedded", selection: "match", language: "zh", title: "简体"`。语言和标题至少一项；两项同时填写时需同时匹配，标题为不区分大小写的包含匹配，语言支持 chi/zho 等别名。每个视频必须匹配到唯一文本轨，不依赖轨道顺序。自动同名文件匹配使用 `source: "matching"`，要求视频旁唯一同名 SRT/ASS/SSA。保存预设时保留匹配条件或同名规则，移除固定文件路径和轨道序号。

可选 `fonts_dir`，编码支持 `utf-8-sig/gb18030/big5`。字号、描边、阴影和边距以 1920×1080 为设计基准，`font_color` 为 `#RRGGBB`；ASS/SSA 原样式不覆盖。正延迟表示晚显示。PGS/VobSub 等位图字幕拒绝烧录，仍可原样保留到 MKV。probe 返回轨道的 `is_text/burn_supported` 和整体 `subtitle_burn.supported/error`；缺少 FFmpeg ass/subtitles 滤镜时创建任务直接报错，避免先运行 AI 推理。

`POST /api/subtitles/preview` 接受 `input/subtitle/width/height/time_s?`，返回 PNG；省略时间则定位第一条字幕，响应头 `X-Subtitle-Time` 给出实际时间，`X-Subtitle-Warnings` 是字体警告 JSON。预览显示源画面缩放后的字幕效果，不执行 AI 推理。

ASS/SSA 默认 `subtitle.style_mode: "preserve"` 保留原样式；设置 `"custom"` 可覆盖所有基础样式的字体、字号、主色、描边、阴影和垂直边距，字号等 1080p 参数会换算到原 ASS 的 PlayResY，保持定位坐标与动画。行内覆盖标签及单行显式边距仍优先；对带复杂特效的字幕应先检查预览。任务、预设与续跑指纹均记录此选择。

快照位于 `.tmp/subtitles/<task_id>`；成功或删除任务后清理，取消/失败后保留。续跑会校验字幕、字体、渲染器、目标尺寸与帧率指纹；改变设置需新建任务。`test_subtitle_burn.py` 用真实 FFmpeg 验证三条管线、补帧、跨段动画、延迟、分数帧率、真实中途取消与续跑、快照一致性、字体附件、API 与预览，以及 MP4/MKV 烧录后保留字幕、音频数据不变和 concat 视频复制。

```bash
$py -m pytest tests/ -q          # 管线/引擎等测试（管线/引擎/服务层/并行/组件/下载器/图片超分/模型对比/PDF 合并/新模型/回归/MCP bridge；从 backend 目录跑；无 GPU/部分模型缺失时按机器跳过）
cd ../app && pnpm test           # 前端 vitest（CI 同跑：ci.yml 后端 pytest + 前端类型检查/单测/构建）
$py scripts/bench.py             # 速度与内存基准表
```

MCP 默认模型：动漫 `animejanai-v31-hd-balanced-sharp`（x2）；黑白漫画 `mangajanai`（默认 x2，权重按源高度自适应）；彩漫 `illustrationjanai-4x-dat2`（x4）。`rf_task_create` 可省略 `model_id`，通过 `content_type=anime/manga_bw/manga_color` 选默认；省略类型时 `kind=manga` 按黑白漫画，其余按动漫。显式模型和倍率优先，真人素材继续通过 `rf_probe` 选择。`rf_probe` 的图片推荐依据黑白/彩色检测，不区分摄影与彩漫，照片请手动选通用模型。

模型清单新增 `category`（主用途）、`version`（具体权重版本）、`temporal`（是否使用跨帧信息）。主用途分为 `anime_video` 动漫视频、`anime_restore` 动漫重建/降噪、`manga_bw` 黑白漫画、`illustration` 彩漫/插画、`photo_restore` 照片/通用修复、`general_upscale` 轻量通用放大、`interp` 补帧。原有 `content` 内容标签与 `scenes` 任务场景保持独立；`rf_models` 返回相同字段。速度档只描述计算取向，不是画质排名；Sharp 为风格选择，逐帧超分不保证无闪烁。IllustrationJaNai 当前权重版本：2x 为 V3 SPAN S，4x 为 V1 ESRGAN，4x DAT2 为 V1 DAT2。

分类说明依据：[AnimeJaNai](https://github.com/the-database/mpv-AnimeJaNai)、[MangaJaNai](https://github.com/the-database/MangaJaNai)、[ArtCNN](https://github.com/Artoriuz/ArtCNN)、[Real-ESRGAN 模型库](https://github.com/xinntao/Real-ESRGAN/blob/master/docs/model_zoo.md)、[HAT](https://github.com/XPixelGroup/HAT)、[SwinIR](https://github.com/JingyunLiang/SwinIR)、[DIS](https://github.com/Kim2091/DIS)、[SeemoRe](https://github.com/eduardzamfir/seemoredetails)。这些分类描述用途，不代表统一素材实测后的质量排名。
