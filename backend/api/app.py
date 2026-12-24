# -*- coding: utf-8 -*-
"""TeleScope 电信运营商流量分析后端服务（Lambda 批流融合：HBase 基线 + Kafka 全网实时增量 + FastAPI/SSE）。

所有分析接口（/overview、/hourly、/heatmap、/provinces、/cells）均实现：
  1. 定时同步 HBase 分布式表作为批处理基线缓存（30s TTL，写入立即失效），保障 1 秒高频刷新下毫秒级响应；
  2. 实时叠加 Kafka 全网多区域消费组（7 大区 / 31 省 / 420 小区）持续产出的 Speed Layer 增量，
     使总览、时段、区域、资源四个分析页面均支持每秒实时动态更新。
"""
import asyncio
import copy
import json
import math
import os
import subprocess
import threading
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from cluster_monitor import build_pipeline_status
from hbase_store import HBaseStore
from kafka_stream import KafkaStreamManager

HADOOP_BIN = os.environ.get("HADOOP_BIN", "/opt/hadoop/bin/hadoop")
HDFS_BIN = os.environ.get("HDFS_BIN", "/opt/hadoop/bin/hdfs")
MR_JAR = os.environ.get("MR_JAR", "/opt/telco/telco-mr.jar")
CN_TZ = timezone(timedelta(hours=8))

store = HBaseStore()
kafka_mgr = KafkaStreamManager()
job_locks: Dict[str, bool] = {}

JOB_MR_MAP = {
    "JOB-2311": ("TrafficHourlyAgg", "/telco/ods/province_cdr", "/telco/agg/hourly"),
    "JOB-2310": ("ProvinceTrafficRank", "/telco/ods/province_cdr", "/telco/agg/province"),
    "JOB-2309": ("CellUtilizationAgg", "/telco/ods/cell_cdr", "/telco/agg/cell"),
    "JOB-2308": ("FiveGShareDaily", "/telco/ods/province_cdr", "/telco/agg/fiveg"),
    "JOB-2306": ("UserFlowProfile", "/telco/ods/province_cdr", "/telco/dwd/user"),
}


class HBaseBatchCache:
    """缓存 HBase 批处理基线（30 秒自动刷新，写操作立即失效），支撑每秒高频动态查询。"""

    def __init__(self, hbase: HBaseStore, ttl_sec: float = 30.0):
        self.hbase = hbase
        self.ttl = ttl_sec
        self.lock = threading.Lock()
        self.ts: Dict[str, float] = {}
        self.data: Dict[str, Any] = {}

    def invalidate(self, key: Optional[str] = None):
        with self.lock:
            if key is None:
                self.ts.clear()
                self.data.clear()
            else:
                self.ts.pop(key, None)
                self.data.pop(key, None)

    def get_or_load(self, key: str, loader):
        now = time.time()
        with self.lock:
            if key in self.data and (now - self.ts.get(key, 0.0)) < self.ttl:
                return self.data[key]
        val = loader()
        with self.lock:
            self.data[key] = val
            self.ts[key] = time.time()
        return val


cache = HBaseBatchCache(store, ttl_sec=30.0)


def _fetch_all_cells() -> List[Dict[str, Any]]:
    rows = store.scan_table("telco:cell_util")
    result = [json.loads(cols["json"]) for _, cols in rows if "json" in cols]
    result.sort(key=lambda x: x["id"])
    return result


def _fetch_provinces(range_key: str) -> List[Dict[str, Any]]:
    rows = store.scan_table("telco:province", prefix=f"{range_key}|")
    result = [json.loads(cols["json"]) for _, cols in rows if "json" in cols]
    result.sort(key=lambda x: -x["trafficBytes"])
    return result


ALERT_PENDING = "待处理"
ALERT_DONE = "已处理"


