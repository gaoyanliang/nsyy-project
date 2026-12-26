-- 康复排班模块建表脚本（MySQL 8 / InnoDB / utf8mb4）
-- 库：nsyy_gyl（沿用 GYL_DB_* 配置）
-- 设计口径：无批次表与 batch_id；名单一次性维护+页面增删改；
--           rehab_calendar 只存例外日，普通工作日/周末由 weekday() 推导。
-- 本脚本 CREATE TABLE IF NOT EXISTS，可重复执行；存量库需按 README/迁移说明 ALTER。
--
-- ============================================================
-- 本模块表一览（共 6 张，均由本脚本定义；库 nsyy_gyl）
-- rehab_staff       康复人员档案：一部(12496)/二部(12497)的治疗师与评估师，含 HIS 账号（文本保留前导 0）、入职/离职日期、年假天数；名单一次性导入后在页面增删改，离职/未入职日期不排班。
-- rehab_calendar    排班日历例外日：只存节假日(holiday)与调休补班(makeup_workday)；普通工作日/周末由 weekday() 推导，不逐年配置，新年只需补内置常量。
-- rehab_schedule    排班明细：最小粒度=人×半天(AM/PM)，含 admin/duty/comp_leave/annual_leave 四类 slot_type、generated/manual 来源、夏冬时段；周视图直接查此表，人工行以 source=manual 标识。
-- rehab_comp_credit 调休额度台账：值班半天数（周六PM/周日全天/节假日每半天）折算成额度，valid_from/until 是消费窗口；由 rehab_schedule.credit_key 关联，优先消费整天。
-- rehab_change_log  审计日志：名单导入/增删改、排班生成/编辑/删除、回填等所有写操作与业务数据同事务写入，记录操作人、动作、目标、前后值；页面「操作记录」读此表。
-- rehab_admin       管理员名单：三位种子超级管理员(is_super=1)，可增删普通管理员；接口 operator 姓名与可选 his_account/oa_username/emp_nub 任一命中即放行（空值不参与匹配，OA 登录人姓名可能不在表内），普通管理员只能改业务数据。
-- ============================================================

