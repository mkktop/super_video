# RTX 5070 Ti 视频超分优化交接

> **用户硬性限制：不允许精简所用超分模型，不允许牺牲超分效果提升速度。**
> 保留用户选择的完整网络、权重、精度、分辨率及画质设置。仅做等价优化。未证明等价的方案不得推荐、合并或上线，任何性能目标均不得覆盖该限制。

交付对象是接手 `D:\super_video` 的开发 agent。当前任务是交接。文档后半部分描述的候选功能仍待实验。建议先拿到足以做决定的数据，再考虑产品改动。一次只改一个主要变量。

## 从这里开始

1. 阅读根目录 `AGENTS.md` 和 [BENCH.md](../../BENCH.md) 最后两节。核对当前工作树是否包含 P0 和扫描工具。按 [00 共用预检](00-validation.md) 第 1～2 节做短测，保存环境和基线。
2. **优先查整片等待时间**。按 [03 音频](03-audio.md) 拆开串行合并、音频转码和磁盘耗时。之前 4431 帧测试的 75.60 秒总耗时减去 66.70 秒分段耗时约 8.90 秒，不能把差额全算成可省的音频时间。若片源本来没有音频或能直接复制，跳过这一项的开发。
3. **优先查纯视频每帧耗时**。按 [02 原生 TensorRT](02-native-trt.md) 先做 A、B，匹配绑定就绪后做 C。只有纯模型结果显示预算足够，再继续 D、E、F。自定义 CUDA 前后处理是独立变量，不能把纯模型速度写成整片速度。
4. **重复帧先扩大抽样**。按 [01 重复帧](01-duplicate-frames.md) 第 2～3 节操作。3 分钟样片只有 1/4431 帧可复用；长片 6 窗中的 127 个命中全部来自片头。优先引入其他独立片源。收益上限太低时到统计报告为止。
5. 按 00 第 3～6 节完成回归、反例、报告和移交。可并行阅读和写代码，GPU 基准、全量测试及大量磁盘读写须错峰。协调者统一收集每个方向的结论，避免多名 agent 同时改 `stream_gpu.py`、`worker.py`、`segmented.py` 或 `BENCH.md`。

| 要交给谁 | 先拿到的产物 | 后续决策 |
|---|---|---|
| 音频 agent | 单轨 FLAC → AAC 的分项耗时、复制轨对照、带音轨夹具 | 只有确实可隐藏的耗时才做后台预转码 |
| 推理 agent | A/B/C 分层耗时、运行时形状、各 EP 节点归属和数值差分 | 判断是否值得引入原生引擎 |
| CUDA agent | 接收推理 agent 的固定输入、参考结果和预算，做 D/E/F | 每次只替换一侧，保持真实预览和编码 |
| 片源 agent | 逐窗口命中率、统计成本、总提速理论上限 | 匹配率不够时停止 GPU 开发 |
| 协调与回归 agent | A/B 交错数据、画面与音轨核对、断点及回退结果 | 实验失败也可结项，写出依据 |

## 可复制给新 agent 的首条指令

```text
进入 D:\super_video，阅读 AGENTS.md、docs/optimization/README.md 和 00-validation.md。
用户硬性限制：禁止精简或替换所用超分模型，禁止牺牲超分效果换速度。
保持完整网络、原权重、精度和画质设置。按 00 第 0 节验收，未证明等价就保留原方案。
本轮只接手下方分配的一个方向。先检查工作树，保护已有 P0 修改、用户素材和断点。
用新目录留存参考结果，不改生产默认值，不把未执行实验写成实测。
先完成各手册第一个决策点。如果有继续价值，再实现独立离线候选并做配对测试。
无收益、功能不等价或环境缺失时，完成其余独立步骤，报告原因和可复跑命令。
交付具体文件、原始数据、已运行与跳过测试、结果、风险、回退方式。不要发布。
```

按需要追加下面一条。

