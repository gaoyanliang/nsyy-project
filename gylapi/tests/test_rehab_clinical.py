"""康复临床业务纯函数规则测试（Phase 0-4，设计基线 REHAB_SYSTEM_DESIGN.md v2.1）。

全部为无 DB 的纯函数测试，覆盖 R4/R5/R6/R7/R11/R17 的核心判定。
"""

from __future__ import annotations

import hashlib

import pytest

from gylapi.api.rehab import clinical_config as cfg
from gylapi.api.rehab.record import rules, service


# ---------------- R6 特殊项目命中 ----------------
class TestSpecialDetect:
    def test_keywords(self):
        assert rules.detect_special("吞咽功能训练（康复）") == "swallow"
        assert rules.detect_special("言语功能训练") == "speech"
        assert rules.detect_special("认知知觉训练") == "cognitive"

    def test_no_keyword(self):
        assert rules.detect_special("中药贴敷") == ""
        assert rules.detect_special("") == ""

    def test_multi_keyword_priority(self):
        # 多词同时命中按 swallow<speech<cognitive 固定优先级（R6/reason）
        assert rules.detect_special("言语吞咽协调训练") == "swallow"
        assert rules.detect_special("认知言语训练") == "speech"

    def test_constants_only_no_db_override(self):
        # 特殊项目已改为纯常量：detect_special 不再接受 enabled 覆盖，多词命中按固定优先级
        import inspect

        assert "enabled" not in inspect.signature(rules.detect_special).parameters
        assert rules.detect_special("吞咽言语训练") == "swallow"
        assert cfg.SPECIAL_KEYWORDS["swallow"] == "吞咽"
        assert cfg.SPECIAL_PRIORITY["swallow"] < cfg.SPECIAL_PRIORITY["speech"]


# ---------------- R11 多选一 ----------------
class TestSpecialPick:
    def test_subkeyword_pick(self):
        assert rules.pick_subkeyword("失语症WAB训练", "speech") == "失语症康复评定单（WAB）"
        assert rules.pick_subkeyword("构音障碍训练", "speech") == "构音障碍康复评定单"
        assert rules.pick_subkeyword("MOCA认知筛查", "cognitive") == "MOCA认知康复评定单"
        assert rules.pick_subkeyword("MMSE评定", "cognitive") == "MMSE康复评定单"

    def test_subkeyword_must_match_candidate_set(self):
        # 「言语」里出现的「认知」词不能误选认知模板（只在该类型候选集里选）
        assert rules.pick_subkeyword("认知", "speech") == ""

    def test_subkeyword_absent(self):
        assert rules.pick_subkeyword("单纯言语训练", "speech") == ""

    def test_deterministic_same_seed(self):
        a = rules.deterministic_pick(["7200687", "4679849"], cfg.SPECIAL_CANDIDATES["cognitive"])
        b = rules.deterministic_pick(["7200687", "4679849"], cfg.SPECIAL_CANDIDATES["cognitive"])
        assert a == b

    def test_deterministic_stable_across_hash_seed(self):
        # 关键：不能用 Python 内置 hash（带进程随机盐）。用稳定哈希，同输入恒定。
        cands = list(cfg.SPECIAL_CANDIDATES["cognitive"])
        expected = cands[int(hashlib.md5("v|o|cognitive".encode()).hexdigest(), 16) % len(cands)]
        assert rules.deterministic_pick(["v", "o", "cognitive"], cands) == expected

    def test_single_candidate(self):
        assert rules.deterministic_pick(["x"], ["only"]) == "only"
        assert rules.deterministic_pick(["x"], []) == ""


# ---------------- 频次 / 住院次数 / 分期（R4/R7）----------------
class TestFreqAndPhase:
    @pytest.mark.parametrize("text,expected", [
        ("每日一次", 1), ("每日二次", 2), ("每日四次", 4),
        ("每日2次", 2), ("一次", 1), ("bid", 2), ("tid", 3), ("qid", 4),
    ])
    def test_frequency(self, text, expected):
        assert rules.parse_frequency(text)[0] == expected

    def test_visit_seq(self):
        assert rules.parse_visit_seq("3") == 3
        assert rules.parse_visit_seq(0) == 0
        assert rules.parse_visit_seq("") == 0
        assert rules.parse_visit_seq("abc") == 0

    def test_phase_days(self):
        assert rules.phase_count_from_days(6) == 1
        assert rules.phase_count_from_days(7) == 3  # A2: D=7 归三期
        assert rules.phase_count_from_days(14) == 3


# ---------------- R5 科室+诊断映射 + 大类护栏 ----------------
def _mapping(code, group, icd="", diag="", dept="", priority=100):
    return {
        "sheet_code": code, "sheet_name": code, "clinical_group": group,
        "icd_prefixes": icd, "diag_keywords": diag, "dept_keywords": dept,
        "priority": priority, "enabled": 1,
    }


class TestMappingGuardrail:
    @pytest.fixture
    def maps(self):
        return [
            _mapping("neuro", "神经", "I60,I63,I67,G81", "脑梗,脑血管,偏瘫", "神内,神经内科"),
            _mapping("park", "神经", "G20", "帕金森", priority=10),
            _mapping("ortho", "骨关节", "M00,M54,Z47", "骨折,骨关节", "骨科"),
            _mapping("cardio", "心肺", "I20,I50,J44", "冠心病,心衰,慢阻肺", "心内,呼吸"),
            _mapping("onco", "肿瘤", "C00,C34", "肿瘤,癌", "肿瘤科"),
        ]

    def test_icd_match(self, maps):
        r = rules.match_general_template("脑血管病(I67.900)", "神经内科三病区", maps, is_new=False)
        assert r["reason"] == "icd_match"
        assert r["clinical_group"] == "神经"
        assert r["sheet_code"] == "neuro"
        assert r["need_review"] == 0

    def test_neuro_never_lands_ortho(self, maps):
        # #10 大类护栏：神经诊断绝不落骨病模板
        r = rules.match_general_template("脑梗死后遗症(I69.300)", "", maps, is_new=False)
        assert r["clinical_group"] == "神经"
        assert r["sheet_code"] != "ortho"

    def test_specialty_priority_within_group(self, maps):
        # 帕金森(G20) 同属神经组，专科 priority=10 应胜过通用 neuro
        r = rules.match_general_template("帕金森病(G20)", "", maps, is_new=False)
        assert r["sheet_code"] == "park"

    def test_ortho_dept_keyword(self, maps):
        r = rules.match_general_template("膝关节疼痛", "骨科一病区", maps, is_new=False)
        assert r["clinical_group"] == "骨关节"

    def test_icd_first_letter_fallback_forced(self, maps):
        # ICD 前缀未命中（M99 不在前缀表）但首字母 M→骨关节 → forced + need_review，仍受护栏约束
        r = rules.match_general_template("某病(M99.999)", "", maps, is_new=False)
        assert r["clinical_group"] == "骨关节"
        assert r["reason"] == "forced"
        assert r["need_review"] == 1

    def test_new_unresolved_pick(self, maps):
        # 新数据完全无线索 → need_pick=1，不猜
        r = rules.match_general_template("", "", maps, is_new=True)
        assert r["need_pick"] == 1
        assert r["sheet_code"] == ""

    def test_old_unresolved_forced_default(self, maps):
        # 老数据完全无线索 → 默认大类(神经) + need_review
        r = rules.match_general_template("", "", maps, is_new=False)
        assert r["clinical_group"] == cfg.DEFAULT_FALLBACK_GROUP
        assert r["need_review"] == 1