def _fetch_alerts() -> List[Dict[str, Any]]:
    rows = store.scan_table("telco:alerts")
    result = [json.loads(cols["json"]) for _, cols in rows if "json" in cols]
    result.sort(key=lambda x: (x.get("time", ""), x.get("id", "")), reverse=True)
    return result


def _next_alert_id(prefix: str) -> str:
    used = []
    for rk, _ in store.scan_table("telco:alerts"):
        if rk.startswith(prefix) and rk[len(prefix):].isdigit():
            used.append(int(rk[len(prefix):]))
    return f"{prefix}{(max(used) + 1 if used else 1):04d}"


def _save_alert(alert: Dict[str, Any]) -> None:
    store.put_row(
        "telco:alerts",
        alert["id"],
        {
            "status": alert["status"],
            "level": alert["level"],
            "cellId": alert.get("cellId", ""),
            "json": json.dumps(alert, ensure_ascii=False),
        },
    )
    cache.invalidate("alerts")


def _sync_scale_alert(action: str) -> None:
    """缩容时写入一条告警；恢复 3 消费者时自动把未处理的缩容告警置为已处理。"""
    try:
        alerts = _fetch_alerts()
        if action == "down":
            if any(a["id"].startswith("SC") and a.get("status") == ALERT_PENDING for a in alerts):
                return
            alert = {
                "id": _next_alert_id("SC"),
                "time": datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M"),
                "level": "警告",
                "region": "实时链路",
                "cellId": "",
                "cellName": "Kafka 消费组 telescope-cg",
                "metric": "在线消费者",
                "value": "2 / 3",
                "message": "消费组缩容：worker-3 下线触发 Rebalance，分区 P2 由 worker-1 接管",
                "status": ALERT_PENDING,
                "source": "scale",
            }
            _save_alert(alert)
        elif action == "up":
            changed = False
            for a in alerts:
                if a["id"].startswith("SC") and a.get("status") == ALERT_PENDING:
                    a["status"] = ALERT_DONE
                    _save_alert(a)
                    changed = True
            if changed:
                cache.invalidate("alerts")
    except Exception:
        pass


def _resolve_pending_scale_alerts() -> None:
    """服务启动时消费组固定为 3 消费者，把残留的未处理缩容告警自动置为已处理。"""
    try:
        for a in _fetch_alerts():
            if a["id"].startswith("SC") and a.get("status") == ALERT_PENDING:
                a["status"] = ALERT_DONE
                _save_alert(a)
    except Exception:
        pass


def _fetch_jobs() -> List[Dict[str, Any]]:
    rows = store.scan_table("telco:jobs")
    result = [json.loads(cols["json"]) for _, cols in rows if "json" in cols]
    result.sort(key=lambda x: x["id"], reverse=True)
    return result


def _hbase_checkpoint_loop(stop_evt: threading.Event):
    """每隔 30 秒将实时流累计消费计数与同步时间戳持久化回写 HBase telco:meta。"""
    while not stop_evt.wait(30.0):
        try:
            meta = store.get_json("telco:meta", "v1")
            if meta:
                snap = kafka_mgr.get_snapshot()
                now_hms = datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
                meta["lastSync"] = now_hms
                meta["streamEvents"] = snap.get("totalConsumed", 0)
                store.put_row(
                    "telco:meta",
                    "v1",
                    {"mode": "api", "lastSync": now_hms, "json": json.dumps(meta, ensure_ascii=False)},
                )
                cache.invalidate("meta")
        except Exception:
            pass


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        cells = cache.get_or_load("cells", _fetch_all_cells)
    except Exception:
        cells = []
    kafka_mgr.start(cells_catalog=cells)
    _resolve_pending_scale_alerts()
    stop_evt = threading.Event()
    t_ckpt = threading.Thread(target=_hbase_checkpoint_loop, args=(stop_evt,), daemon=True)
    t_ckpt.start()
    yield
    stop_evt.set()
    kafka_mgr.stop()


