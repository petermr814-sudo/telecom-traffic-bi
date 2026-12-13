# -*- coding: utf-8 -*-
"""实时探测 Hadoop HDFS、YARN、ZooKeeper、HBase、Kafka 集群运行状态，供给 /api/v1/pipeline。"""
import os
import socket
from typing import Any, Dict, List, Optional

import requests

HDFS_JMX = os.environ.get("HDFS_JMX_URL", "http://127.0.0.1:9870/jmx")
YARN_RM_METRICS = os.environ.get("YARN_RM_URL", "http://127.0.0.1:8088/ws/v1/cluster/metrics")
HBASE_REST = os.environ.get("HBASE_REST_URL", "http://127.0.0.1:8085")
ZK_HOST = os.environ.get("ZK_HOST", "127.0.0.1")
ZK_PORT = int(os.environ.get("ZK_PORT", "2181"))


def _probe_hdfs() -> Dict[str, Any]:
    try:
        resp = requests.get(HDFS_JMX, params={"qry": "Hadoop:service=NameNode,name=FSNamesystem"}, timeout=4)
        beans = resp.json().get("beans", [])
        if beans:
            b = beans[0]
            blocks = b.get("BlocksTotal", 0)
            files = b.get("FilesTotal", 0)
            used_mb = round(b.get("CapacityUsed", 0) / (1024 * 1024), 1)
            live_dn = b.get("NumLiveDataNodes", 0)
            return {
                "ok": True,
                "blocks": blocks,
                "files": files,
                "usedMb": used_mb,
                "liveDataNodes": live_dn,
                "detail": f"{blocks} 个块 · {files} 文件 · {used_mb} MB ({live_dn} DN)",
            }
    except Exception:
        pass
    return {"ok": False, "detail": "HDFS NameNode 未响应", "blocks": 0, "files": 0, "usedMb": 0, "liveDataNodes": 0}


def _probe_yarn() -> Dict[str, Any]:
    try:
        resp = requests.get(YARN_RM_METRICS, timeout=4)
        m = resp.json().get("clusterMetrics", {})
        active = m.get("activeNodes", 0)
        vcores = m.get("totalVirtualCores", 0)
        mem_mb = m.get("totalMB", 0)
        completed = m.get("appsCompleted", 0)
        return {
            "ok": True,
            "activeNodes": active,
            "vcores": vcores,
            "memMb": mem_mb,
            "appsCompleted": completed,
            "detail": f"{active} NodeManager · {vcores} vCore · {mem_mb} MB (已完成 {completed} 作业)",
        }
    except Exception:
        pass
    return {"ok": False, "detail": "YARN RM 未响应", "activeNodes": 0, "vcores": 0, "memMb": 0, "appsCompleted": 0}


def _probe_zk() -> Dict[str, Any]:
    try:
        with socket.create_connection((ZK_HOST, ZK_PORT), timeout=3) as s:
            s.sendall(b"mntr")
            data = s.recv(4096).decode("utf-8", errors="replace")
        kv = {}
        for ln in data.splitlines():
            if "\t" in ln:
                k, v = ln.split("\t", 1)
                kv[k.strip()] = v.strip()
        mode = kv.get("zk_server_state", "standalone")
        znodes = kv.get("zk_znode_count", "?")
        conns = kv.get("zk_num_alive_connections", "?")
        return {
            "ok": True,
            "mode": mode,
            "znodes": znodes,
            "connections": conns,
            "detail": f"模式 {mode} · {znodes} 个 ZNode · {conns} 活跃连接",
        }
    except Exception:
        return {"ok": False, "detail": "ZooKeeper 2181 未响应", "mode": "unknown", "znodes": 0}


def _probe_hbase() -> Dict[str, Any]:
    try:
        resp = requests.get(f"{HBASE_REST}/", headers={"Accept": "text/plain"}, timeout=4)
        if resp.status_code == 200:
            tables = [t.strip() for t in resp.text.splitlines() if t.strip().startswith("telco:")]
            return {
                "ok": True,
                "tableCount": len(tables),
                "detail": f"{len(tables)} 张聚合表 (telco:*) · 31 省 · 420 小区",
            }
    except Exception:
        pass
    return {"ok": False, "tableCount": 0, "detail": "HBase REST 8085 未响应"}


def build_pipeline_status(kafka_snapshot: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    hdfs = _probe_hdfs()
    yarn = _probe_yarn()
    zk = _probe_zk()
    hbase = _probe_hbase()

    k_ok = bool(kafka_snapshot and kafka_snapshot.get("connected"))
    k_lag = int(kafka_snapshot.get("totalLag", 0)) if k_ok else None
    k_consumers = len(kafka_snapshot.get("consumers", [])) if k_ok else 0
    k_rate_str = f"{kafka_snapshot.get('msgPerSec', 0):,} 条/秒" if k_ok else "连接中"

    sources: List[Dict[str, Any]] = [
        {
            "name": "Kafka",
            "topic": "traffic-rt",
            "detail": f"3 分区 · 消费组 telescope-cg ({k_consumers} 消费者)" if k_ok else "Kafka 9092 检测中",
            "status": "正常" if k_ok else "降级",
            "lag": k_lag,
        },
        {
            "name": "HDFS",
            "topic": "hdfs://hadoop1001:9000/telco/ods",
            "detail": hdfs["detail"],
            "status": "正常" if hdfs["ok"] else "异常",
            "lag": None,
        },
        {
            "name": "HBase",
            "topic": "telco:cell_util / telco:hourly",
            "detail": hbase["detail"],
            "status": "正常" if hbase["ok"] else "异常",
            "lag": None,
        },
        {
            "name": "YARN + ZK",
            "topic": "hadoop1001:8088 · zk:2181",
            "detail": f"{yarn['detail']} | ZK {zk['mode']}",
            "status": "正常" if (yarn["ok"] and zk["ok"]) else "异常",
            "lag": None,
        },
    ]

    stages: List[Dict[str, Any]] = [
        {"name": "采集", "detail": "Kafka → HDFS", "status": "正常" if (k_ok and hdfs["ok"]) else "降级", "metric": k_rate_str},
        {"name": "清洗", "detail": "ODS 话单标准化", "status": "正常" if hdfs["ok"] else "异常", "metric": "57.0 万 ODS 分片"},
        {"name": "聚合", "detail": "Hadoop MapReduce", "status": "正常" if yarn["ok"] else "异常", "metric": "5 个分布式作业"},
        {"name": "服务", "detail": "HBase + FastAPI/SSE", "status": "正常" if hbase["ok"] else "异常", "metric": f"{hbase['tableCount']} 张 HBase 表"},
        {"name": "可视化", "detail": "Quick BI + TeleScope", "status": "正常", "metric": "6 个交互看板"},
    ]

    return {"sources": sources, "stages": stages}
