-- MySQL dump 10.13  Distrib 8.4.5, for macos15.2 (arm64)
--
-- Host: 127.0.0.1    Database: nsyy_gyl
-- ------------------------------------------------------
-- Server version	8.4.5

/*!40101 SET @OLD_CHARACTER_SET_CLIENT=@@CHARACTER_SET_CLIENT */;
/*!40101 SET @OLD_CHARACTER_SET_RESULTS=@@CHARACTER_SET_RESULTS */;
/*!40101 SET @OLD_COLLATION_CONNECTION=@@COLLATION_CONNECTION */;
/*!50503 SET NAMES utf8mb4 */;
/*!40103 SET @OLD_TIME_ZONE=@@TIME_ZONE */;
/*!40103 SET TIME_ZONE='+00:00' */;
/*!40014 SET @OLD_UNIQUE_CHECKS=@@UNIQUE_CHECKS, UNIQUE_CHECKS=0 */;
/*!40014 SET @OLD_FOREIGN_KEY_CHECKS=@@FOREIGN_KEY_CHECKS, FOREIGN_KEY_CHECKS=0 */;
/*!40101 SET @OLD_SQL_MODE=@@SQL_MODE, SQL_MODE='NO_AUTO_VALUE_ON_ZERO' */;
/*!40111 SET @OLD_SQL_NOTES=@@SQL_NOTES, SQL_NOTES=0 */;

--
-- Table structure for table `rehab_visit`
--

DROP TABLE IF EXISTS `rehab_visit`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `rehab_visit` (
  `visit_id` bigint unsigned NOT NULL AUTO_INCREMENT,
  `patient_id` varchar(64) NOT NULL COMMENT '住院号：同一患者跨多次入院稳定不变（R17 聚合键）',
  `visit_no` varchar(64) NOT NULL COMMENT '病人住院id：一次入院唯一',
  `visit_seq` int NOT NULL DEFAULT '0' COMMENT '住院次数：第几次入院，0=未知',
  `patient_name` varchar(64) NOT NULL DEFAULT '',
  `gender` varchar(8) NOT NULL DEFAULT '' COMMENT '性别（男/女）',
  `age` varchar(16) NOT NULL DEFAULT '' COMMENT '年龄原文',
  `bed_no` varchar(32) NOT NULL DEFAULT '' COMMENT '床号',
  `ward_name` varchar(64) NOT NULL DEFAULT '' COMMENT '病人病区名称',
  `ward_code` varchar(32) NOT NULL DEFAULT '' COMMENT '病人病区ID',
  `dept_code` varchar(16) NOT NULL DEFAULT '' COMMENT '患者科室ID',
  `dept_name` varchar(64) NOT NULL DEFAULT '',
  `diagnosis_admit` varchar(512) NOT NULL DEFAULT '' COMMENT '入院诊断（含 ICD）',
  `diagnosis_discharge` varchar(1024) NOT NULL DEFAULT '' COMMENT '出院诊断（多诊断串）',
  `admit_date` date DEFAULT NULL COMMENT '入院日期',
  `discharge_date` date DEFAULT NULL COMMENT '出院日期',
  `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`visit_id`),
  UNIQUE KEY `uk_rehab_visit_no` (`visit_no`),
  KEY `idx_rehab_visit_patient` (`patient_id`,`visit_seq`),
  KEY `idx_rehab_visit_dept` (`dept_code`)
) ENGINE=InnoDB AUTO_INCREMENT=75 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='康复住院就诊主数据（HIS 同步）';
/*!40101 SET character_set_client = @saved_cs_client */;

--
-- Dumping data for table `rehab_visit`
--

LOCK TABLES `rehab_visit` WRITE;
/*!40000 ALTER TABLE `rehab_visit` DISABLE KEYS */;
/*!40000 ALTER TABLE `rehab_visit` ENABLE KEYS */;
UNLOCK TABLES;

--
-- Table structure for table `rehab_order`
--

DROP TABLE IF EXISTS `rehab_order`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `rehab_order` (
  `order_id` bigint unsigned NOT NULL AUTO_INCREMENT,
  `his_order_id` varchar(64) NOT NULL COMMENT 'HIS 医嘱ID',
  `his_version` varchar(32) NOT NULL DEFAULT '1' COMMENT 'HIS 医嘱版本号（幂等键之一）',
  `patient_id` varchar(64) NOT NULL DEFAULT '' COMMENT '住院号',
  `visit_no` varchar(64) NOT NULL COMMENT '病人住院id',
  `order_type` varchar(8) NOT NULL COMMENT 'long=长嘱 temp=临嘱',
  `item_code` varchar(64) NOT NULL DEFAULT '' COMMENT '医嘱项目编码（不参与特殊判定）',
  `item_name` varchar(128) NOT NULL COMMENT '医嘱名称=执行项目名称（特殊命中依据）',
  `start_at` datetime DEFAULT NULL COMMENT '医嘱开始执行时间',
  `end_at` datetime DEFAULT NULL COMMENT '医嘱结束时间：长嘱在院执行中为空，停止/出院时回填',
  `frequency_text` varchar(32) NOT NULL DEFAULT '' COMMENT '频次原文：每日一次/每日二次/一次',
  `frequency_per_day` int NOT NULL DEFAULT '1' COMMENT '每日次数（解析值，临嘱=1）',
  `status` varchar(16) NOT NULL DEFAULT 'synced' COMMENT 'synced/active/stopped/completed/cancelled',
  `anomaly_flags` varchar(255) NOT NULL DEFAULT '' COMMENT '历史导入异常标记，逗号分隔，供人工核查',
  `dept_code` varchar(16) NOT NULL DEFAULT '',
  `dept_name` varchar(64) NOT NULL DEFAULT '',
  `diagnosis` varchar(512) NOT NULL DEFAULT '' COMMENT '诊断（用于 R5 映射，含 ICD）',
  `raw_json` text COMMENT '原始医嘱行 JSON（联调追溯）',
  `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`order_id`),
  UNIQUE KEY `uk_rehab_order_version` (`his_order_id`,`his_version`),
  KEY `idx_rehab_order_visit` (`visit_no`,`order_type`),
  KEY `idx_rehab_order_patient` (`patient_id`),
  KEY `idx_rehab_order_status` (`status`)
) ENGINE=InnoDB AUTO_INCREMENT=39 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='康复项目医嘱（HIS 同步，幂等）';
/*!40101 SET character_set_client = @saved_cs_client */;

