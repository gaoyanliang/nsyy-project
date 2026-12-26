-- 康复临床业务模块建表脚本（MySQL 8 / InnoDB / utf8mb4）
-- 库：nsyy_gyl（沿用 GYL_DB_* 配置），与排班/文书共用同一库。
-- 设计基线：data/REHAB_SYSTEM_DESIGN.md v2.1（Phase 0）。
-- 本脚本 CREATE TABLE IF NOT EXISTS，可重复执行；全部写操作复用 rehab_change_log 审计表。
--
-- 患者标识三层映射（R17 基础，务必区分）：
--   patient_id  住院号   —— 同一患者跨多次入院稳定不变，是「同一个患者」的聚合键；
--   visit_no    病人住院id —— 一次入院唯一，多次入院不同；
--   visit_seq   住院次数 —— 第几次入院，用于时序排序与「第N次住院」展示。
--
-- 表一览（现行 12 张，均由本脚本定义；历史废弃表 rehab_special_item / rehab_assess_session /
-- rehab_treatment_cycle / rehab_treatment_log 不再建表，本脚本末尾统一幂等 DROP）：
--   rehab_visit            住院就诊主数据（HIS 同步，含住院号/病人住院id/住院次数/科室/诊断）
--   rehab_order            康复项目医嘱（幂等，长临/可空结束时间）
--   rehab_sync_state       医嘱抓取增量游标
--   rehab_care_plan        治疗计划（一条医嘱一个；含执行次数累计）
--   rehab_assess_mapping   通用评定单科室+诊断映射表（13 份候选）
--   rehab_assessment       评定单（通用一份 + 特殊命中各一份；特殊判定用常量，无配置表）
--                          （阶段会话表已废弃：期别存 form_record.period，进度走 rehab_task）
--   治疗事实由治疗记录单（rehab_form_record, schema.sheet.kind='log'）承载，
--   rehab_treatment_cycle / rehab_treatment_log 均已停用删除
--   rehab_assignment       每日治疗分配（含 start_status）
--   rehab_swap_request     未开始任务调换申请
--   rehab_task             待办中心
--   rehab_sign_log         医生/患者签名留痕
--   rehab_treatment_item   治疗项目主数据（项目编码/名称/方案/启用/单次时长）

