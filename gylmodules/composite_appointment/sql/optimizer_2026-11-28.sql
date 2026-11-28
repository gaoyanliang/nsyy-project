-- ============================================================
-- 综合预约模块索引优化脚本（2026-11-28）
-- 执行方式：由运维手动在线上执行，本脚本不在代码中自动执行
-- 目标库：nsyy_gyl
-- 当前线上规模：
--   appt_schedules        150,403 行 / Data 8.5MB / Index 10.0MB
--   appt_schedules_doctor 471,801 行 / Data 24.6MB / Index 31.0MB
-- 说明：表本身不大，加索引是为了消除全表扫描，不是为了解决表体积
-- ============================================================

-- ------------------------------------------------------------
-- 步骤 0：执行前确认（只读，先跑一遍看结果）
-- ------------------------------------------------------------
SHOW INDEX FROM nsyy_gyl.appt_schedules;
SHOW INDEX FROM nsyy_gyl.appt_schedules_doctor;

-- 确认没有重复索引后再执行下面的 ADD INDEX

-- ------------------------------------------------------------
-- 步骤 1：appt_schedules 增加 (pid, shift_date) 复合索引
-- 用途：query_docs_in_the_same_project / query_proj_info / cache_capacity
--       按项目 + 日期范围查询目前全表扫描
-- ------------------------------------------------------------
ALTER TABLE nsyy_gyl.appt_schedules
  ADD INDEX idx_pid_date (pid, shift_date);

-- ------------------------------------------------------------
-- 步骤 2：appt_schedules 增加 (did, shift_date) 复合索引
-- 用途：按医生 + 日期范围查排班，以及 status 更新定位
-- ------------------------------------------------------------
ALTER TABLE nsyy_gyl.appt_schedules
  ADD INDEX idx_did_date (did, shift_date);

-- ------------------------------------------------------------
-- 步骤 3：appt_schedules_doctor 增加 (shift_date, status) 复合索引
-- 用途：检查目标周是否有有效排班的预检查询（status=1 过滤）
-- 注：现有 UNIQUE(did, shift_date, shift_type) 已覆盖 did+date，
--     此索引服务于不带 did 的按日期扫描
-- ------------------------------------------------------------
ALTER TABLE nsyy_gyl.appt_schedules_doctor
  ADD INDEX idx_date_status (shift_date, status);

-- ------------------------------------------------------------
-- 步骤 4：执行后验证
-- ------------------------------------------------------------
SHOW INDEX FROM nsyy_gyl.appt_schedules;
SHOW INDEX FROM nsyy_gyl.appt_schedules_doctor;

-- 对比优化前后（在业务低峰执行，观察 rows 与 Extra）
EXPLAIN SELECT distinct d.* FROM nsyy_gyl.appt_doctor d
  JOIN nsyy_gyl.appt_schedules s ON s.did = d.id
  WHERE s.pid = 1 AND s.shift_date >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)
    AND d.his_status = 1 ORDER BY d.id;

-- ------------------------------------------------------------
-- 步骤 5（可选）：收缩碎片，回收 Data_free
-- 当前 appt_schedules Data_free=4MB, appt_schedules_doctor Data_free=7MB
-- OPTIMIZE 会锁表，务必在停机窗口或低峰执行；不做也不影响功能
-- ------------------------------------------------------------
-- OPTIMIZE TABLE nsyy_gyl.appt_schedules;
-- OPTIMIZE TABLE nsyy_gyl.appt_schedules_doctor;