--
-- Dumping data for table `rehab_order`
--

LOCK TABLES `rehab_order` WRITE;
/*!40000 ALTER TABLE `rehab_order` DISABLE KEYS */;
/*!40000 ALTER TABLE `rehab_order` ENABLE KEYS */;
UNLOCK TABLES;

--
-- Table structure for table `rehab_care_plan`
--

DROP TABLE IF EXISTS `rehab_care_plan`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `rehab_care_plan` (
  `plan_id` bigint unsigned NOT NULL AUTO_INCREMENT,
  `patient_id` varchar(64) NOT NULL COMMENT '住院号',
  `visit_no` varchar(64) NOT NULL COMMENT '病人住院id',
  `his_order_id` varchar(64) NOT NULL COMMENT '来源医嘱ID',
  `order_type` varchar(8) NOT NULL COMMENT 'long/temp',
  `item_code` varchar(64) NOT NULL DEFAULT '',
  `item_name` varchar(128) NOT NULL,
  `start_at` datetime DEFAULT NULL,
  `end_at` datetime DEFAULT NULL,
  `planned_sessions` int NOT NULL DEFAULT '0' COMMENT '预计次数（历史可估算，长嘱在院中为0）',
  `done_sessions` int NOT NULL DEFAULT '0' COMMENT '已完成次数（执行记录累计）',
  `done_days` int NOT NULL DEFAULT '0' COMMENT '有执行记录的不同日期数（R4/R7 分期依据）',
  `is_first` tinyint(1) NOT NULL DEFAULT '0' COMMENT '是否该住院最早开始的计划（通用评定 D 依据）',
  `owner_staff_id` bigint unsigned DEFAULT NULL COMMENT '主责治疗师',
  `need_review` tinyint(1) NOT NULL DEFAULT '0' COMMENT '需人工复核（如老数据强制映射）',
  `special_type` varchar(16) NOT NULL DEFAULT '' COMMENT '命中特殊项目：swallow/speech/cognitive，空=普通',
  `status` varchar(16) NOT NULL DEFAULT 'draft' COMMENT 'draft/active/paused/completed/cancelled/stopped',
  `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`plan_id`),
  UNIQUE KEY `uk_rehab_plan_order` (`his_order_id`),
  KEY `idx_rehab_plan_visit` (`visit_no`,`is_first`),
  KEY `idx_rehab_plan_patient` (`patient_id`),
  KEY `idx_rehab_plan_status` (`status`)
) ENGINE=InnoDB AUTO_INCREMENT=88 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='康复治疗计划（一条医嘱一个）';
/*!40101 SET character_set_client = @saved_cs_client */;

--
-- Dumping data for table `rehab_care_plan`
--

LOCK TABLES `rehab_care_plan` WRITE;
/*!40000 ALTER TABLE `rehab_care_plan` DISABLE KEYS */;
/*!40000 ALTER TABLE `rehab_care_plan` ENABLE KEYS */;
UNLOCK TABLES;

--
-- Table structure for table `rehab_treatment_cycle`
--

DROP TABLE IF EXISTS `rehab_treatment_cycle`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `rehab_treatment_cycle` (
  `cycle_id` bigint unsigned NOT NULL AUTO_INCREMENT,
  `plan_id` bigint unsigned NOT NULL,
  `seq` int NOT NULL DEFAULT '1' COMMENT '第几个周期',
  `start_date` date DEFAULT NULL,
  `end_date` date DEFAULT NULL,
  `record_session_id` bigint unsigned DEFAULT NULL COMMENT '对接 log 记录单 rehab_form_session',
  `status` varchar(16) NOT NULL DEFAULT 'open' COMMENT 'open/in_progress/closed',
  `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`cycle_id`),
  UNIQUE KEY `uk_rehab_cycle_plan_seq` (`plan_id`,`seq`),
  KEY `idx_rehab_cycle_status` (`status`)
) ENGINE=InnoDB AUTO_INCREMENT=83 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='长嘱治疗记录单周期';
/*!40101 SET character_set_client = @saved_cs_client */;

