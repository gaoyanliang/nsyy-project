-- ============================================================
-- 综合预约模块历史排班归档脚本（备选，2026-11-28）
-- ⚠️ 当前线上规模仅 15万 / 47万行、约 40MB，加索引后性能已足够
-- ⚠️ 本脚本仅在确认查询仍然缓慢、确有归档必要时才执行
-- ⚠️ 全部操作由运维手动执行，代码中不会自动调用
-- 原则：历史数据保留在归档表，不做物理删除
-- ============================================================

-- ------------------------------------------------------------
-- 步骤 0：归档前确认
-- ------------------------------------------------------------
SELECT 'appt_schedules' AS tbl, COUNT(*) AS total,
       SUM(shift_date < DATE_SUB(CURDATE(), INTERVAL 90 DAY)) AS to_archive
FROM nsyy_gyl.appt_schedules
UNION ALL
SELECT 'appt_schedules_doctor', COUNT(*),
       SUM(shift_date < DATE_SUB(CURDATE(), INTERVAL 90 DAY))
FROM nsyy_gyl.appt_schedules_doctor;

-- ------------------------------------------------------------
-- 步骤 1：创建归档表（结构复制，不含 AUTO_INCREMENT 与唯一键
--         以容纳历史重复；如需保留约束可去掉下面 ALTER）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS nsyy_gyl.appt_schedules_archive LIKE nsyy_gyl.appt_schedules;
CREATE TABLE IF NOT EXISTS nsyy_gyl.appt_schedules_doctor_archive LIKE nsyy_gyl.appt_schedules_doctor;

-- ------------------------------------------------------------
-- 步骤 2：分批归档（每次 1 万行，循环执行直到 affected rows = 0）
-- 用事务保证「先插入归档表 → 再从主表删除」的原子性
-- ------------------------------------------------------------
-- 2a 诊室排班
START TRANSACTION;
INSERT INTO nsyy_gyl.appt_schedules_archive
  SELECT * FROM nsyy_gyl.appt_schedules
  WHERE shift_date < DATE_SUB(CURDATE(), INTERVAL 90 DAY)
  ORDER BY sid LIMIT 10000;

DELETE FROM nsyy_gyl.appt_schedules
  WHERE shift_date < DATE_SUB(CURDATE(), INTERVAL 90 DAY)
  ORDER BY sid LIMIT 10000;
COMMIT;
-- 重复执行 2a 直到 INSERT affected rows = 0

-- 2b 医生排班
START TRANSACTION;
INSERT INTO nsyy_gyl.appt_schedules_doctor_archive
  SELECT * FROM nsyy_gyl.appt_schedules_doctor
  WHERE shift_date < DATE_SUB(CURDATE(), INTERVAL 90 DAY)
  ORDER BY dsid LIMIT 10000;

DELETE FROM nsyy_gyl.appt_schedules_doctor
  WHERE shift_date < DATE_SUB(CURDATE(), INTERVAL 90 DAY)
  ORDER BY dsid LIMIT 10000;
COMMIT;
-- 重复执行 2b 直到 INSERT affected rows = 0

-- ⚠️ 警告：INSERT ... SELECT 与 DELETE 的 LIMIT 必须基于同一排序键，
--    且归档期间不能有并发写入历史日期，否则可能漏归档。
--    建议在低峰期、且确认无历史排班编辑操作后执行。

-- ------------------------------------------------------------
-- 步骤 3：归档后校验（两表之和应等于归档前总数）
-- ------------------------------------------------------------
SELECT (SELECT COUNT(*) FROM nsyy_gyl.appt_schedules) +
       (SELECT COUNT(*) FROM nsyy_gyl.appt_schedules_archive) AS schedules_total,
       (SELECT COUNT(*) FROM nsyy_gyl.appt_schedules_doctor) +
       (SELECT COUNT(*) FROM nsyy_gyl.appt_schedules_doctor_archive) AS doctor_total;

-- ------------------------------------------------------------
-- 步骤 4：重置自增值（sid/dsid 已确认无外部引用，安全）
-- 归档后主表行数很少，自增值可回到合理范围
-- ------------------------------------------------------------
ALTER TABLE nsyy_gyl.appt_schedules AUTO_INCREMENT = 1;
ALTER TABLE nsyy_gyl.appt_schedules_doctor AUTO_INCREMENT = 1;

-- ------------------------------------------------------------
-- 步骤 5：历史数据查询入口（如需查历史，改查归档表）
-- 例：SELECT * FROM nsyy_gyl.appt_schedules_archive WHERE shift_date = '2025-06-01';
-- ============================================================
