# AGENTS.md — super_video

AI 视频超分桌面软件（低清视频 → 高分辨率重建），Electron 壳 + Python FastAPI sidecar 架构。Windows 专用（DirectML/CUDA/TensorRT、NVENC/AMF）。

## 布局

- `app/` — Electron + electron-vite 前端（pnpm）。`src/main`（主进程）、`src/preload`、`src/renderer`。
- `backend/` — Python sidecar。`sv/`（核心：`engines/` 推理引擎、`pipeline/` 超分管线、`server/` FastAPI、`models/`、`paths.py`）、`cli.py`（CLI 入口，含 `selftest` 自检）、`tests/`（pytest）、`sidecar.spec`（PyInstaller）。
- `design/` — 图标资源。`bin/`、`models_store/`、`.venv/`、`samples/` 均不入库。
- 文档：`README.md`（总览/打包/更新）、`PLAN.md`（里程碑与风险表）、`BENCH.md`（性能实测）、`RELEASE_NOTES.md`。

## 常用命令

```bash
# 后端（Python 3.14 venv 在仓库根 .venv/）
cd backend && ../.venv/Scripts/python.exe -m pytest tests/ -q   # 全量测试
cd backend && ../.venv/Scripts/python.exe cli.py selftest       # 惰性导入库自检（缺库非零退出）
cd backend && ../.venv/Scripts/python.exe cli.py probe <video>  # 探测媒体信息

# 前端
cd app && pnpm install && pnpm build && npx electron .          # 开发运行
cd app && pnpm dev                                               # electron-vite dev

# 打包
cd backend && ../.venv/Scripts/pyinstaller.exe sidecar.spec --noconfirm   # sidecar（先做）
cd app && pnpm dist                                                       # electron-builder NSIS → ../dist-app/
```

ffmpeg/ffprobe 需自行放入 `bin/`（BtbN 8.1 正式版，勿用 master——master 的 NVENC 要求驱动 ≥610）。模型权重用 `cli.py models download` 下载到 `models_store/`。

## 架构要点 / 编辑规则

- 后端与前端通过 FastAPI sidecar 通信；打包版 worker 由 `sidecar.exe worker <task_id>` 复用同一入口拉起。
- 任务队列严格串行（一次一个视频）；断点续跑依赖分段 checkpoint（GAN 分段 / 扩散分块），改动 pipeline 时必须保持 checkpoint 语义（取消/失败 kill_tree 连坐、双路 checkpoint 并集合并）。
- 双路并行（v0.1.20，设置页开关）：worker 协调者为第 0 路 + 子进程第 1 路交错分段；进度上报按各路局部口径，勿将全局帧号直接相加。小视频门槛 ≥8 段才启用双路。
- 依赖漂移坑：CI 只按 `backend/requirements.txt` 装依赖——本地手工 pip install 过的库必须写进 requirements.txt（曾因此炸过 CI，py7zr 事件）。新增惰性导入库后跑 `cli.py selftest` 验证。
- `status()` 等读组件目录的代码必须显式传本模块的 COMPONENT_DIR（read_manifest 默认读 trt_runtime 的同名副本，曾导致 CI/本机行为分叉）。

## 超分性能优化的硬性限制（用户指定）

- 不允许精简或替换用户选定的超分模型。保留原网络、全部权重、推理精度和完整处理步骤。禁止剪枝、蒸馏、减少层数或通道、跳层、切换轻量模型、降精度量化或按场景降级。
- 不允许牺牲超分效果换速度。禁止降低输入或输出分辨率、用插值代替超分、抽帧、相似帧近似复用、降低色彩精度或编码质量。仅可优化等价计算、数据搬运和调度。完全相同输入的复用须证明模型无时序状态、上下文一致并逐帧保留输出。
- 先验收模型与画面，再比较速度。按 docs/optimization/00-validation.md 执行。未证明等价或出现画面差异的方案不得采用，保留原路径。目标帧率达不到时如实报告，不能放宽限制。

## 约定

- 提交信息沿用现有风格：中文长信息，记录实测数据（帧率/A-B 对比）与踩坑根因。
- 发布：GitHub Releases（`mkktop/super_video`），electron-updater 全量下载（差分 blockmap 已刻意禁用）。release workflow 打包后跑 selftest 闸门。