--
-- Dumping data for table `rehab_treatment_cycle`
--

LOCK TABLES `rehab_treatment_cycle` WRITE;
/*!40000 ALTER TABLE `rehab_treatment_cycle` DISABLE KEYS */;
/*!40000 ALTER TABLE `rehab_treatment_cycle` ENABLE KEYS */;
UNLOCK TABLES;

--
-- Table structure for table `rehab_treatment_log`
--

DROP TABLE IF EXISTS `rehab_treatment_log`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `rehab_treatment_log` (
  `log_id` bigint unsigned NOT NULL AUTO_INCREMENT,
  `cycle_id` bigint unsigned NOT NULL,
  `visit_no` varchar(64) NOT NULL DEFAULT '',
  `his_order_id` varchar(64) NOT NULL DEFAULT '',
  `patient_id` varchar(64) NOT NULL DEFAULT '' COMMENT '住院号',
  `treat_date` date NOT NULL COMMENT '治疗/发生日期',
  `staff_id` bigint unsigned DEFAULT NULL,
  `content_json` text COMMENT '记录内容 JSON（对应记录单行）',
  `form_record_id` bigint unsigned DEFAULT NULL COMMENT '对接 rehab_form_record.record_id',
  `source` varchar(16) NOT NULL COMMENT 'history_import=历史收费流水 manual=手动新增',
  `charge_item` varchar(128) NOT NULL DEFAULT '' COMMENT '收费项目',
  `exec_dept` varchar(128) NOT NULL DEFAULT '' COMMENT '执行科室',
  `charge_qty` decimal(10,2) DEFAULT NULL COMMENT '收费数量',
  `charge_unit` varchar(32) NOT NULL DEFAULT '' COMMENT '计价单位',
  `biller` varchar(64) NOT NULL DEFAULT '' COMMENT '计费人',
  `charge_date` date DEFAULT NULL COMMENT '计费日期',
  `status` varchar(16) NOT NULL DEFAULT 'submitted' COMMENT 'draft/submitted/signed',
  `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`log_id`),
  UNIQUE KEY `uk_rehab_tlog_source` (`visit_no`,`his_order_id`,`treat_date`,`biller`),
  KEY `idx_rehab_tlog_cycle` (`cycle_id`,`treat_date`),
  KEY `idx_rehab_tlog_patient` (`patient_id`)
) ENGINE=InnoDB AUTO_INCREMENT=162 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='滚动治疗记录（历史导入/手动新增）';
/*!40101 SET character_set_client = @saved_cs_client */;

--
-- Dumping data for table `rehab_treatment_log`
--

LOCK TABLES `rehab_treatment_log` WRITE;
/*!40000 ALTER TABLE `rehab_treatment_log` DISABLE KEYS */;
/*!40000 ALTER TABLE `rehab_treatment_log` ENABLE KEYS */;
UNLOCK TABLES;

--
-- Table structure for table `rehab_assessment`
--

DROP TABLE IF EXISTS `rehab_assessment`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `rehab_assessment` (
  `assessment_id` bigint unsigned NOT NULL AUTO_INCREMENT,
  `patient_id` varchar(64) NOT NULL COMMENT '住院号',
  `visit_no` varchar(64) NOT NULL COMMENT '病人住院id',
  `plan_id` bigint unsigned NOT NULL COMMENT '触发计划',
  `kind` varchar(16) NOT NULL COMMENT 'general=通用 special=特殊',
  `special_type` varchar(16) NOT NULL DEFAULT '',
  `template_code` varchar(64) NOT NULL DEFAULT '' COMMENT '最终选定 sheet_code',
  `template_candidates` varchar(512) NOT NULL DEFAULT '' COMMENT '候选 sheet_code（多选一）',
  `phase_count` int NOT NULL DEFAULT '1' COMMENT '阶段数：1 或 3（R4）',
  `pick_mode` varchar(16) NOT NULL DEFAULT 'auto' COMMENT 'auto/history_random/manual',
  `guardrail_group` varchar(32) NOT NULL DEFAULT '' COMMENT '大类护栏判定分组',
  `reason` varchar(64) NOT NULL DEFAULT '' COMMENT '选单依据：icd_match/diag_kw/dept_kw/group_default/forced/manual_pick',
  `need_review` tinyint(1) NOT NULL DEFAULT '0',
  `status` varchar(16) NOT NULL DEFAULT 'pending' COMMENT 'pending/in_progress/submitted/signed',
  `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`assessment_id`),
  KEY `idx_rehab_assess_visit` (`visit_no`,`kind`),
  KEY `idx_rehab_assess_patient` (`patient_id`),
  KEY `idx_rehab_assess_plan` (`plan_id`),
  KEY `idx_rehab_assess_review` (`need_review`,`status`)
) ENGINE=InnoDB AUTO_INCREMENT=56 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='康复评定单实例';
/*!40101 SET character_set_client = @saved_cs_client */;

