# 转写平台最低服务器配置要求

> 状态：**基于 33 生产环境实测**（采集时间 2026-11-19，生产 tag `ad634f1-20261116-02`）。
> 适用：`video-transcribe-platform` 全栈（web / api / moss / postgres / vLLM）。
> 除「华为昇腾」章节外，本文所有资源数字均为实测值，不是按参数量推算的经验值。

## 1. 结论：最低配置

| 部件 | 最低 | 推荐 | 实测依据 |
|---|---|---|---|
| **GPU** | 单卡 **24GB 显存**，算力 ≥ RTX 4090 级别 | RTX 4090 24G / L4 24G | vLLM EngineCore 实测占用 **19,716 MiB** |
| CPU | 8 核 | 16 核 | `run-33.sh` 固定 `--cpus 8`；空载 1.8%，分块转码时爬升 |
| 内存 | **16 GB** | 32 GB | 容器 `--memory 16g`，实测峰值 4.44 GiB |
| 磁盘 | 200 GB SSD | 500 GB NVMe | vLLM 镜像 45 GB + 模型 4.4 GB + 音频 |
| 系统 | Ubuntu 22.04 / 24.04 | 同左 | 镜像基线 `cu129`，驱动需 ≥ 575 |
| 网络 | 千兆内网 | 千兆内网 | 音频经 MinIO 预签名 URL 下载/回传 |
| 共享内存 | `--shm-size 4g` | 4g | vLLM 多进程通信必需，默认 64MB 会崩 |

一句话：**一张 24GB 显卡 + 8 核 16G 内存 + 200GB SSD 就能完整跑起来**，这是当前 81920 上下文 / 66 分钟单次转写配置的下限。

## 2. 实测资源占用明细

采集自 33（4×RTX 4090 24G / Xeon Gold 5318Y 48C / 251GB RAM），转录链路各容器实时占用：

| 容器 | 镜像 | 镜像体积 | 常驻内存 | GPU 占用 |
|---|---|---|---|---|
| `plugin_parser-vllm` | `moss-vllm:cu129-nightly` | **45 GB** | 4.44 GiB | **19,716 MiB**（GPU3 独占） |
| `plugin_parser-moss` | `video-platform-moss` | 12.5 GB | 710 MiB | 2,126 MiB（GPU1，降级路径） |
| `plugin_parser-api` | `video-platform-api` | 1.1 GB | 122 MiB | — |
| `plugin_parser-web` | `video-platform-web` | 216 MB | 56 MiB | — |
| `plugin_parser-postgres` | `postgres:16-alpine` | — | 50 MiB | — |

vLLM 启动参数（`deployment-assets/vllm/run-33.sh`，实际部署在 `/home/jyj/vllm-build/run-33.sh`）：

```
--gpus '"device=3"'  --cpus 8 --memory 16g --shm-size 4g
--gpu-memory-utilization 0.85
--max-model-len 81920
--max-num-seqs 8
--override-generation-config '{"max_new_tokens": 32768}'
-e VLLM_MAX_AUDIO_CLIP_FILESIZE_MB=512
-e VLLM_MAX_AUDIO_DECODE_DURATION_S=14400
```

显存构成（实测）：

| 项 | 占用 |
|---|---|
| 模型权重 | **1.72 GiB**（加载 3.5s，模型目录仅 1.8 GB） |
| KV cache | **110,976 tokens**（81920 上下文下并发 1.35x） |
| CUDA graph + 激活 + 碎片 | 约 5~6 GiB |
| **合计** | **19.7 GiB / 24 GiB**（利用率 0.85） |

模型本身极小（1.8B 级，Qwen3 主干 28 层 + 音频 encoder），**显存几乎全部被 KV cache 和 CUDA graph 吃掉**，这也是为什么不能靠换小模型来降配置。

## 3. 显存 ↔ 单次转写时长

改 `--max-model-len` 与 `max_new_tokens` 即可在低显存卡上跑，代价是单次能处理的会议更短（超阈值自动走分块，质量下降）。

| 上下文 / 输出 | 单次可转写 | 最低显存 | 状态 |
|---|---|---|---|
| 40960 / 16384 | 约 45 分钟 | 16 GB（4080 16G / A4000） | 阶段性实测过，16G 卡未实测 |
| 65536 / 16384 | 约 55 分钟 | 20 GB | 实测过（45min 覆盖 82%） |
| **81920 / 32768** | **约 66 分钟** | **24 GB** | ✅ 当前生产，53min 实测 99.92% 完整 |
| 131072 / 32768 | 约 2 小时 | 32 GB+（5090 / A100 40G） | 模型原生上限，未实测 |

> 12GB 卡（3060 / 4070）不在讨论范围：按 KV 公式只能把上下文压到 16k 左右（约 15 分钟），超过就分块，说话人聚类会碎成十几人。

## 4. 磁盘与容量规划

