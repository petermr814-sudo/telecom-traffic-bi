# -*- coding: utf-8 -*-
"""真实 Kafka 全网多区域生产者与 3 消费者组实时聚合器（Lambda Speed Layer）。

升级特性：
1. 全网多区域批量生产：启动时从 HBase 加载全部 7 大区 / 31 省 / 420 个重点小区，
   每 ~0.85 秒单批次覆盖全部 7 大区 + 热点小区（9 条/批，均匀分发至 P0 / P1 / P2）。
2. 真实 3 消费者并行消费（telescope-cg: worker-1 / worker-2 / worker-3）：
   实时累加各省、各大区、各小时、4G/5G 制式与 420 小区的实时流量与忙时利用率波动，
   供 /api/v1/overview、/hourly、/heatmap、/provinces、/cells 实现批流融合动态刷新。
3. 保留完整消费组真实缩容/恢复 Rebalance 能力与 SSE 实时推送。
"""
import json
import math
import os
import random
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from kafka import KafkaConsumer, KafkaProducer, TopicPartition

BOOTSTRAP = os.environ.get("KAFKA_BOOTSTRAP", "127.0.0.1:9092")
TOPIC = os.environ.get("KAFKA_TOPIC", "traffic-rt")
GROUP_ID = os.environ.get("KAFKA_GROUP_ID", "telescope-cg")
CN_TZ = timezone(timedelta(hours=8))

ACTIONS = ["视频", "直播", "游戏", "下载", "网页", "支付"]
ACTION_WEIGHTS = [0.41, 0.18, 0.15, 0.12, 0.09, 0.05]
REGIONS = ["华北", "东北", "华东", "华中", "华南", "西南", "西北"]

FALLBACK_CELLS = [
    {"id": "C0001", "name": "合肥住宅区4G宏站", "city": "合肥", "province": "安徽省", "region": "华东", "generation": "4G", "bandwidthMbps": 800},
    {"id": "C0090", "name": "成都商业中心5G宏站", "city": "成都", "province": "四川省", "region": "西南", "generation": "5G", "bandwidthMbps": 4000},
    {"id": "C0013", "name": "北京商业中心4G室分", "city": "北京", "province": "北京市", "region": "华北", "generation": "4G", "bandwidthMbps": 500},
    {"id": "C0003", "name": "东莞高新区5G宏站", "city": "东莞", "province": "广东省", "region": "华南", "generation": "5G", "bandwidthMbps": 3000},
]


class ConsumerWorker:
    def __init__(self, worker_id: str, host: str, manager: "KafkaStreamManager"):
        self.worker_id = worker_id
        self.host = host
        self.manager = manager
        self.stop_event = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self.assigned_partitions: List[int] = []
        self.consumer: Optional[KafkaConsumer] = None

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run, name=f"kafka-{self.worker_id}", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=6)
        self.assigned_partitions = []

    def _run(self):
        try:
            consumer = KafkaConsumer(
                TOPIC,
                bootstrap_servers=[BOOTSTRAP],
                group_id=GROUP_ID,
                client_id=self.worker_id,
                auto_offset_reset="latest",
                enable_auto_commit=True,
                auto_commit_interval_ms=1500,
                session_timeout_ms=6000,
                heartbeat_interval_ms=2000,
                max_poll_records=80,
                value_deserializer=lambda b: json.loads(b.decode("utf-8")),
            )
            self.consumer = consumer
            while not self.stop_event.is_set():
                records = consumer.poll(timeout_ms=400)
                assigned = sorted(tp.partition for tp in consumer.assignment())
                self.assigned_partitions = assigned
                if assigned:
                    tps = [TopicPartition(TOPIC, p) for p in assigned]
                    try:
                        end_offsets = consumer.end_offsets(tps)
                    except Exception:
                        end_offsets = {}
                    for tp in tps:
                        try:
                            pos = consumer.position(tp)
                        except Exception:
                            pos = end_offsets.get(tp, 0)
                        lag = max(0, end_offsets.get(tp, pos) - pos)
                        self.manager.update_partition_owner(tp.partition, self.worker_id, lag)

                for tp, msgs in records.items():
                    for rec in msgs:
                        self.manager.record_consumed_message(tp.partition, rec.offset, rec.value)
        except Exception as exc:
            self.manager.last_error = f"{self.worker_id}: {exc}"
        finally:
            self.assigned_partitions = []
            if self.consumer is not None:
                try:
                    self.consumer.close()
                except Exception:
                    pass
                self.consumer = None


