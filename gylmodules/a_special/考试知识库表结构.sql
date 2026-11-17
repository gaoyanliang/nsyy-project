-- =========================================================
-- 护理/科室 专业方向 → 诊断 → 场景 → 任务 → 知识点
-- MySQL 8.0  InnoDB  utf8mb4
-- 说明：不使用物理外键，关联完整性由应用层保证
-- =========================================================
SET NAMES utf8mb4;

-- ---------------------------------------------------------
-- 1. 专业方向表
-- ---------------------------------------------------------
DROP TABLE IF EXISTS kszsk_specialty_direction;
CREATE TABLE kszsk_specialty_direction (
  id             BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '主键',
  direction_type TINYINT         NOT NULL                COMMENT '方向类型：1=护理方向(针对护士) 2=科室方向(针对医生)',
  direction_name VARCHAR(64)     NOT NULL                COMMENT '专业方向名称，如 内科 / 急危重症',
  sort_no        INT             NOT NULL DEFAULT 0      COMMENT '排序号，越小越靠前',
  status         TINYINT         NOT NULL DEFAULT 1      COMMENT '状态：1=启用 0=停用',
  remark         VARCHAR(255)    DEFAULT NULL            COMMENT '备注',
  created_at     DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at     DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_type_name (direction_type, direction_name) COMMENT '同一类型下名称唯一；护理/科室可同名',
  KEY idx_type_sort (direction_type, status, sort_no)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='专业方向表（护理/科室）';


-- ---------------------------------------------------------
-- 2. 诊断表
-- ---------------------------------------------------------
DROP TABLE IF EXISTS kszsk_specialty_diagnosis;
CREATE TABLE kszsk_specialty_diagnosis (
  id            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '主键',
  direction_id  BIGINT UNSIGNED NOT NULL                COMMENT '所属专业方向ID → kszsk_specialty_direction.id（应用层校验）',
  diag_code     VARCHAR(32)     NOT NULL                COMMENT '诊断编码，如 I10.x00x032',
  diag_name     VARCHAR(128)    NOT NULL                COMMENT '诊断名称，如 高血压',
  patient_count INT UNSIGNED    NOT NULL DEFAULT 0      COMMENT '最近一年医院患者人数',
  stat_year     SMALLINT        DEFAULT NULL            COMMENT '统计年度，可空',
  sort_no       INT             NOT NULL DEFAULT 0      COMMENT '排序号',
  status        TINYINT         NOT NULL DEFAULT 1      COMMENT '状态：1=启用 0=停用',
  created_at    DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at    DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_direction_code (direction_id, diag_code)          COMMENT '同一方向下编码唯一；不同方向可重复',
  KEY idx_direction_count (direction_id, patient_count DESC, id)  COMMENT '默认按人数倒序列表',
  KEY idx_diag_name (diag_name)                                   COMMENT '名称模糊搜索',
  KEY idx_diag_code (diag_code)                                   COMMENT '编码搜索'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='专业方向-诊断表';


ALTER TABLE kszsk_specialty_diagnosis
ADD COLUMN is_completed TINYINT NOT NULL DEFAULT 0 COMMENT '是否全部生成完毕: 1是 0否';

-- （可选）如果经常按完成状态筛选，可以加个索引
ALTER TABLE kszsk_specialty_diagnosis ADD INDEX idx_is_completed (is_completed);



ALTER TABLE kszsk_specialty_diagnosis
ADD COLUMN room_name VARCHAR(64) DEFAULT NULL COMMENT '手术室名称(仅手术方向使用)',
ADD COLUMN op_level INT DEFAULT NULL COMMENT '手术级别(仅手术方向使用)';

-- 由于同一方向下，不同手术室可能有相同的手术编码，建议将唯一索引修改为：
ALTER TABLE kszsk_specialty_diagnosis DROP INDEX uk_direction_code;
ALTER TABLE kszsk_specialty_diagnosis ADD UNIQUE KEY uk_dir_room_code (direction_id, room_name, diag_code);



-- ---------------------------------------------------------
-- 3. 护理场景表（需求一回写）
-- ---------------------------------------------------------
DROP TABLE IF EXISTS kszsk_nursing_scenario;
CREATE TABLE kszsk_nursing_scenario (
  id             BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '主键',
  diagnosis_id   BIGINT UNSIGNED NOT NULL                COMMENT '所属诊断ID → kszsk_specialty_diagnosis.id（应用层校验）',
  scenario_no    INT             NOT NULL                COMMENT '场景编号，诊断内从1自增',
  scenario_title VARCHAR(200)    NOT NULL                COMMENT '场景',
  scenario_desc  TEXT            DEFAULT NULL            COMMENT '临床情景说明',
  sort_no        INT             NOT NULL DEFAULT 0      COMMENT '排序号，默认=scenario_no',
  status         TINYINT         NOT NULL DEFAULT 1      COMMENT '状态：1=有效 0=作废',
  created_at     DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at     DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_diag_no (diagnosis_id, scenario_no)      COMMENT '同一诊断下场景编号唯一（防重复回写）',
  KEY idx_diag_sort (diagnosis_id, status, sort_no)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='护理场景表';


-- ---------------------------------------------------------
-- 4. 护理任务表（需求一回写）
-- ---------------------------------------------------------
DROP TABLE IF EXISTS kszsk_nursing_task;
CREATE TABLE kszsk_nursing_task (
  id          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '主键',
  scenario_id BIGINT UNSIGNED NOT NULL                COMMENT '所属场景ID → kszsk_nursing_scenario.id（应用层校验）',
  task_no     INT             NOT NULL                COMMENT '任务编号，场景内从1自增；展示为 场景编号-任务编号',
  task_name   VARCHAR(200)    NOT NULL                COMMENT '护理任务',
  task_desc   TEXT            DEFAULT NULL            COMMENT '护理任务说明',
  sort_no     INT             NOT NULL DEFAULT 0      COMMENT '排序号',
  created_at  DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at  DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_scenario_no (scenario_id, task_no),
  KEY idx_scenario_sort (scenario_id, sort_no)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='护理任务表';


-- ---------------------------------------------------------
-- 5. 知识点表（需求二回写）
-- ---------------------------------------------------------
DROP TABLE IF EXISTS kszsk_nursing_knowledge_point;
CREATE TABLE kszsk_nursing_knowledge_point (
  id             BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '主键',
  task_id        BIGINT UNSIGNED NOT NULL                COMMENT '所属任务ID → kszsk_nursing_task.id（应用层校验）',
  kp_no          INT             NOT NULL                COMMENT '知识点编号，任务内从1自增；展示为 场景-任务-知识点',
  kp_content     VARCHAR(500)    NOT NULL                COMMENT '知识点内容',
  difficulty     DECIMAL(3,1)    NOT NULL                COMMENT '难度系数 1.0-10.0',
  reference_text TEXT            DEFAULT NULL            COMMENT '文献依据，可多条，换行分隔',
  sort_no        INT             NOT NULL DEFAULT 0      COMMENT '排序号',
  created_at     DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at     DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_task_no (task_id, kp_no),
  KEY idx_task_sort (task_id, sort_no),
  CONSTRAINT ck_kp_difficulty CHECK (difficulty >= 1.0 AND difficulty <= 10.0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='护理知识点表';

