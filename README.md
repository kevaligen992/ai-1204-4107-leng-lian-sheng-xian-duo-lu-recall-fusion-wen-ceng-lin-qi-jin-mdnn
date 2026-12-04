> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# coldchain_recall_mesh

生鲜冷链多路召回秩融合、温层履约网格拦截与临期禁售联动引擎（纯 Python 3.11 标准库实现，零第三方依赖）。

## 核心能力

面向社区冷链生鲜实时搜索与推荐召回场景，将多路候选流（BM25 文本、协同过滤、热门榜单）与前置仓温层履约库存、批次保质期及冷媒车厢运力联动，输出经多级安全门禁裁决后的可履约生鲜召回集：

1. **点时刻生鲜查询编码（M1 `fresh_query_encoder`）**：提取冷冻/冷藏/常温意图及克重/计数规格，仅使用 `indexed_at <= as_of_ts` 的历史语料计算平滑 IDF，防止未来词频泄漏。
2. **多路异构校准与 RRF 秩融合（M2 `multi_channel_fusion`）**：对异构通道分数执行通道内确定性排序与 Log-Sum-Exp 稳定化概率校准，再用 RRF 融合，抵御 ±420 极端 logit 溢出与量纲支配。
3. **温层网格校验与冲突仲裁（M3 `temp_zone_validator`）**：基于三温层兼容矩阵、在途时效与显式优先级晶格裁决多条冲突温控规则。
4. **半开保质期与临期禁售门禁（M4 `expiry_embargo_gate`）**：基于 SQLite WAL 持久化批次禁售指令，严格按 `[mfg_ts, exp_ts)` 半开区间与温层临期缓冲带执行拦截。
5. **前置仓冷链槽位与运力过滤（M5 `depot_capacity_filter`）**：按 `(depot_id, temp_zone, policy_hash, state_version)` 维护容量评估缓存，策略或槽位变化时自动失效。
6. **履约感知重排与退化指标保护（M6 `fulfillment_rank_bridge`）**：融合相关性、鲜度裕度、温层安全与仓容余量重排，并对空候选及全拦截场景提供安全有限指标。
7. **跨阶段漏斗折损归因台账（M7 `recall_drop_ledger`）**：将 M3/M4/M5 拦截原因码、禁售版本校验和与策略哈希统一写入 SQLite WAL，便于线上审计追踪。

## 本地快速验证

运行完整单元测试与端到端集成测试：

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

运行命令行演示（输出结构化 JSON）：

```bash
PYTHONPATH=src python3 -m coldchain_recall_mesh.cli demo
PYTHONPATH=src python3 -m coldchain_recall_mesh.cli degraded
```

启动标准库 HTTP API 服务（默认容器映射宿主机 `18207 -> 8000`）：

```bash
PYTHONPATH=src python3 -m coldchain_recall_mesh.api --host 127.0.0.1 --port 18207
```

## 容器部署

```bash
docker compose up --build
```

启动后访问 `http://127.0.0.1:18207/healthz` 与 `http://127.0.0.1:18207/routes` 查看服务状态与接口目录。详细契约见 [docs/SPEC.md](docs/SPEC.md)，模块架构与陷阱登记见 [docs/DEPTH.md](docs/DEPTH.md)。
