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

    def test_mid_trigger(self):
        assert not rules.mid_due(3)
        assert rules.mid_due(4)  # MID_ASSESS_DAYS 默认 4

    def test_cycle_rule(self):
        assert rules.should_build_cycle("long")
        assert not rules.should_build_cycle("temp")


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
                if "FROM rehab_assignment" in sql:
                    return [{
                        "assign_id": 9, "assign_date": "2026-12-19", "slot": "AM",
                        "patient_id": "079672", "visit_no": "V1", "plan_id": 4,
                        "role": "therapist", "source": "auto", "start_status": "已执行",
                        "item_name": "关节松动训练", "his_order_id": "O1", "plan_status": "active",
                        "patient_name": "赵雷", "dept_name": "神经内科三病区",
                        "ward_name": "神经康复病区", "bed_no": "12", "gender": "男", "age": "59岁",
                    }]
                if "FROM rehab_treatment_log" in sql:
                    return [{"visit_no": "V1", "his_order_id": "O1", "treat_date": "2026-12-19",
                             "form_record_id": 77, "source": "manual"}]
                if "FROM rehab_assessment" in sql:
                    return [{"visit_no": "V1"}]
                return []

        monkeypatch.setattr(clinical_router, "db", FakeDB())
        app = FastAPI()
        app.include_router(clinical_router.router)
        resp = TestClient(app).get("/rehab/clinical/workbench", params={"staff_id": 5, "date": "2026-12-19"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["code"] == 20000
        data = body["data"]
        assert data["stats"] == {
            "staff_name": "张三", "todo": 3, "swap_pending": 2,
            "annual_leave_days": 4.0, "comp_leave_days": 2.5,
        }
        row = data["rows"][0]
        assert row["treated"] is True       # start_status=已执行
        assert row["treat_record"] is True  # 有 form_record_id
        assert row["assess_done"] is True   # 有已提交评定单
        # 待办列表所需患者身份信息随分配带出（姓名/科室/病区/床号）。
        assert (row["patient_name"], row["dept_name"], row["ward_name"], row["bed_no"]) == (
            "赵雷", "神经内科三病区", "神经康复病区", "12")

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
        store.list_treatment_logs()
        store.list_tasks()
        store.list_assessments()
        joined = "\n".join(seen)
        assert joined.count("rehab_order_void") >= 5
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
