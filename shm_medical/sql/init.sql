-- ============================================================
-- 深港医疗融合 主动健康实践基地 - 数据库初始化脚本
-- 说明：不做独立公司表，账号所属公司直接存 shm_user.comp_name，
--       所有业务数据按 comp_name 隔离。
-- ============================================================
CREATE DATABASE IF NOT EXISTS shm_medical DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
USE shm_medical;

-- 用户表（账号与公司绑定：comp_name）
CREATE TABLE IF NOT EXISTS shm_user (
    pers_id     VARCHAR(32)  NOT NULL COMMENT '人员ID，业务主键',
    username    VARCHAR(64)  NOT NULL COMMENT '登录账号',
    password    VARCHAR(255) NOT NULL COMMENT 'bcrypt 哈希密码',
    pers_name   VARCHAR(64)  NOT NULL COMMENT '姓名',
    comp_name   VARCHAR(128) NOT NULL COMMENT '所属公司（数据隔离维度）',
    location    VARCHAR(128) DEFAULT NULL COMMENT '所在地',
    mobile      VARCHAR(32)  DEFAULT NULL COMMENT '手机号',
    status      TINYINT(1)   NOT NULL DEFAULT 1 COMMENT '1启用 0禁用',
    created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (pers_id),
    UNIQUE KEY uk_username (username),
    KEY idx_comp (comp_name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='用户表';

-- 客户档案表（姓名 + 身份证号，按公司隔离）
CREATE TABLE IF NOT EXISTS shm_customer (
    id          BIGINT       NOT NULL AUTO_INCREMENT,
    comp_name   VARCHAR(128) NOT NULL COMMENT '所属公司',
    name        VARCHAR(64)  NOT NULL COMMENT '客户姓名',
    id_card     VARCHAR(18)  NOT NULL COMMENT '身份证号',
    mobile      VARCHAR(32)  DEFAULT NULL,
    created_by  VARCHAR(32)  DEFAULT NULL COMMENT '录入人 pers_id',
    created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uk_comp_idcard (comp_name, id_card),
    KEY idx_name (name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='客户档案表';

-- 语音记录表
CREATE TABLE IF NOT EXISTS shm_voice_record (
    id               BIGINT       NOT NULL AUTO_INCREMENT,
    comp_name        VARCHAR(128) NOT NULL COMMENT '所属公司',
    customer_id      BIGINT       DEFAULT NULL,
    customer_name    VARCHAR(64)  NOT NULL,
    id_card          VARCHAR(18)  NOT NULL,
    transcript       TEXT         COMMENT '转写全文',
    audio_key        VARCHAR(512) DEFAULT NULL COMMENT '录音文件 storage key',
    audio_name       VARCHAR(255) DEFAULT NULL COMMENT '录音原始文件名',
    duration_seconds INT          NOT NULL DEFAULT 0,
    created_by       VARCHAR(32)  DEFAULT NULL COMMENT '操作人 pers_id',
    asr_session_id   VARCHAR(64)  DEFAULT NULL COMMENT '实时语音会话 ID，用于关联 ASR 费用',
    created_at       DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    deleted_at       DATETIME     DEFAULT NULL COMMENT '软删除时间，NULL 表示未删除',
    PRIMARY KEY (id),
    KEY idx_comp (comp_name),
    KEY idx_customer (comp_name, id_card),
    KEY idx_created (created_at),
    KEY idx_asr_session (comp_name, asr_session_id),
    KEY idx_deleted (deleted_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='语音录入记录表';

-- 报告解读记录表（OCR 结果持久化，MD5 去重避免重复调 AI）
CREATE TABLE IF NOT EXISTS shm_report_record (
    id               BIGINT       NOT NULL AUTO_INCREMENT,
    comp_name        VARCHAR(128) NOT NULL COMMENT '所属公司',
    customer_id      BIGINT       DEFAULT NULL,
    customer_name    VARCHAR(64)  NOT NULL,
    id_card          VARCHAR(18)  NOT NULL,
    file_md5         VARCHAR(64)  NOT NULL COMMENT '文件 MD5，去重键',
    file_key         VARCHAR(512) NOT NULL COMMENT '报告图片 storage key',
    file_name        VARCHAR(255) DEFAULT NULL COMMENT '原始文件名',
    file_size        INT          DEFAULT NULL,
    status           TINYINT(1)   NOT NULL DEFAULT 1 COMMENT '1已完成 0处理中 2失败',
    report_type      VARCHAR(64)  DEFAULT NULL,
    summary          TEXT         COMMENT '一句话结论',
    findings         TEXT         COMMENT '主要所见',
    abnormal_items   TEXT         COMMENT '异常指标 JSON 数组',
    recommendations  TEXT         COMMENT '健康建议',
    raw_text         LONGTEXT     COMMENT 'OCR 原始文字',
    ai_raw           LONGTEXT     COMMENT 'AI 原始返回 JSON（备份）',
    error_msg        VARCHAR(512) DEFAULT NULL,
    created_by       VARCHAR(32)  DEFAULT NULL,
    created_at       DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    deleted_at       DATETIME     DEFAULT NULL COMMENT '软删除时间，NULL 表示未删除',
    PRIMARY KEY (id),
    UNIQUE KEY uk_comp_md5 (comp_name, file_md5),
    KEY idx_customer (comp_name, id_card),
    KEY idx_created (created_at),
    KEY idx_deleted (deleted_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='检查检验报告解读记录表';

-- API 调用费用记录表（DeepSeek token / 实时语音时长）
CREATE TABLE IF NOT EXISTS shm_api_usage (
    id               BIGINT       NOT NULL AUTO_INCREMENT,
    comp_name        VARCHAR(128) NOT NULL COMMENT '所属公司',
    pers_id          VARCHAR(32)  DEFAULT NULL COMMENT '操作人 pers_id',
    usage_type       VARCHAR(32)  NOT NULL COMMENT 'deepseek_ocr / asr_realtime',
    biz_type         VARCHAR(32)  DEFAULT NULL COMMENT 'report / voice_session',
    biz_id           BIGINT       DEFAULT NULL COMMENT '业务记录ID（可为空）',
    model            VARCHAR(64)  DEFAULT NULL COMMENT '模型名',
    request_id       VARCHAR(64)  DEFAULT NULL COMMENT '上游请求ID',
    input_tokens     INT          NOT NULL DEFAULT 0,
    output_tokens    INT          NOT NULL DEFAULT 0,
    total_tokens     INT          NOT NULL DEFAULT 0,
    cache_hit_tokens INT          NOT NULL DEFAULT 0,
    audio_seconds    DECIMAL(10,2) NOT NULL DEFAULT 0 COMMENT '音频秒数',
    unit_price       DECIMAL(16,8) NOT NULL DEFAULT 0 COMMENT '单价（token 计费为0；历史按秒计费保留）',
    amount           DECIMAL(16,8) NOT NULL DEFAULT 0 COMMENT '本次费用',
    currency         VARCHAR(8)   NOT NULL DEFAULT 'CNY',
    status           TINYINT(1)   NOT NULL DEFAULT 1 COMMENT '1成功 2失败',
    error_msg        VARCHAR(512) DEFAULT NULL,
    raw_usage        TEXT         COMMENT '原始 usage / 计价详情 JSON',
    created_at       DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    KEY idx_comp_created (comp_name, created_at),
    KEY idx_type_created (usage_type, created_at),
    KEY idx_biz (biz_type, biz_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='API 调用费用记录表';

-- ============================================================
-- 已有数据库升级（如果表已存在但缺 deleted_at 字段，手动执行以下语句）
-- ALTER TABLE shm_voice_record  ADD COLUMN deleted_at DATETIME DEFAULT NULL COMMENT '软删除时间' AFTER created_at, ADD KEY idx_deleted (deleted_at);
-- ALTER TABLE shm_report_record ADD COLUMN deleted_at DATETIME DEFAULT NULL COMMENT '软删除时间' AFTER created_at, ADD KEY idx_deleted (deleted_at);
-- ALTER TABLE shm_voice_record  ADD COLUMN asr_session_id VARCHAR(64) DEFAULT NULL COMMENT '实时语音会话 ID，用于关联 ASR 费用' AFTER created_by, ADD KEY idx_asr_session (comp_name, asr_session_id);
-- 说明：软删除后同一份报告（相同 MD5）可重新上传，不会被旧记录的去重挡住。
-- ============================================================