-- ---------------------------------------------------------------------------
-- 1. 住院就诊主数据
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS rehab_visit (
    visit_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    patient_id VARCHAR(64) NOT NULL COMMENT '住院号：同一患者跨多次入院稳定不变（R17 聚合键）',
    visit_no VARCHAR(64) NOT NULL COMMENT '病人住院id：一次入院唯一',
    visit_seq INT NOT NULL DEFAULT 0 COMMENT '住院次数：第几次入院，0=未知',
    patient_name VARCHAR(64) NOT NULL DEFAULT '',
    gender VARCHAR(8) NOT NULL DEFAULT '' COMMENT '性别（男/女），2026-12-18 新增',
    age VARCHAR(16) NOT NULL DEFAULT '' COMMENT '年龄原文（如 49岁/5岁11月），2026-12-18 新增',
    bed_no VARCHAR(32) NOT NULL DEFAULT '' COMMENT '床号，2026-12-18 新增',
    ward_name VARCHAR(64) NOT NULL DEFAULT '' COMMENT '病人病区名称，2026-12-18 新增',
    ward_code VARCHAR(32) NOT NULL DEFAULT '' COMMENT '病人病区ID，2026-12-18 新增',
    dept_code VARCHAR(16) NOT NULL DEFAULT '' COMMENT '患者科室ID',
    dept_name VARCHAR(64) NOT NULL DEFAULT '',
    diagnosis_admit VARCHAR(512) NOT NULL DEFAULT '' COMMENT '入院诊断（含 ICD）',
    diagnosis_discharge VARCHAR(1024) NOT NULL DEFAULT '' COMMENT '出院诊断（多诊断串）',
    admit_date DATE NULL COMMENT '入院日期',
    discharge_date DATE NULL COMMENT '出院日期',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (visit_id),
    UNIQUE KEY uk_rehab_visit_no (visit_no),
    KEY idx_rehab_visit_patient (patient_id, visit_seq),
    KEY idx_rehab_visit_dept (dept_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='康复住院就诊主数据（HIS 同步）';

-- 存量库增量迁移：早期 rehab_visit 可能只有 patient_id(=病人住院id) 无独立住院号列。
-- 用 information_schema 判空后再 ALTER，可重复执行。
SET @col_exists = (SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_visit' AND COLUMN_NAME = 'visit_seq');
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE rehab_visit ADD COLUMN visit_seq INT NOT NULL DEFAULT 0 COMMENT ''住院次数'' AFTER visit_no',
    'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 存量库增量迁移：2026-12-18 新增患者人口学字段（性别/年龄/床号/病区），幂等可重复。
SET @col_exists = (SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_visit' AND COLUMN_NAME = 'gender');
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE rehab_visit ADD COLUMN gender VARCHAR(8) NOT NULL DEFAULT '''' COMMENT ''性别（男/女）'' AFTER patient_name',
    'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;
SET @col_exists = (SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_visit' AND COLUMN_NAME = 'age');
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE rehab_visit ADD COLUMN age VARCHAR(16) NOT NULL DEFAULT '''' COMMENT ''年龄原文'' AFTER gender',
    'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;
SET @col_exists = (SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_visit' AND COLUMN_NAME = 'bed_no');
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE rehab_visit ADD COLUMN bed_no VARCHAR(32) NOT NULL DEFAULT '''' COMMENT ''床号'' AFTER age',
    'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;
SET @col_exists = (SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_visit' AND COLUMN_NAME = 'ward_name');
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE rehab_visit ADD COLUMN ward_name VARCHAR(64) NOT NULL DEFAULT '''' COMMENT ''病人病区名称'' AFTER bed_no',
    'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;
SET @col_exists = (SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_visit' AND COLUMN_NAME = 'ward_code');
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE rehab_visit ADD COLUMN ward_code VARCHAR(32) NOT NULL DEFAULT '''' COMMENT ''病人病区ID'' AFTER ward_name',
    'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- ---------------------------------------------------------------------------
-- 2. 康复项目医嘱
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS rehab_order (
    order_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    his_order_id VARCHAR(64) NOT NULL COMMENT 'HIS 医嘱ID',
    his_version VARCHAR(32) NOT NULL DEFAULT '1' COMMENT 'HIS 医嘱版本号（幂等键之一）',
    patient_id VARCHAR(64) NOT NULL DEFAULT '' COMMENT '住院号',
    visit_no VARCHAR(64) NOT NULL COMMENT '病人住院id',
    order_type VARCHAR(8) NOT NULL COMMENT 'long=长嘱 temp=临嘱',
    item_code VARCHAR(64) NOT NULL DEFAULT '' COMMENT '医嘱项目编码（不参与特殊判定）',
    item_name VARCHAR(128) NOT NULL COMMENT '医嘱名称=执行项目名称（特殊命中依据）',
    start_at DATETIME NULL COMMENT '医嘱开始执行时间',
    end_at DATETIME NULL COMMENT '医嘱结束时间：长嘱在院执行中为空，停止/出院时回填',
    frequency_text VARCHAR(32) NOT NULL DEFAULT '' COMMENT '频次原文：每日一次/每日二次/一次',
    frequency_per_day INT NOT NULL DEFAULT 1 COMMENT '每日次数（解析值，临嘱=1）',
    status VARCHAR(16) NOT NULL DEFAULT 'synced' COMMENT 'synced/active/stopped/completed/cancelled',
    anomaly_flags VARCHAR(255) NOT NULL DEFAULT '' COMMENT '历史导入异常标记（逗号分隔）：已撤销但有收费/已执行但结束时间为空，供人工核查',
    dept_code VARCHAR(16) NOT NULL DEFAULT '',
    dept_name VARCHAR(64) NOT NULL DEFAULT '',
    diagnosis VARCHAR(512) NOT NULL DEFAULT '' COMMENT '诊断（用于 R5 映射，含 ICD）',
    raw_json TEXT NULL COMMENT '原始医嘱行 JSON（联调追溯）',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (order_id),
    UNIQUE KEY uk_rehab_order_version (his_order_id, his_version),
    KEY idx_rehab_order_visit (visit_no, order_type),
    KEY idx_rehab_order_patient (patient_id),
    KEY idx_rehab_order_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='康复项目医嘱（HIS 同步，幂等）';

-- ---------------------------------------------------------------------------
-- 3. 抓取增量游标
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS rehab_sync_state (
    sync_key VARCHAR(64) NOT NULL COMMENT '游标键，如 rehab_order_update_time',
    `last_value` VARCHAR(64) NOT NULL DEFAULT '' COMMENT '上次成功抓取到的最大值（MySQL 8 保留字，须反引号）',
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (sync_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='康复医嘱抓取增量游标';

-- ---------------------------------------------------------------------------
-- 4. 治疗计划（一条医嘱一个，A1）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS rehab_care_plan (
    plan_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    patient_id VARCHAR(64) NOT NULL COMMENT '住院号',
    visit_no VARCHAR(64) NOT NULL COMMENT '病人住院id',
    his_order_id VARCHAR(64) NOT NULL COMMENT '来源医嘱ID',
    order_type VARCHAR(8) NOT NULL COMMENT 'long/temp',
    item_code VARCHAR(64) NOT NULL DEFAULT '',
    item_name VARCHAR(128) NOT NULL,
    start_at DATETIME NULL,
    end_at DATETIME NULL,
    next_treat_at DATETIME NULL COMMENT '与患者约定下次治疗时间（执行完可改）',
    planned_sessions INT NOT NULL DEFAULT 0 COMMENT '预计次数（历史可估算，长嘱在院中为0）',
    done_sessions INT NOT NULL DEFAULT 0 COMMENT '已完成次数（执行记录累计）',
    done_days INT NOT NULL DEFAULT 0 COMMENT '有执行记录的不同日期数（R4/R7 分期依据）',
    is_first TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否该住院最早开始的计划（通用评定 D 依据）',
    owner_staff_id BIGINT UNSIGNED NULL COMMENT '主责治疗师',
    need_review TINYINT(1) NOT NULL DEFAULT 0 COMMENT '需人工复核（如老数据强制映射）',
    special_type VARCHAR(16) NOT NULL DEFAULT '' COMMENT '命中特殊项目：swallow/speech/cognitive，空=普通',
    status VARCHAR(16) NOT NULL DEFAULT 'draft' COMMENT 'draft/active/paused/completed/cancelled/stopped',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (plan_id),
    UNIQUE KEY uk_rehab_plan_order (his_order_id),
    KEY idx_rehab_plan_visit (visit_no, is_first),
    KEY idx_rehab_plan_patient (patient_id),
    KEY idx_rehab_plan_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='康复治疗计划（一条医嘱一个）';

-- ---------------------------------------------------------------------------
-- 5. 通用评定单科室+诊断映射表（R5，13 份候选）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS rehab_assess_mapping (
    mapping_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    sheet_code VARCHAR(64) NOT NULL COMMENT '评定单模板标识（13 份通用）',
    sheet_name VARCHAR(128) NOT NULL DEFAULT '',
    clinical_group VARCHAR(32) NOT NULL COMMENT '临床大类：神经/骨关节/心肺/疼痛/妇产/肿瘤/烧伤',
    icd_prefixes VARCHAR(512) NOT NULL DEFAULT '' COMMENT 'ICD 前缀，逗号分隔（骨病/肿瘤全量枚举约 391 字符）',
    diag_keywords VARCHAR(255) NOT NULL DEFAULT '' COMMENT '诊断关键词，逗号分隔',
    dept_keywords VARCHAR(255) NOT NULL DEFAULT '' COMMENT '科室关键词，逗号分隔',
    priority INT NOT NULL DEFAULT 100 COMMENT '组内容错时优先级，越小越优先',
    enabled TINYINT(1) NOT NULL DEFAULT 1,
    PRIMARY KEY (mapping_id),
    UNIQUE KEY uk_rehab_mapping_sheet (sheet_code),
    KEY idx_rehab_mapping_group (clinical_group, priority)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='通用评定单科室+诊断映射表';

-- 存量库增量迁移：icd_prefixes 原 VARCHAR(255) 装不下骨病/肿瘤全量 ICD 枚举（约 391 字符），
-- 幂等扩到 512；新建库上面的定义已是 512，本语句对其无副作用。
SET @icd_len = (SELECT CHARACTER_MAXIMUM_LENGTH FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_assess_mapping'
      AND COLUMN_NAME = 'icd_prefixes');
SET @sql = IF(@icd_len IS NOT NULL AND @icd_len < 512,
    'ALTER TABLE rehab_assess_mapping MODIFY COLUMN icd_prefixes VARCHAR(512) NOT NULL DEFAULT '''' COMMENT ''ICD 前缀，逗号分隔（骨病/肿瘤全量枚举约 391 字符）''',
    'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- ---------------------------------------------------------------------------
-- 6. 特殊项目配置（R6/R11）——已改为常量，不再建表
-- ---------------------------------------------------------------------------
-- rehab_special_item 已废弃：吞咽/言语/认知的关键词、优先级、候选模板统一放
-- clinical_config.py 的 SPECIAL_KEYWORDS / SPECIAL_PRIORITY / SPECIAL_CANDIDATES（不可变常量）。
-- 生产判定 rules.detect_special() 从读 DB 改为纯常量，判定口径固定、可复现，省一张表与一次查询。
-- 新库不再建表；存量库若仍有 rehab_special_item（3 行），确认无引用后可手动 DROP，本脚本不主动删除。

-- ---------------------------------------------------------------------------
-- 7. 评定单（通用一份 + 特殊命中各一份）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS rehab_assessment (
    assessment_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    patient_id VARCHAR(64) NOT NULL COMMENT '住院号',
    visit_no VARCHAR(64) NOT NULL COMMENT '病人住院id',
    plan_id BIGINT UNSIGNED NOT NULL COMMENT '触发计划',
    kind VARCHAR(16) NOT NULL COMMENT 'general=通用 special=特殊',
    special_type VARCHAR(16) NOT NULL DEFAULT '',
    template_code VARCHAR(64) NOT NULL DEFAULT '' COMMENT '最终选定 sheet_code',
    template_candidates VARCHAR(512) NOT NULL DEFAULT '' COMMENT '候选 sheet_code（多选一）',
    phase_count INT NOT NULL DEFAULT 1 COMMENT '阶段数：1 或 3（R4）',
    pick_mode VARCHAR(16) NOT NULL DEFAULT 'auto' COMMENT 'auto/history_random/manual',
    guardrail_group VARCHAR(32) NOT NULL DEFAULT '' COMMENT '大类护栏判定分组',
    reason VARCHAR(64) NOT NULL DEFAULT '' COMMENT '选单依据：icd_match/diag_kw/dept_kw/group_default/forced/manual_pick',
    need_review TINYINT(1) NOT NULL DEFAULT 0,
    status VARCHAR(16) NOT NULL DEFAULT 'pending' COMMENT 'pending/in_progress/submitted/signed',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (assessment_id),
    KEY idx_rehab_assess_visit (visit_no, kind),
    KEY idx_rehab_assess_patient (patient_id),
    KEY idx_rehab_assess_plan (plan_id),
    KEY idx_rehab_assess_review (need_review, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='康复评定单实例';

-- ---------------------------------------------------------------------------
-- 8. 评定单阶段会话——已废弃，不再建表
-- ---------------------------------------------------------------------------
-- rehab_assess_session 已废弃：原设计按 phase_count 建 initial/mid/final 三期会话，
-- 但生产代码从不读取，due_date/form_session_id 两列也从未填充；期别实际直接存
-- rehab_form_record.period，进度/待办走 rehab_task，阶段数存 rehab_assessment.phase_count。
-- 新库不再建表；存量库若仍有 rehab_assess_session，确认无引用后可手动 DROP，本脚本不主动删除。

-- ---------------------------------------------------------------------------
-- 9. （已移除）rehab_treatment_cycle 长嘱记录单周期表
--     与执行明细表一并停用，治疗事实由治疗记录单承载。
-- ---------------------------------------------------------------------------

-- ---------------------------------------------------------------------------
-- 10. （已移除）rehab_treatment_log 执行明细表
--     治疗事实只来自治疗记录单 rehab_form_record（kind=log），不再维护该表。
-- ---------------------------------------------------------------------------

-- ---------------------------------------------------------------------------
-- 11. 每日治疗分配
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS rehab_assignment (
    assign_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    assign_date DATE NOT NULL,
    slot VARCHAR(2) NOT NULL COMMENT 'AM/PM',
    patient_id VARCHAR(64) NOT NULL COMMENT '住院号',
    visit_no VARCHAR(64) NOT NULL DEFAULT '',
    plan_id BIGINT UNSIGNED NULL,
    staff_id BIGINT UNSIGNED NOT NULL,
    role VARCHAR(16) NOT NULL DEFAULT '',
    source VARCHAR(16) NOT NULL DEFAULT 'auto' COMMENT 'auto/manual/swap/admin',
    score DECIMAL(8,4) NOT NULL DEFAULT 0,
    start_status VARCHAR(16) NOT NULL DEFAULT '未开始' COMMENT '未开始/已开始/已执行（R10 仅未开始可调换）',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (assign_id),
    KEY idx_rehab_assign_day (assign_date, staff_id),
    KEY idx_rehab_assign_patient (patient_id, assign_date),
    UNIQUE KEY uk_rehab_assign_slot (assign_date, slot, patient_id, staff_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='每日治疗分配';

-- ---------------------------------------------------------------------------
-- 12. 未开始任务调换申请（R10）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS rehab_swap_request (
    swap_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    assign_date DATE NOT NULL,
    from_staff BIGINT UNSIGNED NOT NULL,
    to_staff BIGINT UNSIGNED NOT NULL,
    assign_ids VARCHAR(255) NOT NULL DEFAULT '' COMMENT '待调换 assign_id 列表，逗号分隔',
    status VARCHAR(16) NOT NULL DEFAULT 'pending' COMMENT 'pending/accepted/rejected/cancelled/expired',
    created_by VARCHAR(64) NOT NULL DEFAULT '',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    decided_at DATETIME NULL,
    PRIMARY KEY (swap_id),
    KEY idx_rehab_swap_query (assign_date, status, to_staff)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='未开始任务调换申请';

-- ---------------------------------------------------------------------------
-- 13. 待办中心
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS rehab_task (
    task_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    type VARCHAR(32) NOT NULL COMMENT 'assessment_initial/mid/final/treat_today/swap_request/template_pick/need_review 等',
    source_type VARCHAR(32) NOT NULL DEFAULT '' COMMENT 'assessment/plan/assignment/order',
    source_id VARCHAR(64) NOT NULL DEFAULT '' COMMENT '来源对象ID',
    patient_id VARCHAR(64) NOT NULL DEFAULT '' COMMENT '住院号',
    visit_no VARCHAR(64) NOT NULL DEFAULT '',
    assignee VARCHAR(64) NOT NULL DEFAULT '' COMMENT '被派发人 user_name',
    due_at DATETIME NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'todo' COMMENT 'todo/doing/done/overdue/cancelled',
    remark VARCHAR(255) NOT NULL DEFAULT '',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at DATETIME NULL,
    PRIMARY KEY (task_id),
    active_key VARCHAR(160) GENERATED ALWAYS AS (
        CASE WHEN status IN ('todo','doing')
             THEN CONCAT_WS('|', type, source_type, source_id, assignee)
             ELSE NULL END
    ) STORED COMMENT '未完成待办的幂等键（仅 todo/doing 非空）',
    KEY idx_rehab_task_assignee (assignee, status, due_at),
    KEY idx_rehab_task_source (source_type, source_id),
    UNIQUE KEY uk_rehab_task_active (active_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='康复待办中心';

-- ---------------------------------------------------------------------------
-- 14. 签名留痕（医生/患者双轨）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS rehab_sign_log (
    sign_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    biz_type VARCHAR(16) NOT NULL COMMENT 'assessment/treatment/patient',
    biz_id VARCHAR(64) NOT NULL COMMENT '业务对象ID',
    signer_type VARCHAR(16) NOT NULL COMMENT 'doctor/patient',
    user_id VARCHAR(64) NOT NULL DEFAULT '',
    user_name VARCHAR(64) NOT NULL DEFAULT '',
    user_title VARCHAR(64) NOT NULL DEFAULT '' COMMENT '医生职称（redis doctor_title）',
    sign_img VARCHAR(512) NOT NULL DEFAULT '' COMMENT '签名图片路径或 base64（患者手写体 PNG）',
    sign_data TEXT NULL COMMENT 'CA 签名返回 JSON（sign_ret/ts_sign_ret）',
    sign_time DATETIME NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    revoked_at DATETIME NULL COMMENT '撤销时间：NULL=有效，非 NULL=已撤销（签名原文保留不删）',
    revoked_by VARCHAR(64) NOT NULL DEFAULT '' COMMENT '撤销操作人',
    sign_field VARCHAR(128) NOT NULL DEFAULT '' COMMENT '精确签名位 key，含动态行 #N',
    biz_sn VARCHAR(64) NOT NULL DEFAULT '' COMMENT 'CA 云签业务流水号，失败重试复用',
    attempt_no INT NOT NULL DEFAULT 1 COMMENT '同一签名位第几次签署',
    sign_state VARCHAR(16) NOT NULL DEFAULT 'completed' COMMENT 'pending/completed/failed',
    last_error VARCHAR(512) NOT NULL DEFAULT '',
    PRIMARY KEY (sign_id),
    UNIQUE KEY uk_rehab_sign_attempt (biz_type, biz_id, signer_type, user_id, sign_field, attempt_no),
    KEY idx_rehab_sign_user (signer_type, user_id),
    KEY idx_rehab_sign_field (biz_type, biz_id, signer_type, sign_field, revoked_at, sign_state)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='康复医生/患者签名留痕';

-- ---------------------------------------------------------------------------
-- 15. 治疗项目主数据（管理端「主数据维护」，2026-12-18 新增）
-- ---------------------------------------------------------------------------
-- 一医嘱项目=一份治疗计划；本表维护项目字典：编码/名称/治疗方案/启用/单次时长。
-- 以 item_code 为幂等键（对照表导入、人工新增共用），写操作复用 rehab_change_log 审计。
CREATE TABLE IF NOT EXISTS rehab_treatment_item (
    item_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    item_code VARCHAR(64) NOT NULL COMMENT '项目编码（幂等键，来自 HIS/对照表）',
    item_name VARCHAR(128) NOT NULL DEFAULT '' COMMENT '项目名称',
    treatment_plan TEXT NULL COMMENT '治疗方案',
    enabled TINYINT(1) NOT NULL DEFAULT 1 COMMENT '启用状态：1启用 0停用',
    duration_min INT NOT NULL DEFAULT 0 COMMENT '每次治疗时长（分钟）',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    created_by VARCHAR(64) NOT NULL DEFAULT '',
    updated_by VARCHAR(64) NOT NULL DEFAULT '',
    PRIMARY KEY (item_id),
    UNIQUE KEY uk_rehab_treatment_item_code (item_code),
    KEY idx_rehab_treatment_item_name (item_name),
    KEY idx_rehab_treatment_item_enabled (enabled)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='康复治疗项目主数据';

-- ---------------------------------------------------------------------------
-- 存量库清理：移除已停用的执行明细表 rehab_treatment_log
-- 治疗事实改由治疗记录单（rehab_form_record, kind=log）承载；先清空再删表。
-- 用户已确认清空并删表（2026-12-25）。幂等可重复执行。
-- ---------------------------------------------------------------------------
SET @tlog_exists = (SELECT COUNT(*) FROM information_schema.TABLES
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_treatment_log');
SET @sql = IF(@tlog_exists > 0, 'DROP TABLE rehab_treatment_log', 'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 存量库清理：移除已停用的 rehab_treatment_cycle 表（治疗明细表停用后的配套表）
SET @cycle_exists = (SELECT COUNT(*) FROM information_schema.TABLES
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_treatment_cycle');
SET @sql = IF(@cycle_exists > 0, 'DROP TABLE rehab_treatment_cycle', 'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- ---------------------------------------------------------------------------
-- 存量库清理：移除历史废弃表（不建新表、无代码读写；幂等可重复执行）
--   rehab_special_item   特殊项目配置表 → 改用 clinical_config 常量
--   rehab_assess_session 阶段会话表 → 期别存 form_record.period / 进度走 rehab_task
--   rehab_batch          批次表 → 回填改按日期区间重建
-- ---------------------------------------------------------------------------
SET @dep_exists = (SELECT COUNT(*) FROM information_schema.TABLES
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_special_item');
SET @sql = IF(@dep_exists > 0, 'DROP TABLE rehab_special_item', 'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

SET @dep_exists = (SELECT COUNT(*) FROM information_schema.TABLES
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_assess_session');
SET @sql = IF(@dep_exists > 0, 'DROP TABLE rehab_assess_session', 'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

SET @dep_exists = (SELECT COUNT(*) FROM information_schema.TABLES
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_batch');
SET @sql = IF(@dep_exists > 0, 'DROP TABLE rehab_batch', 'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

