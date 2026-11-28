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

 Date: 28/11/2026 08:49:11
*/

SET NAMES utf8mb4;
SET FOREIGN_KEY_CHECKS = 0;

-- ----------------------------
-- Table structure for appt_project
-- ----------------------------
DROP TABLE IF EXISTS `appt_project`;
CREATE TABLE `appt_project` (
  `id` int NOT NULL AUTO_INCREMENT,
  `proj_type` int DEFAULT NULL COMMENT '1 门诊项目 2 院内项目',
  `proj_name` varchar(255) DEFAULT NULL COMMENT '项目名称',
  `location_id` varchar(50) DEFAULT NULL COMMENT '位置码',
  `dept_id` int DEFAULT NULL,
  `dept_name` varchar(255) DEFAULT NULL,
  `is_group` int DEFAULT '0' COMMENT '是否分组',
  `nsnum` int DEFAULT NULL COMMENT '半天号源数量',
  PRIMARY KEY (`id`)
) ENGINE=InnoDB AUTO_INCREMENT=126 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ----------------------------
-- Records of appt_project
-- ----------------------------
BEGIN;
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (1, 1, '全科医学科门诊', '', NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (2, 1, '慢阻肺病门诊', '', NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (3, 1, '儿科门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (5, 1, '临床心理科门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (6, 1, '肿瘤门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (7, 1, '内科门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (8, 1, '风湿免疫科门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (9, 1, '名老中医门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (10, 1, '肾内科/老年医学科门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (11, 1, '内分泌门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (12, 1, '疼痛科门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (13, 1, '脊柱关节科门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (14, 1, '骨科门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (15, 1, '乳腺科门诊', '2805', NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (16, 1, '肝胆胰外科专家门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (17, 1, '普外/肛肠科门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (18, 1, '生殖男科/中医外科门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (19, 1, '泌尿外科门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (20, 1, '妇产科门诊', NULL, NULL, NULL, 1, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (21, 1, '心内科门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (22, 1, '皮肤科门诊', 'M12', NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (23, 1, '烧伤科门诊', 'M12', NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (24, 1, '烧伤整形科门诊', 'M13', NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (25, 1, '眼科门诊', 'M10', NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (26, 1, '神经内科门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (27, 1, '神经内科专家门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (28, 1, '神经外科门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (29, 1, '耳鼻喉科门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (30, 2, '前庭检查室', '2008', NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (31, 1, '口腔科门诊', '2601', NULL, NULL, 1, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (32, 2, '心电生理科', '3101', 148, '心电生理科', 1, 400);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (33, 2, '医学检验科', 'M20', 144, '医学检验科', 0, 400);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (34, 2, '0.5T 核磁共振', '119', 71623, '0.5T 核磁共振', 0, 100);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (35, 2, '1.5T 核磁共振', '117', 74984, '1.5T 核磁共振', 0, 100);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (36, 2, '3.0T 核磁共振', '106', 94763, '3.0T 核磁共振', 0, 100);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (37, 2, '16排 CT', '112', 68643, '16排 CT', 0, 400);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (38, 2, '64排 CT ', '115', 150, '64排 CT', 0, 400);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (39, 2, '320排CT', '112', 1000480, '320排CT', 0, 400);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (40, 2, '双排CT', '112', 149, '双排CT', 0, 400);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (41, 2, '放射科', '102', 206, '放射科', 0, 400);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (42, 2, '0.35T核磁共振室', '119', 74983, '0.35T核磁共振室', 0, 100);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (44, 2, '超声二组', '3001', 1000800, '超声二组', 0, 200);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (45, 2, '住院药房', 'M08', 246, '住院药房', 0, 4000);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (46, 2, '门诊药房', 'M08', 245, '门诊药房', 0, 4000);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (47, 2, 'B超', '3001', 147, 'B超', 0, 200);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (49, 2, '中药房', 'M07', 247, '中药房', 0, 4000);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (50, 1, '急诊', '3208', 158, '急诊医学科', 0, 1000);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (51, 2, '放疗科（治疗）', '3209', 52882, '放疗科', 0, 1000);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (52, 2, '康复治疗一部', '3209', 51323, '康复治疗一部', 0, 1000);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (53, 2, '康复治疗二部', '3209', 93043, '康复治疗二部', 0, 1000);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (54, 2, '康复治疗一部门诊', '3209', 67202, '康复治疗一部门诊', 0, 1000);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (61, 2, '彩超室', '3001', 241, '彩超室', 1, 400);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (72, 2, '血液净化室', '2001', 1282, '血液净化室', 0, 1000);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (73, 2, '皮肤科检查项目', 'M12', 131, '皮肤科门诊', 0, 1000);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (74, 2, '烧伤科检查项目', 'M12', 129, '烧伤科门诊', 0, 1000);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (75, 2, '心脑血管检查项目', '2303', 121, '心血管门诊', 0, 1000);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (76, 2, '耳鼻咽喉检查项目', '2501', 124, '耳鼻咽喉科门诊', 0, 1000);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (77, 2, '中医检查项目', '2201', 134, '中医门诊', 0, 1000);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (78, 2, '儿科检查项目', '2003', 154, '儿科', 0, 1000);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (79, 2, '其他项目', 'M10', NULL, NULL, 0, 4000);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (80, 1, '尹迪门诊', 'M10', NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (81, 2, '测试项目二', 'M10', NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (91, 1, '消化内科门诊', '2101', NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (92, 2, '内镜中心', 'M10', 201, '内镜中心', 0, 200);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (93, 2, '常规心电诊断室', '3103', NULL, NULL, 0, 200);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (94, 2, '脑电图室', '3104', NULL, NULL, 0, 200);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (95, 2, '神经肌电图室一', '3105', NULL, NULL, 0, 200);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (96, 2, '动态心电动态血压佩戴室', '3107', NULL, NULL, 0, 200);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (97, 2, '乳腺外科门诊', '2805', 94103, '乳腺外科', 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (98, 2, '心电图检查室', NULL, NULL, '', 0, 200);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (103, 2, '前列腺盆腔诊疗中心', NULL, NULL, NULL, 0, 50);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (104, 1, '营养门诊/体重管理门诊', '2705', NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (105, 1, '心血管内科/房颤门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (106, 2, '常规心电检查室1', '3106', NULL, NULL, 0, 1000);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (107, 1, '中医门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (108, 1, '体重联合管理门诊', '3201', NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (109, 1, '失眠门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (110, 1, '心内科/心衰门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (111, 1, '北京心内科专家', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (112, 1, '心内科/心脑血管病门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (113, 1, '整形外科/瘢痕修复门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (116, 1, '妇产科/早孕门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (117, 1, '外周血管/肿瘤介入', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (118, 1, '普外科/甲状腺科', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (119, 1, '胸外科门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (121, 1, '睡眠呼吸障碍门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (122, 1, '肺结节门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (123, 1, '戒烟门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (124, 1, '哮喘门诊', NULL, NULL, NULL, 0, 24);
INSERT INTO `appt_project` (`id`, `proj_type`, `proj_name`, `location_id`, `dept_id`, `dept_name`, `is_group`, `nsnum`) VALUES (125, 1, '耳聋耳鸣眩晕中西医结合特色门诊', NULL, NULL, NULL, 0, 11);
COMMIT;

SET FOREIGN_KEY_CHECKS = 1;