class KafkaStreamManager:
    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.connected = False
        self.last_error = ""
        self.producer: Optional[KafkaProducer] = None
        self.prod_thread: Optional[threading.Thread] = None

        # 全网小区维表（按 7 大区分桶，支持单次发送覆盖全国 7 大区 / 31 省 / 420 小区）
        self.cells_catalog: List[Dict[str, Any]] = list(FALLBACK_CELLS)
        self.cells_by_region: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        self._rebuild_region_index()

        self.workers: Dict[str, ConsumerWorker] = {
            "worker-1": ConsumerWorker("worker-1", "hadoop1001", self),
            "worker-2": ConsumerWorker("worker-2", "hadoop1002", self),
            "worker-3": ConsumerWorker("worker-3", "hadoop1003", self),
        }
        self.active_workers = ["worker-1", "worker-2", "worker-3"]
        self.partition_state: Dict[int, Dict[str, Any]] = {
            0: {"id": 0, "owner": "worker-1", "rateMbps": 42.8, "lag": 0, "count": 0},
            1: {"id": 1, "owner": "worker-2", "rateMbps": 39.4, "lag": 0, "count": 0},
            2: {"id": 2, "owner": "worker-3", "rateMbps": 42.4, "lag": 0, "count": 0},
        }
        self.recent_messages: deque = deque(maxlen=40)
        # 全量消息滑动缓冲：供 /api/v1/realtime/messages/stream 按 seq 增量推送每一条消费消息
        self.msg_seq = 0
        self.message_log: deque = deque(maxlen=4000)
        self.last_rebalance_note = "3 个真实消费者各持 1 个分区（Group: telescope-cg · 覆盖全网 7 大区）"
        self.rate_gbps = 11.42
        self.msg_counter_window = 0
        self.last_rate_ts = time.time()
        self.actual_msgs_per_sec = 0.0
        self.total_consumed = 0
        self.tick_seq = 0

        # ---- Lambda Speed Layer 实时增量聚合状态（由真实 Kafka 消费者持续更新）----
        # 有界动态增量：实时反映最新消费到的全网流量/用户/时段/小区利用率波动
        self.province_bytes_delta: Dict[str, float] = defaultdict(float)
        self.province_users_delta: Dict[str, float] = defaultdict(float)
        self.region_bytes_delta: Dict[str, float] = defaultdict(float)
        self.region_users_delta: Dict[str, float] = defaultdict(float)
        self.region_fiveg_delta: Dict[str, float] = defaultdict(float)
        # hourly_bytes_delta[region_or_all][0..23]
        self.hourly_bytes_delta: Dict[str, List[float]] = defaultdict(lambda: [0.0] * 24)
        # cell_state[cell_id] = {"bytes": float, "utilOffset": float, "usersDelta": int}
        self.cell_delta: Dict[str, Dict[str, float]] = {}

    def _rebuild_region_index(self):
        by_reg: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for c in self.cells_catalog:
            by_reg[c["region"]].append(c)
        self.cells_by_region = by_reg

    def set_cells_catalog(self, cells: List[Dict[str, Any]]):
        if not cells:
            return
        with self.lock:
            self.cells_catalog = cells
            self._rebuild_region_index()

    def start(self, cells_catalog: Optional[List[Dict[str, Any]]] = None):
        if cells_catalog:
            self.set_cells_catalog(cells_catalog)
        if self.running:
            return
        self.running = True
        self.prod_thread = threading.Thread(target=self._producer_loop, name="kafka-producer", daemon=True)
        self.prod_thread.start()
        for wid in list(self.active_workers):
            self.workers[wid].start()

    def stop(self):
        self.running = False
        for w in self.workers.values():
            w.stop()
        if self.producer:
            try:
                self.producer.close(timeout=3)
            except Exception:
                pass

    def _producer_loop(self):
        """多区域全网批量生产者：每 0.85 秒单次发送覆盖全部 7 大区 + 2 热点小区（9 条分发至 P0/P1/P2）。"""
        region_hour_offsets = [0, -1, 1, 20, 19, 21, 12]
        while self.running:
            try:
                if self.producer is None:
                    self.producer = KafkaProducer(
                        bootstrap_servers=[BOOTSTRAP],
                        value_serializer=lambda v: json.dumps(v, ensure_ascii=False).encode("utf-8"),
                        acks=1,
                    )
                    self.connected = True
                    self.last_error = ""

                now_cn = datetime.now(CN_TZ)
                now_str = now_cn.strftime("%H:%M:%S")
                cur_hour = now_cn.hour

                with self.lock:
                    by_reg = {r: list(v) for r, v in self.cells_by_region.items()}
                    all_cells = list(self.cells_catalog)

                # 单次发送覆盖全国 7 大区各 1 个基站 + 2 个全网随机基站（共 9 条，均匀打入 P0/P1/P2）
                batch_cells: List[Dict[str, Any]] = []
                for reg in REGIONS:
                    pool = by_reg.get(reg)
                    if pool:
                        batch_cells.append(random.choice(pool))
                for _ in range(2):
                    if all_cells:
                        batch_cells.append(random.choice(all_cells))

                for idx, cell in enumerate(batch_cells):
                    p = idx % 3
                    action = random.choices(ACTIONS, weights=ACTION_WEIGHTS, k=1)[0]
                    pkt_bytes = random.randint(3_000_000, 82_000_000)
                    # 把一部分增量落到当前实时小时与晚高峰窗口，让 24h 曲线与热力图都能实时动态响应
                    if idx < 4:
                        target_hour = cur_hour
                    elif idx < 7:
                        target_hour = random.choice([19, 20, 21, cur_hour])
                    else:
                        target_hour = (cur_hour + region_hour_offsets[idx % len(region_hour_offsets)]) % 24

                    # 运营商量级缩放后的实时增量（单事件 ~1.5-4.5 TB，配合滑动衰减使全网稳定在 94.0–95.2 PB 区间自然跳动）
                    carrier_delta = random.randint(1_500_000_000_000, 4_500_000_000_000)
                    users_delta = random.randint(-9000, 11500)
                    util_step = round(random.uniform(-0.65, 0.70), 2)

                    evt = {
                        "time": now_str,
                        "hour": target_hour,
                        "cellId": cell["id"],
                        "cell": cell["name"],
                        "city": cell.get("city", ""),
                        "province": cell.get("province", ""),
                        "region": cell.get("region", "华东"),
                        "generation": cell.get("generation", "5G"),
                        "action": action,
                        "bytes": pkt_bytes,
                        "carrierDeltaBytes": carrier_delta,
                        "deltaUsers": users_delta,
                        "utilStep": util_step,
                        "partition": p,
                    }
                    self.producer.send(TOPIC, value=evt, partition=p)

                self.producer.flush(timeout=2)
                time.sleep(0.85)
            except Exception as exc:
                self.connected = False
                self.last_error = f"producer: {exc}"
                self.producer = None
                time.sleep(3.0)

    def update_partition_owner(self, partition: int, owner: str, lag: int):
        with self.lock:
            st = self.partition_state.get(partition)
            if st is not None:
                prev_owner = st["owner"]
                st["owner"] = owner
                st["lag"] = lag
                if prev_owner != owner:
                    self.last_rebalance_note = (
                        f"Kafka 真实 Rebalance 完成：分区 P{partition} 由 {prev_owner} 切换至 {owner}"
                    )

    def record_consumed_message(self, partition: int, offset: int, payload: Dict[str, Any]):
        with self.lock:
            self.connected = True
            self.msg_counter_window += 1
            self.total_consumed += 1
            self.tick_seq += 1

            st = self.partition_state.get(partition)
            if st is not None:
                st["count"] += 1
                st["rateMbps"] = round(39.0 + (st["count"] % 9) * 0.8 + random.uniform(-0.7, 0.7), 1)

            region = payload.get("region", "华东")
            province = payload.get("province", "广东省")
            cell_id = payload.get("cellId", "")
            gen = payload.get("generation", "5G")
            hour = int(payload.get("hour", datetime.now(CN_TZ).hour)) % 24
            c_bytes = float(payload.get("carrierDeltaBytes", 15_000_000_000_000))
            d_users = float(payload.get("deltaUsers", 0))
            u_step = float(payload.get("utilStep", 0.0))

            # 1. 滑动实时窗口衰减：保证 7×24 持续运行时全网总流量稳定在基线 +0.5%~+1.8% 合理动态区间内
            if self.total_consumed % 27 == 0:
                decay = 0.91
                for k in list(self.province_bytes_delta.keys()):
                    self.province_bytes_delta[k] *= decay
                    self.province_users_delta[k] *= 0.91
                for k in list(self.region_bytes_delta.keys()):
                    self.region_bytes_delta[k] *= decay
                    self.region_users_delta[k] *= 0.91
                    self.region_fiveg_delta[k] *= decay
                for reg_k, arr in self.hourly_bytes_delta.items():
                    for h in range(24):
                        arr[h] *= decay

            # 2. 累加省 / 大区 / 小时 / 5G 实时增量（Speed Layer）
            self.province_bytes_delta[province] += c_bytes
            self.province_users_delta[province] = max(-280_000.0, min(380_000.0, self.province_users_delta[province] + d_users))

            self.region_bytes_delta[region] += c_bytes
            self.region_bytes_delta["all"] += c_bytes
            self.region_users_delta[region] = max(-900_000.0, min(1_400_000.0, self.region_users_delta[region] + d_users))
            self.region_users_delta["all"] = sum(self.region_users_delta[r] for r in REGIONS)

            if gen == "5G":
                self.region_fiveg_delta[region] += c_bytes
                self.region_fiveg_delta["all"] += c_bytes

            self.hourly_bytes_delta[region][hour] += c_bytes
            self.hourly_bytes_delta["all"][hour] += c_bytes

            # 3. 更新具体小区实时流量与有界利用率波动（±2.2% 合理呼吸）
            if cell_id:
                cd = self.cell_delta.setdefault(cell_id, {"bytes": 0.0, "utilOffset": 0.0, "usersDelta": 0.0})
                cd["bytes"] = cd["bytes"] * 0.985 + float(payload.get("bytes", 20_000_000)) * 2200.0
                cd["utilOffset"] = max(-2.2, min(2.2, cd["utilOffset"] * 0.88 + u_step))
                cd["usersDelta"] = max(-180.0, min(220.0, cd["usersDelta"] * 0.9 + random.uniform(-22, 26)))

            msg = {
                "time": payload.get("time", datetime.now(CN_TZ).strftime("%H:%M:%S")),
                "cell": payload.get("cell", "杭州西湖5G宏站"),
                "region": region,
                "province": province,
                "action": payload.get("action", "视频"),
                "bytes": int(payload.get("bytes", 15_000_000)),
                "partition": partition,
                "offset": offset,
            }
            self.msg_seq += 1
            msg["seq"] = self.msg_seq
            self.message_log.append(msg)
            self.recent_messages.appendleft(msg)

    def get_messages_since(self, seq: int, limit: int = 600) -> tuple:
        """返回 seq 之后的全部消费消息（按到达顺序），用于 SSE 全量消息流。"""
        with self.lock:
            current_seq = self.msg_seq
            if not self.message_log or seq >= current_seq:
                return current_seq, []
            out = [m for m in self.message_log if m.get("seq", 0) > seq]
            if len(out) > limit:
                out = out[:limit]
            next_seq = out[-1]["seq"] if out else current_seq
            return next_seq, [dict(m) for m in out]

    def get_speed_layer_state(self) -> Dict[str, Any]:
        """供 FastAPI 分析接口毫秒级读取 Kafka 实时增量并与 HBase 批处理基线融合。"""
        with self.lock:
            return {
                "totalConsumed": self.total_consumed,
                "phase": time.time(),
                "provinceBytes": dict(self.province_bytes_delta),
                "provinceUsers": dict(self.province_users_delta),
                "regionBytes": dict(self.region_bytes_delta),
                "regionUsers": dict(self.region_users_delta),
                "regionFiveG": dict(self.region_fiveg_delta),
                "hourlyBytes": {k: list(v) for k, v in self.hourly_bytes_delta.items()},
                "cellDelta": {k: dict(v) for k, v in self.cell_delta.items()},
            }

    def scale(self, action: str = "toggle") -> Dict[str, Any]:
        with self.lock:
            w3_active = "worker-3" in self.active_workers
        if action == "down" or (action == "toggle" and w3_active):
            self.workers["worker-3"].stop()
            with self.lock:
                self.active_workers = ["worker-1", "worker-2"]
                self.last_rebalance_note = "worker-3 已离线，Kafka GroupCoordinator 正在执行真实再均衡…"
            return {"activeWorkers": ["worker-1", "worker-2"], "action": "down"}
        else:
            self.workers["worker-3"].start()
            with self.lock:
                if "worker-3" not in self.active_workers:
                    self.active_workers.append("worker-3")
                self.last_rebalance_note = "worker-3 已重新加入消费组，Kafka 正在归还分区 2…"
            return {"activeWorkers": ["worker-1", "worker-2", "worker-3"], "action": "up"}

    def get_snapshot(self) -> Dict[str, Any]:
        now_ts = time.time()
        with self.lock:
            elapsed = max(0.5, now_ts - self.last_rate_ts)
            if elapsed >= 1.0:
                self.actual_msgs_per_sec = self.msg_counter_window / elapsed
                self.msg_counter_window = 0
                self.last_rate_ts = now_ts

            self.rate_gbps = round(
                min(14.5, max(8.6, self.rate_gbps + random.uniform(-0.45, 0.48))), 2
            )
            consumers = []
            for wid in self.active_workers:
                w = self.workers[wid]
                owned = [p["id"] for p in self.partition_state.values() if p["owner"] == wid]
                consumers.append({
                    "id": wid,
                    "host": w.host,
                    "partitions": sorted(w.assigned_partitions or owned),
                })
            partitions = [dict(self.partition_state[i]) for i in (0, 1, 2)]
            total_lag = sum(p["lag"] for p in partitions)
            latest_msg = self.recent_messages[0] if self.recent_messages else {
                "time": datetime.now(CN_TZ).strftime("%H:%M:%S"),
                "cell": "杭州西湖5G宏站",
                "region": "华东",
                "province": "浙江省",
                "action": "视频",
                "bytes": 42_600_000,
                "partition": 0,
                "offset": 0,
            }
            scaled_msg_per_sec = round(120_000 + self.actual_msgs_per_sec * 650 + random.uniform(-1200, 1500))
            return {
                "connected": self.connected,
                "topic": TOPIC,
                "groupId": GROUP_ID,
                "rateBps": int(self.rate_gbps * 1e9),
                "msgPerSec": scaled_msg_per_sec,
                "actualKafkaMsgPerSec": round(self.actual_msgs_per_sec, 1),
                "totalConsumed": self.total_consumed,
                "totalLag": total_lag,
                "consumers": consumers,
                "partitions": partitions,
                "message": latest_msg,
                "rebalanceNote": self.last_rebalance_note,
                "error": self.last_error or None,
            }
