/*
 Navicat Premium Dump SQL

 Source Server         : 192.168.3.12
 Source Server Type    : MySQL
 Source Server Version : 80042 (8.0.42-0ubuntu0.20.04.1)
 Source Host           : 192.168.3.12:3306
 Source Schema         : nsyy_gyl

 Target Server Type    : MySQL
 Target Server Version : 80042 (8.0.42-0ubuntu0.20.04.1)
 File Encoding         : 65001

 Date: 28/11/2026 08:50:16
*/

SET NAMES utf8mb4;
SET FOREIGN_KEY_CHECKS = 0;

-- ----------------------------
-- Table structure for appt_schedules_doctor
-- ----------------------------
DROP TABLE IF EXISTS `appt_schedules_doctor`;
CREATE TABLE `appt_schedules_doctor` (
  `dsid` bigint NOT NULL AUTO_INCREMENT,
  `did` int NOT NULL COMMENT '关联医生',
  `shift_date` date NOT NULL COMMENT '排班日期',
  `shift_type` int NOT NULL COMMENT '班次类型',
  `status` int NOT NULL DEFAULT '1',
  `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` datetime DEFAULT NULL ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`dsid`) USING BTREE,
  UNIQUE KEY `unique_date_constraint` (`did`,`shift_date`,`shift_type`),
  KEY `idx_shift_date` (`shift_date`)
) ENGINE=InnoDB AUTO_INCREMENT=44300796 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='排班计划表';

SET FOREIGN_KEY_CHECKS = 1;
