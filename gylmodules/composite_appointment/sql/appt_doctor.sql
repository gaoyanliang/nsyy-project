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

 Date: 28/11/2026 08:48:31
*/

SET NAMES utf8mb4;
SET FOREIGN_KEY_CHECKS = 0;

-- ----------------------------
-- Table structure for appt_doctor
-- ----------------------------
DROP TABLE IF EXISTS `appt_doctor`;
CREATE TABLE `appt_doctor` (
  `id` int NOT NULL AUTO_INCREMENT,
  `dept_id` int DEFAULT NULL,
  `dept_name` varchar(50) DEFAULT NULL,
  `emp_nub` varchar(10) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci DEFAULT NULL COMMENT '员工号',
  `no` int DEFAULT NULL COMMENT '员工号',
  `name` varchar(50) DEFAULT NULL,
  `his_name` varchar(50) DEFAULT NULL,
  `career` varchar(50) DEFAULT NULL COMMENT '职称',
  `fee` decimal(10,4) DEFAULT NULL COMMENT '挂号费',
  `appointment_id` varchar(20) DEFAULT NULL COMMENT '医生预约id',
  `photo` varchar(100) DEFAULT NULL COMMENT '医生图片',
  `desc` varchar(512) DEFAULT NULL COMMENT '医生简介',
  `phone` varchar(20) DEFAULT NULL COMMENT '医生联系方式',
  `update_time` datetime DEFAULT NULL COMMENT '最后一次更新时间',
  `visit_id` varchar(30) DEFAULT NULL,
  `his_status` int DEFAULT NULL COMMENT 'his 中的状态',
  `farther_dept_id` varchar(10) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci DEFAULT NULL,
  `farther_dept_name` varchar(50) DEFAULT NULL,
  `sex` varchar(10) DEFAULT NULL,
  `u_count` int DEFAULT NULL,
  `shoufei_xm` varchar(50) DEFAULT NULL,
  `good_at` varchar(255) DEFAULT NULL,
  PRIMARY KEY (`id`) USING BTREE
) ENGINE=InnoDB AUTO_INCREMENT=834 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

SET FOREIGN_KEY_CHECKS = 1;