--
-- Dumping data for table `rehab_assessment`
--

LOCK TABLES `rehab_assessment` WRITE;
/*!40000 ALTER TABLE `rehab_assessment` DISABLE KEYS */;
/*!40000 ALTER TABLE `rehab_assessment` ENABLE KEYS */;
UNLOCK TABLES;

--
-- Table structure for table `rehab_form_session`
--

DROP TABLE IF EXISTS `rehab_form_session`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `rehab_form_session` (
  `session_id` bigint unsigned NOT NULL AUTO_INCREMENT,
  `patient_id` varchar(64) NOT NULL,
  `visit_no` varchar(64) NOT NULL DEFAULT '',
  `stage` varchar(32) NOT NULL DEFAULT '',
  `status` varchar(16) NOT NULL DEFAULT 'draft' COMMENT 'draft/submitted/signed',
  `created_by` varchar(64) NOT NULL DEFAULT '',
  `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`session_id`),
  KEY `idx_rehab_form_session_patient` (`patient_id`,`visit_no`)
) ENGINE=InnoDB AUTO_INCREMENT=169 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='康复文书填单会话';
/*!40101 SET character_set_client = @saved_cs_client */;

--
-- Dumping data for table `rehab_form_session`
--

LOCK TABLES `rehab_form_session` WRITE;
/*!40000 ALTER TABLE `rehab_form_session` DISABLE KEYS */;
/*!40000 ALTER TABLE `rehab_form_session` ENABLE KEYS */;
UNLOCK TABLES;

--
-- Table structure for table `rehab_form_record`
--

DROP TABLE IF EXISTS `rehab_form_record`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `rehab_form_record` (
  `record_id` bigint unsigned NOT NULL AUTO_INCREMENT,
  `session_id` bigint unsigned NOT NULL,
  `template_id` bigint unsigned NOT NULL,
  `period` varchar(16) NOT NULL DEFAULT '' COMMENT '评定时间分期：initial/mid/final，空=普通单',
  `values_json` json NOT NULL COMMENT '按字段 key 存填写值；动态行 key 带行序号',
  `form_version` int NOT NULL COMMENT '渲染所用模板版本，历史记录不随模板改版变化',
  `status` varchar(16) NOT NULL DEFAULT 'draft' COMMENT 'draft/submitted/signed',
  `revision` int NOT NULL DEFAULT '1',
  `updated_by` varchar(64) NOT NULL DEFAULT '',
  `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  `submitted_at` datetime DEFAULT NULL,
  `signed_at` datetime DEFAULT NULL COMMENT '签名留痕时间',
  `signed_by` varchar(64) NOT NULL DEFAULT '' COMMENT '签名留痕操作人',
  PRIMARY KEY (`record_id`),
  UNIQUE KEY `uk_rehab_form_record_revision` (`session_id`,`template_id`,`period`,`revision`),
  KEY `idx_rehab_form_record_template` (`template_id`,`revision`)
) ENGINE=InnoDB AUTO_INCREMENT=168 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='康复文书填写记录';
/*!40101 SET character_set_client = @saved_cs_client */;

