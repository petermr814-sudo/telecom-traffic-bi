# -*- coding: utf-8 -*-
"""从 HBase 聚合表导出 Quick BI 标准数据文件（CSV + MySQL 建表与导入 SQL）。

输出目录：/opt/telco/bi_export/
  - bi_hourly_traffic.csv      (24 小时流量曲线与上期对比)
  - bi_heatmap_7x24.csv        (近 7 天 × 24 小时热力图交叉表)
  - bi_province_rank.csv       (31 省流量、用户、人均、占比、增速排行)
  - bi_cell_utilization.csv    (420 重点小区利用率、状态、带宽余量与扩容建议)
  - bi_user_profile.csv        (7 大区 × 6 类业务流量画像)
  - quickbi_mysql_ddl.sql      (可直接导入阿里云 Quick BI MySQL 数据源的建表脚本)
"""
import base64
import csv
import json
import os
from pathlib import Path

import requests

HBASE_REST = os.environ.get("HBASE_REST_URL", "http://127.0.0.1:8085")
OUT_DIR = Path(os.environ.get("BI_EXPORT_DIR", "/opt/telco/bi_export"))


def scan_table(table: str):
    resp = requests.get(f"{HBASE_REST}/{table}/*", headers={"Accept": "application/json"}, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    rows = []
    for item in data.get("Row", []):
        rk = base64.b64decode(item["key"]).decode("utf-8")
        cols = {}
        for cell in item.get("Cell", []):
            col = base64.b64decode(cell["column"]).decode("utf-8")
            val = base64.b64decode(cell["$"]).decode("utf-8")
            cols[col.split(":", 1)[-1]] = val
        rows.append((rk, cols))
    return rows


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    # 1. bi_hourly_traffic.csv
    hourly_rows = scan_table("telco:hourly")
    with (OUT_DIR / "bi_hourly_traffic.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["range_key", "region", "hour", "current_bytes", "compare_bytes", "current_pb", "current_tbps"])
        for rk, cols in sorted(hourly_rows):
            rkey, reg = rk.split("|", 1)
            obj = json.loads(cols["json"])
            for h in range(24):
                cb = obj["current"][h]
                pb = obj["compare"][h]
                w.writerow([rkey, reg, h, cb, pb, round(cb / 1e15, 4), round(cb * 8 / 3600 / 1e12, 4)])

    # 2. bi_heatmap_7x24.csv
    hm_rows = scan_table("telco:heatmap")
    with (OUT_DIR / "bi_heatmap_7x24.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["region", "day_index", "hour", "traffic_bytes", "traffic_pb"])
        for rk, cols in sorted(hm_rows):
            pts = json.loads(cols["json"])
            for h, di, val in pts:
                w.writerow([rk, di, h, val, round(val / 1e15, 4)])

    # 3. bi_province_rank.csv
    prov_rows = scan_table("telco:province")
    with (OUT_DIR / "bi_province_rank.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["range_key", "rank", "province", "region", "traffic_bytes", "traffic_pb", "users", "per_user_mb", "share_pct", "growth_pct", "cells"])
        for rk, cols in sorted(prov_rows):
            obj = json.loads(cols["json"])
            w.writerow([
                cols["range"], cols["rank"], obj["province"], obj["region"],
                obj["trafficBytes"], round(obj["trafficBytes"] / 1e15, 4),
                obj["users"], round(obj["perUserBytes"] / 1e6, 2),
                obj["share"], obj["growth"], obj["cells"],
            ])

    # 4. bi_cell_utilization.csv
    cell_rows = scan_table("telco:cell_util")
    with (OUT_DIR / "bi_cell_utilization.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow([
            "cell_id", "cell_name", "city", "province", "region", "type", "generation",
            "bandwidth_mbps", "users", "util_today_pct", "util_7d_pct", "util_30d_pct",
            "busy_mbps", "headroom_mbps", "traffic_tb", "status", "expand_suggestion",
        ])
        for rk, cols in sorted(cell_rows):
            obj = json.loads(cols["json"])
            u = obj["utilization"]["today"]
            st = "拥塞" if u >= 85 else ("预警" if u >= 70 else "正常")
            sug = (
                "新增 1 个载波 / 调整邻区负载" if u >= 85
                else ("扩容 1 个 5G 载波" if (u >= 70 and obj["generation"] == "5G")
                      else ("升级为 5G 室分" if u >= 70 else "维持常规监控"))
            )
            headroom = round(obj["bandwidthMbps"] * (1 - u / 100.0))
            w.writerow([
                obj["id"], obj["name"], obj["city"], obj["province"], obj["region"],
                obj["type"], obj["generation"], obj["bandwidthMbps"], obj["users"],
                u, obj["utilization"]["7d"], obj["utilization"]["30d"],
                obj["busyMbps"], headroom, round(obj["trafficBytes"] / 1e12, 3), st, sug,
            ])

    # 5. bi_user_profile.csv
    prof_rows = scan_table("telco:user_profile")
    with (OUT_DIR / "bi_user_profile.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["region", "biz_type", "total_bytes", "total_pb", "record_count"])
        for rk, cols in sorted(prof_rows):
            tb = int(cols["totalBytes"])
            w.writerow([cols["region"], cols["bizType"], tb, round(tb / 1e15, 4), cols["records"]])

    # 6. quickbi_mysql_ddl.sql
    ddl = """-- 阿里云 Quick BI 标准分析数据集 MySQL 建表脚本（与 HBase telco:* 指标口径完全一致）
CREATE DATABASE IF NOT EXISTS bi_export DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
USE bi_export;

CREATE TABLE IF NOT EXISTS bi_hourly_traffic (
  range_key VARCHAR(16) NOT NULL,
  region VARCHAR(16) NOT NULL,
  hour TINYINT NOT NULL,
  current_bytes BIGINT NOT NULL,
  compare_bytes BIGINT NOT NULL,
  current_pb DECIMAL(12,4),
  current_tbps DECIMAL(12,4),
  PRIMARY KEY (range_key, region, hour)
) COMMENT='24小时流量分布与潮汐分析表';

CREATE TABLE IF NOT EXISTS bi_province_rank (
  range_key VARCHAR(16) NOT NULL,
  rank_no INT NOT NULL,
  province VARCHAR(32) NOT NULL,
  region VARCHAR(16) NOT NULL,
  traffic_bytes BIGINT NOT NULL,
  traffic_pb DECIMAL(12,4),
  users BIGINT NOT NULL,
  per_user_mb DECIMAL(10,2),
  share_pct DECIMAL(6,2),
  growth_pct DECIMAL(6,2),
  cells INT NOT NULL,
  PRIMARY KEY (range_key, province)
) COMMENT='全国31省流量排行与区域分布表';

CREATE TABLE IF NOT EXISTS bi_cell_utilization (
  cell_id VARCHAR(16) PRIMARY KEY,
  cell_name VARCHAR(64) NOT NULL,
  city VARCHAR(32),
  province VARCHAR(32),
  region VARCHAR(16),
  cell_type VARCHAR(16),
  generation VARCHAR(8),
  bandwidth_mbps INT,
  users INT,
  util_today_pct DECIMAL(5,1),
  util_7d_pct DECIMAL(5,1),
  util_30d_pct DECIMAL(5,1),
  busy_mbps DECIMAL(10,1),
  headroom_mbps INT,
  traffic_tb DECIMAL(10,3),
  status VARCHAR(16),
  expand_suggestion VARCHAR(64)
) COMMENT='420重点小区忙时负载与扩容建议表';
"""
    (OUT_DIR / "quickbi_mysql_ddl.sql").write_text(ddl, encoding="utf-8")
    print(f"Quick BI export completed in {OUT_DIR}:")
    for p in sorted(OUT_DIR.iterdir()):
        print(f"  {p.name:<28s} {p.stat().st_size:>10,d} bytes")


if __name__ == "__main__":
    main()
