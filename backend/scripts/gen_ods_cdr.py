# -*- coding: utf-8 -*-
"""生成电信运营商原始 ODS 层话单明细 CSV（用于上传 HDFS 供 MapReduce 分布式聚合）。

与前端 data/gen_data.py 保持完全一致的业务口径与固定种子（SEED = 20261108）：
- 时间窗口：2026-10-10 至 2026-11-08（30 天 × 24 小时）
- 空间粒度：7 大区、31 省级行政区、420 重点监控小区
- 业务切片：4G / 5G 制式 × 6 类业务（视频、游戏、直播、网页、下载、支付）

输出目录（默认 /opt/telco/ods_local）：
  1. province_cdr/cdr_YYYY-MM-DD.csv  (267,840 行：30天 × 24h × 31省 × 2制式 × 6业务)
  2. cell_cdr/cell_YYYY-MM-DD.csv     (302,400 行：30天 × 24h × 420小区)
  3. dim_metadata.json                (省份/小区静态维表与基准口径元数据)
"""
import json
import math
import os
import random
import sys
from datetime import date, timedelta
from pathlib import Path

SEED = 20261108
REGIONS = ["华北", "东北", "华东", "华中", "华南", "西南", "西北"]

PROVINCES = [
    ("北京市", "华北", 2.8), ("天津市", "华北", 1.3), ("河北省", "华北", 5.0),
    ("山西省", "华北", 2.4), ("内蒙古自治区", "华北", 1.9),
    ("辽宁省", "东北", 2.9), ("吉林省", "东北", 1.6), ("黑龙江省", "东北", 2.0),
    ("上海市", "华东", 3.2), ("江苏省", "华东", 8.4), ("浙江省", "华东", 7.2),
    ("安徽省", "华东", 4.2), ("福建省", "华东", 3.8), ("江西省", "华东", 3.0),
    ("山东省", "华东", 6.9),
    ("河南省", "华中", 5.6), ("湖北省", "华中", 4.5), ("湖南省", "华中", 4.0),
    ("广东省", "华南", 10.8), ("广西壮族自治区", "华南", 3.2), ("海南省", "华南", 1.0),
    ("重庆市", "西南", 2.8), ("四川省", "西南", 5.8), ("贵州省", "西南", 2.6),
    ("云南省", "西南", 3.1), ("西藏自治区", "西南", 0.4),
    ("陕西省", "西北", 3.0), ("甘肃省", "西北", 1.8), ("青海省", "西北", 0.6),
    ("宁夏回族自治区", "西北", 0.7), ("新疆维吾尔自治区", "西北", 1.8),
]

CITIES = {
    "北京市": ["北京"], "天津市": ["天津"], "河北省": ["石家庄", "唐山", "保定"],
    "山西省": ["太原", "大同"], "内蒙古自治区": ["呼和浩特", "包头"],
    "辽宁省": ["沈阳", "大连"], "吉林省": ["长春", "吉林"], "黑龙江省": ["哈尔滨", "大庆"],
    "上海市": ["上海"], "江苏省": ["南京", "苏州", "无锡", "徐州"],
    "浙江省": ["杭州", "宁波", "温州"], "安徽省": ["合肥", "芜湖"],
    "福建省": ["福州", "厦门", "泉州"], "江西省": ["南昌", "赣州"],
    "山东省": ["济南", "青岛", "烟台"], "河南省": ["郑州", "洛阳"],
    "湖北省": ["武汉", "宜昌"], "湖南省": ["长沙", "株洲"],
    "广东省": ["广州", "深圳", "东莞", "佛山"], "广西壮族自治区": ["南宁", "桂林"],
    "海南省": ["海口", "三亚"], "重庆市": ["重庆"],
    "四川省": ["成都", "绵阳"], "贵州省": ["贵阳", "遵义"],
    "云南省": ["昆明", "大理"], "西藏自治区": ["拉萨"],
    "陕西省": ["西安", "咸阳"], "甘肃省": ["兰州"], "青海省": ["西宁"],
    "宁夏回族自治区": ["银川"], "新疆维吾尔自治区": ["乌鲁木齐", "喀什"],
}

AREAS = ["城区", "高新区", "大学城", "火车站", "商业中心", "住宅区", "工业园区", "机场"]
HOUR_BASE = [
    0.36, 0.30, 0.27, 0.25, 0.26, 0.33, 0.52, 0.72, 0.84, 0.80,
    0.78, 0.83, 0.94, 0.86, 0.80, 0.82, 0.88, 0.96, 1.02, 1.04,
    1.06, 0.99, 0.82, 0.58,
]
CELL_TYPES = [
    ("5G宏站", "5G", 0.44), ("5G室分", "5G", 0.16),
    ("4G宏站", "4G", 0.30), ("4G室分", "4G", 0.10),
]
BIZ_WEIGHTS = [
    ("视频", 0.41), ("直播", 0.18), ("游戏", 0.15),
    ("下载", 0.12), ("网页", 0.09), ("支付", 0.05),
]

