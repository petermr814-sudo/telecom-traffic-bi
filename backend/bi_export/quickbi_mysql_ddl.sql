-- 阿里云 Quick BI 标准分析数据集 MySQL 建表脚本（与 HBase telco:* 指标口径完全一致）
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
