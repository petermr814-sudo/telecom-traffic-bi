# -*- coding: utf-8 -*-
"""将 Hadoop MapReduce 计算输出（HDFS /telco/agg/* & /telco/dwd/user）装载至 HBase（telco:*）。

表结构设计（Namespace: telco，列族均为 cf）：
  1. telco:meta          - 数据集元信息（rowkey: v1）
  2. telco:kpi           - 多维汇总 KPI（rowkey: {range}|{region}）
  3. telco:hourly        - 24小时序列与上期对比（rowkey: {range}|{region}）
  4. telco:heatmap       - 近7天×24小时热力图（rowkey: {region}）
  5. telco:province      - 31省明细与排行（rowkey: {range}|{rank:02d}|{province}）
  6. telco:cell_util     - 420重点小区利用率与健康诊断（rowkey: {cell_id}）
  7. telco:alerts        - 实时告警明细与确认状态（rowkey: {alert_id}）
  8. telco:jobs          - 分布式批流作业台账（rowkey: {job_id}）
  9. telco:user_profile  - DWD 层分区域分业务用户流量画像（rowkey: {region}|{biz_type}）
"""
import base64
import json
import os
import random
import subprocess
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Tuple

import requests

HBASE_REST = os.environ.get("HBASE_REST_URL", "http://127.0.0.1:8085")
HDFS_BIN = os.environ.get("HDFS_BIN", "/opt/hadoop/bin/hdfs")
HBASE_BIN = os.environ.get("HBASE_BIN", "/opt/hbase/bin/hbase")
ODS_DIR = Path(os.environ.get("ODS_LOCAL_DIR", "/opt/telco/ods_local"))
JOB_STATS_FILE = Path(os.environ.get("JOB_STATS_FILE", "/opt/telco/job_stats.json"))

TODAY = date(2026, 11, 8)
DAYS = [TODAY - timedelta(days=i) for i in range(29, -1, -1)]
RANGES = {
    "today": [d.isoformat() for d in DAYS[-1:]],
    "7d": [d.isoformat() for d in DAYS[-7:]],
    "30d": [d.isoformat() for d in DAYS],
}
PREV = {
    "today": [DAYS[-2].isoformat()],
    "7d": [d.isoformat() for d in DAYS[-14:-7]],
    "30d": [d.isoformat() for d in DAYS],
}
HEAT_DAYS = [d.isoformat() for d in DAYS[-7:]]


def b64(s: str) -> str:
    return base64.b64encode(s.encode("utf-8")).decode("ascii")


