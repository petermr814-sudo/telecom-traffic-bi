#!/usr/bin/env bash
set -e
source /etc/profile.d/bigdata.sh

TELCO_DIR=/opt/telco
MR_DIR=$TELCO_DIR/mapreduce
BUILD_DIR=$TELCO_DIR/build
JAR_PATH=$TELCO_DIR/telco-mr.jar
ODS_LOCAL=$TELCO_DIR/ods_local
PY_BIN=$TELCO_DIR/venv/bin/python

mkdir -p "$BUILD_DIR" "$ODS_LOCAL"

echo "=== [1/6] 编译 5 个 Hadoop MapReduce 作业源码 ==="
rm -rf "$BUILD_DIR"/*
javac -cp "$(hadoop classpath)" -d "$BUILD_DIR" \
  "$MR_DIR/TrafficHourlyAgg.java" \
  "$MR_DIR/ProvinceTrafficRank.java" \
  "$MR_DIR/CellUtilizationAgg.java" \
  "$MR_DIR/FiveGShareDaily.java" \
  "$MR_DIR/UserFlowProfile.java"
jar -cvf "$JAR_PATH" -C "$BUILD_DIR" .
ls -lh "$JAR_PATH"

echo "=== [2/6] 生成 30 天 ODS 原始电信话单 CSV ==="
"$PY_BIN" "$TELCO_DIR/scripts/gen_ods_cdr.py" "$ODS_LOCAL"

echo "=== [3/6] 上传 ODS 原始话单至 HDFS (/telco/ods) ==="
hdfs dfs -rm -r -f /telco/ods/province_cdr /telco/ods/cell_cdr /telco/agg /telco/dwd
hdfs dfs -mkdir -p /telco/ods/province_cdr /telco/ods/cell_cdr /telco/agg /telco/dwd
hdfs dfs -put "$ODS_LOCAL/province_cdr/"*.csv /telco/ods/province_cdr/
hdfs dfs -put "$ODS_LOCAL/cell_cdr/"*.csv /telco/ods/cell_cdr/
hdfs dfs -du -h /telco/ods

echo "=== [4/6] 依次提交 Hadoop YARN MapReduce 分布式计算作业 ==="
echo "{}" > "$TELCO_DIR/job_stats.json"

run_mr() {
  local jid="$1"
  local cls="$2"
  local inp="$3"
  local outp="$4"
  local rows="$5"
  local start_hm
  start_hm=$(date +"%Y-%m-%d %H:%M")
  local t0
  t0=$(date +%s)
  echo ">>> Running $jid ($cls): $inp -> $outp"
  hadoop jar "$JAR_PATH" "$cls" "$inp" "$outp"
  local t1
  t1=$(date +%s)
  local dt=$((t1 - t0))
  local dur
  if [ "$dt" -ge 60 ]; then
    dur="$((dt / 60))m $(printf '%02d' $((dt % 60)))s"
  else
    dur="${dt}s"
  fi
  echo "<<< Finished $jid in $dur"
  "$PY_BIN" - <<PY
import json
p = "$TELCO_DIR/job_stats.json"
d = json.load(open(p, encoding="utf-8"))
d["$jid"] = {"status": "成功", "startTime": "$start_hm", "duration": "$dur", "rows": $rows}
json.dump(d, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
PY
}

run_mr "JOB-2311" "TrafficHourlyAgg"    "/telco/ods/province_cdr" "/telco/agg/hourly"   267840
run_mr "JOB-2310" "ProvinceTrafficRank" "/telco/ods/province_cdr" "/telco/agg/province" 267840
run_mr "JOB-2309" "CellUtilizationAgg"  "/telco/ods/cell_cdr"     "/telco/agg/cell"     302400
run_mr "JOB-2308" "FiveGShareDaily"     "/telco/ods/province_cdr" "/telco/agg/fiveg"    267840
run_mr "JOB-2306" "UserFlowProfile"     "/telco/ods/province_cdr" "/telco/dwd/user"     267840

echo "=== [5/6] 将 HDFS 聚合结果装载至 HBase (telco:*) ==="
"$PY_BIN" "$TELCO_DIR/scripts/load_hbase.py"

echo "=== [6/6] 导出 Quick BI 标准分析表 (CSV + MySQL DDL) ==="
"$PY_BIN" "$TELCO_DIR/scripts/export_quickbi.py"

echo "=== ALL PIPELINE STAGES COMPLETED ==="
hdfs dfs -ls -R /telco/agg /telco/dwd