| 项 | 大小 | 说明 |
|---|---|---|
| vLLM 镜像 | 45 GB | `moss-vllm:cu129-nightly`；可裁剪（去掉未用到的 CUDA 组件，预计能降到 25 GB 上下，未实测） |
| 模型目录 | 4.4 GB | `moss/` 1.8 GB + `summary/` 2.6 GB（Qwen3.5-4B GGUF，纪要模型） |
| 业务镜像 | 约 14 GB | api 1.1 + moss 12.5 + web 0.2 |
| 音频存储 | 约 110 MB / 小时 | 16k 单声道 wav；webm 源文件约 20~30 MB/h |
| 建议磁盘 | **200 GB** 起 | 留出镜像重建、日志、多版本镜像空间 |

⚠️ 音频不会自动清理：设置页的「任务保留天数 30」后端未接线（无任何代码读取），`/data/meetings` 会持续累积，需定期手工清理或补清理任务。

## 5. 并发能力（容易被漏算）

`--max-num-seqs 8` 看起来能并发 8 路，但 KV cache 只有 110,976 tokens：

- **长会议（60~66min）**：单请求吃 ~50k prompt + 32k 输出 → 并发 **1.35x**，实际**同时只能跑 1 路**，第 2 路排队。
- **短音频（≤20min）**：可并发 3~5 路。
- 需要稳定支持 N 路长会议并发 → **N 张 24GB 卡 + N 个 vLLM 实例**（或单实例多卡 TP，但 1.8B 模型 TP 收益很低）。

## 6. 无 GPU 兜底（不推荐，仅应急）

`plugin_parser-moss` 容器是 transformers 直跑路径（`MOSS_DEVICE=cuda`，可切 `cpu`）。CPU fp32 实测约 7~10× 实时：45 分钟音频需 2~5 小时。仅适合验证链路，不用于生产。

## 7. 华为昇腾适配评估

> 本节**未实机验证**，结论基于 vLLM-Ascend 官方支持矩阵与公开实测数据（2026-11）。

**结论：能跑，但不能直接迁移；当前方案与 CUDA/vLLM 深度绑定，换卡等于换一条技术路线。**

三个硬约束：

1. **vLLM-Ascend 官方支持矩阵中 Whisper 类音频编码器模型为 ❌ 不支持**，编码器-解码器架构标注「计划支持」。
2. 本模型走 `--trust-remote-code`，建模代码在模型目录内（`modeling_moss_transcribe_diarize.py`），不在任何验证列表，NPU 算子需自行适配。
3. 模型 `dtype: bfloat16`，而 310P 以 fp16 为主，需转精度并验证质量。

| 路线 | 做法 | 可行性 | 代价 |
|---|---|---|---|
| **A. vLLM-Ascend 替换** | CANN 8.x + torch_npu + 版本严格对齐的 vllm-ascend（当前 vLLM 0.33） | 低 | 自定义建模的 mel/conv/attention 要在 NPU 跑通，1~2 周起且不确定 |
| **B. 走 moss 降级路径** | 现成的 `plugin_parser-moss` 就是 transformers 直跑，`MOSS_DEVICE` 改 `npu` + 装 torch_npu | **中（最快验证）** | 无 PagedAttention，长音频明显变慢；需排查 `.cuda()` 硬编码与 flash-attn 依赖 |
| **C. MindIE / ModelArts** | 华为官方推理引擎 | 中 | 权重转换 + 配置体系重做，自定义音频模型未必支持，适合正式生产 |

硬件侧：Atlas 300I Duo（310P，96GB LPDDR4X，408 GB/s，150W）显存绰绰有余，但带宽仅 4090 的 40%；910B（Atlas 800I A2）算子支持好得多，价格也高。**落地前必须先做 PoC**：路线 B 跑一段 30min 音频，比对字数、耗时与说话人数量。

## 8. 部署验收清单

| 检查项 | 期望 |
|---|---|
| `nvidia-smi` 显存占用 | 15~20 GB（单实例） |
| `docker logs plugin_parser-vllm \| grep "KV cache size"` | 110,976 tokens 左右、并发 ≥1.35x |
| 启动耗时 | 约 100 s（模型加载 3.5 s，其余是编译/graph capture） |
| 转录 53min 音频 | 200 / 约 215 s / 15000+ 字 / 末段覆盖 >99% |
| `GET /v1/models` | 返回 `moss-transcribe` |

## 9. 未验证 / 风险项

- **16 GB 卡跑 40960 上下文**：按 KV 公式推算可行，但未实机验证，CUDA graph 开销可能挤爆。
- **昇腾全路线**：无实机数据，路线 A/B/C 均需 PoC。
- **超 66 分钟音频**：仍走分块（约 4 小时为实际长度上限），瓶颈是质量（说话人聚类碎片化），不是时间。
- **输出被静默夹断**：尚无完整度守卫，`fallback_end_ms` 会把末段补到音频总长，表面完整。建议以「原始输出末时间戳 / 音频时长 < 0.95」判降级。