- 音频：`执行 03-audio.md，先量化收尾差额，首版只覆盖零偏移单轨 FLAC → AAC，报告真实整任务净节时。`
- 推理：`执行 02-native-trt.md 第 1～3 节，优先验证固定 RGB 的 ORT/TRT 对照。没绑定也完成 A/B。提交纯模型与真实管线之间的剩余预算。`
- CUDA：`读取 02-native-trt.md 及推理报告，先验证是否值得做融合，按 D/E/F 分阶段实现并逐帧对拍。`
- 重复帧：`执行 01-duplicate-frames.md，按不同影片和场景独立统计，不用单个片头推断全片，先算上限再决定是否写 GPU 比较器。`
- 回归：`按 00-validation.md 复核所有正反例。对每一个候选独立验证吞吐、帧序、音轨、断点、取消与回退。`

## 别丢失实验基线

撰写时 HEAD 为 `b1418cd8adc5efa624ecee7f21b98ce45897c080`。**仅拉这个提交会缺少已验证的 P0 和扫描脚本。** 工作树另有用户文件，不要执行全局清理、重置、覆盖或全量暂存。

- 现有 P0 覆盖 `backend/sv/pipeline/gpu_codec.py`、`stream_gpu.py`、`backend/tests/test_gpu_codec.py`、`test_stream_gpu.py` 和 `BENCH.md`。包括限时切段、短产重试、后台预览、显存释放与时间戳修复。核对函数 `_cut_duration`、`_attempt`、`_submit_preview` 及封装参数 `setts`。旧版 30 fps 错误输出不用于同步验收。
- [参数扫描工具](../../backend/scripts/bench_trt_scan.py) 及本交接目录可能尚未纳入版本控制。实测基线为 Builder 3、10 GiB 上限、辅助流自动、Batch 1、FP16、单路。67.25 fps 对照、68.22 fps 的历史实验存在像素差异，已排除。不能把冷构建时的差异当作稳定免费收益。不要覆盖历史缓存。
- [基线生成工具](run_reference.py) 和 [视频校验工具](verify_pair.py) 放在本目录，按相对位置定位仓库。不要单独搬走脚本。实际输入、模型、ffmpeg、虚拟环境和运行库由执行环境提供。

### 同机接手与跨工作区移交

同一工作树直接使用当前文件，**不要应用补丁**。若使用配套 zip，在空目录解压后检查 `MANIFEST.sha256`。压缩包带交接文档、工具、AGENTS.md 快照和 `baseline.patch`，不含片源、依赖、模型、缓存或完整仓库。跨机器请先取得对应仓库。下列指令仅适用于**全新且没有本地变更**的基线检出。若 HEAD 已演进，先人工比较缺失的修改，不要强行套用。

```powershell
# 修改为实际解压目录；工作目录是新检出的仓库根。
$bundle = 'D:\handoff-unpacked'
if ((git rev-parse HEAD) -ne 'b1418cd8adc5efa624ecee7f21b98ce45897c080') { throw '基线不同' }
if (git status --porcelain) { throw '目标工作树不干净' }
foreach ($line in Get-Content -LiteralPath "$bundle/MANIFEST.sha256") {
    $hash,$rel = $line -split '  ',2
    if ((Get-FileHash -LiteralPath (Join-Path $bundle $rel) -Algorithm SHA256).Hash -ne $hash) { throw $rel }
}
git apply --check "$bundle/baseline.patch"
if ($LASTEXITCODE) { throw '补丁不兼容' }
git apply --whitespace=nowarn "$bundle/baseline.patch"
if ($LASTEXITCODE) { throw '补丁应用失败' }
foreach ($item in @('AGENTS.md','backend/scripts/bench_trt_scan.py','docs/optimization')) {
    if (Test-Path -LiteralPath $item) { throw "已有文件，保留并手工比较 $item" }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent (Join-Path $PWD.Path $item)) | Out-Null
    Copy-Item -LiteralPath (Join-Path $bundle $item) -Destination $item -Recurse
}
git status --short
```

恢复后按 00 的预检重新确认硬件、权重和环境。手册中的原始测试数值只描述当时这台机器。