--
-- Dumping data for table `rehab_form_record`
--

LOCK TABLES `rehab_form_record` WRITE;
/*!40000 ALTER TABLE `rehab_form_record` DISABLE KEYS */;
/*!40000 ALTER TABLE `rehab_form_record` ENABLE KEYS */;
UNLOCK TABLES;

--
-- Table structure for table `rehab_assess_mapping`
--

DROP TABLE IF EXISTS `rehab_assess_mapping`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `rehab_assess_mapping` (
  `mapping_id` bigint unsigned NOT NULL AUTO_INCREMENT,
  `sheet_code` varchar(64) NOT NULL COMMENT '评定单模板标识（13 份通用）',
  `sheet_name` varchar(128) NOT NULL DEFAULT '',
  `clinical_group` varchar(32) NOT NULL COMMENT '临床大类：神经/骨关节/心肺/疼痛/妇产/肿瘤/烧伤',
  `icd_prefixes` varchar(512) NOT NULL DEFAULT '' COMMENT 'ICD 前缀，逗号分隔（骨病/肿瘤全量枚举约 391 字符）',
  `diag_keywords` varchar(255) NOT NULL DEFAULT '' COMMENT '诊断关键词，逗号分隔',
  `dept_keywords` varchar(255) NOT NULL DEFAULT '' COMMENT '科室关键词，逗号分隔',
  `priority` int NOT NULL DEFAULT '100' COMMENT '组内容错时优先级，越小越优先',
  `enabled` tinyint(1) NOT NULL DEFAULT '1',
  PRIMARY KEY (`mapping_id`),
  UNIQUE KEY `uk_rehab_mapping_sheet` (`sheet_code`),
  KEY `idx_rehab_mapping_group` (`clinical_group`,`priority`)
) ENGINE=InnoDB AUTO_INCREMENT=56 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='通用评定单科室+诊断映射表';
/*!40101 SET character_set_client = @saved_cs_client */;

--
-- Dumping data for table `rehab_assess_mapping`
--

