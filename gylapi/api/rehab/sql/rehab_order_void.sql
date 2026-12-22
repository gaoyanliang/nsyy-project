-- 康复医嘱「软作废」登记表（2026-12-21 新增）
-- 用途：患者不再继续某项治疗时，按单条医嘱(his_order_id)作废；不改动任何现有业务表的
--       数据，历史文书/执行记录全部保留只读可追溯，仅在查询层面统一排除已作废医嘱。
-- 幂等：CREATE TABLE IF NOT EXISTS，可重复执行；恢复=DELETE 本表对应行。
-- 库：nsyy_gyl（沿用 GYL_DB_* 配置）。

CREATE TABLE IF NOT EXISTS rehab_order_void (
    void_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    his_order_id VARCHAR(64) NOT NULL COMMENT '作废的医嘱ID（贯穿 order/plan/log 的主键）',
    patient_id VARCHAR(64) NOT NULL DEFAULT '' COMMENT '住院号（便于按患者批量查询）',
    visit_no VARCHAR(64) NOT NULL DEFAULT '' COMMENT '病人住院id',
    item_code VARCHAR(64) NOT NULL DEFAULT '' COMMENT '医嘱项目编码',
    item_name VARCHAR(128) NOT NULL DEFAULT '' COMMENT '医嘱项目名称',
    reason VARCHAR(255) NOT NULL DEFAULT '' COMMENT '作废原因',
    operator VARCHAR(64) NOT NULL DEFAULT '' COMMENT '操作人',
    voided_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (void_id),
    UNIQUE KEY uk_rehab_order_void (his_order_id),
    KEY idx_rehab_order_void_patient (patient_id),
    KEY idx_rehab_order_void_visit (visit_no)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='康复医嘱软作废登记（按单条医嘱，支持恢复）';