# ---------------- R1 医嘱归一化 ----------------
class TestNormalizeOrder:
    def test_chinese_columns_three_level_identity(self):
        row = {
            "住院号": "P00123", "病人住院id": "7200687", "住院次数": "2", "病人姓名": "张三",
            "医嘱项目id": "4679849", "医嘱名称": "吞咽功能训练（康复）", "频次": "每日二次",
            "医嘱标志": "长嘱", "医嘱开始执行时间": "1/1/2026 08:00:00", "医嘱结束时间": "",
            "医嘱状态": "已执行", "病人科室": "神经内科三病区", "入院诊断": "脑血管病(I67.900)",
        }
        n = service.normalize_order(row)
        assert n["patient_id"] == "P00123"       # 住院号
        assert n["visit_no"] == "7200687"        # 病人住院id
        assert n["visit_seq"] == 2               # 住院次数
        assert n["order_type"] == "long"
        assert n["frequency_per_day"] == 2
        assert n["special_type"] == "swallow"
        assert n["end_at"] is None               # 已执行长嘱结束时间为空

    def test_dev_sync_tab_row(self):
        """开发测试 tab 的默认行必须能被自动抓取链路识别（visit_no + his_order_id 为必填键）。"""
        row = {
            "patient_id": "DEV001", "visit_no": "DEV20261221001", "visit_seq": "1",
            "patient_name": "开发测试患者", "gender": "男", "age": "59岁",
            "admit_date": "2026-12-20", "bed_no": "12", "ward_name": "康复病区",
            "item_code": "DEV-REHAB-001",
            "item_name": "运动疗法（开发测试）", "frequency_text": "每日一次",
            "order_flag": "长嘱", "start_at": "2026-12-21 16:00:00", "end_at": "",
            "status": "在用", "dept_code": "12496", "dept_name": "康复治疗一部",
            "diagnosis": "脑梗死恢复期",
        }
        n = service.normalize_order(row)
        assert n["visit_no"] == "DEV20261221001"
        assert n["his_order_id"] == "DEV-REHAB-001"
        assert n["patient_id"] == "DEV001"
        assert n["visit_seq"] == 1
        assert n["patient_name"] == "开发测试患者"
        assert n["gender"] == "男" and n["age"] == "59岁"
        assert str(n["admit_date"]).startswith("2026-12-20")
        assert n["bed_no"] == "12" and n["ward_name"] == "康复病区"
        assert n["order_type"] == "long"
        assert n["frequency_per_day"] == 1
        assert n["status"] == "active"
        assert n["end_at"] is None               # 在用长嘱不回填结束时间
        assert n["raw_json"] == row

    def test_sync_orders_passes_patient_fields_to_visit(self):
        """姓名/性别/年龄/入院时间/住院次数必须随医嘱同步写入就诊表，否则患者列表整列空白。"""
        class FakeStore:
            def __init__(self):
                self.visit = None

            def upsert_visit(self, **kwargs):
                self.visit = kwargs
                return 1

            def upsert_order(self, item):
                return {"order_id": 1}, True

            def upsert_plan(self, item, operator=None):
                return {"plan_id": 1}, True

        row = {
            "patient_id": "DEV001", "visit_no": "DEV20261221001", "visit_seq": "1",
            "patient_name": "开发测试患者", "gender": "男", "age": "59岁",
            "admit_date": "2026-12-20", "bed_no": "12", "ward_name": "康复病区",
            "item_code": "DEV-REHAB-001", "item_name": "运动疗法", "frequency_text": "每日一次",
            "order_flag": "长嘱", "status": "在用", "start_at": "2026-12-21 16:00:00",
        }
        store = FakeStore()
        stats = service.sync_orders(store, [row], operator="dev")
        assert stats["rows"] == 1
        assert store.visit["patient_name"] == "开发测试患者"
        assert store.visit["gender"] == "男" and store.visit["age"] == "59岁"
        assert store.visit["visit_seq"] == 1
        assert str(store.visit["admit_date"]).startswith("2026-12-20")
        assert store.visit["bed_no"] == "12" and store.visit["ward_name"] == "康复病区"

    def test_temp_order(self):
        row = {"病人住院id": "7200687", "医嘱标志": "临嘱", "频次": "一次", "医嘱项目id": "9"}
        assert service.normalize_order(row)["order_type"] == "temp"

    def test_his_english_alias(self):
        row = {
            "zhuyuanhao": "P00999", "bingrenzyid": "888", "zhuyuancs": "1",
            "yizhubz": "长期", "yizhumc": "认知功能训练", "pincl": "每日四次",
        }
        n = service.normalize_order(row)
        assert n["patient_id"] == "P00999"
        assert n["order_type"] == "long"
        assert n["special_type"] == "cognitive"

    def test_stopped_order_fills_end(self):
        row = {"病人住院id": "1", "医嘱标志": "长嘱", "医嘱状态": "已停止",
               "医嘱结束时间": "2026-01-10 10:00:00"}
        n = service.normalize_order(row)
        assert n["status"] == "stopped"
        assert n["end_at"] is not None


# ---------------- R17 对比数值提取 ----------------
class TestComparisonValues:
    def test_comparable_value(self):
        assert rules.comparable_value(85)
        assert rules.comparable_value("90.5")
        assert not rules.comparable_value(None)
        assert not rules.comparable_value(True)
        assert not rules.comparable_value("正常")
        assert not rules.comparable_value("")

    def test_to_float(self):
        assert rules.to_float("85") == 85.0
        assert rules.to_float("90.5") == 90.5
        assert rules.to_float("N/A") is None


