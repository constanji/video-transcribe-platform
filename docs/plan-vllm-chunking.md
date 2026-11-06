# vLLM 转录池迭代计划：分块 + 健康监控 + 热词 + 服务化

> 2026-11-03 · 状态：待确认
> 范围：前次评审的迭代点 1/2/3/4/5（6 纪要走池搁置——摘要将由 Agent 平台侧承接）

## 0. 背景与现状

- 33 生产 vLLM 池（GPU3 24GB，`--max-model-len 65536`、`--gpu-memory-utilization 0.90`、`max-num-seqs 8`）。
- 44min 会议音频（2637.9s → ~35k token）53s 转完，但整段直塞：
  - 上下文上限 ≈ 80min 音频，更长的会直接被拒；
  - 一条长任务即可把 KV 余量挤没，多任务并发实际不可用；
  - 显存贴着 0.90 跑，无安全余量。
- 关键代码：`apps/api/main.py` `_run_vllm_transcription()`（约 L2308）单次同步 HTTP 提交整段 wav；
  `_segments_from_moss_text()`（L2216）解析 `[ts][Sxx]text` 内联标注；`probe_vllm()/ensure_asr_available()`（L1806-1830）
  已有探活与 auto 回退。

## 1.（P0）分块转写 `_run_vllm_transcription`

### 1.1 切分
- 16k wav 用 `wave` 模块按帧切（无重编码、纯字节拼接，秒级完成）：
  - 块长默认 **10 分钟**（`vllm_chunk_minutes` 可配，settings + env）
  - 重叠默认 **20s**（`vllm_chunk_overlap_seconds`）
  - 切点对齐静音：在目标切点 ±10s 窗口内按能量找最低振幅帧（纯 Python，wave 帧遍历足够快）
- 切完得 N 块临时文件，任务日志记录「已切分为 N 块」。

### 1.2 并行提交
- `ThreadPoolExecutor(max_workers=vllm_chunk_concurrency 默认 4)`，每块一次 `/v1/audio/transcriptions` 调用。
- 超时按块时长 ×2（不再是整段 ×2），下限 300s。
- 进度映射：0.3 起按完成块数线性推进到 0.68；每块完成写一条 job log。
- 取消语义：每块提交前查 job 状态，已取消则中止剩余块并清理。
- 单块失败重试 1 次；重试仍失败 → 整任务失败（错误信息带块序号），不做半截结果。

### 1.3 时间戳偏移与重叠去重
- 块 i 的全局偏移 = `i × (chunk_len - overlap)`；段 start/end 加偏移。
- 去重只在相邻块的重叠区做：后块起始 20s 内与前块末尾 20s 内，时间戳相近（±1.5s）且文本相似度高
  （`difflib.SequenceMatcher` ≥ 0.8）的段丢弃后块版本。

### 1.4 跨块说话人对齐（简单版先行）
- 每块说话人标号是块内的（S01..Sn）。用重叠区做映射：对每对（前块全局说话人 → 后块块内说话人）
  在重叠区算文本相似度得分，贪心一对一匹配。
- 匹配上的沿用全局标号；匹配不上的新说话人分配递增的全局新标号。
- 对齐结果在 job log 里记一行映射表（如 `chunk2: S01→A, S02→B(新)`），便于排查。
- 已知局限：重叠区太短或纯静音时映射可能失准 → 标号漂移。先上简单版，生产观察后再决定是否上 embedding 聚类。

### 1.5 验证
- 单元级：切分函数（静音对齐、偏移计算、重叠去重、说话人映射）纯函数直测。
- 集成：33 生产分别跑 ~10min / 44min / 80min / 120min 音频各一次（**设计目标：120min 会议**）：
  - 80min/120min 此前会被 65536 上限拒绝，分块后应成功；
  - 44min 分块 vs 之前整段结果的段数/说话人数对比（数量级一致即认为可接受）；
  - 记录墙钟耗时对比（预期 120min ≈ 12 块 ÷ 4 并发 + 提取 ≈ 1 分钟出头）。
