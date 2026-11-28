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

 Date: 28/11/2026 08:49:35
*/

SET NAMES utf8mb4;
SET FOREIGN_KEY_CHECKS = 0;

-- ----------------------------
-- Table structure for appt_room
-- ----------------------------
DROP TABLE IF EXISTS `appt_room`;
CREATE TABLE `appt_room` (
  `id` int NOT NULL AUTO_INCREMENT,
  `no` varchar(50) DEFAULT NULL COMMENT '房间号',
  `group_id` int DEFAULT '-1' COMMENT '分组id',
  `ip` varchar(20) DEFAULT NULL COMMENT '房间电脑 ip',
  `need_signin` int DEFAULT '0' COMMENT '0=不需要签到 1=需要签到',
  PRIMARY KEY (`id`)
) ENGINE=InnoDB AUTO_INCREMENT=201 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

SET FOREIGN_KEY_CHECKS = 1;