# ---------------- 康复工单工作台聚合接口 ----------------
class TestWorkbench:
    def test_workbench_stats_and_treatment_status(self, monkeypatch):
        """工作台统计按人名查待办、按 staff_id 查调班，治疗列表带文书状态。"""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from gylapi.api.rehab.workbench import router as clinical_router

        class FakeDB:
            def __init__(self):
                self.batch_reads = 0

            def query_one(self, sql, params=None):
                if "FROM rehab_staff" in sql:
                    return {"staff_name": "张三", "annual_leave_days": 5}
                if "FROM rehab_task" in sql:
                    return {"n": 3}
                if "FROM rehab_swap_request" in sql:
                    return {"n": 2}
                if "FROM rehab_schedule" in sql:
                    return {"n": 2}  # 已排 1 天年假
                if "FROM rehab_comp_credit" in sql:
                    return {"n": 5}  # 剩余 2.5 天调休
                return {}

            def query_all(self, sql, params=None):
                self.batch_reads += 1
                if "FROM rehab_assignment" in sql:
                    return [{
                        "assign_id": 9, "assign_date": "2026-12-19", "slot": "AM",
                        "patient_id": "079672", "visit_no": "V1", "plan_id": 4,
                        "role": "therapist", "source": "auto", "start_status": "已执行",
                        "item_name": "关节松动训练", "his_order_id": "O1", "plan_status": "active",
                        "patient_name": "赵雷", "dept_name": "神经内科三病区",
                        "ward_name": "神经康复病区", "bed_no": "12", "gender": "男", "age": "59岁",
                    }, {
                        "assign_id": 10, "assign_date": "2026-12-19", "slot": "PM",
                        "patient_id": "079673", "visit_no": "V2", "plan_id": 5,
                        "role": "therapist", "source": "auto", "start_status": "未开始",
                        "item_name": "关节松动训练", "his_order_id": "O2", "plan_status": "active",
                        "patient_name": "李雷", "dept_name": "神经内科三病区",
                        "ward_name": "神经康复病区", "bed_no": "13", "gender": "女", "age": "60岁",
                    }]
                if "sheet.kind" in sql and "FROM rehab_form_record" in sql:
                    # 治疗记录单（kind=log），period 存医嘱ID；用于判定 treat_record/treated
                    return [{"record_id": 77, "period": "O1", "values_json": "{}",
                             "status": "submitted", "visit_no": "V1",
                             "schema_json": "{}"}]
                if "FROM rehab_assessment" in sql:
                    return [{"visit_no": "V1"}]
                return []

        fake_db = FakeDB()
        monkeypatch.setattr(clinical_router, "db", fake_db)
        app = FastAPI()
        app.include_router(clinical_router.router)
        resp = TestClient(app).get("/rehab/clinical/workbench", params={"staff_id": 5, "date": "2026-12-19"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["code"] == 20000
        data = body["data"]
        assert data["stats"] == {
            "staff_id": 5, "staff_name": "张三", "todo": 3, "swap_pending": 2,
            "annual_leave_days": 4.0, "comp_leave_days": 2.5,
        }
        row = data["rows"][0]
        assert row["treated"] is True       # start_status=已执行
        assert row["treat_record"] is True  # 有治疗记录单（kind=log）
        assert row["assess_done"] is True   # 有已提交评定单
        # 待办列表所需患者身份信息随分配带出（姓名/科室/病区/床号）。
        assert (row["patient_name"], row["dept_name"], row["ward_name"], row["bed_no"]) == (
            "赵雷", "神经内科三病区", "神经康复病区", "12")
        # 两条分配仍只批量读取治疗流水/评定单各一次，不能退化为逐行 N+1。
        assert fake_db.batch_reads == 3
        assert data["rows"][1]["assess_done"] is False

    def test_workbench_end_date_extends_range(self, monkeypatch):
        """end_date 覆盖后一天翻页：区间终点取 end_date；非法值被拒。"""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from gylapi.api.rehab.workbench import router as clinical_router

        captured = {}

        class FakeDB:
            def query_one(self, sql, params=None):
                if "FROM rehab_staff" in sql:
                    return {"staff_name": "张三", "annual_leave_days": 5}
                return {"n": 0}

            def query_all(self, sql, params=None):
                if "FROM rehab_assignment" in sql:
                    captured["span"] = params
                    return []
                return []

        monkeypatch.setattr(clinical_router, "db", FakeDB())
        app = FastAPI()
        app.include_router(clinical_router.router)
        client = TestClient(app)
        body = client.get("/rehab/clinical/workbench", params={
            "staff_id": 5, "date": "2026-12-19", "days": 4, "end_date": "2026-12-20",
        }).json()
        assert body["code"] == 20000
        # start=12-16（base-3），end=12-20（end_date 覆盖 base）
        assert captured["span"][1:3] == ("2026-12-16", "2026-12-20")
        bad = client.get("/rehab/clinical/workbench", params={
            "staff_id": 5, "date": "2026-12-19", "end_date": "not-a-date",
        }).json()
        assert bad["code"] == 50000
        assert "end_date" in bad["res"]

    def test_workbench_rejects_bad_staff_id(self, monkeypatch):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from gylapi.api.rehab.workbench import router as clinical_router

        app = FastAPI()
        app.include_router(clinical_router.router)
        body = TestClient(app).get("/rehab/clinical/workbench", params={"staff_id": "abc"}).json()
        assert body["code"] == 50000

    def test_workbench_resolves_staff_by_identity(self, monkeypatch):
        """手机端免全量人员名单：his_account 优先、姓名兜底，未匹配时不报错。"""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from gylapi.api.rehab.workbench import router as clinical_router

        looked = []

        class FakeDB:
            def query_one(self, sql, params=None):
                looked.append((sql, params))
                if "FROM rehab_staff WHERE his_account" in sql:
                    return {"staff_id": 7} if params == ("0007",) else None
                if "FROM rehab_staff WHERE staff_name" in sql:
                    return {"staff_id": 8} if params == ("王五",) else None
                if "FROM rehab_staff WHERE staff_id" in sql:
                    return {"staff_name": "赵六", "annual_leave_days": 5}
                return {"n": 0}

            def query_all(self, sql, params=None):
                return []

        monkeypatch.setattr(clinical_router, "db", FakeDB())
        client = TestClient(FastAPI())
        client.app.include_router(clinical_router.router)

        by_his = client.get("/rehab/clinical/workbench", params={
            "his_account": "0007", "staff_name": "王五",
        }).json()
        assert by_his["code"] == 20000
        assert by_his["data"]["stats"]["staff_id"] == 7
        assert "his_account" in looked[0][0]
        assert not any("WHERE staff_name=%s" in sql for sql, _ in looked)  # HIS 账号命中即不再按姓名查

        by_name = client.get("/rehab/clinical/workbench", params={"staff_name": "王五"}).json()
        assert by_name["data"]["stats"]["staff_id"] == 8

        unmatched = client.get("/rehab/clinical/workbench", params={"staff_name": "查无此人"}).json()
        assert unmatched["code"] == 20000
        assert unmatched["data"]["stats"]["staff_id"] == 0
        assert unmatched["data"]["rows"] == []


# ---------------- 评定单映射管理（store 写操作 + 审计）----------------
class _MapFakeDB:
    """支持 transaction/fetchone 的最小 DB 替身，记录 SQL 供断言。"""

    class Cur:
        def __init__(self, db):
            self.db = db
            self.lastrowid = 0

        def execute(self, sql, params=None):
            self.db.calls.append((sql, params))
            s = " ".join(sql.split())
            if "SELECT * FROM rehab_assess_mapping" in s:
                self._row = dict(self.db.mapping_row) if self.db.mapping_row else None
            elif "SELECT mapping_id FROM rehab_assess_mapping" in s:
                self._row = {"mapping_id": 7}
            elif "SELECT sheet_code, enabled FROM rehab_assess_mapping" in s:
                self._row = {"sheet_code": "neuro", "enabled": 1}
            else:
                self._row = None
            return 1

        def fetchone(self):
            return self._row

    class Tx:
        def __init__(self, cur):
            self._cur = cur

        def __enter__(self):
            return self._cur

        def __exit__(self, *a):
            return False

    def __init__(self, mapping_row=None):
        self.mapping_row = mapping_row
        self.calls = []

    def transaction(self):
        return self.Tx(self.Cur(self))


class TestAssessmentMappingManagement:
    def _store(self, mapping_row=None):
        from gylapi.api.rehab.record.store import ClinicalStore

        db = _MapFakeDB(mapping_row=mapping_row)
        return ClinicalStore(db), db

    def test_save_mapping_update_writes_audit(self):
        old = {
            "mapping_id": 7, "sheet_code": "neuro", "sheet_name": "神经康复评定单",
            "clinical_group": "神经", "icd_prefixes": "I60", "diag_keywords": "脑梗",
            "dept_keywords": "神内", "priority": 100, "enabled": 1,
        }
        store, db = self._store(mapping_row=old)
        result = store.save_mapping(7, {
            "sheet_code": "neuro", "sheet_name": "神经康复评定单", "clinical_group": "神经",
            "diag_keywords": "脑梗,偏瘫", "priority": 90, "enabled": 1,
        }, operator="刘春敏")
        assert result == {"mapping_id": 7}
        sqls = " ".join(s for s, _ in db.calls)
        assert "UPDATE rehab_assess_mapping" in sqls
        assert "INSERT INTO rehab_change_log" in sqls
        # action 走参数绑定，校验参数里含审计动作与新值
        assert "mapping_update" in [p for _, params in db.calls for p in (params or ()) if isinstance(p, str)]
        assert "脑梗,偏瘫" in [p for _, params in db.calls for p in (params or ()) if isinstance(p, str)]
        # 全部 SQL 参数化：值不拼进语句
        assert "脑梗,偏瘫" not in sqls

    def test_save_mapping_rejects_empty_code_and_duplicate(self):
        from gylapi.api.rehab.record.store import ClinicalError

        store, _ = self._store()
        with pytest.raises(ClinicalError, match="sheet_code"):
            store.save_mapping(0, {"sheet_code": ""}, operator="x")
        # sheet_code 已存在 → 拒绝新增（防覆盖已有映射）
        with pytest.raises(ClinicalError, match="已存在"):
            store.save_mapping(0, {"sheet_code": "neuro", "clinical_group": "神经"}, operator="x")

    def test_save_mapping_clips_long_fields(self):
        old = {"mapping_id": 7, "sheet_code": "neuro", "clinical_group": "神经"}
        store, db = self._store(mapping_row=old)
        # mapping_id>0 走更新分支，避免受"已存在"幂等检查拦截
        store.save_mapping(7, {
            "sheet_code": "neuro", "clinical_group": "神经",
            "icd_prefixes": "I" * 900,
        }, operator="x")
        update = [(s, p) for s, p in db.calls if "UPDATE rehab_assess_mapping" in s][0]
        # cols 顺序：sheet_code, sheet_name, clinical_group, icd_prefixes,...
        assert len(update[1][3]) == 512  # icd_prefixes 被裁到列宽上限

    def test_toggle_mapping_writes_audit(self):
        store, db = self._store()
        assert store.toggle_mapping(7, enabled=0, operator="刘春敏") == {"mapping_id": 7, "enabled": 0}
        sqls = " ".join(s for s, _ in db.calls)
        assert "UPDATE rehab_assess_mapping SET enabled" in sqls
        assert "mapping_toggle" in [p for _, params in db.calls for p in (params or ()) if isinstance(p, str)]


# ---------------- 映射管理接口：confirm 与参数校验 ----------------
class TestMappingRouterGuards:
    def _client(self, monkeypatch):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from gylapi.api.rehab.master import router as clinical_router

        app = FastAPI()
        app.include_router(clinical_router.clinical_router)
        return TestClient(app)

    def test_mapping_save_requires_confirm(self):
        body = self._client(None).post(
            "/rehab/clinical/assessment/mapping/save", json={"sheet_code": "x"}
        ).json()
        assert body["code"] == 50000
        assert "confirm" in body["res"]

    def test_mapping_toggle_requires_id(self):
        body = self._client(None).post(
            "/rehab/clinical/assessment/mapping/toggle?confirm=true"
        ).json()
        assert body["code"] == 50000
        assert "mapping_id" in body["res"]


def test_assess_session_implementation_fully_removed():
    """阶段会话表已废弃：生产代码与数据脚本不得再引用该表或 PHASE_ORDER。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "api" / "rehab"
    hits: list[str] = []
    for path in root.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if "rehab_assess_session" in text or "PHASE_ORDER" in text:
            hits.append(str(path.relative_to(root)))
    assert hits == [], f"废弃的阶段会话实现残留：{hits}"


def test_seed_demo_pairs_by_visit_no_and_uses_demo_pid() -> None:
    """演示脚本按 visit_no 精确关联患者信息，并用 DEMO 前缀 patient_id，不污染真实患者。"""
    from datetime import date

    from gylapi.api.rehab.data.seed_workbench_demo import build

    # visits 与 plans 顺序故意错位：若按 zip 位置配对，姓名会串到错误编号。
    # SPECS 最大 pidx=15，需 16 条占位。
    visits = [
        {"patient_id": "111", "visit_no": "V1", "patient_name": "甲真实", "gender": "男",
         "age": "50", "dept_code": "D1", "dept_name": "甲科室"},
        {"patient_id": "222", "visit_no": "V2", "patient_name": "乙真实", "gender": "女",
         "age": "60", "dept_code": "D2", "dept_name": "乙科室"},
    ]
    plans = [
        {"visit_no": "V2", "patient_id": "222", "his_order_id": "O2", "item_name": "项目乙"},
        {"visit_no": "V1", "patient_id": "111", "his_order_id": "O1", "item_name": "项目甲"},
    ]
    for i in range(3, 17):
        visits.append({"patient_id": str(i), "visit_no": "V" + str(i), "patient_name": "占位",
                       "gender": "男", "age": "40", "dept_code": "D", "dept_name": "科室"})
        plans.append({"visit_no": "V" + str(i), "patient_id": str(i),
                      "his_order_id": "O" + str(i), "item_name": "项目"})
    out = build(visits, plans, [1], date(2026, 12, 19))
    # build 用 SPECS（最大 pidx=15）索引 demo，构造至少 16 条占位
    by_no = {row[1]: row for row in out["visits"]}
    assert "DEMO111" == by_no["DV1"][0]
    assert "甲真实" == by_no["DV1"][2]
    assert "甲科室" == by_no["DV1"][6]
    assert "DEMO222" == by_no["DV2"][0]
    assert "乙真实" == by_no["DV2"][2]
    # 演示 patient_id 与真实住院号不同，绝不污染历史聚合
    assert all(str(row[0]).startswith("DEMO") for row in out["visits"])


# ---------------- 待办关联治疗计划名 ----------------
class TestTaskPlanName:
    def test_list_tasks_joins_plan_name(self):
        """待办列表按 source_type 关联出治疗计划名，供患者详情待办提醒展示。"""
        from gylapi.api.rehab.record.store import ClinicalStore

        seen = {}

        class FakeDB:
            def query_all(self, sql, params=None):
                seen["sql"] = sql
                seen["params"] = params
                return [{
                    "task_id": 1, "type": "assessment_initial", "source_type": "assessment",
                    "source_id": "9", "status": "todo", "plan_name": "偏瘫肢体综合训练",
                    "remark": "首次评定待完成",
                }]

        store = ClinicalStore(FakeDB())
        rows = store.list_tasks(patient_id="079672")
        sql = seen["sql"]
        # assessment 路径：assessment_id -> rehab_assessment.plan_id -> rehab_care_plan
        assert "LEFT JOIN rehab_assessment a" in sql
        assert "COALESCE(pa.item_name, pp.item_name, '') AS plan_name" in sql
        assert "LEFT JOIN rehab_care_plan pp" in sql
        # 参数化：patient_id + limit，无字符串拼接注入
        assert "079672" in seen["params"]
        assert rows[0]["plan_name"] == "偏瘫肢体综合训练"


class TestOrderVoid:
    """软作废：按单条医嘱登记，不改动历史数据，查询统一排除。"""

    def test_void_and_restore_uses_transaction_and_audit(self):
        from gylapi.api.rehab.record.store import ClinicalStore

        void_rows = {}
        execs = []

        class Cur:
            def execute(self, sql, args=None):
                execs.append((sql, args))
                if "INSERT INTO rehab_order_void" in sql:
                    void_rows[args[0]] = {
                        "void_id": 1, "his_order_id": args[0], "patient_id": args[1],
                        "visit_no": args[2], "item_code": args[3], "item_name": args[4],
                        "reason": args[5], "operator": args[6], "voided_at": args[7],
                    }
                if "DELETE FROM rehab_order_void" in sql:
                    void_rows.pop(args[0], None)

        class Tx:
            def __enter__(self): return Cur()
            def __exit__(self, *a): return False

        class FakeDB:
            def transaction(self): return Tx()
            def query_one(self, sql, params=None):
                if "FROM rehab_order_void" in sql:
                    return void_rows.get(params[0])
                if "FROM rehab_order" in sql:
                    return {"patient_id": "079672", "visit_no": "V1",
                            "item_code": "I1", "item_name": "运动训练"}
                return {}
            def query_all(self, sql, params=None): return list(void_rows.values())

        store = ClinicalStore(FakeDB())
        r = store.void_order(his_order_id="O1", reason="患者不再做", operator="admin")
        assert r["item_name"] == "运动训练" and r["reason"] == "患者不再做"
        assert any("INSERT INTO rehab_order_void" in s for s, _ in execs)
        assert any("order_void" in str(a) or "order_void" in s for s, a in execs)
        assert store.get_void("O1") is not None

        store.restore_order(his_order_id="O1", operator="admin")
        assert store.get_void("O1") is None

    def test_query_filters_exclude_voided(self):
        from gylapi.api.rehab.record.store import ClinicalStore
        seen = []

        class FakeDB:
            def query_all(self, sql, params=None):
                seen.append(sql)
                return []

        store = ClinicalStore(FakeDB())
        store.list_orders()
        store.list_plans()
        store.list_tasks()
        store.list_assessments()
        joined = "\n".join(seen)
        assert joined.count("rehab_order_void") >= 4
        assert "void_plan_filter_sql" not in joined  # 已展开为 SQL
        assert "vp.plan_id" in joined  # assessment/task 经 plan_id 关联
        # include_voided=True 时不加排除
        seen.clear()
        store.list_orders(include_voided=True)
        assert "rehab_order_void" not in seen[0]

    def test_void_filter_sql_variants(self):
        from gylapi.api.rehab.record.store import ClinicalStore
        assert ClinicalStore.void_filter_sql() == (
            "NOT EXISTS (SELECT 1 FROM rehab_order_void v WHERE v.his_order_id = his_order_id)")
        assert "t.his_order_id" in ClinicalStore.void_filter_sql("t")
        assert "a.plan_id" in ClinicalStore.void_plan_filter_sql("a.plan_id")


# ---------------- 医嘱 HIS 增量抓取（2026-12-24） ----------------
class TestOrderSyncHis:
    def test_build_order_sql_incremental_cursor(self):
        """无游标用 now()-5min 起步；有游标用严格大于。"""
        from datetime import datetime, timedelta
        from gylapi.api.rehab.record import sync_job

        sql, args = sync_job.build_order_sql("2026-12-23 12:00:00")
        assert "yb.xiugaisj > %s" in sql
        assert args == ("2026-12-23 12:00:00",)
        # 白名单固定写进 SQL
        assert "'67202'" in sql and "'51323'" in sql and "'93043'" in sql
        assert "'135264'" in sql and "'83355'" in sql
        # 未确认状态被排除
        assert "yb.yizhuzt not in (-1,0,1)" in sql

        sql2, args2 = sync_job.build_order_sql("")
        assert "yb.xiugaisj >= %s" in sql2
        start = datetime.strptime(args2[0], "%Y-%m-%d %H:%M:%S")
        assert abs((datetime.now() - timedelta(minutes=5) - start).total_seconds()) < 60

    def test_his_order_id_prefers_yizhuid(self):
        """医嘱ID（yizhuid）才是医嘱记录唯一项；医嘱项目ID 记为 item_code。"""
        row = {
            "病人住院id": "7200687", "住院号": "P00123", "病历号": "",
            "医嘱ID": "Y999001", "医嘱项目ID": "4679849", "医嘱名称": "运动疗法",
            "频次": "每日一次", "医嘱标志": "长嘱", "医嘱状态": "已执行",
            "医嘱开始执行时间": "2026-12-23 08:00:00", "修改时间": "2026-12-23 12:00:00",
        }
        n = service.normalize_order(row)
        assert n["his_order_id"] == "Y999001"
        assert n["item_code"] == "4679849"

    def test_cancelled_and_stopped_semantics(self):
        """已停止 → stopped；已撤销 → cancelled；已确认/已执行 → active。"""
        base = {"病人住院id": "1", "医嘱ID": "Y1", "医嘱标志": "长嘱", "医嘱名称": "针灸"}
        assert service.normalize_order(dict(base, 医嘱状态="已停止"))["status"] == "stopped"
        assert service.normalize_order(dict(base, 医嘱状态="已撤销"))["status"] == "cancelled"
        assert service.normalize_order(dict(base, 医嘱状态="已确认"))["status"] == "active"
        assert service.normalize_order(dict(base, 医嘱状态="已执行"))["status"] == "active"

    def test_sync_orders_cancelled_plan_and_close_tasks(self):
        """已撤销：计划置 cancelled 并关闭未完成待办；已停止：计划置 stopped 不关待办。"""
        class FakeStore:
            def __init__(self):
                self.plan_status = []
                self.closed = []

            def upsert_visit(self, **kwargs):
                return 1

            def upsert_order(self, item):
                return 1, True

            def upsert_plan(self, item, operator=None):
                self.plan_status.append(item["status"])
                return len(self.plan_status), True

            def close_open_tasks_for_plan(self, plan_id, operator=""):
                self.closed.append(plan_id)
                return 2 if plan_id == 1 else 0

        rows = [
            {"病人住院id": "1", "医嘱ID": "Y1", "医嘱标志": "长嘱", "医嘱名称": "针灸",
             "医嘱状态": "已撤销", "医嘱开始执行时间": "2026-12-20 08:00:00"},
            {"病人住院id": "1", "医嘱ID": "Y2", "医嘱标志": "长嘱", "医嘱名称": "按摩",
             "医嘱状态": "已停止", "医嘱开始执行时间": "2026-12-21 08:00:00"},
        ]
        store = FakeStore()
        stats = service.sync_orders(store, rows, operator="dev")
        assert store.plan_status == ["cancelled", "stopped"]
        assert store.closed == [1]
        assert stats["tasks_closed"] == 2

    class _FakeRedis:
        """只实现同步锁用到的 SET NX EX / EVAL 的假 Redis。"""

        def __init__(self) -> None:
            self.values: dict[str, str] = {}
            self.ops: list[tuple[str, str]] = []

        def set(self, key, value, nx=False, ex=None):
            self.ops.append(("set", key))
            if nx and key in self.values:
                return None
            self.values[key] = value
            return True

        def eval(self, script, numkeys, key, token):
            self.ops.append(("eval", key))
            if self.values.get(key) == token:
                del self.values[key]
                return 1
            return 0

    def test_sync_from_his_uses_redis_global_lock(self, monkeypatch):
        """同一时间只允许一个同步任务：锁被占用时直接拒绝，完成后释放。"""
        from gylapi.api.rehab.record import sync_job

        fake_redis = self._FakeRedis()
        monkeypatch.setattr(sync_job, "redis_client", type("R", (), {"raw": fake_redis})())
        monkeypatch.setattr(sync_job, "db", object())
        monkeypatch.setattr(sync_job, "ClinicalStore", lambda db: type("S", (), {
            "get_sync_state": lambda self, key: "",
            "set_sync_state": lambda self, key, value: None,
            "mark_overdue_tasks": lambda self: 0,
        })())
        monkeypatch.setattr(sync_job, "fetch_his_orders", lambda cursor: ([], ""))

        # 第一次占用锁并执行
        stats = sync_job.sync_from_his(operator="dev")
        assert stats["rows"] == 0
        assert fake_redis.values == {}  # 执行完已释放
        assert ("set", sync_job.SYNC_LOCK_KEY) in fake_redis.ops
        assert ("eval", sync_job.SYNC_LOCK_KEY) in fake_redis.ops

        # 锁被别的任务占用时，新任务被拒绝且不访问 HIS
        fake_redis.values[sync_job.SYNC_LOCK_KEY] = "other-task"
        called = []
        monkeypatch.setattr(sync_job, "fetch_his_orders", lambda cursor: called.append(cursor) or ([], ""))
        import pytest as _pytest
        with _pytest.raises(sync_job.SyncAlreadyRunning):
            sync_job.sync_from_his(operator="dev")
        assert called == []

    def test_sync_from_his_cursor_advances_after_success(self, monkeypatch):
        """入库成功后游标推进到本批最大 xiugaisj；失败不推进。"""
        from gylapi.api.rehab.record import sync_job

        monkeypatch.setattr(sync_job, "redis_client", type("R", (), {"raw": self._FakeRedis()})())
        state = {"rehab_order_update_time": "2026-12-23 11:00:00"}
        set_calls = []

        class FakeStore:
            def get_sync_state(self, key):
                return state.get(key, "")

            def set_sync_state(self, key, value):
                set_calls.append((key, value))
                state[key] = value

        class FakeForm:
            pass

        monkeypatch.setattr(sync_job, "db", object())
        monkeypatch.setattr(
            sync_job, "ClinicalStore", lambda db: FakeStore()
        )
        rows = [
            {"病人住院id": "1", "医嘱ID": "Y1", "医嘱名称": "针灸", "医嘱状态": "已执行",
             "修改时间": "2026-12-23 12:00:00"},
            {"病人住院id": "2", "医嘱ID": "Y2", "医嘱名称": "按摩", "医嘱状态": "已执行",
             "修改时间": "2026-12-23 12:05:00"},
        ]
        monkeypatch.setattr(sync_job, "fetch_his_orders", lambda cursor: (rows, "2026-12-23 12:05:00"))
        monkeypatch.setattr(sync_job, "run_sync", lambda rows, operator, cursor: {"rows": 2})
        stats = sync_job.sync_from_his(operator="dev")
        assert set_calls == [(sync_job.SYNC_KEY, "2026-12-23 12:05:00")]
        assert stats["cursor"] == "2026-12-23 12:05:00"

        # 失败不推进游标
        set_calls.clear()
        monkeypatch.setattr(sync_job, "fetch_his_orders", lambda cursor: (rows, "2026-12-23 12:06:00"))

        def boom(rows, operator, cursor):
            raise RuntimeError("入库失败")

        monkeypatch.setattr(sync_job, "run_sync", boom)
        import pytest as _pytest
        with _pytest.raises(RuntimeError):
            sync_job.sync_from_his(operator="dev")
        assert set_calls == []

    def test_sync_route_rejects_manual_rows(self, monkeypatch):
        """手动同步接口只允许调 HIS 抓取，不接受前端 rows。"""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from gylapi.api.body import BodyCaptureMiddleware
        from gylapi.api.rehab.record import router as record_router

        app = FastAPI()
        app.add_middleware(BodyCaptureMiddleware)
        app.include_router(record_router.router)
        called = []
        monkeypatch.setattr(
            "gylapi.api.rehab.record.sync_job.sync_from_his",
            lambda operator=None: called.append(operator) or {"rows": 0},
        )
        resp = TestClient(app).post(
            "/rehab/clinical/orders/sync?confirm=true",
            json={"rows": [{"visit_no": "1"}]},
        )
        body = resp.json()
        assert body["code"] == 50000
        assert "只能从 HIS 抓取" in body["res"]
        assert called == []

        # 手动接口必须走 HIS 抓取，不带 rows 时允许调用
        ok = TestClient(app).post(
            "/rehab/clinical/orders/sync?confirm=true", json={}
        ).json()
        assert ok["code"] == 20000
        # 未传操作人时不再固定兜底人名，统一记为「系统」
        assert called and called[0] == "系统"


class TestStoreHardening:
    """2026-12-25 后端加固：累计次数不被同步清零、逾期含 doing、
    撤销关闭分配待办、游标只进不退、列表 limit 上限。"""

    def test_upsert_plan_update_does_not_reset_done_counts(self):
        """HIS 同步不带 done_sessions/done_days，UPDATE 不得把累计次数写成 0。"""
        from gylapi.api.rehab.record.store import ClinicalStore

        calls: list[tuple[str, tuple]] = []

        class _Cur:
            def execute(self, sql, params=None):
                calls.append((sql, params or ()))

            def fetchone(self):
                return {"plan_id": 7}

            def lastrowid(self):
                return 7

        class _Tx:
            def __enter__(self):
                return _Cur()

            def __exit__(self, *a):
                return False

        class _DB:
            def transaction(self):
                return _Tx()

        store = ClinicalStore(_DB())
        store.upsert_plan({"his_order_id": "H1", "status": "stopped", "end_at": "2026-12-25 10:00:00"}, operator="dev")
        updates = [(sql, args) for sql, args in calls if sql.startswith("UPDATE rehab_care_plan")]
        assert len(updates) == 1
        sql, args = updates[0]
        assert "done_sessions" not in sql and "done_days" not in sql
        assert args[:2] == ("2026-12-25 10:00:00", "stopped")

        # 显式带累计次数（人工/分析场景）时才覆盖
        calls.clear()
        store.upsert_plan({"his_order_id": "H1", "status": "active",
                           "done_sessions": 3, "done_days": 2}, operator="dev")
        sql, args = [(s, a) for s, a in calls if s.startswith("UPDATE rehab_care_plan")][0]
        assert "done_sessions=%s" in sql
        assert args[2:] == (3, 2, 7)

    def test_mark_overdue_tasks_covers_doing(self):
        from gylapi.api.rehab.record.store import ClinicalStore

        seen = {}

        class _Cur:
            rowcount = 2

            def execute(self, sql, params=None):
                seen["sql"] = sql
                seen["params"] = params

        class _Tx:
            def __enter__(self):
                return _Cur()

            def __exit__(self, *a):
                return False

        class _DB:
            def transaction(self):
                return _Tx()

        n = ClinicalStore(_DB()).mark_overdue_tasks()
        assert n == 2
        assert "status IN ('todo','doing')" in seen["sql"]

    def test_close_open_tasks_for_plan_also_closes_assignment_tasks(self):
        """撤销/停止医嘱时，管理员手动分配生成的「待治疗/待评定」提醒也要关。"""
        from gylapi.api.rehab.record.store import ClinicalStore

        sqls: list[tuple[str, tuple]] = []

        class _Cur:
            def __init__(self):
                self._rows = [{"assign_id": 11}, {"assign_id": 12}]
                self.rowcount = 0

            def execute(self, sql, params=None):
                sqls.append((sql, params or ()))
                self.rowcount = 1 if "rehab_task" in sql else 0

            def fetchall(self):
                return self._rows

        class _Tx:
            def __enter__(self):
                return _Cur()

            def __exit__(self, *a):
                return False

        class _DB:
            def transaction(self):
                return _Tx()

        closed = ClinicalStore(_DB()).close_open_tasks_for_plan(7, operator="dev")
        assert closed == 2
        task_updates = [s for s, _ in sqls if s.startswith("UPDATE rehab_task")]
        assert len(task_updates) == 2
        assert "source_type='plan'" in task_updates[0]
        assert "source_type='assignment'" in task_updates[1]
        assign_select = [a for s, a in sqls if s.startswith("SELECT assign_id FROM rehab_assignment")]
        assert assign_select == [(7,)]

    def test_set_sync_state_only_moves_forward(self):
        from gylapi.api.rehab.record.store import ClinicalStore

        captured: list[tuple[str, tuple]] = []

        class _DB:
            def execute(self, sql, params=None):
                captured.append((sql, params or ()))

        store = ClinicalStore(_DB())
        captured.clear()
        store.set_sync_state("rehab_order_update_time", "2026-12-25 10:00:00")
        sql, params = captured[0]
        assert "IF(VALUES(`last_value`) > `last_value`" in sql
        assert params == ("rehab_order_update_time", "2026-12-25 10:00:00")

        # 空游标不写
        store.set_sync_state("rehab_order_update_time", "   ")
        assert len(captured) == 1

    def test_router_clamps_limit(self):
        from gylapi.api.rehab.record.router import _limit
        assert _limit({}, 200) == 200
        assert _limit({"limit": "999999"}, 500) == 1000
        assert _limit({"limit": 0}, 500) == 500
        assert _limit({"limit": "abc"}, 500) == 500


# ---------------- 待分配计划手动分配 + 下次治疗时间（2026-12-24） ----------------
class TestPlanAssignAndNextTreat:
    def test_unassigned_query_only_active_and_not_assigned(self):
        """待分配计划：只取 active 且未被 rehab_assignment 引用的计划。"""
        from gylapi.api.rehab.record.store import ClinicalStore

        captured = {}

        class FakeDB:
            def query_all(self, sql, params=None):
                captured["sql"] = sql
                return []

        ClinicalStore(FakeDB()).list_unassigned_plans()
        sql = captured["sql"]
        assert "p.status = 'active'" in sql
        assert "NOT EXISTS (SELECT 1 FROM rehab_assignment" in sql

    def test_assign_plan_role_must_match_staff(self, monkeypatch):
        """岗位必须与人员岗位一致；计划需 active。"""
        from gylapi.api.rehab.record import service as svc
        from gylapi.api.rehab.record.service import assign_plan

        store = _FakeAssignStore()
        store.plan = {"plan_id": 1, "status": "active", "patient_id": "P1", "visit_no": "V1"}
        monkeypatch.setattr(
            "gylapi.api.rehab.schedule.store.RehabStore",
            lambda db: _FakeStaffStore({"staff_id": 5, "role": "therapist", "staff_name": "张治疗"}),
        )
        with pytest.raises(svc.ClinicalError, match="岗位不一致"):
            assign_plan(store, plan_id=1, staff_id=5, role="assessor",
                        assign_date="2026-12-24", slot="AM", operator="管理员")
        store.plan = None
        with pytest.raises(svc.ClinicalError, match="治疗计划不存在"):
            assign_plan(store, plan_id=9, staff_id=5, role="therapist",
                        assign_date="2026-12-24", slot="AM", operator="管理员")
        store.plan = {"plan_id": 1, "status": "stopped", "patient_id": "P1", "visit_no": "V1"}
        with pytest.raises(svc.ClinicalError, match="只有 active 计划可分配"):
            assign_plan(store, plan_id=1, staff_id=5, role="therapist",
                        assign_date="2026-12-24", slot="AM", operator="管理员")

    def test_assign_plan_success_and_assessor_triggers_assessment(self, monkeypatch):
        from gylapi.api.rehab.record import service as svc
        from gylapi.api.rehab.record.service import assign_plan

        store = _FakeAssignStore()
        store.plan = {"plan_id": 1, "status": "active", "patient_id": "P1", "visit_no": "V1"}
        monkeypatch.setattr(
            "gylapi.api.rehab.schedule.store.RehabStore",
            lambda db: _FakeStaffStore({"staff_id": 5, "role": "assessor", "staff_name": "李评估"}),
        )
        built = []
        monkeypatch.setattr(svc, "build_assessment_plan",
                            lambda *a, **k: built.append((a, k)) or [7])
        res = assign_plan(store, plan_id=1, staff_id=5, role="assessor",
                          assign_date="2026-12-24", slot="AM", operator="管理员",
                          with_assessment=True)
        assert res["assign_id"] == 11 and res["role"] == "assessor"
        assert res["assessment_ids"] == [7]
        assert store.last_item["source"] == "manual"
        assert store.last_item["role"] == "assessor"
        # 分配后自动建待办提醒被分配人（评估师 -> 首次评定待办）
        assert res["task_id"] == 21
        assert store.last_task["type"] == "assessment_initial"
        assert store.last_task["source_type"] == "assignment"
        assert store.last_task["source_id"] == "11"
        assert store.last_task["assignee"] == "李评估"

    def test_set_plan_next_treat_and_invalid_value(self, monkeypatch):
        from gylapi.api.rehab.record.store import ClinicalStore, ClinicalError, _parse_dt_strict

        assert _parse_dt_strict("2026-12-25 09:30") == "2026-12-25 09:30:00"
        assert _parse_dt_strict("2026-12-25 09:30:00") == "2026-12-25 09:30:00"
        assert _parse_dt_strict("2026-12-25") == "2026-12-25 00:00:00"
        with pytest.raises(ClinicalError):
            _parse_dt_strict("not-a-date")

        class FakeCur:
            rowcount = 1
            lastrowid = 1

            def __init__(self):
                self.sql = ""
                self.params = None

            def execute(self, sql, params=None):
                self.sql = sql
                self.params = params

            def fetchone(self):
                return None

        class FakeTx:
            def __init__(self):
                self.cur = FakeCur()

            def __enter__(self):
                return self.cur

            def __exit__(self, *a):
                return False

        class FakeDB:
            def __init__(self):
                self.execs = []

            def transaction(self):
                return FakeTx()

            def execute(self, sql, params=None):
                self.execs.append((sql, params))

            def query_one(self, sql, params=None):
                if "ALTER TABLE" in sql:
                    raise Exception("already exists")
                if "FROM rehab_care_plan" in sql:
                    return {"plan_id": 1, "status": "active", "next_treat_at": None}
                return None

            def query_all(self, sql, params=None):
                return []

        db = FakeDB()
        store = ClinicalStore(db)
        monkeypatch.setattr(store, "_log", lambda *a, **k: None)
        res = store.set_plan_next_treat(1, "2026-12-25 09:30", operator="张治疗")
        assert res is not None


class _FakeAssignStore:
    def __init__(self):
        self.plan = None
        self.last_item = None
        self.last_task = None
        self._db = object()

    def get_plan(self, plan_id):
        return self.plan

    def upsert_assignment(self, item, *, operator):
        self.last_item = item
        return 11

    def add_task(self, item, *, operator="system"):
        self.last_task = item
        return 21


class _FakeStaffStore:
    def __init__(self, staff):
        self._staff = staff

    def get_staff(self, staff_id):
        return self._staff


def test_set_plan_next_treat_creates_and_updates_task(monkeypatch):
    """设置下次治疗时间 → 幂等生成 next_treat 待办（due_at=约定时间）；清空 → 取消待办。"""
    from gylapi.api.rehab.record.store import ClinicalStore

    rows = {"existing_task": None}
    executed = []

    class FakeCur:
        rowcount = 1

        def __init__(self):
            self._row = None

        def execute(self, sql, params=None):
            executed.append((sql, params))
            if "SELECT task_id FROM rehab_task" in sql:
                self._row = rows["existing_task"]
            elif "INSERT INTO rehab_task" in sql:
                rows["existing_task"] = {"task_id": 99}
            self.lastrowid = 99

        def fetchone(self):
            return self._row

    class FakeTx:
        def __enter__(self):
            return FakeCur()

        def __exit__(self, *a):
            return False

    class FakeDB:
        def transaction(self):
            return FakeTx()

        def query_one(self, sql, params=None):
            if "FROM rehab_assignment a" in sql:
                return {"staff_name": "张治疗"}
            if "rehab_care_plan" in sql and "SELECT *" in sql:
                return {"plan_id": 1, "patient_id": "P1", "visit_no": "V1",
                        "item_name": "针灸", "next_treat_at": None, "status": "active"}
            return None

        def query_all(self, sql, params=None):
            return []

    store = ClinicalStore(FakeDB())
    monkeypatch.setattr(store, "_log", lambda *a, **k: None)
    store.set_plan_next_treat(1, "2026-12-25 09:30", operator="张治疗")
    insert = [s for s, _ in executed if "INSERT INTO rehab_task" in s]
    assert insert, "应生成 next_treat 待办"
    args = [p for s, p in executed if "INSERT INTO rehab_task" in s][0]
    assert args[4] == "2026-12-25 09:30:00"   # due_at 即约定时间
    assert args[0] == "1"                     # source_id = plan_id

    # 清空下次治疗时间 → 取消待办
    executed.clear()
    store.set_plan_next_treat(1, "", operator="张治疗")
    cancel = [s for s, _ in executed if "status='cancelled'" in s]
    assert cancel


def test_list_assignments_supports_date_range():
    """分配列表支持 date_from/date_to 查询多天（含两端）；单日仍用 assign_date。"""
    from gylapi.api.rehab.record.store import ClinicalStore

    captured = {}

    class FakeDB:
        def query_all(self, sql, params=None):
            captured["sql"], captured["params"] = sql, params
            return []

    store = ClinicalStore(FakeDB())
    store.list_assignments(date_from="2026-12-20", date_to="2026-12-24")
    assert "a.assign_date >= %s" in captured["sql"]
    assert "a.assign_date <= %s" in captured["sql"]
    assert captured["params"][:2] == ("2026-12-20", "2026-12-24")

    store.list_assignments(assign_date="2026-12-24")
    assert "a.assign_date = %s" in captured["sql"]
    assert captured["params"][0] == "2026-12-24"


def test_duty_staff_only_admin_duty_and_role_filter():
    """当班人员查询：只算行政班/值班（不含调休/年假），可按岗位过滤。"""
    from gylapi.api.rehab.schedule.store import RehabStore

    captured = {}

    class FakeDB:
        def query_all(self, sql, params=None):
            captured["sql"], captured["params"] = sql, params
            return []

    RehabStore(FakeDB()).duty_staff("2026-12-24", "AM", role="therapist")
    sql, params = captured["sql"], captured["params"]
    assert "r.slot_type IN ('admin','duty')" in sql
    assert "s.role = %s" in sql
    assert "comp_leave" not in sql and "annual_leave" not in sql
    assert tuple(params) == ("2026-12-24", "AM", "therapist")
    # 非法时段拒绝
    with pytest.raises(ValueError):
        RehabStore(FakeDB()).duty_staff("2026-12-24", "XX")


def test_duty_staff_assessor_returns_all_active_assessors():
    """评估师排班表无 assessor 行：分配评估师时返回全部在册评估师（不按排班过滤）。"""
    from gylapi.api.rehab.schedule.store import RehabStore

    captured = {}

    class FakeDB:
        def query_all(self, sql, params=None):
            captured["sql"], captured["params"] = sql, params
            return []

    RehabStore(FakeDB()).duty_staff("2026-12-25", "AM", role="assessor")
    sql, params = captured["sql"], captured["params"]
    assert "FROM rehab_staff s" in sql and "rehab_schedule" not in sql
    assert "s.role = %s" in sql
    assert tuple(params) == ("assessor",)


def test_assessment_pick_task_assignee_is_assigned_assessor():
    """待选模板/待复核待办的责任人应是被分配的评估师，而不是分配操作人。"""
    from unittest.mock import MagicMock, patch

    from gylapi.api.rehab.record import service as svc

    tasks = []
    store = MagicMock()
    store.get_plan.return_value = {
        "plan_id": 174, "is_first": 1, "diagnosis": "未知诊断", "dept_name": "未知科室",
        "special_type": "", "visit_no": "7309116", "patient_id": "127351",
        "item_name": "腰部疾病推拿",
    }
    store.list_mappings.return_value = []
    store.create_assessment.return_value = 87
    store.add_task.side_effect = lambda item, operator=None: tasks.append(item) or 21
    with patch.object(svc.rules, "match_general_template", return_value={
        "sheet_code": "", "need_pick": True, "need_review": 0,
        "clinical_group": "", "reason": "unresolved",
    }):
        svc.build_assessment_plan(
            store, 174, operator="刘春敏", is_new=True, done_days=0, assignee="付漫漫",
        )
    assert tasks and tasks[0]["type"] == "template_pick"
    assert tasks[0]["assignee"] == "付漫漫"


def test_list_tasks_supports_open_status_and_date_range():
    """工单待办列表：status='open' = 未完成；date_from/date_to 按 due_at 过滤。"""
    from gylapi.api.rehab.record.store import ClinicalStore

    captured = {}

    class FakeDB:
        def query_all(self, sql, params=None):
            captured["sql"], captured["params"] = sql, params
            return []

    store = ClinicalStore(FakeDB())
    store.list_tasks(status="open", date_from="2026-12-20", date_to="2026-12-26")
    sql, params = captured["sql"], captured["params"]
    assert "t.status IN ('todo','doing','overdue')" in sql
    assert "t.due_at >= %s" in sql
    assert "DATE_ADD(%s, INTERVAL 1 DAY)" in sql
    assert params[:2] == ("2026-12-20 00:00:00", "2026-12-26")

    # 具体状态仍按等值过滤
    store.list_tasks(status="done")
    assert "t.status = %s" in captured["sql"]
    assert captured["params"][0] == "done"


def test_workbench_and_tasks_expose_visit_seq():
    """手机工单患者详情展示住院次数：两处取数都必须带出 rehab_visit.visit_seq。"""
    from gylapi.api.rehab.record.store import ClinicalStore

    captured = []

    class FakeDB:
        def query_all(self, sql, params=None):
            captured.append(sql)
            return []

    store = ClinicalStore(FakeDB())
    store.list_tasks(assignee="测试")
    store.workbench_treatment(staff_id=1, start_date="2026-12-01", end_date="2026-12-31")
    assert len(captured) >= 2
    assert "v.visit_seq" in captured[0]
    assert "v.visit_seq" in captured[1]