- 上限保护：块数 > 24（即 >4h）时任务失败并提示时长上限，防御异常输入刷爆临时盘。

## 2.（P0，随 1 一起）显存参数回安全值

分块后单块 ≈ 10min ≈ 8k token，`run-33.sh` 调整：
- `--max-model-len 65536 → 32768`（仍留一倍余量，允许 `vllm_chunk_minutes` 调大到 20）
- `--gpu-memory-utilization 0.90 → 0.85`
- `VLLM_MAX_AUDIO_CLIP_FILESIZE_MB=512 / VLLM_MAX_AUDIO_DECODE_DURATION_S=14400` 保留（防御外部直传）

## 3.（P1）池健康监控（主动探活）

现状：auto 回退只在提交时被动触发，长音频要等 ffmpeg 提取完才发现池挂了。
- 新增后台轻量探活：`asyncio` 任务每 60s `probe_vllm()` 一次（2.5s 超时），结果缓存在进程内
  （`{reachable, last_ok_at, last_fail_at, fail_streak}`）。
- `ensure_asr_available` 与 `_run_transcription` 改读缓存（提交前 0 探测开销）；连续 3 次失败标记池离线，
  auto 直接走 moss 并在 job log 提示「转录池离线，已走本机慢速道」。
- `/api/system/health` 增加池状态字段；前端会议页的 `moss_ready` 提示逻辑顺带覆盖池状态。
- 探活不写库，进程重启即重置。

## 4.（P1，调研先行）热词支持

- 现状：`_run_vllm_transcription` 遇热词直接忽略 + warning。
- 调研项：vLLM `/v1/audio/transcriptions` 对 MOSS-Transcribe 是否支持 extra body（如 prompt/bias 词表）；
  看 vLLM 0.32.0 `speech_to_text` 端点源码 + 模型 README。
- 可行 → 热词拼进请求参数，加 A/B 对比（热词命中计数字段）；
  不可行 → 维持现状，但把 warning 文案改为「转录池暂不支持热词，如需热词请切换 moss 后端」，并把该提示带上 UI。
- 时间盒：调研半天，不可行即止。

## 5.（P1）vLLM 池服务化

现状：裸 `docker run`（run-33.sh），--restart 兜底，参数散在脚本里。
- `deploy.env` 增加 `VLLM_GPU_DEVICE=3`、`VLLM_HTTP_PORT=18110`、`VLLM_IMAGE=moss-vllm:stable032`、
  `VLLM_MODEL_DIR=/home/goodeep/jzj/models/moss/...`；
- 新增 `deployment-assets/server/vllm-pool.sh`（读 deploy.env → 渲染 docker run 参数），run-33.sh 保留为薄封装；
- compose **不**纳管 vLLM（避免 `docker compose up -d` 误重启 GPU 引擎 + 引擎启动慢拖累发布验证），仅脚本化统一入口；
- `release.sh` 不动；提供 `vllm-pool.sh status|restart|logs` 子命令。

## 6. 交付顺序

1. 分块 + 显存回调（同一分支，一起验证）→ 33 生产 release
2. 健康监控 → 同一 release
3. 热词调研（半天时间盒）→ 可行则实现
4. 池服务化脚本 → 33 落地 + 文档更新（deployment-assets/README）

## 7. 风险与边界

- 说话人对齐简单版在多人快速插话场景可能漂移（标记为已知局限，观察后升级）。
- 分块并行 4 路 × 8k token，KV 占用 ≈ 单条 44min 整段的量级，0.85 显存下安全。
- `wave` 切分仅适用本次 16k wav 中间产物（均为 PCM 单声道），不处理压缩格式——输入统一先过 ffmpeg，边界可控。
- 热词若 vLLM 端点不支持则不硬造（不走 prompt 注入 hack，避免污染转录质量）。
- 时长设计目标 120min：上传侧真实约束是「压缩格式源文件 ≤ 500MB」，wav 直传 4h 会超（代码无时长校验，靠块数 > 24 的任务级保护兜底）。