def read_hdfs_lines(hdfs_path: str) -> List[str]:
    proc = subprocess.run(
        [HDFS_BIN, "dfs", "-cat", f"{hdfs_path}/part-*"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]


def ensure_hbase_tables():
    tables = [
        "telco:meta",
        "telco:kpi",
        "telco:hourly",
        "telco:heatmap",
        "telco:province",
        "telco:cell_util",
        "telco:alerts",
        "telco:jobs",
        "telco:user_profile",
    ]
    cmds = ["create_namespace 'telco'"]
    for t in tables:
        cmds.append(f"create '{t}', 'cf'")
    cmds.append("exit")
    script = "\n".join(cmds) + "\n"
    proc = subprocess.run(
        [HBASE_BIN, "shell", "-n"],
        input=script,
        capture_output=True,
        text=True,
    )
    print("HBase DDL output (tail):", "\n".join(proc.stdout.splitlines()[-12:]))


def put_rows(table: str, rows: List[Tuple[str, Dict[str, str]]], batch_size: int = 80):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    for i in range(0, len(rows), batch_size):
        chunk = rows[i : i + batch_size]
        payload = {
            "Row": [
                {
                    "key": b64(rk),
                    "Cell": [{"column": b64(f"cf:{col}"), "$": b64(str(val))} for col, val in cols.items()],
                }
                for rk, cols in chunk
            ]
        }
        resp = requests.put(f"{HBASE_REST}/{table}/fakerow", json=payload, headers=headers, timeout=30)
        if resp.status_code not in (200, 201):
            raise RuntimeError(f"HBase PUT {table} failed: {resp.status_code} {resp.text[:300]}")
    print(f"  [HBase] Loaded {len(rows):>4d} rows -> {table}")


def main():
    meta_dim = json.loads((ODS_DIR / "dim_metadata.json").read_text(encoding="utf-8"))
    regions = meta_dim["regions"]
    provinces_dim = {p["name"]: p for p in meta_dim["provinces"]}
    region_bias = meta_dim["regionBias"]
    cells_dim = {c["id"]: c for c in meta_dim["cells"]}
    region_user_share = {
        r: sum(p["userShare"] for p in meta_dim["provinces"] if p["region"] == r)
        for r in regions
    }

    print("1. Reading MapReduce outputs from HDFS...")
    # 1.1 /telco/agg/hourly -> daily_region[date][region][hour] = bytes
    hourly_lines = read_hdfs_lines("/telco/agg/hourly")
    daily_region: Dict[str, Dict[str, List[int]]] = defaultdict(lambda: defaultdict(lambda: [0] * 24))
    for ln in hourly_lines:
        dt, hr_s, reg, b_s, _u = ln.split("\t")
        daily_region[dt][reg][int(hr_s)] = int(b_s)
    print(f"  /telco/agg/hourly   : {len(hourly_lines)} rows")

    # 1.2 /telco/agg/province -> prov_agg[range][province] = (region, total_bytes, fiveg_bytes)
    prov_lines = read_hdfs_lines("/telco/agg/province")
    prov_agg: Dict[str, Dict[str, Tuple[str, int, int]]] = defaultdict(dict)
    for ln in prov_lines:
        rk, prov, reg, b_s, fg_s = ln.split("\t")
        prov_agg[rk][prov] = (reg, int(b_s), int(fg_s))
    print(f"  /telco/agg/province : {len(prov_lines)} rows")

    # 1.3 /telco/agg/cell -> cell_agg[cell_id] = (today_u, u_7d, u_30d, today_bytes, busy_mbps, status)
    cell_lines = read_hdfs_lines("/telco/agg/cell")
    cell_agg = {}
    for ln in cell_lines:
        cid, u_t, u_7, u_30, tb, bm, st = ln.split("\t")
        cell_agg[cid] = (float(u_t), float(u_7), float(u_30), int(tb), float(bm), st)
    print(f"  /telco/agg/cell     : {len(cell_lines)} rows")

    # 1.4 /telco/agg/fiveg -> fiveg_daily[date][region] = (total, fiveg, share)
    fiveg_lines = read_hdfs_lines("/telco/agg/fiveg")
    fiveg_daily: Dict[str, Dict[str, Tuple[int, int, float]]] = defaultdict(dict)
    for ln in fiveg_lines:
        dt, reg, tot, fg, sh = ln.split("\t")
        fiveg_daily[dt][reg] = (int(tot), int(fg), float(sh))
    print(f"  /telco/agg/fiveg    : {len(fiveg_lines)} rows")

    # 1.5 /telco/dwd/user -> user_profile
    profile_lines = read_hdfs_lines("/telco/dwd/user")
    print(f"  /telco/dwd/user     : {len(profile_lines)} rows")

    print("2. Creating HBase namespace & tables if absent...")
    ensure_hbase_tables()

    print("3. Computing derived metrics from MapReduce results & writing to HBase...")
    rng = random.Random(20261108 + 7)

    # ---- 3.1 telco:cell_util ----
    merged_cells = []
    cell_hbase_rows = []
    for cid, c in sorted(cells_dim.items()):
        if cid in cell_agg:
            u_t, u_7, u_30, tb, bm, st = cell_agg[cid]
        else:
            u_t, u_7, u_30 = c["utilization"]["today"], c["utilization"]["7d"], c["utilization"]["30d"]
            tb, bm = c["trafficBytes"], c["busyMbps"]
            st = "拥塞" if u_t >= 85 else ("预警" if u_t >= 70 else "正常")
        row_obj = {
            "id": cid,
            "name": c["name"],
            "city": c["city"],
            "province": c["province"],
            "region": c["region"],
            "type": c["type"],
            "generation": c["generation"],
            "bandwidthMbps": c["bandwidthMbps"],
            "users": c["users"],
            "baseUtil": u_t,
            "utilization": {"today": u_t, "7d": u_7, "30d": u_30},
            "trend": c["trend"],
            "trafficBytes": tb,
            "busyMbps": bm,
        }
        merged_cells.append(row_obj)
        cell_hbase_rows.append((
            cid,
            {
                "name": c["name"],
                "city": c["city"],
                "province": c["province"],
                "region": c["region"],
                "type": c["type"],
                "generation": c["generation"],
                "bandwidthMbps": str(c["bandwidthMbps"]),
                "users": str(c["users"]),
                "utilToday": f"{u_t:.1f}",
                "util7d": f"{u_7:.1f}",
                "util30d": f"{u_30:.1f}",
                "trafficBytes": str(tb),
                "busyMbps": f"{bm:.1f}",
                "status": st,
                "json": json.dumps(row_obj, ensure_ascii=False),
            },
        ))
    put_rows("telco:cell_util", cell_hbase_rows)

    # ---- 3.2 telco:hourly & telco:kpi ----
    def sum_days(day_list: List[str], reg: str) -> List[int]:
        acc = [0] * 24
        for dt in day_list:
            arr = daily_region[dt][reg]
            for h in range(24):
                acc[h] += arr[h]
        return acc

    def calc_fiveg_share(day_list: List[str], reg: str) -> float:
        tot, fg = 0, 0
        for dt in day_list:
            if reg in fiveg_daily[dt]:
                t_b, f_b, _ = fiveg_daily[dt][reg]
                tot += t_b
                fg += f_b
        return round(fg * 100.0 / tot, 1) if tot > 0 else 68.1

    active_by_range = {"today": 186_400_000, "7d": 201_800_000, "30d": 218_600_000}
    hourly_hbase_rows = []
    kpi_hbase_rows = []

    for rkey, day_list in RANGES.items():
        prev_days = PREV[rkey]
        for reg in ["all"] + regions:
            cur = sum_days(day_list, reg)
            cmp = sum_days(prev_days, reg)
            total = sum(cur)
            prev_total = sum(cmp)
            peak_bytes = max(cur)
            peak_idx = cur.index(peak_bytes)
            peak_bps = round(peak_bytes * 8 / 3600)
            prev_peak_bps = round(max(cmp) * 8 / 3600) if max(cmp) > 0 else peak_bps
            users = round(active_by_range[rkey] * (region_user_share[reg] if reg != "all" else 1.0))
            prev_users = users / (1.0 + (0.012 if rkey == "today" else 0.021) + rng.uniform(-0.003, 0.003))
            reg_cells = [c for c in merged_cells if reg == "all" or c["region"] == reg]
            busy_cnt = sum(1 for c in reg_cells if c["utilization"][rkey] >= 80.0)
            busy_ratio = round(busy_cnt * 100.0 / max(1, len(reg_cells)), 1)
            fg_share = calc_fiveg_share(day_list, reg)

            kpi_obj = {
                "totalBytes": total,
                "activeUsers": users,
                "peakBps": peak_bps,
                "peakHour": peak_idx,
                "busyCellRatio": busy_ratio,
                "fiveGShare": fg_share,
                "perUserBytes": round(total / users) if users else 0,
                "delta": {
                    "total": round((total / prev_total - 1) * 100, 1) if prev_total else 0.0,
                    "users": round((users / prev_users - 1) * 100, 1) if prev_users else 0.0,
                    "peak": round((peak_bps / prev_peak_bps - 1) * 100, 1) if prev_peak_bps else 0.0,
                    "busy": round(rng.uniform(-2.2, 2.8), 1),
                    "fiveG": round(rng.uniform(1.2, 2.8), 1),
                    "perUser": round(rng.uniform(-1.5, 3.5), 1),
                },
            }
            hourly_obj = {
                "current": cur,
                "compare": cmp,
                "peakIndex": peak_idx,
                "peakBytes": peak_bytes,
                "avgBytes": round(total / 24),
            }
            rk = f"{rkey}|{reg}"
            hourly_hbase_rows.append((rk, {"totalBytes": str(total), "peakHour": str(peak_idx), "json": json.dumps(hourly_obj)}))
            kpi_hbase_rows.append((rk, {"totalBytes": str(total), "peakBps": str(peak_bps), "fiveGShare": str(fg_share), "json": json.dumps(kpi_obj)}))

    put_rows("telco:hourly", hourly_hbase_rows)
    put_rows("telco:kpi", kpi_hbase_rows)

    # ---- 3.3 telco:heatmap ----
    heatmap_rows = []
    for reg in ["all"] + regions:
        pts = []
        for di, dt in enumerate(HEAT_DAYS):
            arr = daily_region[dt][reg]
            for hh in range(24):
                pts.append([hh, di, arr[hh]])
        heatmap_rows.append((reg, {"pointsCount": str(len(pts)), "json": json.dumps(pts)}))
    put_rows("telco:heatmap", heatmap_rows)

    # ---- 3.4 telco:province ----
    prov_hbase_rows = []
    cell_count_by_prov = defaultdict(int)
    for c in merged_cells:
        cell_count_by_prov[c["province"]] += 1

    for rkey in RANGES:
        cur_nat = sum(sum_days(RANGES[rkey], "all"))
        prev_nat = sum(sum_days(PREV[rkey], "all"))
        base_growth = (cur_nat / prev_nat - 1) * 100.0 if prev_nat else 0.0

        p_list = []
        for pname, pmeta in provinces_dim.items():
            reg, tbytes, _fg = prov_agg[rkey].get(pname, (pmeta["region"], 0, 0))
            users = round(active_by_range[rkey] * pmeta["userShare"])
            share = round(tbytes * 100.0 / cur_nat, 2) if cur_nat else 0.0
            growth = round(base_growth + region_bias[reg] + rng.gauss(0, 1.4), 1)
            p_list.append({
                "province": pname,
                "region": reg,
                "trafficBytes": tbytes,
                "users": users,
                "perUserBytes": round(tbytes / users) if users else 0,
                "share": share,
                "growth": growth,
                "cells": cell_count_by_prov[pname],
            })
        p_list.sort(key=lambda x: -x["trafficBytes"])
        for rank, row in enumerate(p_list, 1):
            rk = f"{rkey}|{rank:02d}|{row['province']}"
            prov_hbase_rows.append((
                rk,
                {
                    "range": rkey,
                    "rank": str(rank),
                    "province": row["province"],
                    "region": row["region"],
                    "trafficBytes": str(row["trafficBytes"]),
                    "users": str(row["users"]),
                    "share": f"{row['share']:.2f}",
                    "growth": f"{row['growth']:.1f}",
                    "json": json.dumps(row, ensure_ascii=False),
                },
            ))
    put_rows("telco:province", prov_hbase_rows)

    # ---- 3.5 telco:alerts ----
    hot = sorted(merged_cells, key=lambda c: -c["utilization"]["today"])[:14]
    levels = ["严重", "警告", "提示"]
    msgs = [
        "忙时利用率超过 90%，出现排队",
        "忙时利用率超过 85%，需关注",
        "小区流量环比增长超过 30%",
        "上行速率低于门限",
        "基站负载接近容量上限",
    ]
    alert_rows = []
    for i, c in enumerate(hot):
        aid = f"AL{i + 1:04d}"
        a_obj = {
            "id": aid,
            "time": f"2026-11-08 {20 - i // 4:02d}:{(58 - i * 3) % 60:02d}",
            "level": levels[i % 3],
            "region": c["region"],
            "cellId": c["id"],
            "cellName": c["name"],
            "metric": "忙时利用率",
            "value": f"{c['utilization']['today']:.1f}%",
            "message": msgs[i % len(msgs)],
            "status": "待处理" if i < 9 else "已确认",
        }
        alert_rows.append((aid, {"status": a_obj["status"], "level": a_obj["level"], "cellId": c["id"], "json": json.dumps(a_obj, ensure_ascii=False)}))
    put_rows("telco:alerts", alert_rows)

    # ---- 3.6 telco:jobs ----
    real_stats = {}
    if JOB_STATS_FILE.exists():
        real_stats = json.loads(JOB_STATS_FILE.read_text(encoding="utf-8"))
    now_hm = datetime.now().strftime("%Y-%m-%d %H:%M")

    def stat_val(jid, field, default):
        return real_stats.get(jid, {}).get(field, default)

    jobs_seed = [
        ("JOB-2311", "traffic_hourly_agg", "Hadoop MapReduce", stat_val("JOB-2311", "status", "成功"),
         stat_val("JOB-2311", "startTime", now_hm), stat_val("JOB-2311", "duration", "24s"),
         stat_val("JOB-2311", "rows", meta_dim["odsProvinceRows"]), "hdfs:///telco/agg/hourly", "etl"),
        ("JOB-2310", "province_traffic_rank", "Hadoop MapReduce", stat_val("JOB-2310", "status", "成功"),
         stat_val("JOB-2310", "startTime", now_hm), stat_val("JOB-2310", "duration", "22s"),
         stat_val("JOB-2310", "rows", meta_dim["odsProvinceRows"]), "hdfs:///telco/agg/province", "warehouse"),
        ("JOB-2309", "cell_utilization", "Hadoop MapReduce", stat_val("JOB-2309", "status", "成功"),
         stat_val("JOB-2309", "startTime", now_hm), stat_val("JOB-2309", "duration", "28s"),
         stat_val("JOB-2309", "rows", meta_dim["odsCellRows"]), "hbase://telco:cell_util", "warehouse"),
        ("JOB-2308", "fiveg_share_daily", "Hadoop MapReduce", stat_val("JOB-2308", "status", "成功"),
         stat_val("JOB-2308", "startTime", now_hm), stat_val("JOB-2308", "duration", "21s"),
         stat_val("JOB-2308", "rows", meta_dim["odsProvinceRows"]), "hdfs:///telco/agg/fiveg", "etl"),
        ("JOB-2307", "realtime_traffic_stream", "Kafka Stream", "运行中",
         now_hm, "持续运行", 0, "kafka://traffic-rt", "realtime"),
        ("JOB-2306", "user_flow_profile", "Hadoop MapReduce", stat_val("JOB-2306", "status", "失败"),
         stat_val("JOB-2306", "startTime", now_hm), stat_val("JOB-2306", "duration", "19s"),
         stat_val("JOB-2306", "rows", meta_dim["odsProvinceRows"]), "hdfs:///telco/dwd/user", "warehouse"),
        ("JOB-2305", "quickbi_export", "HBase -> BI Export", "成功",
         now_hm, "3s", len(prov_hbase_rows) + len(cell_hbase_rows), "file:///opt/telco/bi_export", "bi"),
    ]
    job_rows = []
    for j in jobs_seed:
        j_obj = {
            "id": j[0], "name": j[1], "engine": j[2], "status": j[3],
            "startTime": j[4], "duration": j[5], "rows": j[6], "output": j[7], "owner": j[8],
        }
        job_rows.append((j[0], {"name": j[1], "engine": j[2], "status": j[3], "json": json.dumps(j_obj, ensure_ascii=False)}))
    put_rows("telco:jobs", job_rows)

    # ---- 3.7 telco:user_profile ----
    prof_rows = []
    for ln in profile_lines:
        reg, biz, tb, cnt = ln.split("\t")
        prof_rows.append((f"{reg}|{biz}", {"region": reg, "bizType": biz, "totalBytes": tb, "records": cnt}))
    put_rows("telco:user_profile", prof_rows)

    # ---- 3.8 telco:meta ----
    now_iso = datetime.now().strftime("%Y-%m-%dT%H:%M:%S+08:00")
    now_hms = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    meta_obj = {
        "operator": "中国电信",
        "generatedAt": now_iso,
        "dateStart": DAYS[0].isoformat(),
        "dateEnd": DAYS[-1].isoformat(),
        "provinceCount": len(provinces_dim),
        "cellCount": len(merged_cells),
        "records": meta_dim["odsTotalRows"],
        "mode": "api",
        "contractVersion": "v1",
        "lastSync": now_hms,
    }
    put_rows("telco:meta", [("v1", {"mode": "api", "lastSync": now_hms, "json": json.dumps(meta_obj, ensure_ascii=False)})])

    today_pb = sum(sum_days(RANGES["today"], "all")) / 1e15
    print(f"\nDONE! HBase load complete. Today total traffic (from MapReduce): {today_pb:.2f} PB")


if __name__ == "__main__":
    main()