LOCK TABLES `rehab_assess_mapping` WRITE;
/*!40000 ALTER TABLE `rehab_assess_mapping` DISABLE KEYS */;
INSERT INTO `rehab_assess_mapping` VALUES (30,'1_fd72a7ae','神经康复评定单','神经','I60,I61,I62,I63,I64,I65,I66,I67,I69,G81','脑梗,脑血管,偏瘫,脑卒中','神内,神经内科',100,1),(31,'5_de3af7a9_cpf93f91_cpec2b50_cp1623ae','帕金森病康复评定单','神经','G20','帕金森','',10,1),(32,'5_de3af7a9_cp28d9b0','脊髓损伤康复评定单','神经','G82,S14','脊髓损伤,截瘫','',10,1),(33,'5_de3af7a9_cpf93f91','骨病康复评定单','骨关节','M00,M01,M02,M10,M11,M12,M13,M14,M15,M16,M17,M18,M19,M20,M21,M22,M23,M24,M25,M30,M31,M32,M33,M34,M35,M36,M37,M38,M39,M40,M41,M42,M43,M44,M45,M46,M47,M48,M49,M50,M51,M52,M53,M54,M55,M56,M57,M58,M59,M60,M61,M62,M63,M64,M65,M66,M67,M68,M69,M70,M71,M72,M73,M74,M75,M76,M77,M78,M79,M80,M81,M82,M83,M84,M85,M86,M87,M88,M89,M90,M91,M92,M93,M94,M95,M96,M97,M98,M99','骨折,骨关节,骨质,关节炎','骨科,骨病',100,1),(34,'5_de3af7a9_cpf93f91_cpec2b50_cpb51057','膝关节置换康复评定单','骨关节','Z47.8','膝关节置换,膝置换','骨科',10,1),(35,'5_de3af7a9_cpf93f91_cpec2b50','髋关节置换康复评定单','骨关节','Z47.8','髋关节置换,髋置换','骨科',10,1),(36,'心脏康复评定单','心脏康复评定单','心肺','I20,I21,I22,I23,I24,I25,I50','冠心病,心衰,心梗,心律失常','心内,心血管',100,1),(37,'5_de3af7a9_cpf93f91_cpec2b50_cp1623ae_cpbadc26','肺功能康复评定单','心肺','J43,J44,J45,J46,J47,J48','慢阻肺,肺功能,哮喘,肺气肿','呼吸科',100,1),(38,'疼痛康复评定单','疼痛康复评定单','疼痛','','疼痛,慢性疼痛','疼痛科',100,1),(39,'5_de3af7a9','妇产康复评定单','妇产','','产后,妇科,产科','妇产,妇科,产科',100,1),(40,'盆底康复评定单','盆底康复评定单','妇产','N39.3','盆底,尿失禁,压力性尿失禁','妇产',10,1),(41,'5_de3af7a9_cpf93f91_cpec2b50_cpb51057_cpd86fd2','肿瘤康复评定单','肿瘤','C00,C01,C02,C03,C04,C05,C06,C07,C08,C09,C10,C11,C12,C13,C14,C15,C16,C17,C18,C19,C20,C21,C22,C23,C24,C25,C26,C27,C28,C29,C30,C31,C32,C33,C34,C35,C36,C37,C38,C39,C40,C41,C42,C43,C44,C45,C46,C47,C48,C49,C50,C51,C52,C53,C54,C55,C56,C57,C58,C59,C60,C61,C62,C63,C64,C65,C66,C67,C68,C69,C70,C71,C72,C73,C74,C75,C76,C77,C78,C79,C80,C81,C82,C83,C84,C85,C86,C87,C88,C89,C90,C91,C92,C93,C94,C95,C96,C97','肿瘤,癌,恶性','肿瘤科',100,1),(42,'烧伤康复评定单','烧伤康复评定单','烧伤','T20,T21,T22,T23,T24,T25,T26,T27,T28,T29,T30,T31,T32','烧伤,烫伤,灼伤','烧伤科',100,1),(53,'5_de3af7a9_cpf93f91_cpec2b50_cpb51057_cp4b21da','盆底康复评定单','妇产','N39.3','盆底,尿失禁,压力性尿失禁','妇产',10,1);
/*!40000 ALTER TABLE `rehab_assess_mapping` ENABLE KEYS */;
UNLOCK TABLES;
/*!40103 SET TIME_ZONE=@OLD_TIME_ZONE */;

/*!40101 SET SQL_MODE=@OLD_SQL_MODE */;
/*!40014 SET FOREIGN_KEY_CHECKS=@OLD_FOREIGN_KEY_CHECKS */;
/*!40014 SET UNIQUE_CHECKS=@OLD_UNIQUE_CHECKS */;
/*!40101 SET CHARACTER_SET_CLIENT=@OLD_CHARACTER_SET_CLIENT */;
/*!40101 SET CHARACTER_SET_RESULTS=@OLD_CHARACTER_SET_RESULTS */;
/*!40101 SET COLLATION_CONNECTION=@OLD_COLLATION_CONNECTION */;
/*!40111 SET SQL_NOTES=@OLD_SQL_NOTES */;

-- Dump completed on 2026-12-21 16:27:55