CREATE TABLE IF NOT EXISTS rehab_staff (
    staff_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    dept_code VARCHAR(16) NOT NULL COMMENT '12496=康复治疗一部 12497=康复治疗二部',
    dept_name VARCHAR(64) NOT NULL DEFAULT '' COMMENT '科室完整名称，按 dept_code 自动填充',
    staff_name VARCHAR(64) NOT NULL,
    his_account VARCHAR(32) NOT NULL DEFAULT '' COMMENT 'HIS 账号，文本保留前导 0',
    role VARCHAR(16) NOT NULL COMMENT 'therapist=治疗师 assessor=评估师',
    hire_date DATE NOT NULL COMMENT '入职日期，之前不排班',
    leave_date DATE NULL COMMENT '离职日期，之后不排班',
    annual_leave_days INT NOT NULL DEFAULT 5 COMMENT '每年年假天数（1天=2个半天），可按人覆盖',
    source VARCHAR(16) NOT NULL DEFAULT 'imported',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (staff_id),
    UNIQUE KEY uk_rehab_staff_identity (dept_code, staff_name, role),
    KEY idx_rehab_staff_dept_role (dept_code, role),
    KEY idx_rehab_staff_his (his_account)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='康复科工作人员名单';

CREATE TABLE IF NOT EXISTS rehab_calendar (
    cal_date DATE NOT NULL COMMENT '仅存例外日：节假日/调休补班',
    day_type VARCHAR(20) NOT NULL COMMENT 'holiday/makeup_workday',
    holiday_name VARCHAR(64) NOT NULL DEFAULT '',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (cal_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='康复排班日历（仅例外日）';

CREATE TABLE IF NOT EXISTS rehab_schedule (
    schedule_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    cal_date DATE NOT NULL,
    slot VARCHAR(2) NOT NULL COMMENT 'AM/PM',
    dept_code VARCHAR(16) NOT NULL COMMENT '12496/12497',
    staff_id BIGINT UNSIGNED NOT NULL,
    role VARCHAR(16) NOT NULL,
    slot_type VARCHAR(16) NOT NULL COMMENT 'admin/duty/comp_leave/annual_leave',
    season VARCHAR(8) NOT NULL,
    time_range VARCHAR(32) NOT NULL DEFAULT '',
    holiday_name VARCHAR(64) NOT NULL DEFAULT '',
    credit_key VARCHAR(64) NOT NULL DEFAULT '' COMMENT 'comp_leave 关联的调休额度',
    source VARCHAR(16) NOT NULL DEFAULT 'generated' COMMENT 'generated/manual',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (schedule_id),
    UNIQUE KEY uk_rehab_schedule_slot (cal_date, slot, staff_id),
    KEY idx_rehab_schedule_query (dept_code, cal_date, slot_type),
    KEY idx_rehab_schedule_staff (staff_id, cal_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='康复排班明细（最小单位半天）';

CREATE TABLE IF NOT EXISTS rehab_comp_credit (
    credit_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    credit_key VARCHAR(64) NOT NULL,
    staff_id BIGINT UNSIGNED NOT NULL,
    dept_code VARCHAR(16) NOT NULL,
    role VARCHAR(16) NOT NULL,
    source_date DATE NOT NULL COMMENT '产生额度的值班日期',
    source_type VARCHAR(20) NOT NULL COMMENT 'saturday/sunday/holiday',
    earned_half_days INT NOT NULL,
    remaining_half_days INT NOT NULL,
    valid_from DATE NOT NULL,
    valid_until DATE NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (credit_id),
    UNIQUE KEY uk_rehab_credit_key (credit_key),
    KEY idx_rehab_credit_staff (staff_id, valid_from)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='值班产生的调休额度台账';

-- 数据修改审计记录：所有写操作与业务数据同事务写入，业务提交才留痕。
-- operator 由接口入参传入（缺省「刘春敏」），将来 OA 嵌入后由 OA 传入账号。
CREATE TABLE IF NOT EXISTS rehab_change_log (
    log_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    op_time DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '操作时间（本地时间）',
    operator VARCHAR(64) NOT NULL DEFAULT '刘春敏' COMMENT '操作人账号，接口 operator 入参',
    action VARCHAR(32) NOT NULL COMMENT 'staff_import/staff_update/staff_delete/schedule_upsert/schedule_delete/backfill',
    target_type VARCHAR(24) NOT NULL COMMENT 'staff/schedule/range',
    target_key VARCHAR(128) NOT NULL DEFAULT '' COMMENT '对象标识，如 staff:12 / 2026-12-14|AM|12',
    summary VARCHAR(255) NOT NULL DEFAULT '' COMMENT '变更摘要，可直接展示',
    before_value TEXT NULL COMMENT '变更前字段 JSON',
    after_value TEXT NULL COMMENT '变更后字段 JSON',
    PRIMARY KEY (log_id),
    KEY idx_rehab_log_time (op_time),
    KEY idx_rehab_log_action_time (action, op_time),
    KEY idx_rehab_log_operator_time (operator, op_time)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='康复排班数据修改审计记录';

-- 管理员：三位种子管理员为超级管理员（可新增/删除管理员）；
-- 后续新增的管理员均为普通管理员，只能改排班/名单/审计内的业务数据。
-- INSERT IGNORE 保证存量库重复执行不会覆盖已有管理员的等级。
CREATE TABLE IF NOT EXISTS rehab_admin (
    admin_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    admin_name VARCHAR(64) NOT NULL COMMENT '管理员姓名，作为接口 operator 入参',
    his_account VARCHAR(32) NOT NULL DEFAULT '' COMMENT 'HIS 账号（OA 的 his_no），权限匹配键之一',
    oa_username VARCHAR(64) NOT NULL DEFAULT '' COMMENT 'OA 登录账号（username），权限匹配键之一',
    emp_nub VARCHAR(32) NOT NULL DEFAULT '' COMMENT 'OA 工号（emp_nub），权限匹配键之一',
    is_super TINYINT(1) NOT NULL DEFAULT 0 COMMENT '1=超级管理员，可新增管理员',
    created_by VARCHAR(64) NOT NULL DEFAULT '',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (admin_id),
    UNIQUE KEY uk_rehab_admin_name (admin_name),
    KEY idx_rehab_admin_his (his_account),
    KEY idx_rehab_admin_oa (oa_username),
    KEY idx_rehab_admin_emp (emp_nub)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='康复排班管理员名单';

-- 存量库增量迁移（2026-12-20）：OA 嵌入后按姓名/HIS账号/OA账号/工号任一匹配管理员。
-- information_schema 判空后再 ALTER，可重复执行；空值不参与匹配（见 store.is_admin）。
SET @col_exists = (SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_admin' AND COLUMN_NAME = 'oa_username');
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE rehab_admin ADD COLUMN oa_username VARCHAR(64) NOT NULL DEFAULT '''' COMMENT ''OA 登录账号（username），权限匹配键之一'' AFTER his_account',
    'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;
SET @col_exists = (SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_admin' AND COLUMN_NAME = 'emp_nub');
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE rehab_admin ADD COLUMN emp_nub VARCHAR(32) NOT NULL DEFAULT '''' COMMENT ''OA 工号（emp_nub），权限匹配键之一'' AFTER oa_username',
    'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;
SET @idx_exists = (SELECT COUNT(*) FROM information_schema.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_admin' AND INDEX_NAME = 'idx_rehab_admin_oa');
SET @sql = IF(@idx_exists = 0,
    'ALTER TABLE rehab_admin ADD KEY idx_rehab_admin_oa (oa_username)',
    'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;
SET @idx_exists = (SELECT COUNT(*) FROM information_schema.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_admin' AND INDEX_NAME = 'idx_rehab_admin_emp');
SET @sql = IF(@idx_exists = 0,
    'ALTER TABLE rehab_admin ADD KEY idx_rehab_admin_emp (emp_nub)',
    'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 存量库增量迁移（2026-12-20）：人员档案增加科室完整名称，按 dept_code 回填。
SET @col_exists = (SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_staff' AND COLUMN_NAME = 'dept_name');
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE rehab_staff ADD COLUMN dept_name VARCHAR(64) NOT NULL DEFAULT '''' COMMENT ''科室完整名称，按 dept_code 自动填充'' AFTER dept_code',
    'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;
UPDATE rehab_staff SET dept_name = CASE dept_code WHEN '12496' THEN '康复治疗一部' WHEN '12497' THEN '康复治疗二部' ELSE dept_name END WHERE dept_name = '';

-- 崔世阳不在现有人员名单中，HIS 账号留空；后续可在库里补录。
INSERT IGNORE INTO rehab_admin (admin_name, his_account, is_super, created_by) VALUES
('王辉', '0395', 1, 'system'), ('刘春敏', '0392', 1, 'system'), ('崔世阳', '0408', 1, 'system');

-- rehab_batch 已移除：数据导入一次性完成，后续在页面维护人员与排班，
-- 回填幂等改为按日期区间重建，不再需要批次追踪。
