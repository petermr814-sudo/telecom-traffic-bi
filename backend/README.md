# TeleScope 分布式后端与数据链路（Hadoop + ZooKeeper + HBase + Kafka + FastAPI）

本目录为《分布式系统原理与实践》大作业「电信运营商用户流量分析（TeleScope 平台）」的完整后端实现，部署于 Ubuntu 24.04 节点（`hadoop1001`），与 `web/` 前端通过 [接口契约-v1.md](../docs/接口契约-v1.md) 完全解耦对接。

## 目录结构

```text
backend/
├─ mapreduce/
│  ├─ TrafficHourlyAgg.java      # JOB-2311: 24h 流量趋势与 7×24 热力图聚合
│  ├─ ProvinceTrafficRank.java   # JOB-2310: 31 省 / 7 大区多窗口流量排行
│  ├─ CellUtilizationAgg.java    # JOB-2309: 420 重点小区忙时利用率与拥塞诊断
│  ├─ FiveGShareDaily.java       # JOB-2308: 每日分区域 4G/5G 分流比统计
│  └─ UserFlowProfile.java       # JOB-2306: DWD 层分区域分业务流量画像（支持重跑）
├─ scripts/
│  ├─ gen_ods_cdr.py             # 生成 30 天 ODS 原始话单 CSV（570,240 行，60 文件）
│  ├─ run_all_jobs.sh            # 编译 JAR → 上传 HDFS → 提交 5 个 YARN MapReduce → 装载 HBase → 导出 Quick BI
│  ├─ load_hbase.py              # 从 HDFS 读取 MapReduce 结果装载至 HBase（telco:* 9 张表）
│  └─ export_quickbi.py          # 从 HBase 导出 Quick BI 标准 CSV 与 MySQL DDL
├─ bi_export/                    # Quick BI 标准导出数据（5 份分析 CSV + MySQL 建表 DDL）
└─ api/
   ├─ app.py                     # FastAPI Lambda 批流融合 REST (/api/v1/*) + SSE + POST 持久化
   ├─ hbase_store.py             # HBase REST 客户端（端口 8085）
   ├─ cluster_monitor.py         # 实时探测 HDFS / YARN / ZooKeeper / HBase / Kafka 状态
   ├─ kafka_stream.py            # Kafka 全网 7 大区多区域批量生产者 + 3 消费者组（telescope-cg）再均衡
   └─ requirements.txt
```

## 前端联调方式

在 `web/.env.local` 中配置：

```bash
VITE_DATA_MODE=api
VITE_API_BASE=http://<server-ip>:<api-port>
```

若仅通过内网端口部署，也可使用 SSH 本地端口转发映射 `8080`：

```bash
ssh -N -L 8080:127.0.0.1:8080 -p <ssh-port> root@<server-ip>
```

随后在 `web/` 目录执行 `pnpm dev`，访问 `http://127.0.0.1:5178`，右上角信息栏「数据模式」将显示 **真实接口**，分析看板默认每 1 秒静默动态刷新。
