-- 康复电子文书模板与填单建表脚本（MySQL 8 / InnoDB / utf8mb4）
-- 沿用 GYL_DB_* 配置指向的库；CREATE TABLE IF NOT EXISTS 可重复执行。
-- 模板 JSON 不可原地修改：每次保存生成新 version，发布只影响新填单；
-- 填写值按 session + template + revision 存储，提交后只读，修订产生新版本。

CREATE TABLE IF NOT EXISTS rehab_form_group (
    group_code VARCHAR(64) NOT NULL,
    group_name VARCHAR(128) NOT NULL,
    enabled TINYINT NOT NULL DEFAULT 1,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (group_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='康复文书分组';

INSERT INTO rehab_form_group (group_code, group_name) VALUES ('rehab_forms', '康复评定与治疗记录')
ON DUPLICATE KEY UPDATE group_name = VALUES(group_name);

CREATE TABLE IF NOT EXISTS rehab_form_template (
    template_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    group_code VARCHAR(64) NOT NULL DEFAULT 'rehab_forms',
    sheet_code VARCHAR(64) NOT NULL COMMENT '单据标识，同一单据多个版本共用',
    name VARCHAR(128) NOT NULL,
    version INT NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'draft' COMMENT 'draft/published/deprecated',
    schema_json JSON NOT NULL COMMENT '版式与字段定义，纯数据',
    source_hash VARCHAR(64) NOT NULL DEFAULT '' COMMENT '来源 docx 的 sha256',
    created_by VARCHAR(64) NOT NULL DEFAULT '',
    remark VARCHAR(255) NOT NULL DEFAULT '',
    published_at DATETIME NULL,
    deleted TINYINT NOT NULL DEFAULT 0 COMMENT '软删除标记：1=已删除，列表与填单不可见但数据保留可恢复',
    deleted_at DATETIME NULL,
    deleted_by VARCHAR(64) NOT NULL DEFAULT '',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (template_id),
    UNIQUE KEY uk_rehab_form_template_version (sheet_code, version),
    KEY idx_rehab_form_template_group (group_code, status),
    KEY idx_rehab_form_template_status (status),
    KEY idx_rehab_form_template_deleted (deleted)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='康复文书模板版本';

-- 存量库增量迁移（CREATE TABLE IF NOT EXISTS 不会补列；用 information_schema 判空后再 ALTER，可重复执行）。
SET @col := (SELECT COUNT(*) FROM information_schema.COLUMNS
             WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_form_template' AND COLUMN_NAME = 'deleted');
SET @sql := IF(@col = 0,
    'ALTER TABLE rehab_form_template ADD COLUMN deleted TINYINT NOT NULL DEFAULT 0 COMMENT ''软删除标记'' AFTER published_at, ADD COLUMN deleted_at DATETIME NULL AFTER deleted, ADD COLUMN deleted_by VARCHAR(64) NOT NULL DEFAULT '''' AFTER deleted_at, ADD KEY idx_rehab_form_template_deleted (deleted)',
    'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 模板编辑时间：存量库补列（ON UPDATE 自动维护，保存/改名/发布/删除/恢复均会刷新）。
SET @col := (SELECT COUNT(*) FROM information_schema.COLUMNS
             WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_form_template' AND COLUMN_NAME = 'updated_at');
SET @sql := IF(@col = 0,
    'ALTER TABLE rehab_form_template ADD COLUMN updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP AFTER created_at',
    'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

CREATE TABLE IF NOT EXISTS rehab_form_session (
    session_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    patient_id VARCHAR(64) NOT NULL,
    visit_no VARCHAR(64) NOT NULL DEFAULT '',
    stage VARCHAR(32) NOT NULL DEFAULT '',
    status VARCHAR(16) NOT NULL DEFAULT 'draft' COMMENT 'draft/submitted/signed',
    created_by VARCHAR(64) NOT NULL DEFAULT '',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (session_id),
    KEY idx_rehab_form_session_patient (patient_id, visit_no)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='康复文书填单会话';

CREATE TABLE IF NOT EXISTS rehab_form_record (
    record_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    session_id BIGINT UNSIGNED NOT NULL,
    template_id BIGINT UNSIGNED NOT NULL,
    values_json JSON NOT NULL COMMENT '按字段 key 存填写值；动态行 key 带行序号',
    form_version INT NOT NULL COMMENT '渲染所用模板版本，历史记录不随模板改版变化',
    status VARCHAR(16) NOT NULL DEFAULT 'draft' COMMENT 'draft/submitted/signed',
    revision INT NOT NULL DEFAULT 1,
    updated_by VARCHAR(64) NOT NULL DEFAULT '',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    submitted_at DATETIME NULL,
    signed_at DATETIME NULL COMMENT '签名留痕时间',
    signed_by VARCHAR(64) NOT NULL DEFAULT '' COMMENT '签名留痕操作人',
    PRIMARY KEY (record_id),
    UNIQUE KEY uk_rehab_form_record_revision (session_id, template_id, revision),
    KEY idx_rehab_form_record_template (template_id, revision)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='康复文书填写记录';

-- 签名留痕：存量库补列（幂等）。
SET @col := (SELECT COUNT(*) FROM information_schema.COLUMNS
             WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'rehab_form_record' AND COLUMN_NAME = 'signed_at');
SET @sql := IF(@col = 0,
    'ALTER TABLE rehab_form_record ADD COLUMN signed_at DATETIME NULL COMMENT ''签名留痕时间'' AFTER submitted_at, ADD COLUMN signed_by VARCHAR(64) NOT NULL DEFAULT '''' COMMENT ''签名留痕操作人'' AFTER signed_at',
    'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 评分预设/收藏：全科共享（不按 operator 隔离），替代浏览器 localStorage，换电脑仍一致。
CREATE TABLE IF NOT EXISTS rehab_form_preset_pref (
    pref_key VARCHAR(64) NOT NULL COMMENT '固定值：score_override / favorite',
    data_json JSON NOT NULL COMMENT '预设覆盖或收藏 id 列表',
    updated_by VARCHAR(64) NOT NULL DEFAULT '',
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (pref_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='康复文书评分预设（全科共享）';