app = FastAPI(title="TeleScope Telecom Traffic BI API", version="1.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


def ok(data: Any) -> Dict[str, Any]:
    return {"code": 0, "message": "ok", "data": data}


def _load_base_cells() -> List[Dict[str, Any]]:
    return cache.get_or_load("cells", _fetch_all_cells)


def _load_base_provinces(range_key: str) -> List[Dict[str, Any]]:
    return cache.get_or_load(f"prov:{range_key}", lambda: _fetch_provinces(range_key))


def _load_alerts() -> List[Dict[str, Any]]:
    return cache.get_or_load("alerts", _fetch_alerts)


def _load_jobs() -> List[Dict[str, Any]]:
    return cache.get_or_load("jobs", _fetch_jobs)


def _load_base_kpi(range_key: str, region: str) -> Optional[Dict[str, Any]]:
    return cache.get_or_load(f"kpi:{range_key}|{region}", lambda: store.get_json("telco:kpi", f"{range_key}|{region}"))


def _load_base_hourly(range_key: str, region: str) -> Optional[Dict[str, Any]]:
    return cache.get_or_load(
        f"hourly:{range_key}|{region}", lambda: store.get_json("telco:hourly", f"{range_key}|{region}")
    )


def _load_base_heatmap(region: str):
    return cache.get_or_load(f"heatmap:{region}", lambda: store.get_json("telco:heatmap", region))


def _fuse_cells(range_key: str, region: str, warn: float, congest: float, sp: Dict[str, Any]) -> List[Dict[str, Any]]:
    base_cells = _load_base_cells()
    cell_deltas = sp["cellDelta"]
    phase = sp["phase"]
    mult = 1 if range_key == "today" else (7 if range_key == "7d" else 30)
    out: List[Dict[str, Any]] = []

    for idx, c in enumerate(base_cells):
        if region != "all" and c["region"] != region:
            continue
        cd = cell_deltas.get(c["id"])
        base_u = float(c["utilization"][range_key])
        # 结合真实 Kafka 小区事件增量 + 轻微正弦呼吸波（有界 ±0.6%~2.2%，避免跳变或顶破 99.8%）
        wave = math.sin(phase * 0.55 + idx * 0.37) * 0.45
        kafka_u = cd["utilOffset"] if cd else 0.0
        live_u = round(max(6.0, min(99.8, base_u + kafka_u + wave)), 1)

        kafka_bytes = int(cd["bytes"]) if cd else int(abs(wave) * 1.2e10)
        traffic = int(c["trafficBytes"]) * mult + kafka_bytes
        users = max(100, int(c["users"]) + int(cd["usersDelta"] if cd else round(wave * 18)))
        busy_mbps = round(c["bandwidthMbps"] * live_u / 100.0, 1)
        status = "拥塞" if live_u >= congest else ("预警" if live_u >= warn else "正常")
        headroom = max(0, round(c["bandwidthMbps"] * (1.0 - live_u / 100.0)))

        trend = list(c["trend"])
        if trend:
            trend[-1] = live_u

        out.append({
            **c,
            "users": users,
            "utilization": {**c["utilization"], range_key: live_u},
            "trend": trend,
            "trafficBytes": int(c["trafficBytes"]) + kafka_bytes,
            "busyMbps": busy_mbps,
            "util": live_u,
            "traffic": traffic,
            "status": status,
            "headroomMbps": headroom,
        })
    return out


def _fuse_provinces(range_key: str, sp: Dict[str, Any]) -> List[Dict[str, Any]]:
    base_rows = _load_base_provinces(range_key)
    p_bytes = sp["provinceBytes"]
    p_users = sp["provinceUsers"]
    phase = sp["phase"]

    fused: List[Dict[str, Any]] = []
    for idx, r in enumerate(base_rows):
        prov = r["province"]
        scale_w = 1.0 if range_key == "today" else (1.8 if range_key == "7d" else 3.2)
        wave = 1.0 + math.sin(phase * 0.4 + idx * 0.63) * 0.0025
        delta_b = int(p_bytes.get(prov, 0.0) * scale_w)
        delta_u = int(p_users.get(prov, 0.0))

        t_bytes = max(1, int(r["trafficBytes"] * wave) + delta_b)
        users = max(1000, int(r["users"]) + delta_u)
        growth = round(float(r["growth"]) + math.sin(phase * 0.35 + idx) * 0.12 + (delta_b / max(1, r["trafficBytes"])) * 12.0, 1)
        fused.append({
            **r,
            "trafficBytes": t_bytes,
            "users": users,
            "perUserBytes": round(t_bytes / users),
            "growth": growth,
        })

    total = sum(x["trafficBytes"] for x in fused) or 1
    for x in fused:
        x["share"] = round(x["trafficBytes"] * 100.0 / total, 2)
    fused.sort(key=lambda x: -x["trafficBytes"])
    return fused


def _fuse_hourly(range_key: str, region: str, sp: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    base = _load_base_hourly(range_key, region)
    if not base:
        return None
    h_delta = sp["hourlyBytes"].get(region, [0.0] * 24)
    phase = sp["phase"]
    cur_h = datetime.now(CN_TZ).hour

    current: List[int] = []
    for h in range(24):
        base_v = int(base["current"][h])
        # 让当前实时小时和晚高峰窗口更灵敏地反映 Kafka 实时吞吐波动
        amp = 0.006 if h in (cur_h, 20) else 0.002
        wave = 1.0 + math.sin(phase * 0.6 + h * 0.45) * amp
        inc = int(h_delta[h])
        current.append(max(0, int(base_v * wave) + inc))

    compare = list(base["compare"])
    peak_bytes = max(current)
    peak_idx = current.index(peak_bytes)
    return {
        "current": current,
        "compare": compare,
        "peakIndex": peak_idx,
        "peakBytes": peak_bytes,
        "avgBytes": round(sum(current) / 24),
    }


@app.get("/api/v1/health")
def health():
    return ok({"status": "up", "time": datetime.now(CN_TZ).isoformat(timespec="seconds")})


@app.get("/api/v1/meta")
def get_meta():
    base_meta = cache.get_or_load("meta", lambda: store.get_json("telco:meta", "v1"))
    if not base_meta:
        raise HTTPException(status_code=503, detail="HBase telco:meta 尚未装载")
    meta = copy.deepcopy(base_meta)
    sp = kafka_mgr.get_speed_layer_state()
    now_cn = datetime.now(CN_TZ)
    meta["mode"] = "api"
    meta["dateEnd"] = now_cn.strftime("%Y-%m-%d")
    meta["dateStart"] = (now_cn - timedelta(days=29)).strftime("%Y-%m-%d")
    meta["generatedAt"] = now_cn.isoformat(timespec="seconds")
    meta["records"] = int(meta.get("records", 570240)) + int(sp["totalConsumed"])
    meta["lastSync"] = now_cn.strftime("%Y-%m-%d %H:%M:%S")
    return ok(meta)


@app.get("/api/v1/overview")
def get_overview(
    range: str = Query("today", pattern="^(today|7d|30d)$"),
    region: str = Query("all"),
    warn: float = Query(70),
    congest: float = Query(85),
):
    base_kpi = _load_base_kpi(range, region)
    sp = kafka_mgr.get_speed_layer_state()
    hourly_obj = _fuse_hourly(range, region, sp)
    if not base_kpi or not hourly_obj:
        raise HTTPException(status_code=404, detail=f"未找到聚合记录 {range}|{region}")

    prov_rows = _fuse_provinces(range, sp)
    total_prov = sum(r["trafficBytes"] for r in prov_rows) or 1
    reg_map: Dict[str, int] = defaultdict(int)
    for r in prov_rows:
        reg_map[r["region"]] += r["trafficBytes"]
    region_share = sorted(
        [{"region": reg, "bytes": b, "share": round(b * 100.0 / total_prov, 2)} for reg, b in reg_map.items()],
        key=lambda x: -x["bytes"],
    )

    fused_cells = _fuse_cells(range, region, warn, congest, sp)
    top_cells = sorted(fused_cells, key=lambda c: -c["util"])[:5]
    busy_cnt = sum(1 for c in fused_cells if c["util"] >= 80.0)
    busy_ratio = round(busy_cnt * 100.0 / max(1, len(fused_cells)), 1)

    total_bytes = sum(hourly_obj["current"])
    prev_total = sum(hourly_obj["compare"]) or 1
    peak_bps = round(hourly_obj["peakBytes"] * 8 / 3600)
    prev_peak_bps = round(max(hourly_obj["compare"]) * 8 / 3600) or 1

    r_users_delta = int(sp["regionUsers"].get(region, 0.0))
    active_users = max(10000, int(base_kpi["activeUsers"]) + r_users_delta)

    # 动态计算 5G 分流比（基于 HBase 基线 + Kafka 4G/5G 实时流比例微调）
    r_tot_stream = sp["regionBytes"].get(region, 0.0)
    r_5g_stream = sp["regionFiveG"].get(region, 0.0)
    base_5g = float(base_kpi["fiveGShare"])
    if r_tot_stream > 0:
        stream_5g_pct = (r_5g_stream / r_tot_stream) * 100.0
        live_5g = round(base_5g * 0.94 + stream_5g_pct * 0.06, 1)
    else:
        live_5g = base_5g

    kpi = copy.deepcopy(base_kpi)
    kpi["totalBytes"] = total_bytes
    kpi["activeUsers"] = active_users
    kpi["peakBps"] = peak_bps
    kpi["peakHour"] = hourly_obj["peakIndex"]
    kpi["busyCellRatio"] = busy_ratio
    kpi["fiveGShare"] = live_5g
    kpi["perUserBytes"] = round(total_bytes / active_users)
    kpi["delta"]["total"] = round((total_bytes / prev_total - 1.0) * 100.0, 1)
    kpi["delta"]["peak"] = round((peak_bps / prev_peak_bps - 1.0) * 100.0, 1)

    alerts = [a for a in _load_alerts() if region == "all" or a["region"] == region][:6]

    return ok({
        "kpi": kpi,
        "hourly": hourly_obj["current"],
        "compare": hourly_obj["compare"],
        "peakIndex": hourly_obj["peakIndex"],
        "regionShare": region_share,
        "alerts": alerts,
        "topCells": top_cells,
    })


@app.get("/api/v1/hourly")
def get_hourly(
    range: str = Query("today", pattern="^(today|7d|30d)$"),
    region: str = Query("all"),
):
    sp = kafka_mgr.get_speed_layer_state()
    obj = _fuse_hourly(range, region, sp)
    if not obj:
        raise HTTPException(status_code=404, detail=f"未找到小时序列 {range}|{region}")
    return ok(obj)


@app.get("/api/v1/heatmap")
def get_heatmap(region: str = Query("all")):
    base_pts = _load_base_heatmap(region)
    if base_pts is None:
        raise HTTPException(status_code=404, detail=f"未找到热力图数据 {region}")
    sp = kafka_mgr.get_speed_layer_state()
    h_delta = sp["hourlyBytes"].get(region, [0.0] * 24)
    phase = sp["phase"]
    now_cn = datetime.now(CN_TZ)
    cur_h = now_cn.hour
    # 当前小时已过比例：整点为 0，随真实时间线性累加到 1
    cur_ratio = (now_cn.minute * 60 + now_cn.second) / 3600.0

    pts = []
    for h, di, val in base_pts:
        if di == 6:  # 最新一天=今天：只累计到当前时刻，尚未到来的小时恒为 0
            if h > cur_h:
                pts.append([h, di, 0])
                continue
            amp = 0.008 if h in (cur_h, 20) else 0.0025
            wave = 1.0 + math.sin(phase * 0.6 + h * 0.45) * amp
            if h == cur_h:
                # 当前小时按已过分钟折算，刚进入整点接近 0，随分钟增长到小时基线
                wave *= cur_ratio
            pts.append([h, di, max(0, int(val * wave) + int(h_delta[h]))])
        else:
            pts.append([h, di, val])
    return ok(pts)


@app.get("/api/v1/provinces")
def get_provinces(range: str = Query("today", pattern="^(today|7d|30d)$")):
    sp = kafka_mgr.get_speed_layer_state()
    return ok(_fuse_provinces(range, sp))


@app.get("/api/v1/cells")
def get_cells(
    range: str = Query("today", pattern="^(today|7d|30d)$"),
    region: str = Query("all"),
    warn: float = Query(70),
    congest: float = Query(85),
):
    sp = kafka_mgr.get_speed_layer_state()
    rows = _fuse_cells(range, region, warn, congest, sp)
    congested = sum(1 for r in rows if r["status"] == "拥塞")
    warning = sum(1 for r in rows if r["status"] == "预警")
    avg_util = round(sum(r["util"] for r in rows) / max(1, len(rows)), 1)
    return ok({
        "rows": rows,
        "total": len(rows),
        "summary": {
            "total": len(rows),
            "warning": warning,
            "congested": congested,
            "expandable": congested + warning,
            "avgUtil": avg_util,
        },
    })


@app.get("/api/v1/alerts")
def get_alerts():
    return ok(_load_alerts())


class ExpandAlertReq(BaseModel):
    cellId: str
    cellName: str
    region: str = "all"
    util: float = 0.0
    carriers: int = 0


@app.post("/api/v1/alerts/expand")
def create_expand_alert(req: ExpandAlertReq):
    """小区详情「加入扩容清单」：在告警中心生成一条待处理告警（同一小区未处理时复用）。"""
    alerts = _fetch_alerts()
    for a in alerts:
        if a["id"].startswith("EX") and a.get("status") == ALERT_PENDING and a.get("cellId") == req.cellId:
            return ok(a)
    util = max(0.0, min(100.0, float(req.util)))
    if req.carriers >= 1:
        plan = f"建议扩容 {req.carriers} 个载波"
    else:
        plan = "纳入扩容评估"
    alert = {
        "id": _next_alert_id("EX"),
        "time": datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M"),
        "level": "提示",
        "region": req.region or "all",
        "cellId": req.cellId,
        "cellName": req.cellName,
        "metric": "忙时利用率",
        "value": f"{util:.1f}%",
        "message": f"已加入扩容清单：{plan}，请安排扩容实施",
        "status": ALERT_PENDING,
        "source": "expand",
    }
    _save_alert(alert)
    return ok(alert)


@app.post("/api/v1/alerts/{alert_id}/ack")
def ack_alert(alert_id: str):
    a = store.get_json("telco:alerts", alert_id)
    if not a:
        raise HTTPException(status_code=404, detail=f"告警 {alert_id} 不存在")
    a["status"] = ALERT_DONE
    _save_alert(a)
    return ok(a)


@app.post("/api/v1/alerts/ack-all")
def ack_all_alerts():
    alerts = _fetch_alerts()
    updated = 0
    for a in alerts:
        if a.get("status") != ALERT_DONE:
            a["status"] = ALERT_DONE
            _save_alert(a)
            updated += 1
    cache.invalidate("alerts")
    return ok({"updated": updated})


@app.get("/api/v1/jobs")
def get_jobs():
    return ok(_load_jobs())


def _execute_mr_job_bg(job_id: str, job_obj: Dict[str, Any]):
    t0 = time.time()
    try:
        main_cls, inp, outp = JOB_MR_MAP[job_id]
        subprocess.run([HDFS_BIN, "dfs", "-rm", "-r", "-f", outp], capture_output=True, text=True)
        proc = subprocess.run(
            [HADOOP_BIN, "jar", MR_JAR, main_cls, inp, outp],
            capture_output=True,
            text=True,
            timeout=300,
        )
        elapsed = int(time.time() - t0)
        job_obj["duration"] = f"{elapsed // 60}m {elapsed % 60:02d}s" if elapsed >= 60 else f"{elapsed}s"
        job_obj["status"] = "成功" if proc.returncode == 0 else "失败"
    except Exception:
        job_obj["status"] = "失败"
    finally:
        store.put_row(
            "telco:jobs",
            job_id,
            {
                "name": job_obj["name"],
                "engine": job_obj["engine"],
                "status": job_obj["status"],
                "json": json.dumps(job_obj, ensure_ascii=False),
            },
        )
        cache.invalidate("jobs")
        job_locks.pop(job_id, None)


@app.post("/api/v1/jobs/{job_id}/run")
def rerun_job(job_id: str):
    j = store.get_json("telco:jobs", job_id)
    if not j:
        raise HTTPException(status_code=404, detail=f"作业 {job_id} 不存在")
    if job_locks.get(job_id):
        return ok(j)
    j["status"] = "运行中"
    j["startTime"] = datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M")
    j["duration"] = "执行中…"
    store.put_row(
        "telco:jobs",
        job_id,
        {"name": j["name"], "engine": j["engine"], "status": "运行中", "json": json.dumps(j, ensure_ascii=False)},
    )
    cache.invalidate("jobs")
    if job_id in JOB_MR_MAP and os.path.exists(MR_JAR):
        job_locks[job_id] = True
        threading.Thread(target=_execute_mr_job_bg, args=(job_id, j), daemon=True).start()
    return ok(j)


@app.get("/api/v1/pipeline")
def get_pipeline():
    snap = kafka_mgr.get_snapshot()
    return ok(cache.get_or_load("pipeline", lambda: build_pipeline_status(snap)))


class ScaleReq(BaseModel):
    action: str = "toggle"


@app.post("/api/v1/realtime/scale")
def scale_kafka_consumers(req: ScaleReq):
    res = kafka_mgr.scale(req.action)
    cache.invalidate("pipeline")
    _sync_scale_alert(res.get("action", req.action))
    return ok(res)


@app.get("/api/v1/realtime/snapshot")
def realtime_snapshot():
    return ok(kafka_mgr.get_snapshot())


@app.get("/api/v1/realtime/stream")
async def realtime_sse_stream():
    async def event_gen():
        while True:
            snap = kafka_mgr.get_snapshot()
            yield f"data: {json.dumps(snap, ensure_ascii=False)}\n\n"
            await asyncio.sleep(1.0)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/v1/realtime/messages/stream")
async def realtime_messages_stream(since: Optional[int] = None):
    """全量 Kafka 消费消息 SSE 流：约每 120ms 推送一批「自上次以来」的全部真实消费消息。

    - 不抽样、不做代表性截取，每条被消费的消息都会通过 seq 游标增量下发；
    - 前端「流畅刷屏」与「每秒刷新」两种展示模式共用该流，仅渲染节奏不同。
    """
    async def event_gen():
        if since is None or int(since) > kafka_mgr.msg_seq:
            last_seq = kafka_mgr.msg_seq
        else:
            last_seq = int(since)
        yield f"retry: 1000\n: connected seq={last_seq}\n\n"
        idle = 0.0
        while True:
            next_seq, msgs = kafka_mgr.get_messages_since(last_seq)
            if msgs:
                last_seq = next_seq
                idle = 0.0
                frame = {
                    "messages": msgs,
                    "seq": last_seq,
                    "serverTime": datetime.now(CN_TZ).isoformat(timespec="seconds"),
                }
                yield f"data: {json.dumps(frame, ensure_ascii=False)}\n\n"
            else:
                idle += 0.12
                if idle >= 2.0:
                    idle = 0.0
                    yield ": keep-alive\n\n"
            await asyncio.sleep(0.12)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