NATIONAL_DAILY = 88e15
TODAY = date(2026, 11, 8)
DAYS = [TODAY - timedelta(days=i) for i in range(29, -1, -1)]


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


def soften(u):
    if u <= 0.90:
        return u
    return 0.90 + (1 - math.exp(-(u - 0.90) / 0.07)) * 0.098


def day_factor(d, rng):
    weekend = 1.08 if d.weekday() >= 5 else 1.0
    seasonal = 1 + 0.06 * math.sin((d - DAYS[0]).days / 30 * 2 * math.pi)
    return weekend * seasonal * rng.uniform(0.97, 1.03)


def hour_weights(weekend):
    w = list(HOUR_BASE)
    if weekend:
        for h in range(0, 7):
            w[h] *= 0.88
        for h in range(19, 24):
            w[h] *= 1.10
        for h in range(8, 11):
            w[h] *= 0.92
    s = sum(w)
    return [x / s for x in w]


def main():
    out_dir = Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/telco/ods_local")
    prov_dir = out_dir / "province_cdr"
    cell_dir = out_dir / "cell_cdr"
    prov_dir.mkdir(parents=True, exist_ok=True)
    cell_dir.mkdir(parents=True, exist_ok=True)

    rng = random.Random(SEED)

    # 1. 全国 30 天 × 24 小时基准流量（与 gen_data.py 完全一致的随机序列消费顺序）
    daily = {}
    for d in DAYS:
        weights = hour_weights(d.weekday() >= 5)
        total = NATIONAL_DAILY * day_factor(d, rng)
        daily[d.isoformat()] = [total * w * rng.uniform(0.97, 1.03) for w in weights]

    total_weight = sum(p[2] for p in PROVINCES)
    prov_shares = {p[0]: p[2] / total_weight for p in PROVINCES}
    user_shares = {p[0]: p[2] * rng.uniform(0.74, 1.32) for p in PROVINCES}
    total_user_weight = sum(user_shares.values())
    user_shares = {k: v / total_user_weight for k, v in user_shares.items()}

    # 2. 420 个重点监控小区静态维表（保持与 gen_data.py 完全同序）
    cells = []
    for i in range(1, 421):
        province, region, weight = rng.choices(PROVINCES, weights=[p[2] for p in PROVINCES])[0]
        city = rng.choice(CITIES[province])
        area = rng.choice(AREAS)
        ctype, generation, _ = rng.choices(CELL_TYPES, weights=[c[2] for c in CELL_TYPES])[0]
        if generation == "5G":
            bandwidth = rng.choice([2000, 3000, 4000] if ctype == "5G宏站" else [1000, 1600])
        else:
            bandwidth = rng.choice([800, 1000] if ctype == "4G宏站" else [300, 500])
        base_util = rng.gauss(0.55, 0.19) + rng.uniform(-0.015, 0.02)
        base_util += 0.055 if generation == "4G" else -0.02
        base_util = soften(clamp(base_util, 0.10, 1.6))
        users = int(clamp(rng.gauss(4200, 2100), 600, 12000))
        trend = [round(clamp(base_util + rng.gauss(0, 0.055), 0.05, 0.99) * 100, 1) for _ in range(7)]
        util = {
            "today": round(base_util * 100, 1),
            "7d": round(soften(clamp(base_util * 1.03 + rng.uniform(-0.012, 0.012), 0.05, 1.6)) * 100, 1),
            "30d": round(soften(clamp(base_util * 1.06 + rng.uniform(-0.012, 0.012), 0.05, 1.6)) * 100, 1),
        }
        cells.append({
            "id": f"C{i:04d}",
            "name": f"{city}{area}{ctype}",
            "city": city,
            "province": province,
            "region": region,
            "type": ctype,
            "generation": generation,
            "bandwidthMbps": bandwidth,
            "users": users,
            "baseUtil": round(base_util * 100, 1),
            "utilization": util,
            "trend": trend,
        })

    for c in cells:
        u = c["utilization"]["today"] / 100.0
        busy_bps = u * c["bandwidthMbps"] * 1e6
        day_bytes = busy_bps * 3600 / 0.092 / 8
        c["trafficBytes"] = int(day_bytes * rng.uniform(0.9, 1.12))
        c["busyMbps"] = round(busy_bps / 1e6, 1)

    # 3. 写出 province_cdr 原始 ODS CSV（30 文件，267,840 行）
    #    严格守恒：每日每小时各省切片求和 == daily[date][hour] * prov_share
    cdr_rng = random.Random(SEED + 99)
    prov_rows_written = 0
    for di, d in enumerate(DAYS):
        d_str = d.isoformat()
        # 5G 占比随 30 天温和抬升：65.2% -> 68.4%，华东/华南略高
        base_5g = 0.652 + (di / 29.0) * 0.032
        fpath = prov_dir / f"cdr_{d_str}.csv"
        lines = ["date,hour,region,province,generation,biz_type,traffic_bytes,users"]
        for h in range(24):
            nat_h = daily[d_str][h]
            for pname, region, _ in PROVINCES:
                prov_h = nat_h * prov_shares[pname]
                share_5g = clamp(base_5g + (0.008 if region in ("华东", "华南") else -0.003), 0.55, 0.78)
                prov_users_h = max(100, round(186_400_000 * user_shares[pname] / 24.0))
                rem_bytes = round(prov_h)
                slices = []
                for gi, (gen, g_ratio) in enumerate([("5G", share_5g), ("4G", 1.0 - share_5g)]):
                    for bi, (biz, b_ratio) in enumerate(BIZ_WEIGHTS):
                        slices.append((gen, biz, g_ratio * b_ratio))
                acc = 0
                for idx, (gen, biz, ratio) in enumerate(slices):
                    if idx == len(slices) - 1:
                        val = max(0, rem_bytes - acc)
                    else:
                        val = max(0, round(rem_bytes * ratio))
                        acc += val
                    u_cnt = max(10, round(prov_users_h * ratio))
                    lines.append(f"{d_str},{h},{region},{pname},{gen},{biz},{val},{u_cnt}")
                    prov_rows_written += 1
        fpath.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 4. 写出 cell_cdr 原始 ODS CSV（30 文件，302,400 行）
    #    确保每个小区在 today(第29天) 峰值小时等于 utilization.today，
    #    在 7d 内峰值小时等于 utilization.7d，在 30d 内峰值小时等于 utilization.30d，
    #    且 today 24 小时字节累加精确等于 trafficBytes。
    cell_rows_written = 0
    hw_norm = hour_weights(False)
    peak_hw = max(hw_norm)
    for di, d in enumerate(DAYS):
        d_str = d.isoformat()
        fpath = cell_dir / f"cell_{d_str}.csv"
        lines = [
            "date,hour,cell_id,cell_name,city,province,region,cell_type,generation,bandwidth_mbps,users,traffic_bytes,util_pct"
        ]
        for c in cells:
            u_today = c["utilization"]["today"]
            u_7d = c["utilization"]["7d"]
            u_30d = c["utilization"]["30d"]
            if di == 29:
                day_peak = u_today
            elif di == 25:
                day_peak = u_7d
            elif di == 10:
                day_peak = u_30d
            elif di >= 23:
                day_peak = min(u_7d, c["trend"][di - 23])
            else:
                day_peak = clamp(u_today * cdr_rng.uniform(0.86, 1.0), 8.0, u_30d)

            day_total_bytes = c["trafficBytes"] if di == 29 else round(c["trafficBytes"] * cdr_rng.uniform(0.90, 1.08))
            acc_b = 0
            for h in range(24):
                if h == 23:
                    b = max(0, day_total_bytes - acc_b)
                else:
                    b = max(0, round(day_total_bytes * hw_norm[h]))
                    acc_b += b
                # 20:00 达到当天峰值利用率，其余小时按潮汐权重缩放
                u_h = round(day_peak if h == 20 else day_peak * (hw_norm[h] / peak_hw), 1)
                lines.append(
                    f"{d_str},{h},{c['id']},{c['name']},{c['city']},{c['province']},{c['region']},"
                    f"{c['type']},{c['generation']},{c['bandwidthMbps']},{c['users']},{b},{u_h}"
                )
                cell_rows_written += 1
        fpath.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 5. 保存维表元数据（供 HBase 装载脚本关联城市/用户份额/同比基准）
    region_bias = {"华东": 1.2, "华南": 0.8, "华北": 0.2, "华中": 0.5, "西南": 0.9, "西北": -0.6, "东北": -1.1}
    meta = {
        "seed": SEED,
        "dateStart": DAYS[0].isoformat(),
        "dateEnd": DAYS[-1].isoformat(),
        "regions": REGIONS,
        "provinces": [{"name": p[0], "region": p[1], "weight": p[2], "userShare": user_shares[p[0]]} for p in PROVINCES],
        "regionBias": region_bias,
        "cells": cells,
        "odsProvinceRows": prov_rows_written,
        "odsCellRows": cell_rows_written,
        "odsTotalRows": prov_rows_written + cell_rows_written,
    }
    (out_dir / "dim_metadata.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Generated ODS CSV in {out_dir}")
    print(f"  province_cdr rows: {prov_rows_written:,} (30 files)")
    print(f"  cell_cdr rows    : {cell_rows_written:,} (30 files)")
    print(f"  total ODS rows   : {prov_rows_written + cell_rows_written:,}")


if __name__ == "__main__":
    main()
