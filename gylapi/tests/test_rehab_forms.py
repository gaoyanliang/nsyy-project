"""康复电子文书：模板 schema、docx 草稿转换、路由注册与 DB 规范。"""

from __future__ import annotations

import copy
import inspect
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from gylapi.main import create_app
from gylapi.tests.test_contracts import iter_public_routes


def _paths() -> set[str]:
    return {path for path, _ in iter_public_routes(create_app())}


def _insert_param(sql: str, params: tuple, column: str):
    """按列名取 INSERT 参数，避免表加列后固定下标断言错位。"""
    m = re.search(r"INSERT INTO \w+ \(([^)]+)\)", sql)
    assert m, sql
    columns = [c.strip().strip("`") for c in m.group(1).split(",")]
    return params[columns.index(column)]


def test_flag_default_off_has_no_form_routes() -> None:
    paths = _paths()
    assert not any(path.startswith("/rehab/forms/") for path in paths)


def test_routes_registered_with_rehab_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GYL_FEATURE_REHAB", "true")
    paths = _paths()
    assert "/rehab/forms/bootstrap" in paths
    assert "/rehab/forms/template/save" in paths
    assert "/rehab/forms/template/copy" in paths
    assert "/rehab/forms/template/update" in paths
    assert "/rehab/forms/record/save" in paths
    assert "/rehab/forms/preset/pref" in paths
    assert "/rehab/forms/record/sign" not in paths
    assert "/rehab/clinical/sign/patient" not in paths
    assert "/rehab/forms/patient-history" in paths


def test_form_routes_are_directly_matchable(monkeypatch: pytest.MonkeyPatch) -> None:
    """嵌套 include_router 在 FastAPI 下只出现在快照、实际匹配不到，需直接注册。"""
    monkeypatch.setenv("GYL_FEATURE_REHAB", "true")
    client = TestClient(create_app())
    resp = client.get("/rehab/forms/bootstrap", params={"operator": "刘春敏"})
    assert resp.status_code == 200
    assert resp.json().get("error", {}).get("code") != "not_found"


def test_routes_are_sync() -> None:
    # 主数据页与记录页各持有一部分原 /rehab/forms 端点，URL 保持不变。
    from gylapi.api.rehab.master import router as master_form_router
    from gylapi.api.rehab.record import router as record_form_router

    for name in ("bootstrap", "save_template", "update_template", "publish_template", "import_docx",
                 "import_log", "save_log_structure"):
        assert not inspect.iscoroutinefunction(getattr(master_form_router, name)), name
    for name in ("save_record", "submit_record", "get_preset_pref", "save_preset_pref"):
        assert not inspect.iscoroutinefunction(getattr(record_form_router, name)), name


def test_no_module_level_mutable_state() -> None:
    from gylapi.api.rehab.master import converter, router, schema, store

    for module in (converter, router, schema, store):
        mutable = {
            name for name, value in vars(module).items()
            if isinstance(value, (dict, set, list)) and not name.startswith("__")
        }
        assert not mutable, f"{module.__name__}: {mutable}"
        assert not {"lru_cache", "threading", "Lock"} & set(vars(module))


def test_sql_has_no_business_value_fstring() -> None:
    from gylapi.api.rehab.master import store

    src = inspect.getsource(store)
    sql_lines = [
        line for line in src.splitlines()
        if re.search(r"\b(SELECT|INSERT|UPDATE|DELETE)\b", line)
    ]
    for line in sql_lines:
        assert not re.search(r"\{(patient_id|operator|values|template_id|session_id)\}", line), line


def test_rehab_large_html_uses_etag_negotiation() -> None:
    """康复文书大页未变化时返回 304，避免重复传输数百 KB 内联脚本。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from gylapi.health import router

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    first = client.get("/rehab-clinical-admin")
    assert first.status_code == 200
    etag = first.headers.get("ETag")
    assert etag and first.headers.get("Cache-Control") == "no-cache"
    second = client.get("/rehab-clinical-admin", headers={"If-None-Match": etag})
    assert second.status_code == 304
    assert second.content == b""
    assert second.headers.get("ETag") == etag


def test_form_board_served_from_same_origin() -> None:
    from fastapi import FastAPI
    from gylapi.health import router

    app = FastAPI()
    app.include_router(router)
    resp = TestClient(app).get("/rehab-forms-board")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "/rehab/forms/bootstrap" in resp.text


def test_rehab_pager_tool_injected_on_all_pages() -> None:
    """统一分页工具脚本与样式注入到全部康复主页面；网页15/手机10。"""
    from fastapi import FastAPI
    from gylapi.health import router

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    # JS 路由可用
    js = client.get("/rehab-pager.js")
    assert js.status_code == 200
    assert "RehabPager" in js.text
    assert "w <= 640 ? 10 : 15" in js.text
    assert "上一页" in js.text and "下一页" in js.text
    # 服务端分页控件：每页数量 / 跳页 / 上下页
    assert "serverPager" in js.text and "data-rps-size" in js.text and "data-rps-jump" in js.text
    # 全部康复页面注入脚本标签与样式（含自定义弹框组件）
    for path in ("/rehab-board", "/rehab-forms-board", "/rehab-patient-history",
                 "/rehab-clinical-admin", "/rehab-clinical-workbench", "/rehab-comparison"):
        text = client.get(path).text
        assert '<script src="/rehab-pager.js"></script>' in text, path
        assert 'id="rehab-pager-css"' in text, path
        assert '<script src="/rehab-dialog.js"></script>' in text, path
    dialog_js = client.get("/rehab-dialog.js")
    assert dialog_js.status_code == 200
    assert "uiConfirm" in dialog_js.text and "uiAlert" in dialog_js.text and "uiPrompt" in dialog_js.text


def test_server_pager_wired_on_history_and_master() -> None:
    """历史患者列表与主数据维护两处服务端分页统一到 RehabPager.serverPager。"""
    from gylapi.health import _load_rehab_html

    forms = _load_rehab_html("rehab-forms.html")
    assert forms is not None
    # 两处均用统一服务端分页控件，可调整每页数量 / 跳页
    assert "RehabPager.serverPager" in forms
    assert "data-rps-size" not in forms  # 生成逻辑在 rehab-pager.js，页面只传配置
    assert "onSize:n=>{PH_SIZE=n" in forms
    assert "onSize:n=>{_mSize=n" in forms
    assert 'id="mPager"' in forms and 'id="ph-pager"' in forms
    assert "_phServerPager" in forms and "_mServerPager" in forms
    # 旧的固定分页按钮已移除
    assert 'id="mPrev"' not in forms and 'id="mNext"' not in forms


def test_rehab_workbench_page_structure() -> None:
    """康复工单：问候横幅 + 4 统计卡 + 单日单列表（评定+治疗合并）+ 过滤 + 前后天。"""
    from gylapi.health import _load_rehab_html

    html = _load_rehab_html("rehab-clinical-workbench.html")
    assert html is not None
    # 问候横幅与人员选择
    assert 'id="hero-hi"' in html and 'id="wbStaff"' in html
    # 4 个统计卡：待办事项/调班申请/年假剩余/调休剩余
    assert 'id="sv-todo"' in html and 'id="sv-swap"' in html
    assert 'id="sv-annual"' in html and 'id="sv-comp"' in html
    # 聚合接口 + 评定待办接口：合并成一张列表，end_date 覆盖后一天翻页
    assert "api('/workbench'" in html and "days:4" in html
    assert "end_date:dateOffset(base,1)" in html
    assert "api('/tasks'" in html
    assert "r.date===base" in html
    assert 'id="wbDays"' in html
    # 四维过滤：类型/状态/日期/关键词
    for fid in ("fKind", "fStatus", "wbDate", "fKey"):
        assert f'id="{fid}"' in html
    assert "function filteredRows(){" in html
    # 前后天 / 今天 便捷按钮
    for fid in ("wbPrevDay", "wbNextDay", "wbToday"):
        assert f'id="{fid}"' in html
    assert "function gotoDate(" in html
    # 类型徽标区分治疗/评定，状态列 + 治疗记录/评估单列
    assert "kind-tag tx" in html and "kind-tag as" in html
    assert "治疗记录/评估单" in html
    # 单日单列表 + 统一分页；旧的视图 Tab 与按天分组折叠已移除
    assert "wb-day-pager" in html
    assert "day-group" not in html and "day-head" not in html
    assert "role-tab" not in html
    assert 'id="viewTx"' not in html and 'id="viewAs"' not in html
    # 辅助操作只保留人工选模板；新增执行记录已下线（治疗事实走治疗记录单）
    assert 'id="as_pickList"' in html
    assert 'id="tx_btnAddExec"' not in html and 'execution/add' not in html


def test_fill_panel_uses_fixed_demo_patient() -> None:
    """在线填单简化：固定演示患者卡 + 自动建会话；用户只需选单据填写。"""
    from gylapi.health import _load_rehab_html

    html = _load_rehab_html("rehab-forms.html")
    assert html is not None
    # 固定演示患者信息卡（赵雷 / 079672）
    assert 'class="demo-patient"' in html
    assert '赵雷' in html and '079672' in html and '演示患者' in html
    assert 'id="demo-session-status"' in html
    # 手动患者输入移除：patient-id 变隐藏字段兼容历史查询逻辑
    assert 'type="hidden" id="patient-id" value="079672"' in html
    assert 'id="btn-session"' not in html
    # 自动建会话并保存提交
    assert "async function ensureDemoSession(){" in html
    assert "name==='fill'&&!_demoSessionReady" in html
    # 单据选择 + 保存即可签名：去掉独立提交/签名按钮，签名在编辑态签名字段行完成
    assert 'id="fill-template"' in html and 'id="btn-fill-save"' in html
    assert 'id="btn-fill-submit"' not in html
    assert 'id="btn-fill-sign"' not in html and 'id="btn-fill-revoke-sign"' not in html
    assert 'data-sign-do=' in html and 'data-sign-revoke=' in html


def test_record_status_merged_and_inline_sign_in_fill() -> None:
    """状态文案合并为已保存/已签名；在线填单同样在签名字段行内联签名。"""
    from gylapi.health import _load_rehab_html

    html = _load_rehab_html("rehab-forms.html")
    assert html is not None
    assert "RECORD_ST={submitted:'已保存',draft:'已保存',signed:'已签名'}" in html
    assert "async function refreshFillSignContext()" in html
    assert "$('fill-canvas').addEventListener('click',handleSignAction)" in html
    assert "async function fillSubmit()" not in html
    assert "'/rehab/forms/record/submit'" not in html
    # 未保存的新单据也出签名按钮；先确认再保存且保持编辑态，避免弹框期间文书被切回预览
    assert "record_id:'',field:findSignField(state.fillTemplate),rowSigns:{}" in html
    assert "if(!await askConfirm('确定对该单据进行医生电子签名" in html
    assert "if(inFill)await fillSave();else savedItem=await phEditSave({keepEdit:true});" in html
    assert html.index("askConfirm('确定对该单据进行医生电子签名") < html.index("phEditSave({keepEdit:true})")
    assert "const keepEdit=!!(opts&&opts.keepEdit);" in html
    assert "if(!keepEdit){\n      const savedIdx=_phEditIndex;exitPhRecordEdit();" in html
    assert "未获取到云签账号，无法签名或撤销" in html
    # 签名身份取 OA sessionStorage 当前登录人，随签名/撤销请求一起提交
    assert "user_id:su,user_name:state.operator||''" in html
    assert html.count("user_id:su,user_name:state.operator||''") == 2
    assert "catch(e){throw e;}" in html
    # 签名状态查询失败必须显式报错；刷新串行化并丢弃过期响应
    assert "签名状态加载失败，请刷新后重试" in html
    assert "let _signRefreshSeq=0;" in html
    assert "if(seq!==_signRefreshSeq)return;" in html
    assert "在线填单/新建单据首次签名时按钮上的 record_id 为空" in html
    # 左侧患者信息栏吸附跟随滚动，避让 OA 固定顶栏
    assert ".fill-side{position:sticky;top:var(--rehab-sticky-top,10px)" in html


def test_patient_detail_single_column_three_level_tree() -> None:
    """患者详情：单栏布局；医嘱→计划→明细三层级树；文书单据下移；评估对比内嵌为独立块。"""
    from gylapi.health import _load_rehab_html

    html = _load_rehab_html("rehab-forms.html")
    assert html is not None
    # 单栏：去掉左右分栏容器
    assert "ph-left" not in html and "ph-right" not in html
    # 住院就诊与治疗医嘱合并为单一 details，承载三层级树，计划/明细不再作为独立折叠模块
    assert 'data-ph-key="visits"' in html
    assert 'data-ph-key="plans"' not in html
    assert 'data-ph-key="treatments"' not in html
    assert 'id="ph-plans"' not in html and 'id="ph-treatments"' not in html
    # 三层级渲染函数与展开状态
    assert "function renderPhOrderTree(){" in html
    assert "_phOpenOrders" in html and "_phOpenPlans" in html
    assert "function planRow(" in html
    # 文书单据作为一栏（.ph-rec），在治疗医嘱之后
    assert 'class="card ph-rec"' in html
    # 评估对比融合为独立可折叠 details，去掉全屏跳转按钮
    assert 'id="ph-compare-card"' in html
    assert 'id="ph-compare-open"' not in html


def test_master_and_template_lists_use_pager() -> None:
    """康复主数据：模板列表与保留的管理端列表接入统一分页；主数据服务端分页响应式。"""
    from gylapi.health import _load_rehab_html

    html = _load_rehab_html("rehab-forms.html")
    assert html is not None
    for pid in ("template-pager", "task-pager", "assign-pager", "swap-pager"):
        assert 'id="'+pid+'"' in html, pid
    # 医嘱/治疗计划已整合进康复记录，对应分页容器不再存在于主数据页。
    for pid in ("plan-pager", "order-pager"):
        assert 'id="'+pid+'"' not in html
    assert "window.RehabPager.create({mount:'template-rows'" in html
    assert "setList('tasks'" in html and "setList('master" not in html  # 主数据走服务端分页
    assert "RehabPager.defaultSize()" in html  # 主数据/历史患者页大小响应式


def test_rehab_nav_is_four_pages_with_new_names() -> None:
    """顶部导航收敛为 4 项，名称按用户确认改为：排班/记录/主数据/工单。"""
    from fastapi import FastAPI
    from gylapi.health import _REHAB_NAV_ITEMS, router

    expected = [
        ("/rehab-board", "康复排班"),
        ("/rehab-patient-history", "康复记录"),
        ("/rehab-clinical-admin", "康复主数据"),
        ("/rehab-clinical-workbench", "康复工单"),
    ]
    assert list(_REHAB_NAV_ITEMS) == expected

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    for path in ("/rehab-board", "/rehab-forms-board", "/rehab-clinical-admin", "/rehab-clinical-workbench",
                 "/rehab-patient-history", "/rehab-comparison", "/rehab-therapist", "/rehab-assessor"):
        resp = client.get(path)
        assert resp.status_code == 200, path
        m = re.search(r'<nav class="rc-nav">(.*?)</nav>', resp.text, re.DOTALL)
        assert m, path
        links = re.findall(r'<a href="([^"]+)"(?: class="on")?>([^<]+)</a>', m.group(1))
        assert links == expected, path


def test_old_rehab_paths_highlight_new_main_pages() -> None:
    """旧地址仍可用，但高亮到合并后的 4 项主导航。"""
    from fastapi import FastAPI
    from gylapi.health import router

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    aliases = {
        "/rehab-forms-board": "/rehab-clinical-admin",
        "/rehab-comparison": "/rehab-patient-history",
        "/rehab-therapist": "/rehab-clinical-workbench",
        "/rehab-assessor": "/rehab-clinical-workbench",
    }
    for old, target in aliases.items():
        html = client.get(old).text
        assert f'<a href="{target}" class="on">' in html, old


def test_page_titles_and_patient_compare_embed() -> None:
    """页面标题按新名称展示；患者详情内嵌对比页，且展开卡片时才懒加载请求。"""
    from gylapi.health import _load_rehab_html

    forms = _load_rehab_html("rehab-forms.html")
    assert forms is not None
    assert "<h1>康复记录</h1>" in forms
    assert 'id="ph-compare-frame"' in forms
    assert "function cmpEnsureLoaded()" in forms
    assert "embed:'1',patient_id:_phCurrentPid" in forms
    assert "addEventListener('toggle',cmpEnsureLoaded)" in forms
    open_fn = forms[forms.index("async function openPatient("):]
    assert "cmpReset()" in open_fn[:1200]
    assert "/rehab-comparison?" not in open_fn[:1200]
    # 管理端功能已提升为一级 Tab；医嘱/治疗计划整合进康复记录、配置与同步移除，
    # 保留隔离脚本与联动入口。
    assert 'id="panel-admin"' in forms
    for key, label in (
        ("admin-tasks", "待办中心"),
        ("admin-assign", "分配与调换"),
        ("admin-master", "主数据维护"),
        ("admin-mapping", "评定单映射"),
    ):
        assert f'data-tab="{key}">{label}</div>' in forms
    for removed in ("admin-plans", "admin-orders", "admin-config", "配置与同步"):
        assert removed not in forms
    # 治疗计划写能力整合进康复记录详情树
    assert "phFinishPlan(" in forms
    assert "window.admShow=admShow" in forms
    assert "window.admActivate=activateAdmin" in forms

    # 评定单映射管理（康复主数据 admin 内部 tab）；特殊项目已改为常量，无表/无编辑 UI
    assert 'data-p="mapping">评定单映射</button>' in forms
    assert 'id="p-mapping"' in forms and 'id="mapBody"' in forms
    assert 'id="spBody"' not in forms and 'id="spMask"' not in forms
    assert 'mapping:function(){loadMapping();}' in forms
    for ep in ("/assessment/mapping", "/assessment/mapping/save",
               "/assessment/mapping/toggle", "/config/seed"):
        assert ep in forms
    for gone in ("/assessment/special-items", "/assessment/special-item/save", "adm_editSpecial"):
        assert gone not in forms
    assert "SPECIAL_KEYWORDS / SPECIAL_PRIORITY / SPECIAL_CANDIDATES" in forms
    assert "window.adm_editMapping=openMapForm" in forms

    # 遗留未挂载页面已移除；康复主数据实际由 rehab-forms.html 的 admin 模式承担
    assert _load_rehab_html("rehab-clinical-admin.html") is None

    workbench = _load_rehab_html("rehab-clinical-workbench.html")
    assert workbench is not None
    assert "<title>康复工单 · 南石医院康复系统</title>" in workbench

    comparison = _load_rehab_html("rehab-comparison.html")
    assert comparison is not None
    assert "params.get('embed') !== '1'" in comparison
    assert "params.get('patient_id')" in comparison


def test_history_doc_edit_and_compare_fusion() -> None:
    """康复记录页：文书单据原地编辑（预览区）+ 历次评估对比融合为原生控件条。"""
    from gylapi.health import _load_rehab_html

    html = _load_rehab_html("rehab-forms.html")
    assert html is not None
    # 文书单据：编辑按钮 + 预览区原地编辑条（保存并返回预览/取消）+ 按 record_id 留痕保存
    assert "data-ph-edit=" in html and "class=\"ph-edit-btn\"" in html
    assert 'id="ph-edit-bar"' in html and 'id="ph-edit-save"' in html and 'id="ph-edit-cancel"' in html
    assert "function editPhRecord(" in html and "function phEditSave(" in html
    assert "function activeEditCanvas(" in html and "state.phDocEdit?$('ph-paper')" in html
    assert "renderTemplate(t.schema,state.fillValues,'edit',state.activeStage)" in html
    assert "'/rehab/forms/record/update'" in html and "if(state.editingRecordId)" in html
    assert "include_deleted:'true'" in html
    # 历史单据编辑不按阶段降级为只读（否则带 initial/mid/final 块的评估单全部字段变灰改不动）
    assert "!state.phDocEdit" in html and "partMode=mode==='edit'" in html
    # 新增单据入口：患者详情原地新建（选模板 + 建/复用会话 + record/save）
    assert 'id="ph-add-doc"' in html and 'id="ph-new-doc"' in html
    assert "function openPhNewDoc(" in html and "async function startNewPhDoc(" in html
    assert "if(state.phDocNew)" in html and "'/rehab/forms/record/save'" in html
    # 不再跳填单 Tab 编辑：editPhRecord 内不含 switchTab('fill')
    edit_body = html.split("async function editPhRecord(i){", 1)[1].split("\n}", 1)[0]
    assert "switchTab('fill')" not in edit_body
    # 评估对比融合：父页面统一控件条（评定单下拉 + 两视图 Tab），postMessage 驱动
    assert "cmp-toolbar" in html and 'id="cmp-scale"' in html
    assert html.count('data-cmp-view=') == 2
    assert 'data-cmp-view="trend"' not in html
    assert "function cmpPost(" in html and "d.type==='ready'" in html
    assert "d.type==='height'" in html and "cmpPost('view'" in html
    # 对比子页面：embed 深度收敛（查询区按 id 隐藏，旧选择器已弃用）+ 消息指令 + 高度自适应
    cmp_html = _load_rehab_html("rehab-comparison.html")
    assert cmp_html is not None
    assert 'id="queryCard"' in cmp_html
    assert "body.embed-mode #queryCard{display:none" in cmp_html
    assert "body.embed-mode #viewSwitch{display:none" in cmp_html
    assert "cmpPost('ready'" in cmp_html and "cmpPost('height'" in cmp_html
    assert "d.type==='view'" in cmp_html and "d.type==='scale'" in cmp_html
    assert "d.type==='compact'" not in cmp_html
    assert "id=\"trendCard\"" not in cmp_html and "showTrend" not in cmp_html
    assert "次入院" in cmp_html and "p.sheet_name" in cmp_html and "PHASE[p.period]" in cmp_html
    assert "new ResizeObserver" in cmp_html


def test_sys_admin_features_migrated_from_schedule_page() -> None:
    """人员名单/操作记录/管理员管理：已从排班页迁至康复主数据页，排班页仅保留周视图+值班。"""
    from gylapi.health import _load_rehab_html

    forms = _load_rehab_html("rehab-forms.html")
    assert forms is not None
    # 一级 Tab 入口（admin 模式可见）
    assert 'data-tab="admin-staff">人员名单</div>' in forms
    assert 'data-tab="admin-log">操作记录</div>' in forms
    assert 'data-tab="admin-sysadmin">管理员管理</div>' in forms
    # pane 与表格/弹窗
    assert 'id="p-staff"' in forms and 'id="p-log"' in forms and 'id="p-sysadmin"' in forms
    for key in ("sysStaffTable", "sysLogTable", "sysAdminTable", "sysMaskStaff", "sysMaskAdmin", "sysOperator"):
        assert 'id="' + key + '"' in forms
    # 自封装 rehabApi 走 /rehab/* 前缀（区别于 /rehab/clinical），写操作带 confirm/operator
    assert "async function rehabApi(" in forms and "let url='/rehab'+path" in forms
    assert "body.confirm=true" in forms and "body.operator=sysOp()" in forms
    # loader 注册 + 切 tab 数据加载
    assert "staff:function(){sysLoadStaff();}" in forms
    assert "log:function(){sysLoadLogs();}" in forms
    assert "sysadmin:function(){sysLoadAdmins();}" in forms
    assert "function sysLoadStaff(" in forms and "function sysLoadLogs(" in forms and "function sysLoadAdmins(" in forms
    assert "function sysRenderOperator(" in forms and "function sysOpenAdminAdd(" in forms
    assert "function sysSaveStaff(" in forms and "function sysDeleteStaff(" in forms
    # 接口路径齐全
    for ep in ("/staff/import", "/staff/update", "/staff/delete", "/change-log", "/admin/add", "/admin/delete", "/admins"):
        assert "'" + ep + "'" in forms

    sched = _load_rehab_html("rehab-schedule.html")
    assert sched is not None
    # 排班页三功能已移除：只保留周视图+值班两个 tab
    pane_tabs = [line for line in sched.splitlines() if 'data-pane=' in line]
    assert len(pane_tabs) == 2
    assert 'data-pane="pane-week"' in sched and 'data-pane="pane-duty"' in sched
    for gone in ("pane-staff", "pane-log", "pane-admin", "maskStaff", "maskAdmin",
                 "staffTable", "adminTable", "logTable"):
        assert 'id="' + gone + '"' not in sched
    # 但保留周视图/单元格/操作人下拉依赖的数据加载
    assert "function renderStaff(rows) { state.staff = rows || []; }" in sched
    assert "api('/rehab/admins', {})" in sched
    assert "els.operator.addEventListener('change', renderOperator)" in sched


def test_rehab_record_and_master_modes_are_separate() -> None:
    """康复记录只显示历史患者；康复主数据包含模板编辑与合并进来的业务主数据。"""
    from fastapi import FastAPI
    from gylapi.health import router

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    history = client.get("/rehab-patient-history").text
    assert 'id="rc-history-mode"' in history
    assert '.tabs{display:none!important}' in history
    assert '#panel-history{display:block!important}' in history
    assert 'document.title="康复记录"' in history
    assert '<a href="/rehab-patient-history" class="on">' in history

    admin = client.get("/rehab-clinical-admin").text
    assert 'id="rc-admin-mode"' in admin
    assert '.tabs .tab[data-tab="history"],#panel-history{display:none!important}' in admin
    assert 'document.title="康复主数据"' in admin
    assert 'id="panel-admin"' in admin
    assert 'data-tab="admin-tasks">待办中心</div>' in admin
    assert 'data-tab="admin-master">主数据维护</div>' in admin
    assert "switchTab('admin-tasks')" in admin
    assert "/rehab/forms/bootstrap" in admin
    assert '<a href="/rehab-clinical-admin" class="on">' in admin

    legacy = client.get("/rehab-forms-board").text
    assert 'id="rc-admin-mode"' in legacy
    assert '<a href="/rehab-clinical-admin" class="on">' in legacy


def test_master_functions_are_top_level_tabs_with_loader_binding() -> None:
    """管理端 6 项功能均为一级入口，点击后驱动对应面板并绑定数据加载函数。"""
    from gylapi.health import _load_rehab_html

    html = _load_rehab_html("rehab-forms.html")
    assert html is not None
    # switchTab 对 admin-* 入口：激活 panel-admin 并调用 admShow 对应面板
    assert "if(name.indexOf('admin-')===0)" in html
    assert "p.id==='panel-admin'" in html
    assert "window.admShow(name.substring(6))" in html
    # admShow 依面板 key 绑定保留的加载函数（医嘱/治疗计划已整合进康复记录、配置与同步移除）
    for key in ("tasks", "assign", "master", "staff", "log", "sysadmin"):
        assert f"{key}:" in html
    for pane in ("p-tasks", "p-assign", "p-master", "p-staff", "p-log", "p-sysadmin"):
        assert f'id="{pane}"' in html
    for pane in ("p-plans", "p-orders", "p-config"):
        assert f'id="{pane}"' not in html
    # 管理端二级 tabbar 在整合页隐藏，一级入口承担导航
    assert ".adm-scope .tabbar{display:none!important}" in html


def test_rehab_workbench_has_mobile_layout() -> None:
    """康复工单在手机上可操作：窄屏重排工具条，表格保留横向滚动。"""
    from gylapi.health import _load_rehab_html

    html = _load_rehab_html("rehab-clinical-workbench.html")
    assert html is not None
    assert "@media(max-width:720px)" in html
    assert ".filter-bar" in html and ".filter-bar .fcount" in html
    assert ".table-scroll{max-height:none;overflow:auto" in html
    assert "table{min-width:720px" in html


def test_template_list_stats_panel() -> None:
    """模板列表上方必须有统计卡片：总数/已发布/各分类，且随列表刷新自动更新。"""
    from gylapi.health import _load_rehab_html

    html = _load_rehab_html("rehab-forms.html")
    assert html is not None
    assert 'id="tpl-stats" class="tpl-stats"' in html
    assert "function renderTemplateStats(){" in html
    assert "function renderTemplateRows(){\n  renderTemplateStats();" in html
    for label in (
        "模板总数", "已发布", "草稿", "已停用",
        "HIS 导入", "自定义", "评估单", "记录单", "已删除",
    ):
        assert "label:'" + label + "'" in html, f"统计卡片缺少：{label}"
    # 软删除不计入有效总数，另出一张「已删除」卡片
    assert "const live=all.filter(t=>!t.deleted)" in html
    assert "if(del)cards.push({v:del,label:'已删除'" in html


def test_new_components_in_type_dropdown_and_palette() -> None:
    """属性面板「类型」下拉与左侧「控件与结构」字段库必须都列出全部基础组件。"""
    from fastapi import FastAPI
    from gylapi.health import router

    app = FastAPI()
    app.include_router(router)
    html = TestClient(app).get("/rehab-forms-board").text
    # 从服务端实际返回的 HTML 检查，防止静态缓存继续吐旧版页面
    for token in (
        "time:'时间（时分秒）'",
        "datetime_sec:'日期时间（年月日 时分秒）'",
        "radio_result:'单选·结果式'",
        "computed_grade:'自动分级'",
        "figure:'固定图文'",
    ):
        assert token in html, f"类型下拉缺少：{token}"
    for token in ("id:'time'", "id:'datetime_sec'", "id:'radio_result'", "id:'computed_grade'", "id:'figure'"):
        assert token in html, f"控件与结构字段库缺少：{token}"


def test_radio_result_is_single_selection_result_in_fill_mode() -> None:
    """单选·结果式在填单态只显示选中项（未选为空），不与普通单选组一样铺开全部选项。"""
    from gylapi.health import _load_rehab_html

    html = _load_rehab_html("rehab-forms.html")
    assert html is not None
    # radio_result 独立于 radio 分支渲染，且填单态走"结果按钮 + 展开集合"逻辑
    assert "else if(p.type==='radio_result'){" in html
    assert "p.type==='radio'||p.type==='radio_result'" not in html
    assert "data-rr-open=" in html and "data-rr-clear=" in html
    assert "state.rrExpanded.has(key)" in html
    assert "state.rrExpanded.delete(el.dataset.key)" in html
    # 普通 radio 仍铺开整组（没被误伤）
    assert "else if(p.type==='radio')html='<span class=\"chk\">'" in html


def test_view_mode_static_controls_show_field_name() -> None:
    """查看态（历史单/预览/打印）的静态文本控件，未勾选「隐藏字段名」时也要显示组件名称。"""
    from gylapi.health import _load_rehab_html

    html = _load_rehab_html("rehab-forms.html")
    assert html is not None
    # 静态文本分支（date/datetime/time/textarea/radio_result/computed_grade）
    assert "mode==='view'&&['textarea','date','datetime','datetime_sec','time','radio_result','computed_grade']" in html
    # 分支内拼上组件名称，且受 no_label(show) 控制
    assert "const namePre=show?'<span class=\"view-field-name\">'" in html
    assert "FIELD_NAMES[p.type]||'字段')+':</span>':''" in html
    assert "return namePre+'<span class=\"'+cls+'\"" in html
    assert ".view-field-name{" in html


def test_view_mode_checkbox_uses_high_contrast_style() -> None:
    """查看/预览/打印态的勾选框不能被浏览器默认画成浅灰勾，须自绘成主题色实心勾。"""
    from gylapi.health import _load_rehab_html

    html = _load_rehab_html("rehab-forms.html")
    assert html is not None
    # 只针对 disabled（只读态）自绘，填单态无 disabled 不受影响
    assert "input[type=checkbox]:disabled:checked{background:var(--brand)" in html
    assert "input[type=radio]:disabled:checked::after" in html
    assert "input[type=checkbox]:disabled:checked::after" in html


def test_computed_grade_supports_field_picker() -> None:
    """自动分级的「参与字段 key」必须能像自动计算一样点按钮勾选，而不是只能手填。"""
    from gylapi.health import _load_rehab_html

    html = _load_rehab_html("rehab-forms.html")
    assert html is not None
    # 属性面板里的勾选入口
    assert "pf-pick-grade-fields" in html
    assert "勾选字段" in html
    # openCalcEditor 支持 grade 模式，且与公式模式分流
    assert "function openCalcEditor(p,inputEl,refresh,mode){" in html
    assert "const grade=mode==='grade';" in html
    assert "modal.classList.toggle('grade-mode',grade)" in html
    assert "p.grade_fields=expr" in html
    # 分级模式按逗号拼 key，而不是拼公式
    assert "if(grade)return parts.join(',');" in html
    # 字段范围与公式弹框一致：单选·结果式必须在内（用户的评分项就是这类），仅排除自身/图片/签名/其它分级
    assert "(!grade||loc.p.type!=='computed_grade')" in html
    assert "loc.p.type!=='radio_result'" not in html
    # 组件类型过滤：grade 模式有分组下拉与 data-ftype，公式模式隐藏
    assert 'id="calc-type-filter"' in html
    assert "TYPE_GROUPS={\n    number:['number','score','computed']" in html
    assert "TYPE_GROUPS.grade=TYPE_GROUPS.number.concat(TYPE_GROUPS.radio)" in html
    assert 'data-ftype="' in html
    assert "const okType=!allowed||allowed.indexOf(row.dataset.ftype)>=0" in html
    assert "typeSel.hidden=!grade" in html
    # 计算规则的原有入口未被误伤（编辑按钮改为独立 class，避免误绑 BMI 按钮）
    assert "q('.pf-pick-calc')" in html


def test_bmi_compute_function_and_editor() -> None:
    """自动计算必须支持 BMI=体重kg÷身高m²，并有选字段生成公式的入口。"""
    from gylapi.health import _load_rehab_html

    html = _load_rehab_html("rehab-forms.html")
    assert html is not None
    # 引擎：bmi 函数 + 身高单位自动识别（>3 视为 cm）
    assert "if(fn==='bmi'){" in html
    assert "if(u===1||(!u&&h>3))h=h/100;" in html
    assert "return Math.round((w/(h*h))*10)/10;" in html
    # 配置入口：BMI 按钮 + 弹框 + 字段选择 + 公式回填/生成
    assert "pf-pick-bmi" in html
    assert 'id="bmi-modal"' in html
    assert "function openBmiEditor(p,inputEl,refresh){" in html
    assert "id=\"bmi-weight\"" in html and "id=\"bmi-height\"" in html
    assert "'bmi('+w+','+h+')'" in html
    assert 'openBmiEditor(p,q(\'.pf-computed\'),refresh)' in html
    # 帮助文案说明 bmi 用法
    assert "bmi(体重,身高)" in html


def test_custom_formula_editor_with_aq_template() -> None:
    """自动计算必须支持自由公式编辑器，内置失语指数 AQ 模板、点选字段、实时试算。"""
    from gylapi.health import _load_rehab_html

    html = _load_rehab_html("rehab-forms.html")
    assert html is not None
    # 配置入口：自定义按钮 + 弹框
    assert "pf-pick-formula" in html
    assert 'id="formula-modal"' in html
    assert "function openFormulaEditor(p,inputEl,refresh){" in html
    assert "openFormulaEditor(p,q('.pf-computed'),refresh)" in html
    # 内置 AQ 模板：四个字段下拉 + 公式骨架（S/理解/20 + 复述/10 + 命名/10）*2
    assert 'id="formula-tpl"' in html and 'value="aq"' in html
    for token in ("aq-spont", "aq-comp", "aq-rep", "aq-name"):
        assert f'id="{token}"' in html
    assert "return '('+k[0]+'+'+k[1]+'/20+'+k[2]+'/10+'+k[3]+'/10)*2';" in html
    # 点选字段插入 + 实时试算（复用 evalComputed）
    assert "data-fkey=" in html and "formula-chip" in html
    assert "evalComputed(expr.value,values)" in html
    assert "data-tkey=" in html


def test_computed_grade_value_mode() -> None:
    """自动分级必须支持「按字段数值判断」（如 AQ 指数），区间支持小数，且能读到本轮算出的计算值。"""
    from gylapi.health import _load_rehab_html

    html = _load_rehab_html("rehab-forms.html")
    assert html is not None
    # 判断方式下拉 + 数值来源字段
    assert "pf-grade-mode" in html and "pf-grade-value-field" in html
    assert "p.grade_mode==='value'" in html
    assert "p.grade_value_field" in html
    # 区间规则支持小数（AQ 指数常带小数）
    assert "const GRADE_NUM='-?\\\\d+(?:\\\\.\\\\d+)?'" in html
    # 两轮求值：先算普通计算字段，再算分级（分级读本轮结果）
    assert "if(f.type==='computed_grade')return;" in html
    assert "const out=evalGrade(schema,f.part,src2);" in html
    # 后端 schema 持久化新增属性
    from gylapi.api.rehab.master import schema as forms_schema

    src = inspect.getsource(forms_schema)
    assert '"grade_mode"' in src and '"grade_value_field"' in src


# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------

def test_schema_normalizes_merged_cells_and_generates_stable_keys() -> None:
    from gylapi.api.rehab.master.schema import field_count, validate_template

    raw = {
        "sheet": {"code": "test_a", "name": "测试单据", "stages": ["initial", "mid"], "page": {"size": "A4"}},
        "blocks": [
            {"kind": "text", "t": "说明"},
            {"kind": "table", "stage": "initial", "cols_mm": [20, 80], "rows": [
                {"cells": [
                    {"r": 0, "c": 0, "rowSpan": 2, "text": "项目", "align": "center", "bold": True},
                    {"r": 0, "c": 1, "parts": [
                        {"type": "checkbox", "label": "清醒"},
                        {"type": "image", "label": "图", "no_label": True, "gap": 10, "img_pos": "top"},
                        {"t": "  "},
                    ]},
                ]},
                {"cells": [{"r": 1, "c": 1, "parts": [{"type": "text", "label": "填空"}]}]},
            ]},
        ],
    }
    result = validate_template(raw)
    assert result["sheet"]["stages"] == ["initial", "mid"]
    assert result["blocks"][1]["stage"] == "initial"
    cell = result["blocks"][1]["rows"][0]["cells"][0]
    assert cell["rowSpan"] == 2 and cell["colSpan"] == 1
    assert cell["align"] == "center" and cell["bold"] is True
    keys = [part["key"] for part in result["blocks"][1]["rows"][0]["cells"][1]["parts"] if "type" in part]
    assert keys[0].startswith("__tmp."), "validate_template 只给草稿临时 key"
    from gylapi.api.rehab.master.schema import normalize_keys
    normalized = normalize_keys(result, 72)
    norm_keys = [part["key"] for part in normalized["blocks"][1]["rows"][0]["cells"][1]["parts"] if "type" in part]
    assert norm_keys[0] == "t72.f1", "落库时统一为 t{模板ID}.f{序号}"
    assert field_count(result) == 3
    img_part = [p for p in result["blocks"][1]["rows"][0]["cells"][1]["parts"] if p.get("type") == "image"][0]
    assert img_part["no_label"] is True and img_part["gap"] == 10 and img_part["img_pos"] == "top"
    assert raw["blocks"][1]["rows"][0]["cells"][1]["parts"][0].get("key") is None


def test_schema_accepts_check_other_field() -> None:
    """「其它（勾选后填写）」组件必须能通过模板校验，否则无法保存/发布。"""
    from gylapi.api.rehab.master.schema import field_count, validate_template

    raw = {
        "sheet": {"code": "other_sheet", "name": "其它测试", "stages": ["initial"]},
        "blocks": [{"kind": "table", "stage": "initial", "cols_mm": [80], "rows": [
            {"cells": [{"r": 0, "c": 0, "parts": [
                {"type": "check_other", "label": "其它", "no_label": True},
            ]}]},
        ]}],
    }
    result = validate_template(raw)
    part = result["blocks"][0]["rows"][0]["cells"][0]["parts"][0]
    assert part["type"] == "check_other" and part["key"]
    assert field_count(result) == 1


def test_schema_accepts_computed_field() -> None:
    """自动计算字段必须能通过模板校验，否则带总分的 Berg 模板无法保存。"""
    from gylapi.api.rehab.master.schema import field_count, validate_template

    raw = {
        "sheet": {"code": "computed_sheet", "name": "自动计算测试", "stages": ["initial"]},
        "blocks": [{"kind": "table", "stage": "initial", "cols_mm": [80], "rows": [
            {"cells": [{"r": 0, "c": 0, "parts": [
                {"type": "radio", "label": "评分1", "options": ["0", "1", "2"]},
                {"type": "radio", "label": "评分2", "options": ["0", "1", "2"]},
                {"type": "computed", "label": "总分", "computed": "sum(a,b)"},
            ]}]},
        ]}],
    }
    result = validate_template(raw)
    parts = result["blocks"][0]["rows"][0]["cells"][0]["parts"]
    total = [p for p in parts if p.get("type") == "computed"][0]
    assert total["key"] and total["computed"] == "sum(a,b)"
    assert field_count(result) == 3


def test_schema_accepts_new_field_types_and_grade_attrs() -> None:
    """自动分级/单选结果式/时间/带秒日期时间必须能过校验，且新属性正确透传。"""
    from gylapi.api.rehab.master.schema import field_count, validate_template

    raw = {
        "sheet": {"code": "new_fields", "name": "新字段", "stages": []},
        "blocks": [{"kind": "table", "cols_mm": [80], "rows": [
            {"cells": [{"r": 0, "c": 0, "parts": [
                {"type": "radio", "label": "评分1", "options": ["a", "b", "c"]},
                {"type": "radio", "label": "评分2", "options": ["a", "b", "c"]},
                {"type": "computed_grade", "label": "严重程度分级",
                 "grade_target": "a", "grade_fields": "", "grade_rules": "2:正常\n0-1:障碍"},
                {"type": "radio_result", "label": "构音障碍类型", "options": ["痉挛型", "迟缓型"]},
                {"type": "time", "label": "开始时间"},
                {"type": "datetime_sec", "label": "评定时间"},
            ]}]},
        ]}],
    }
    result = validate_template(raw)
    parts = result["blocks"][0]["rows"][0]["cells"][0]["parts"]
    grade = [p for p in parts if p.get("type") == "computed_grade"][0]
    assert grade["grade_target"] == "a"
    assert grade["grade_rules"] == "2:正常\n0-1:障碍"
    rr = [p for p in parts if p.get("type") == "radio_result"][0]
    assert rr["options"] == ["痉挛型", "迟缓型"]
    assert any(p.get("type") == "time" for p in parts)
    assert any(p.get("type") == "datetime_sec" for p in parts)
    assert field_count(result) == 6
    # 非 grade 字段的脏属性应被移除，避免污染前端
    raw["blocks"][0]["rows"][0]["cells"][0]["parts"][0]["grade_rules"] = "脏数据"
    parts2 = validate_template(raw)["blocks"][0]["rows"][0]["cells"][0]["parts"]
    assert "grade_rules" not in parts2[0]


def test_schema_preserves_score_range() -> None:
    """权威量表总分的满分范围必须被保存，否则刷新后满分校验失效。"""
    from gylapi.api.rehab.master.schema import validate_template

    raw = {
        "sheet": {"code": "score_range", "name": "满分校验", "stages": []},
        "blocks": [{"kind": "table", "cols_mm": [80], "rows": [
            {"cells": [{"r": 0, "c": 0, "parts": [
                {"type": "computed", "label": "总分", "computed": "sum(a)",
                 "score_min": 0, "score_max": 56, "score_hint": "（满分 56）"},
            ]}]},
        ]}],
    }
    parts = validate_template(raw)["blocks"][0]["rows"][0]["cells"][0]["parts"]
    total = parts[0]
    assert total["score_min"] == 0.0 and total["score_max"] == 56.0
    assert total["score_hint"] == "（满分 56）"

    # 非法范围值应被清除，不污染前端校验
    raw["blocks"][0]["rows"][0]["cells"][0]["parts"][0]["score_max"] = "abc"
    parts2 = validate_template(raw)["blocks"][0]["rows"][0]["cells"][0]["parts"]
    assert "score_max" not in parts2[0]


def test_schema_preserves_group_cols_with_float_precision() -> None:
    """行级列宽必须随模板保存且保留小数，否则每行独立列宽在保存后丢失或总宽漂移。"""
    from gylapi.api.rehab.master.schema import validate_template

    raw = {
        "sheet": {"code": "groupcol_sheet", "name": "行级列宽测试", "stages": ["initial"]},
        "blocks": [{"kind": "table", "stage": "initial", "cols_mm": [120, 60, 20],
                    "group_cols": {"0": [120.5, 59.25, 20.25], "12": [100.1, 70.2, 29.7]},
                    "rows": [
                        {"cells": [{"r": 0, "c": 0, "parts": []}]},
                        {"cells": [{"r": 1, "c": 0, "parts": []}]},
                    ]}],
    }
    result = validate_template(raw)
    block = result["blocks"][0]
    assert block["group_cols"]["0"] == [120.5, 59.25, 20.25]
    assert block["group_cols"]["12"] == [100.1, 70.2, 29.7]


def test_schema_column_mode_and_float_width() -> None:
    """列宽模式与小数宽度必须随模板保存：默认整表对齐，避免跨行错位。"""
    from gylapi.api.rehab.master.schema import validate_template

    base = {
        "sheet": {"code": "colmode_sheet", "name": "列宽模式测试", "stages": ["initial"]},
        "blocks": [{"kind": "table", "stage": "initial", "cols_mm": [60.125, 119.875],
                    "rows": [{"cells": [{"r": 0, "c": 0, "parts": []}]}]}],
    }
    aligned = validate_template(base)["blocks"][0]
    assert aligned["col_mode"] == "aligned"
    assert aligned["cols_mm"] == [60.125, 119.875]

    raw = copy.deepcopy(base)
    raw["blocks"][0]["col_mode"] = "free"
    free = validate_template(raw)["blocks"][0]
    assert free["col_mode"] == "free"


def test_schema_rejects_duplicate_key_and_unknown_type() -> None:
    from gylapi.api.rehab.master.schema import FormSchemaError, validate_template

    base = {"sheet": {"code": "x", "name": "x"}, "blocks": []}
    dup = {
        **base,
        "blocks": [{"kind": "table", "rows": [{"cells": [
            {"r": 0, "c": 0, "parts": [{"type": "text", "key": "same"}]},
            {"r": 0, "c": 1, "parts": [{"type": "text", "key": "same"}]},
        ]}]}],
    }
    with pytest.raises(FormSchemaError, match="key 重复"):
        validate_template(dup)
    with pytest.raises(FormSchemaError, match="字段类型不支持"):
        validate_template({**base, "blocks": [{"kind": "table", "rows": [{"cells": [
            {"r": 0, "c": 0, "parts": [{"type": "danger"}]},
        ]}]}]})


def _minimal_template(code: str = "NEURO01", name: str = "测试单") -> dict:
    """满足 validate_template 的最小模板。"""
    return {
        "sheet": {"code": code, "name": name, "kind": "assessment", "stages": [], "page": {"margin_mm": [15, 15, 15, 15]}},
        "blocks": [{
            "kind": "table", "key": "t1", "cols_mm": [100],
            "rows": [{"cells": [{"c": 0, "parts": [{"type": "text", "key": "k1", "label": "姓名"}]}]}],
        }],
    }


class _FakeCursor:
    def __init__(self) -> None:
        self.lastrowid = 100
        self.rowcount = 1
        self.executed: list[tuple[str, tuple]] = []

    def execute(self, sql: str, params: tuple = ()) -> None:
        self.executed.append((" ".join(sql.split()), tuple(params or ())))


class _FakeDB:
    """按调用序列返回预设结果，并记录 cursor 上的写操作。"""

    def __init__(self, *, draft: dict | None, max_v: int, deleted: int = 0) -> None:
        self.draft = draft
        self.max_v = max_v
        self.cur = _FakeCursor()
        self.queries: list[str] = []
        self._get_row = {
            "template_id": (draft or {}).get("template_id", 100),
            "sheet_code": "NEURO01", "name": "测试单", "version": (draft or {}).get("version", 1),
            "status": "draft", "group_code": "rehab_forms", "template_type": "his", "source_hash": "",
            "created_by": "刘春敏", "remark": "", "published_at": None, "created_at": "2026-12-12 00:00:00",
            "updated_at": "2026-12-12 17:00:00",
            "deleted": deleted, "deleted_at": None, "deleted_by": "",
            "schema_json": __import__("json").dumps(_minimal_template(), ensure_ascii=False),
        }

    def query_all(self, sql: str, params=None):
        s = " ".join(sql.split())
        self.queries.append(s)
        return []

    def query_one(self, sql: str, params=None):
        s = " ".join(sql.split())
        self.queries.append(s)
        if "status = %s" in s and "ORDER BY version DESC" in s:
            return self.draft
        if "MAX(version)" in s:
            return {"v": self.max_v}
        if s.startswith("SELECT template_id") and "FROM rehab_form_template" in s:
            return dict(self._get_row)
        return None

    def transaction(self):
        cur = self.cur

        class _Ctx:
            def __enter__(self):
                return cur

            def __exit__(self, *exc):
                return False

        return _Ctx()


def test_save_reuses_draft_version_without_insert() -> None:
    """同一单子已有草稿：覆盖同版本，不 INSERT、不查 MAX(version)。"""
    from gylapi.api.rehab.master.store import FormStore

    db = _FakeDB(draft={"template_id": 55, "version": 3}, max_v=9)
    item = FormStore(db).save_template(_minimal_template(), "刘春敏", remark="设计器保存")
    writes = [sql for sql, _ in db.cur.executed]
    assert not any(sql.startswith("INSERT INTO rehab_form_template") for sql in writes), "草稿应覆盖而非新增"
    assert any(sql.startswith("UPDATE rehab_form_template") for sql in writes), "应走 UPDATE"
    assert not any("MAX(version)" in sql for sql in db.queries), "有草稿时不应计算新版本"
    assert item["template_id"] == 55, "覆盖应复用同一 template_id"


def test_save_creates_new_version_when_no_draft() -> None:
    """没有草稿：按 MAX(version)+1 新建。"""
    from gylapi.api.rehab.master.store import FormStore

    db = _FakeDB(draft=None, max_v=4)
    item = FormStore(db).save_template(_minimal_template(code="NEURO02"), "刘春敏", remark="设计器保存")
    writes = [sql for sql, _ in db.cur.executed]
    assert any(sql.startswith("INSERT INTO rehab_form_template") for sql in writes), "无草稿应 INSERT"
    assert any("MAX(version)" in sql for sql in db.queries), "无草稿应计算新版本"
    ins = [(sql, params) for sql, params in db.cur.executed if sql.startswith("INSERT INTO rehab_form_template")][0]
    assert _insert_param(*ins, "version") == 5, "新版本为 MAX+1"


def test_copy_template_creates_independent_code_and_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """复制模板：新 sheet_code、字段 key 及引用同步改前缀、v1 草稿、原 schema 不被改动。"""
    from gylapi.api.rehab.master.store import FormStore

    src_schema = {
        "sheet": {"code": "ORTHO01", "name": "骨科评定", "kind": "assessment"},
        "blocks": [{
            "kind": "table", "key": "b1", "cols_mm": [80, 80],
            "rows": [{"cells": [
                {"c": 0, "parts": [{"type": "text", "key": "ORTHO01.r0c0.姓名.1", "label": "姓名",
                                    "show_if": "ORTHO01.r0c0.姓名.1 != ''", "computed": "ORTHO01.r0c0.年龄.2+1"}]},
                {"c": 1, "parts": [{"type": "text", "key": "ORTHO01.r0c1.年龄.2", "label": "年龄",
                                    "bind": "ORTHO01.r0c0.姓名.1"}]},
            ]}],
        }],
    }
    src = {"template_id": 9, "sheet_code": "ORTHO01", "name": "骨科评定", "version": 2, "schema": src_schema}
    db = _FakeDB(draft=None, max_v=5)
    captured: dict = {}

    def fake_save(raw, operator, source_hash="", remark="", template_type=""):
        captured.update(raw=raw, source_hash=source_hash, remark=remark, template_type=template_type)
        return {"template_id": 99, "name": raw["sheet"]["name"], "sheet_code": raw["sheet"]["code"], "version": 1}

    store = FormStore(db)
    monkeypatch.setattr(store, "get_template", lambda **kwargs: src)
    monkeypatch.setattr(store, "save_template", fake_save)
    item = store.copy_template(9, "刘春敏")

    raw = captured["raw"]
    new_code = raw["sheet"]["code"]
    assert new_code.startswith("copy_") and len(new_code) == 13 and new_code != "ORTHO01"
    assert raw["sheet"]["name"] == "骨科评定（副本）"
    assert captured["source_hash"] == "" and "复制自 ORTHO01 v2" in captured["remark"]
    assert captured["template_type"] == "custom", "副本应标记为自定义"
    assert raw["sheet"]["code"] == new_code, "副本只设置定长新编号，字段 key 由 save_template 按新 ID 统一规范"
    assert "ORTHO01" in __import__("json").dumps(src_schema, ensure_ascii=False), "源 schema 不应被就地改写"
    assert item["version"] == 1


def test_save_ignores_soft_deleted_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    """已软删除的草稿不能复用，否则保存后发布报「模板不存在」。"""
    from gylapi.api.rehab.master.store import FormStore

    db = _FakeDB(draft={"template_id": 7, "version": 2}, max_v=9)
    original = db.query_one

    def query_one(sql, params=None):
        flat = " ".join(sql.split())
        if "status = %s" in flat and "deleted = 0" in flat:
            return None  # 已删除草稿被过滤掉
        return original(sql, params)

    monkeypatch.setattr(db, "query_one", query_one)
    FormStore(db).save_template(_minimal_template(code="REVIVE01"), "刘春敏")
    inserts = [(sql, params) for sql, params in db.cur.executed if sql.startswith("INSERT INTO rehab_form_template")]
    assert inserts and _insert_param(*inserts[0], "version") == 10, "应新建版本而不是复用已删除草稿"
    # 新建时只有一次按新 template_id 规范字段 key 的 UPDATE，不得复用已删除草稿（含 deleted = 0）
    assert not any(
        sql.startswith("UPDATE rehab_form_template") and "deleted = 0" in sql
        for sql, _ in db.cur.executed
    )

    # 复用有效草稿时，UPDATE 必须清掉 deleted 标记
    db2 = _FakeDB(draft={"template_id": 22, "version": 5}, max_v=9)
    FormStore(db2).save_template(_minimal_template(), "刘春敏")
    ups = [sql for sql, _ in db2.cur.executed if sql.startswith("UPDATE rehab_form_template")]
    assert ups and "deleted = 0" in ups[0], "覆盖草稿需确保 deleted 复位"


def test_save_return_has_key_fields_when_requery_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """保存后回查失败也不能让前端提示 undefined。"""
    from gylapi.api.rehab.master import store as store_mod

    db = _FakeDB(draft=None, max_v=6)
    monkeypatch.setattr(store_mod.FormStore, "get_template", lambda self, **kwargs: None)
    item = store_mod.FormStore(db).save_template(_minimal_template(code="FALLBACK01"), "刘春敏")
    assert item["sheet_code"] == "FALLBACK01"
    assert item["version"] == 7
    assert item["name"] == "测试单"
    assert item["template_id"] > 0
    assert item["schema"]["sheet"]["code"] == "FALLBACK01"


def test_list_templates_filters_deleted_by_default() -> None:
    """默认列表排除已删除模板；include_deleted=True 才全量返回。"""
    from gylapi.api.rehab.master.store import FormStore

    db = _FakeDB(draft=None, max_v=1)
    FormStore(db).list_templates()
    assert any("deleted = 0" in q for q in db.queries), "默认应带 deleted = 0 过滤"
    db2 = _FakeDB(draft=None, max_v=1)
    FormStore(db2).list_templates(include_deleted=True)
    assert not any("deleted = 0" in q for q in db2.queries), "include_deleted 时不应过滤"
    # 列表列必须带 deleted 标记，供前端识别已删除行；同时返回创建/编辑时间供列表展示
    assert any("deleted, deleted_at, deleted_by" in q for q in db.queries)
    assert any("created_at, updated_at" in q for q in db.queries)


def test_get_template_returns_deleted_flag() -> None:
    """get_template 必须返回 deleted 列，delete/restore 才能正确判断状态。"""
    from gylapi.api.rehab.master.store import FormStore

    db = _FakeDB(draft=None, max_v=1, deleted=1)
    item = FormStore(db).get_template(template_id=100, include_deleted=True)
    assert item and item.get("deleted") == 1
    assert "deleted, deleted_at, deleted_by" in db.queries[-1]


def test_delete_template_marks_and_logs() -> None:
    """软删除写 deleted=1 并落审计，重复删除抛错。"""
    from gylapi.api.rehab.master.store import FormStore
    from gylapi.api.rehab.master.store import FormError

    db = _FakeDB(draft=None, max_v=1, deleted=0)
    store = FormStore(db)
    result = store.delete_template(100, "刘春敏")
    assert result == {"template_id": 100, "deleted": 1}
    upd = [(sql, p) for sql, p in db.cur.executed if sql.startswith("UPDATE rehab_form_template SET deleted = 1")]
    assert upd and "deleted_by" in upd[0][0]
    # 模拟已删除后再删
    db2 = _FakeDB(draft=None, max_v=1, deleted=1)
    with pytest.raises(FormError):
        FormStore(db2).delete_template(100, "刘春敏")


def test_restore_template_clears_flags_and_validates() -> None:
    """恢复写 deleted=0 并清空字段；未删除的模板恢复应抛错。"""
    from gylapi.api.rehab.master.store import FormStore
    from gylapi.api.rehab.master.store import FormError

    db = _FakeDB(draft=None, max_v=1, deleted=1)
    result = FormStore(db).restore_template(100, "刘春敏")
    assert result == {"template_id": 100, "deleted": 0}
    upd = [(sql, p) for sql, p in db.cur.executed if sql.startswith("UPDATE rehab_form_template SET deleted = 0")]
    assert upd and "deleted_at = NULL" in upd[0][0]
    db2 = _FakeDB(draft=None, max_v=1, deleted=0)
    with pytest.raises(FormError):
        FormStore(db2).restore_template(100, "刘春敏")


def test_history_aggregates_across_sessions_and_filters_template() -> None:
    """在线填单历史：按患者跨会话聚合记录、带会话信息、按更新时间倒序、可按模板过滤。"""
    import json
    from gylapi.api.rehab.master.store import FormStore

    class _HistoryDB(_FakeDB):
        def __init__(self) -> None:
            super().__init__(draft=None, max_v=1)
            self.sessions = [
                {"session_id": 11, "patient_id": "P1", "visit_no": "V2", "stage": "mid",
                 "status": "open", "created_by": "刘春敏", "created_at": "2026-12-10 09:00:00"},
                {"session_id": 10, "patient_id": "P1", "visit_no": "V1", "stage": "initial",
                 "status": "open", "created_by": "刘春敏", "created_at": "2026-12-01 09:00:00"},
            ]
            self.records = {
                10: [{"record_id": 101, "session_id": 10, "template_id": 5, "values_json": json.dumps({"__stage": "initial"}),
                      "form_version": 2, "status": "submitted", "revision": 1, "updated_by": "刘春敏",
                      "created_at": "2026-12-01 09:00:00", "updated_at": "2026-12-01 10:00:00", "submitted_at": "2026-12-01 10:05:00",
                      "sheet_code": "NEURO01", "name": "神经评定"}],
                11: [{"record_id": 102, "session_id": 11, "template_id": 6, "values_json": json.dumps({"__stage": "mid"}),
                      "form_version": 1, "status": "draft", "revision": 1, "updated_by": "刘春敏",
                      "created_at": "2026-12-10 09:00:00", "updated_at": "2026-12-10 11:00:00", "submitted_at": None,
                      "sheet_code": "HEART01", "name": "心脏评定"}],
            }

        def query_all(self, sql, params=None):
            s = " ".join(sql.split())
            if "FROM rehab_form_session" in s:
                return list(self.sessions)
            if "FROM rehab_form_record" in s:
                # 单次 JOIN 查询：session_id IN (...)，按参数列表展开多个 session 的记录
                ids = [int(x) for x in (params or ())]
                if len(ids) == 1:
                    return list(self.records.get(ids[0], []))
                return [rec for sid in ids for rec in self.records.get(sid, [])]
            return []

    db = _HistoryDB()
    store = FormStore(db)
    assert store.list_history("") == []
    all_items = store.list_history("P1")
    assert len(all_items) == 2
    # 按更新时间倒序：12-10 的会话在前
    assert all_items[0]["record_id"] == 102 and all_items[1]["record_id"] == 101
    assert all_items[0]["visit_no"] == "V2" and all_items[0]["session_stage"] == "mid"
    assert all_items[0]["values"] == {"__stage": "mid"}
    assert all_items[0]["form_version"] == 1
    only = store.list_history("P1", template_id=5)
    assert len(only) == 1 and only[0]["record_id"] == 101


def test_history_all_across_patients_with_limit() -> None:
    """全局历史：跨患者取记录，SQL LIMIT 参数化，字段结构与按患者一致（供列表/预览复用）。"""
    import json
    from gylapi.api.rehab.master.store import FormStore

    class _AllHistoryDB(_FakeDB):
        def __init__(self) -> None:
            super().__init__(draft=None, max_v=1)
            self.last_params = None

        def query_all(self, sql, params=None):
            s = " ".join(sql.split())
            if "FROM rehab_form_record" in s and "LIMIT %s" in s:
                self.last_params = tuple(params or ())
                return [
                    {"record_id": 201, "session_id": 20, "template_id": 5,
                     "values_json": json.dumps({"f1": "A"}), "form_version": 2, "status": "submitted",
                     "revision": 1, "updated_by": "刘春敏", "created_at": "2026-12-11 09:00:00",
                     "updated_at": "2026-12-11 09:30:00", "submitted_at": "2026-12-11 09:30:00",
                     "patient_id": "P1", "visit_no": "V1", "session_stage": "mid",
                     "sheet_code": "NEURO01", "name": "神经评定"},
                    {"record_id": 202, "session_id": 21, "template_id": 6,
                     "values_json": json.dumps({"f2": "B"}), "form_version": 1, "status": "draft",
                     "revision": 2, "updated_by": "张医生", "created_at": "2026-12-12 08:00:00",
                     "updated_at": "2026-12-12 08:20:00", "submitted_at": None,
                     "patient_id": "P2", "visit_no": "V9", "session_stage": "initial",
                     "sheet_code": "HEART01", "name": "心脏评定"},
                ]
            return []

    db = _AllHistoryDB()
    store = FormStore(db)
    items = store.list_history_all(limit=50)
    assert len(items) == 2
    assert db.last_params == (50,), "LIMIT 必须参数化传入"
    assert {i["patient_id"] for i in items} == {"P1", "P2"}, "全局历史跨患者"
    assert items[0]["values"] == {"f1": "A"}, "values_json 应解析为对象"
    assert items[0]["session_stage"] == "mid" and items[0]["visit_no"] == "V1"
    assert items[0]["form_version"] == 2 and items[0]["status"] == "submitted"
    # 上限钳制：超过 200 收敛到 200
    store.list_history_all(limit=9999)
    assert db.last_params == (200,)
    # 非法/缺省回落到默认 100
    store.list_history_all(limit=0)
    assert db.last_params == (100,)


def test_preset_pref_roundtrip() -> None:
    """共享预设偏好：读 JSON 列解析；写走 ON DUPLICATE KEY 幂等 upsert。"""
    import json as _json
    from gylapi.api.rehab.master.store import FormStore

    class _DB:
        def __init__(self, row):
            self.row = row
            self.cur = _FakeCursor()

        def query_one(self, sql, params=None):
            return self.row

        def transaction(self):
            cur = self.cur

            class _Ctx:
                def __enter__(self):
                    return cur

                def __exit__(self, *exc):
                    return False

            return _Ctx()

    data = {"berg": {"name": "Berg 平衡", "total": {"hint": "满分 56"}}}
    db = _DB({"data_json": _json.dumps(data, ensure_ascii=False)})
    store = FormStore(db)
    assert store.get_preset_pref("score_override", {}) == data
    assert store.get_preset_pref("favorite", []) == data
    out = store.save_preset_pref("score_override", data, "刘春敏")
    assert out == data
    sqls = [s for s, _ in db.cur.executed]
    assert any(s.startswith("INSERT INTO rehab_form_preset_pref") and "ON DUPLICATE KEY" in s for s in sqls)


def test_common_rows_pref_roundtrip() -> None:
    """常用行：common_rows 作为 list 走同一套共享偏好存取，可整行存取。"""
    import json as _json
    from gylapi.api.rehab.master.store import FormStore

    class _DB:
        def __init__(self, row):
            self.row = row
            self.cur = _FakeCursor()

        def query_one(self, sql, params=None):
            return self.row

        def transaction(self):
            cur = self.cur

            class _Ctx:
                def __enter__(self):
                    return cur

                def __exit__(self, *exc):
                    return False

            return _Ctx()

    rows = [{
        "id": "cr_abc_xyz", "name": "盆底肌力评分", "created_by": "刘春敏",
        "row": {"cells": [{"c": 0, "colSpan": 1, "rowSpan": 1, "text": "项目", "parts": [
            {"type": "radio", "key": "f_x1", "label": "正常"}
        ]}]},
    }]
    db = _DB({"data_json": _json.dumps(rows, ensure_ascii=False)})
    store = FormStore(db)
    assert store.get_preset_pref("common_rows", []) == rows
    out = store.save_preset_pref("common_rows", rows, "刘春敏")
    assert out == rows
    assert any("common_rows" in str(params) for _, params in db.cur.executed)


def test_common_rows_validation() -> None:
    """常用行写入校验：结构非法应被拒，合法通过。"""
    from gylapi.api.rehab.master.router import _valid_common_rows

    assert _valid_common_rows([{"id": "cr_1", "name": "行A", "row": {"cells": []}}]) is True
    assert _valid_common_rows([]) is True
    assert _valid_common_rows([{"id": "", "name": "行A", "row": {"cells": []}}]) is False
    assert _valid_common_rows([{"id": "cr_1", "name": "行A", "row": {"cells": "bad"}}]) is False
    assert _valid_common_rows("not-a-list") is False
    # 多行块：合法 rows（含跨行合并的 cell）通过；仅有非法 rows 且无合法 row 时拒绝
    block = {"id": "cr_2", "name": "块B", "rows": [
        {"cells": [{"c": 0, "rowSpan": 3, "parts": []}]},
        {"cells": []},
        {"cells": []},
    ]}
    assert _valid_common_rows([block]) is True
    assert _valid_common_rows([{"id": "cr_3", "name": "块C", "rows": []}]) is False
    assert _valid_common_rows([{"id": "cr_4", "name": "块D", "rows": [{"cells": "bad"}]}]) is False


def test_sign_record_allows_saved_and_rejects_signed() -> None:
    """签名留痕：保存即已可签名（含未迁移存量 draft）；已签名拒绝重复签。"""
    from gylapi.api.rehab.master import schema as sc
    from gylapi.api.rehab.master.store import FormError, FormStore

    class _SignDB:
        def __init__(self, status):
            self.status = status
            self.cur = _FakeCursor()
            self.row = {
                "record_id": 7, "session_id": 3, "template_id": 1,
                "values_json": "{}", "form_version": 1, "status": status,
                "revision": 1, "updated_by": "", "created_at": "2026-12-13 00:00:00",
                "updated_at": "2026-12-13 00:00:00", "submitted_at": None,
                "signed_at": None, "signed_by": "",
            }

        def query_one(self, sql, params=None):
            s = " ".join(sql.split())
            if "FROM rehab_form_record" in s:
                return dict(self.row)
            return None

        def transaction(self):
            cur = self.cur

            class _Ctx:
                def __enter__(self):
                    return cur

                def __exit__(self, *exc):
                    return False

            return _Ctx()

    db0 = _SignDB(sc.RECORD_DRAFT)
    FormStore(db0).sign_record(7, "刘春敏")
    assert any("signed_at" in s for s, _ in db0.cur.executed)

    db2 = _SignDB(sc.RECORD_SUBMITTED)
    FormStore(db2).sign_record(7, "刘春敏")
    sqls = [s for s, _ in db2.cur.executed]
    assert any(s.startswith("UPDATE rehab_form_record") and "signed_at" in s for s in sqls)
    assert any(s.startswith("UPDATE rehab_form_session") and "status" in s for s in sqls)

    with pytest.raises(FormError):
        FormStore(_SignDB(sc.RECORD_SIGNED)).sign_record(7, "刘春敏")


def test_submit_record_idempotent_for_saved_and_converts_legacy_draft() -> None:
    """保存即 submitted：旧提交入口对已保存/已签名幂等，仅补提交存量 draft。"""
    from gylapi.api.rehab.master import schema as sc
    from gylapi.api.rehab.master.store import FormStore

    class _SubmitDB:
        def __init__(self, status):
            self.row = {
                "record_id": 7, "session_id": 3, "template_id": 1,
                "values_json": "{}", "form_version": 1, "status": status,
                "revision": 1, "updated_by": "", "created_at": "2026-12-13 00:00:00",
                "updated_at": "2026-12-13 00:00:00", "submitted_at": None,
                "signed_at": None, "signed_by": "",
            }
            self.cur = _FakeCursor()

        def query_one(self, sql, params=None):
            return dict(self.row) if "FROM rehab_form_record" in sql else None

        def transaction(self):
            cur = self.cur

            class _Ctx:
                def __enter__(self):
                    return cur

                def __exit__(self, *exc):
                    return False

            return _Ctx()

    for st in (sc.RECORD_SUBMITTED, sc.RECORD_SIGNED):
        db = _SubmitDB(st)
        assert FormStore(db).submit_record(7, "刘春敏")["status"] == st
        assert not db.cur.executed, "已保存/已签名记录不应再写库"

    db2 = _SubmitDB(sc.RECORD_DRAFT)
    FormStore(db2).submit_record(7, "刘春敏")
    assert any("UPDATE rehab_form_record SET status = %s, submitted_at" in s
               and p and p[0] == sc.RECORD_SUBMITTED
               for s, p in db2.cur.executed)


def test_schema_preserves_log_date_flag() -> None:
    from gylapi.api.rehab.master.schema import validate_template

    template = _minimal_template()
    template["blocks"].append({
        "kind": "repeat", "key": "r1", "columns": ["日期", "内容"], "min_rows": 3,
        "cells": [
            {"parts": [{"type": "date", "key": "d1", "label": "日期", "no_label": True, "options": []}]},
            {"parts": []},
        ],
        "log_date": True,
    })
    assert validate_template(template)["blocks"][-1]["log_date"] is True


def test_log_import_route_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GYL_FEATURE_REHAB", "true")
    assert "/rehab/forms/log/import" in _paths()


def test_log_structure_route_registered_and_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    import inspect

    from gylapi.api.rehab.master import router as form_router

    monkeypatch.setenv("GYL_FEATURE_REHAB", "true")
    assert "/rehab/forms/log/structure" in _paths()
    assert not inspect.iscoroutinefunction(form_router.save_log_structure)


# ---------------------------------------------------------------------------
# 评定时间分期单：一份模板、初期/中期/末期三份独立记录
# ---------------------------------------------------------------------------

def _period_template(code: str = "PERIOD01") -> dict:
    """带「评定时间」三勾选的 assessment 模板（模拟 converter 输出）。"""
    return {
        "schema_version": "1.0",
        "group_code": "rehab_forms",
        "sheet": {
            "code": code, "name": "评定分期单", "kind": "assessment", "stages": [], "stage": "",
            "period_mode": "assess_time",
            "period_fields": {"initial": f"{code}.r0c1.初期评定.1", "mid": f"{code}.r0c1.中期评定.2", "final": f"{code}.r0c1.末期评定.3"},
            "page": {"size": "A4", "margin_mm": [15, 15, 15, 15]},
        },
        "blocks": [{"kind": "table", "key": f"{code}_t", "cols_mm": [40, 80], "rows": [
            {"cells": [
                {"r": 0, "c": 0, "text": "评定时间", "parts": []},
                {"r": 0, "c": 1, "parts": [
                    {"type": "checkbox", "key": f"{code}.r0c1.初期评定.1", "label": "初期评定"},
                    {"type": "checkbox", "key": f"{code}.r0c1.中期评定.2", "label": "中期评定"},
                    {"type": "checkbox", "key": f"{code}.r0c1.末期评定.3", "label": "末期评定"},
                ]},
            ]},
        ]}],
        "computed": {}, "show_if": [],
    }


def test_schema_transports_period_mode_and_fields() -> None:
    from gylapi.api.rehab.master.schema import validate_template

    result = validate_template(_period_template())
    assert result["sheet"]["period_mode"] == "assess_time"
    assert set(result["sheet"]["period_fields"]) == {"initial", "mid", "final"}
    # 普通单不因 period 字段凭空产生分期模式
    plain = _minimal_template()
    out = validate_template(plain)
    assert out["sheet"]["period_mode"] == "" and out["sheet"]["period_fields"] == {}


def test_converter_marks_period_mode_from_three_checkboxes() -> None:
    from gylapi.api.rehab.master.converter import docx_to_draft

    draft = docx_to_draft(Path(__file__).resolve().parents[1] / "api" / "rehab" / "data"
                          / "HIS康复评定单" / "MOCA认知康复评定单.docx")
    assess = [s for s in draft["sheets"] if s["sheet"]["kind"] == "assessment"]
    assert any(s["sheet"].get("period_mode") == "assess_time" for s in assess), "带三勾选项的评估单应标记为分期单"
    marked = next(s for s in assess if s["sheet"].get("period_mode") == "assess_time")
    assert set(marked["sheet"]["period_fields"]) == {"initial", "mid", "final"}
    assert marked["sheet"]["stages"] == [], "分期单不按 stage 拆块"


def _period_store_db(tpl: dict, *, published: bool = True):
    """分期单 save_record 用 DB 替身：按 period 隔离记录，INSERT 落到内存。"""
    import json

    cur = _FakeCursor()
    records: list[dict] = []
    tpl_row = {
        "template_id": 77, "sheet_code": tpl["sheet"]["code"], "name": tpl["sheet"]["name"],
        "version": 1, "status": "published" if published else "draft", "group_code": "rehab_forms",
        "source_hash": "h", "created_by": "刘春敏", "remark": "", "published_at": None,
        "created_at": "2026-12-16 00:00:00", "updated_at": "2026-12-16 00:00:00",
        "deleted": 0, "deleted_at": None, "deleted_by": "",
        "schema_json": json.dumps(tpl, ensure_ascii=False),
    }

    class _DB:
        def __init__(self) -> None:
            self.cur = cur
            self.records = records

        def query_all(self, sql, params=None):
            return []

        def query_one(self, sql, params=None):
            s = " ".join(sql.split())
            if "FROM rehab_form_template" in s and "ORDER BY version DESC" in s:
                if published and "status = %s" not in s:
                    return None
                return dict(tpl_row)
            if "FROM rehab_form_session" in s:
                return {"session_id": 9, "patient_id": "P1", "visit_no": "V1", "stage": "",
                        "status": "draft", "created_by": "刘春敏", "created_at": "2026-12-16 00:00:00"}
            if "WHERE record_id = %s" in s:
                rid = params[0] if params else None
                row = next((r for r in records if r["record_id"] == rid), None)
                if row:
                    out = dict(row)
                    out["values"] = json.loads(out["values_json"])
                    return out
                return None
            if "FROM rehab_form_record" in s:
                period = params[2] if params and len(params) > 2 else ""
                rows = [r for r in records if r["period"] == period]
                rows.sort(key=lambda r: r["revision"], reverse=True)
                return dict(rows[0]) if rows else None
            return None

        def transaction(self):
            class _Ctx:
                def __enter__(self):
                    return cur

                def __exit__(self, *exc):
                    return False

            return _Ctx()

    original_execute = cur.execute

    def _exec(sql, params=None):
        s = " ".join(sql.split())
        if s.startswith("INSERT INTO rehab_form_record"):
            cur.lastrowid = len(records) + 1
            records.append({
                "record_id": cur.lastrowid, "session_id": params[0], "template_id": params[1],
                "period": params[2], "values_json": params[3], "form_version": params[4],
                "status": params[5], "revision": params[6], "updated_by": params[7],
                "submitted_at": params[8],
            })
        elif s.startswith("UPDATE rehab_form_record SET values_json"):
            row = next((r for r in records if r["record_id"] == params[5]), None)
            if row:
                row["values_json"] = params[0]
                row["status"] = params[1]
                row["submitted_at"] = params[2]
                row["revision"] = params[3]
                row["updated_by"] = params[4]
        original_execute(sql, params)

    cur.execute = _exec
    return _DB()


def test_save_record_keeps_three_periods_independent() -> None:
    """同一会话同一模板，初期/中期/末期各存一份，互不覆盖、各自 revision。"""
    from gylapi.api.rehab.master.store import FormStore

    db = _period_store_db(_period_template("PERIOD02"))
    store = FormStore(db)
    r1 = store.save_record(9, 77, {"v": "初"}, "刘春敏", period="initial")
    r2 = store.save_record(9, 77, {"v": "中"}, "刘春敏", period="mid")
    r3 = store.save_record(9, 77, {"v": "末"}, "刘春敏", period="final")
    assert len(db.records) == 3, "三份单子应各存一条记录"
    assert {r["period"] for r in db.records} == {"initial", "mid", "final"}
    assert r1["record_id"] != r2["record_id"] != r3["record_id"]
    # 保存即 submitted；同一期再次保存覆盖同一条并升 revision 留痕，不新增单据
    r1b = store.save_record(9, 77, {"v": "初2"}, "刘春敏", period="initial")
    assert len(db.records) == 3, "同一期重复保存不新增记录"
    assert r1b["record_id"] == r1["record_id"] and r1b["values"]["v"] == "初2"
    assert r1["status"] == "submitted" and r1["submitted_at"]
    assert r1b["revision"] == r1["revision"] + 1


def test_save_record_period_template_requires_period() -> None:
    from gylapi.api.rehab.master.store import FormError, FormStore

    db = _period_store_db(_period_template("PERIOD03"))
    with pytest.raises(FormError, match="期别"):
        FormStore(db).save_record(9, 77, {}, "刘春敏", period="")


def test_record_update_bumps_revision_and_keeps_status() -> None:
    """编辑历史单据：原地升 revision、值更新，状态/提交时间不变，写审计。"""
    import json

    from gylapi.api.rehab.master.store import FormError, FormStore

    logs: list[tuple] = []
    rec = {
        "record_id": 5, "session_id": 9, "template_id": 77, "period": "",
        "values_json": json.dumps({"v": "旧", "gone": "删除项", "same": "不变"}, ensure_ascii=False), "form_version": 1,
        "status": "submitted", "revision": 2, "updated_by": "原填写人",
        "created_at": "2026-12-16 00:00:00", "updated_at": "2026-12-16 00:00:00",
        "submitted_at": "2026-12-16 10:00:00",
    }
    cur = _FakeCursor()

    class _DB:
        def query_one(self, sql, params=None):
            s = " ".join(sql.split())
            if "WHERE record_id = %s" in s and "FROM rehab_form_record" in s:
                out = dict(rec)
                out["values"] = json.loads(out["values_json"])
                return out
            return None

        def transaction(self):
            class _Ctx:
                def __enter__(self):
                    return cur

                def __exit__(self, *exc):
                    return False

            return _Ctx()

    def _exec(sql, params=None):
        s = " ".join(sql.split())
        if s.startswith("UPDATE rehab_form_record SET values_json"):
            rec["values_json"] = params[0]
            rec["revision"] = params[1]
            rec["updated_by"] = params[2]
        elif s.startswith("INSERT INTO rehab_change_log"):
            logs.append((sql, params))
        return 1

    cur.execute = _exec
    store = FormStore(_DB())
    out = store.update_record(5, {"v": "新", "same": "不变", "added": "新增项"}, "刘春敏", expected_revision=2)
    assert out["values"]["v"] == "新"
    assert out["revision"] == 3
    assert out["status"] == "submitted" and out["submitted_at"] == "2026-12-16 10:00:00"
    assert any("编辑历史记录" in str(p[5]) for _, p in logs if p and len(p) > 5)
    # 审计日志 after_value 内应含字段级 diff：v=改、gone=删、added=增，same 不变不入列
    audit = [p for _, p in logs if p and len(p) > 7 and "编辑历史记录" in str(p[5])]
    assert audit, "应写入编辑审计"
    after = json.loads(audit[-1][7])
    diff = after["diff"]
    assert diff["count"] == 3
    ops = {c["key"]: c["op"] for c in diff["changed"]}
    assert ops == {"v": "update", "gone": "remove", "added": "add"}
    vitem = next(c for c in diff["changed"] if c["key"] == "v")
    assert vitem["from"] == "旧" and vitem["to"] == "新"
    gitem = next(c for c in diff["changed"] if c["key"] == "gone")
    assert gitem["from"] == "删除项" and gitem["to"] is None
    with pytest.raises(FormError, match="values"):
        store.update_record(5, "不是对象", "刘春敏", expected_revision=2)


def test_update_record_rejects_signed_and_stale_revision() -> None:
    from unittest.mock import MagicMock
    from gylapi.api.rehab.master.store import FormError, FormStore

    db = MagicMock()
    db.query_one.return_value = {
        "record_id": 5, "template_id": 1, "values_json": "{}", "status": "signed", "revision": 2,
    }
    with pytest.raises(FormError, match="已签名"):
        FormStore(db).update_record(5, {"v": "新"}, "刘春敏", expected_revision=2)
    db.transaction.assert_not_called()

    db.query_one.return_value["status"] = "submitted"
    with pytest.raises(FormError, match="已被他人更新"):
        FormStore(db).update_record(5, {"v": "新"}, "刘春敏", expected_revision=1)
    db.transaction.assert_not_called()


def test_save_record_ignores_period_for_plain_template() -> None:
    """普通单即使误传 period 也归一为空，保持一份记录语义。"""
    from gylapi.api.rehab.master.store import FormStore

    plain = _minimal_template(code="PLAIN01")
    plain["sheet"]["period_mode"] = ""
    db = _period_store_db(plain)
    store = FormStore(db)
    store.save_record(9, 77, {"v": "1"}, "刘春敏", period="mid")
    assert len(db.records) == 1 and db.records[0]["period"] == ""


def test_save_record_keeps_sign_fields_server_owned() -> None:
    """普通保存不能伪造签名值，也不能覆盖已回填的签名与留痕字段。"""
    import json

    from gylapi.api.rehab.master.store import FormStore

    tpl = _minimal_template(code="SIGNOWN01")
    part = tpl["blocks"][0]["rows"][0]["cells"][0]["parts"][0]
    part["role"] = "doctor_sign"
    db = _period_store_db(tpl)
    store = FormStore(db)
    first = store.save_record(
        9, 77, {"k1": "forged", "k1_time": "forged-time", "v": "正常"}, "刘春敏",
    )
    assert first["values"] == {"v": "正常"}

    db.records[0]["values_json"] = json.dumps(
        {"k1": "trusted-sign", "k1_time": "signed-time", "v": "旧值"}, ensure_ascii=False,
    )
    second = store.save_record(
        9, 77, {"k1": "forged-again", "k1_time": "forged-again", "v": "新值"}, "刘春敏",
    )
    assert second["values"]["k1"] == "trusted-sign"
    assert second["values"]["k1_time"] == "signed-time"
    assert second["values"]["v"] == "新值"


def test_save_record_derives_period_from_period_fields_key() -> None:
    """期别只认 sheet.period_fields 字段 key；有无 period_fields 即是否期别模板。"""
    from gylapi.api.rehab.master.store import FormError, FormStore

    legacy = _period_template("LEGACY01")
    legacy["sheet"]["period_mode"] = ""
    db = _period_store_db(legacy)
    store = FormStore(db)
    key = legacy["sheet"]["period_fields"]["final"]
    r = store.save_record(9, 77, {key: True}, "刘春敏", period="")
    assert r["period"] == "final" and len(db.records) == 1
    # 期别模板未勾选期别：必须拒绝（不再落成 period="" 的普通记录）
    with pytest.raises(FormError, match="期别"):
        store.save_record(9, 77, {}, "刘春敏", period="")
    # 兼容：未勾选但显式传入合法 period 时按传入期别存
    r2 = store.save_record(9, 77, {}, "刘春敏", period="mid")
    assert r2["period"] == "mid"
    # 未配置 period_fields 的模板（治疗记录单等）忽略误传的 period，保持单份记录语义
    no_pf = _period_template("LEGACY02")
    no_pf["sheet"]["period_mode"] = ""
    no_pf["sheet"]["period_fields"] = {}
    db2 = _period_store_db(no_pf)
    r3 = FormStore(db2).save_record(9, 77, {"LEGACY02.r0c1.末期评定.3": True}, "刘春敏", period="mid")
    assert r3["period"] == ""


def test_template_type_auto_detected_from_source_hash() -> None:
    """未显式指定类型：有 source_hash=his（docx 导入），无=custom（新建）。"""
    from gylapi.api.rehab.master.store import FormStore

    db = _FakeDB(draft=None, max_v=2)
    FormStore(db).save_template(_minimal_template(code="AUTO01"), "刘春敏", source_hash="abc123")
    inserts = [(s, p) for s, p in db.cur.executed if s.startswith("INSERT INTO rehab_form_template")]
    assert _insert_param(*inserts[0], "template_type") == "his"

    db2 = _FakeDB(draft=None, max_v=2)
    FormStore(db2).save_template(_minimal_template(code="AUTO02"), "刘春敏")
    inserts2 = [(s, p) for s, p in db2.cur.executed if s.startswith("INSERT INTO rehab_form_template")]
    assert _insert_param(*inserts2[0], "template_type") == "custom"


def test_template_type_explicit_override_and_invalid_ignored() -> None:
    """显式类型优先；非法值回退到按来源判定，不落非法数据。"""
    from gylapi.api.rehab.master.store import FormStore

    db = _FakeDB(draft=None, max_v=0)
    FormStore(db).save_template(
        _minimal_template(code="OVR01"), "刘春敏", source_hash="h", template_type="custom"
    )
    inserts = [(s, p) for s, p in db.cur.executed if s.startswith("INSERT INTO rehab_form_template")]
    assert _insert_param(*inserts[0], "template_type") == "custom"

    db2 = _FakeDB(draft=None, max_v=0)
    FormStore(db2).save_template(
        _minimal_template(code="BAD01"), "刘春敏", source_hash="h", template_type="DROP TABLE"
    )
    inserts2 = [(s, p) for s, p in db2.cur.executed if s.startswith("INSERT INTO rehab_form_template")]
    assert _insert_param(*inserts2[0], "template_type") == "his"


def test_list_templates_filters_by_type() -> None:
    """列表筛选只在合法类型时加到 WHERE，非法/空值不过滤。"""
    from gylapi.api.rehab.master.store import FormStore

    db = _FakeDB(draft=None, max_v=1)
    captured: dict = {}
    original_query_all = db.query_all

    def query_all(sql, params=None):
        captured["sql"] = " ".join(sql.split())
        captured["params"] = tuple(params or ())
        return original_query_all(sql, params)

    db.query_all = query_all
    FormStore(db).list_templates(template_type="custom")
    assert "template_type = %s" in captured["sql"]
    assert "custom" in captured["params"]

    db2 = _FakeDB(draft=None, max_v=1)
    store2 = FormStore(db2)
    store2.list_templates(template_type="DROP TABLE")
    assert not any("template_type = %s" in q for q in db2.queries)


def test_update_template_changes_type() -> None:
    """改名/备注接口可改类型，UPDATE 带 template_type 且非法值报错。"""
    import pytest as _pytest

    from gylapi.api.rehab.master.store import FormError, FormStore

    db = _FakeDB(draft=None, max_v=1)
    FormStore(db).update_template(100, "刘春敏", template_type="custom")
    ups = [(s, p) for s, p in db.cur.executed if s.startswith("UPDATE rehab_form_template")]
    assert ups and "template_type = %s" in ups[0][0] and "custom" in ups[0][1]

    with _pytest.raises(FormError, match="his 或 custom"):
        FormStore(_FakeDB(draft=None, max_v=1)).update_template(100, "刘春敏", template_type="xxx")


def test_treatment_sheets_filter_by_patient_id_is_parameterized() -> None:
    """治疗记录单按患者 ID 过滤时 SQL 参数化，杜绝拼接（已不再读废弃执行明细表）。"""
    from gylapi.api.rehab.record.store import ClinicalStore

    db = _FakeDB(draft=None, max_v=1)
    ClinicalStore(db).treatment_log_summary_by_plan(patient_id="P1")
    sql = db.queries[-1]
    assert "rehab_form_record" in sql and "sheet.kind" in sql
    assert "s.patient_id = %s" in sql
    assert "P1" not in sql
    assert "rehab_treatment_log" not in sql


def test_patient_history_requires_patient_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """历史患者聚合接口：缺患者 ID 时返回业务错误，不抛异常。"""
    monkeypatch.setenv("GYL_FEATURE_REHAB", "true")
    client = TestClient(create_app())
    resp = client.get("/rehab/forms/patient-history", params={"operator": "刘春敏"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 50000
    assert "患者" in body["res"]


def test_patient_history_aggregates_all_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """聚合接口：一次返回就诊/医嘱/计划/治疗记录/历史文书五个区块。"""
    from gylapi.api.rehab.record import router as form_router

    class _AggDB(_FakeDB):
        def query_one(self, sql, params=None):
            s = " ".join(sql.split())
            self.queries.append(s)
            if "FROM rehab_visit" in s and "patient_id" in s:
                return {"patient_id": "P1", "patient_name": "张三", "gender": "男",
                        "age": "45岁", "dept_name": "神经内科三病区", "ward_name": "康复病区",
                        "bed_no": "12"}
            return {}

        def query_all(self, sql, params=None):
            s = " ".join(sql.split())
            self.queries.append(s)
            if "FROM rehab_visit" in s:
                return [{"visit_no": "V1", "patient_name": "张三"}]
            if "FROM rehab_care_plan" in s:
                return [{"item_name": "运动治疗", "done_sessions": 3, "his_order_id": "O1"}]
            if "FROM rehab_order WHERE" in s:
                return [{"item_name": "关节松动术"}]
            if "JOIN rehab_form_template t" in s and "FROM rehab_form_record" in s:
                # 治疗记录单（kind=log）总览查询；文书记录列表查询为 LEFT JOIN
                return [{"record_id": 501, "period": "O1", "values_json": "{}",
                         "status": "submitted", "visit_no": "V1",
                         "schema_json": "{}"}]
            return []

    db = _AggDB(draft=None, max_v=1)
    monkeypatch.setattr(form_router, "db", db)
    import json as _json
    result = form_router.patient_history(_req_with_params({"patient_id": "P1", "operator": "刘春敏"}))
    data = _json.loads(result.body)["data"]
    assert data["patient_id"] == "P1"
    assert set(data.keys()) >= {"patient", "visits", "orders", "plans", "treatment_sheets", "records"}
    # 患者摘要（姓名/性别/年龄/科室）供详情标题展示，不再只显示住院号
    assert data["patient"]["patient_name"] == "张三"
    assert data["patient"]["gender"] == "男"
    assert data["patient"]["age"] == "45岁"
    assert data["visits"][0]["visit_no"] == "V1"
    assert data["orders"][0]["item_name"] == "关节松动术"
    # 治疗事实只来自治疗记录单：计划上带记录单份数/次数汇总，无执行明细字段
    assert data["plans"][0]["doc_count"] == 1
    assert "treatments" not in data
    assert data["treatment_sheets"][0]["record_id"] == 501
    assert isinstance(data["records"], list)


def test_patient_detail_meta_renders_name_gender_age() -> None:
    """患者详情头部展示姓名/性别/年龄/科室，不再只显示住院号。"""
    from gylapi.health import _load_rehab_html

    forms = _load_rehab_html("rehab-forms.html")
    assert forms is not None
    assert 'id="ph-detail-meta"' in forms
    assert 'pat.patient_name' in forms and 'pat.gender' in forms and 'pat.age' in forms
    assert 'const pat=d&&d.patient||{}' in forms
    assert '.ph-detail-meta' in forms


def _req_with_params(params: dict):
    from starlette.requests import Request

    q = "&".join(f"{k}={v}" for k, v in params.items())
    return Request({"type": "http", "method": "GET", "path": "/", "query_string": q.encode(),
                    "headers": [], "scheme": "http", "server": ("test", 80)})


def test_list_patients_unions_sources_with_params() -> None:
    """患者分页列表：合并两表去重、参数化、分页参数正确。"""
    from gylapi.api.rehab.master.store import FormStore

    class _PatientDB(_FakeDB):
        def query_one(self, sql, params=None):
            s = " ".join(sql.split())
            self.queries.append((s, params))
            if "COUNT(" in s and "SELECT COUNT(*) AS n" in s:
                return {"n": 2}
            return {}

        def query_all(self, sql, params=None):
            s = " ".join(sql.split())
            self.queries.append((s, params))
            return [
                {"patient_id": "P1", "patient_name": "张三", "gender": "男", "age": "45岁",
                 "dept_name": "神经内科三病区", "diagnosis_admit": "脑梗死(I67.900)、高血压(I10)",
                 "admit_date": "2026-02-03", "last_at": "2026-12-01",
                 "doc_sessions": 2, "visits": 1},
                {"patient_id": "P2", "patient_name": "", "last_at": "2026-12-02",
                 "doc_sessions": 0, "visits": 3},
            ]

    db = _PatientDB(draft=None, max_v=1)
    result = FormStore(db).list_patients(page=2, page_size=10, keyword="张")
    assert result["total"] == 2
    assert result["page"] == 2 and result["page_size"] == 10
    assert result["patients"][0]["patient_name"] == "张三"
    assert result["patients"][1]["patient_name"] == "P2"  # 空姓名回退编号
    # 列表展示字段：性别/年龄/科室/诊断/入院时间随列表一并返回（无值回退空串）
    p1 = result["patients"][0]
    assert (p1["gender"], p1["age"], p1["dept_name"]) == ("男", "45岁", "神经内科三病区")
    assert p1["diagnosis_admit"].startswith("脑梗死") and p1["admit_date"] == "2026-02-03"
    assert all(result["patients"][1][k] == "" for k in
               ("gender", "age", "dept_name", "diagnosis_admit", "admit_date"))
    # 参数化：无业务值直接拼进 SQL；like/分页值都在 params。
    all_sql = " ".join(q[0] for q in db.queries)
    assert "rehab_form_session" in all_sql and "rehab_visit" in all_sql
    assert "UNION ALL" in all_sql
    assert all(k in all_sql for k in ("gender", "age", "dept_name", "diagnosis_admit", "admit_date"))
    assert "%张%" not in all_sql
    like_params = [p for q, p in db.queries if "%张%" in (p or ())]
    assert like_params, "keyword 应作为参数传入"
    # 仅统计有文书记录的会话：空草稿会话（选了患者未保存）不进患者列表
    assert "EXISTS (SELECT 1 FROM rehab_form_record r0 WHERE r0.session_id = t0.session_id)" in all_sql


def test_list_patients_admit_date_filter() -> None:
    """历史患者列表支持按入院日期区间过滤：HAVING 作用于聚合后的 MAX(admit_date)，参数化。"""
    from gylapi.api.rehab.master.store import FormStore

    class _PatientDB(_FakeDB):
        def query_one(self, sql, params=None):
            s = " ".join(sql.split())
            self.queries.append((s, params))
            return {"n": 0}

        def query_all(self, sql, params=None):
            self.queries.append((" ".join(sql.split()), params))
            return []

    db = _PatientDB(draft=None, max_v=1)
    FormStore(db).list_patients(page=1, page_size=15, admit_from="2026-01-01", admit_to="2026-12-31")
    all_sql = " ".join(q[0] for q in db.queries)
    assert "HAVING" in all_sql
    assert "MAX(admit_date) >= %s" in all_sql and "MAX(admit_date) <= %s" in all_sql
    # 入院日期边界作为参数传入，不拼接进 SQL。
    assert any("2026-01-01" in (p or ()) and "2026-12-31" in (p or ()) for _, p in db.queries)


def test_list_patient_documents_parses_kind() -> None:
    """患者文书：一次 JOIN 在服务端抽 $.sheet.kind，不传输整份 schema_json。"""
    from gylapi.api.rehab.master.store import FormStore

    class _DocDB(_FakeDB):
        def query_all(self, sql, params=None):
            s = " ".join(sql.split())
            self.queries.append((s, params))
            return [
                {"record_id": 1, "template_id": 10, "sheet_code": "FIM", "name": "FIM评定",
                 "values_json": "{}", "form_version": 1, "status": "submitted", "revision": 1,
                 "updated_by": "刘", "updated_at": "2026-12-01", "submitted_at": None,
                 "visit_no": "V1", "session_stage": "", "period": "initial",
                 "sheet_kind": "assessment"},
                {"record_id": 2, "template_id": 11, "sheet_code": "LOG", "name": "治疗记录",
                 "values_json": "{}", "form_version": 1, "status": "draft", "revision": 2,
                 "updated_by": "刘", "updated_at": "2026-12-02", "submitted_at": None,
                 "visit_no": "V1", "session_stage": "", "period": "",
                 "sheet_kind": "log"},
                {"record_id": 3, "template_id": 12, "sheet_code": "OLD", "name": "旧版单据",
                 "values_json": "{}", "form_version": 1, "status": "submitted", "revision": 1,
                 "updated_by": "刘", "updated_at": "2026-12-03", "submitted_at": None,
                 "visit_no": "V1", "session_stage": "", "period": "",
                 "sheet_kind": None},
            ]

    db = _DocDB(draft=None, max_v=1)
    rows = FormStore(db).list_patient_documents("P1")
    assert len(rows) == 3
    assert rows[0]["kind"] == "assessment"
    assert rows[1]["kind"] == "log"
    assert rows[2]["kind"] == "assessment"  # LEFT JOIN 无模板时回退默认
    assert "schema_json" not in rows[0]
    assert "sheet_kind" not in rows[0]  # 已转为 kind，不污染响应
    assert "values" in rows[0]
    main_q = next(q for q in db.queries if "JSON_UNQUOTE(JSON_EXTRACT(t.schema_json" in q[0])
    sql, params = main_q
    assert "JOIN rehab_form_template" in sql
    assert "JSON_UNQUOTE(JSON_EXTRACT(t.schema_json, '$.sheet.kind')) AS sheet_kind" in sql
    assert "t.name, t.schema_json" not in sql  # 不再整份传输模板结构
    assert params == ("P1",)


def test_log_document_summary_extracts_item_name_and_dates() -> None:
    """治疗记录单列表按模板标签抽真实治疗项目名与日期范围（动态行 key #N）。"""
    import json
    from gylapi.api.rehab.master.store import FormStore, _log_summary, _schema_field_labels

    schema = {"blocks": [{"key": "rows", "log_date": True, "rows": [{"cells": [{"parts": [
        {"key": "t72.f6", "label": "日期"},
        {"key": "t72.f7", "label": "治疗方案"},
    ]}]}]}]}
    labels = _schema_field_labels(schema)
    values = {
        "t72.f6#0": "2026-08-26", "t72.f7#0": "常规针法",
        "t72.f6#1": "2026-08-30", "t72.f7#1": "常规针法",
        "t72.f6#2": "2026-09-01", "t72.f7#2": "常规针法",
        "t72.f8#0": "初次治疗，患者配合。",
    }
    item_name, date_range = _log_summary(values, labels)
    assert item_name == "常规针法"
    assert date_range == "2026-08-26 ~ 2026-09-01 · 共3次"

    class _SummaryDB(_FakeDB):
        def query_all(self, sql, params=None):
            s = " ".join(sql.split())
            self.queries.append((s, params))
            if "JSON_UNQUOTE(JSON_EXTRACT(t.schema_json" in s:
                return [{"record_id": 2, "template_id": 11, "sheet_code": "LOG", "name": "治疗记录",
                         "values_json": json.dumps(values, ensure_ascii=False), "form_version": 9,
                         "status": "submitted", "revision": 1, "updated_by": "刘",
                         "updated_at": "2026-09-01", "submitted_at": "2026-09-01 08:50:00",
                         "visit_no": "V1", "session_stage": "treatment_log", "period": "",
                         "sheet_kind": "log"}]
            return [{"template_id": 11, "version": 9, "schema_json": json.dumps(schema, ensure_ascii=False)}]

    db = _SummaryDB(draft=None, max_v=1)
    rows = FormStore(db).list_patient_documents("P1")
    assert len(rows) == 1
    assert rows[0]["item_name"] == "常规针法"
    assert rows[0]["date_range"] == "2026-08-26 ~ 2026-09-01 · 共3次"
    assert rows[0]["start_date"] == "2026-08-26"
    assert rows[0]["end_date"] == "2026-09-01"
    assert rows[0]["session_count"] == 3
    assert "schema_json" not in rows[0]


def test_patients_route_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    from gylapi.api.rehab.record import router as form_router
    paths = [r.path for r in form_router.forms_router.routes]
    assert "/rehab/forms/patients" in paths


# ---------------- 固定图文组件 figure ----------------
def test_figure_field_is_supported_and_normalized() -> None:
    """figure 是模板固定图，属性（源/尺寸/对齐/四向说明）规范化且与非图字段隔离。"""
    from gylapi.api.rehab.master.schema import FIELD_FIGURE, FIELD_TYPES, validate_template

    assert FIELD_FIGURE in FIELD_TYPES
    raw = {
        "schema_version": "1.0",
        "sheet": {"code": "moca", "name": "MOCA 认知评定单"},
        "blocks": [{
            "kind": "table", "key": "t", "cols_mm": [60, 60],
            "rows": [{"cells": [
                {"r": 0, "c": 0, "parts": [{
                    "type": "figure", "label": "立方体",
                    "figure_src": "data:image/png;base64,iVBORw0KGgo=",
                    "figure_w": 220, "figure_h": 0, "figure_align": "right",
                    "figure_gap": 10, "cap_top": "复制立方体", "cap_right": "得分 4/5",
                }]},
                {"r": 0, "c": 1, "parts": [{
                    "type": "text", "label": "姓名", "figure_src": "data:image/png;base64,BAD",
                    "cap_top": "脏数据",
                }]},
            ]}],
        }],
    }
    parts = validate_template(raw)["blocks"][0]["rows"][0]["cells"]
    fig = parts[0]["parts"][0]
    assert fig["type"] == "figure"
    assert fig["figure_w"] == 220 and fig["figure_h"] == 0
    assert fig["figure_align"] == "right" and fig["figure_gap"] == 10
    assert fig["cap_top"] == "复制立方体" and fig["cap_right"] == "得分 4/5"
    text = parts[1]["parts"][0]
    assert "figure_src" not in text and "cap_top" not in text  # 非图字段不携带脏属性


def test_figure_schema_rejects_bad_src_and_clamps() -> None:
    """非法图片源被丢弃；尺寸/间距越界被夹到允许区间。"""
    from gylapi.api.rehab.master import schema as sc

    base = {
        "schema_version": "1.0",
        "sheet": {"code": "moca", "name": "MOCA"},
        "blocks": [{"kind": "table", "key": "t", "cols_mm": [60], "rows": [{"cells": [
            {"r": 0, "c": 0, "parts": [{"type": "figure", "label": "图"}]}
        ]}]}],
    }
    part = base["blocks"][0]["rows"][0]["cells"][0]["parts"][0]
    part.update({"figure_src": "javascript:alert(1)", "figure_w": 9999,
                 "figure_h": -5, "figure_gap": 999, "figure_align": "middle"})
    fig = sc.validate_template(base)["blocks"][0]["rows"][0]["cells"][0]["parts"][0]
    assert fig["figure_src"] == ""
    assert fig["figure_w"] == 1200 and fig["figure_h"] == 0
    assert fig["figure_gap"] == 60 and fig["figure_align"] == "center"


def test_figure_html_has_layout_upload_and_caption_controls() -> None:
    """页面需含 figure 渲染（尺寸/位置/四向说明）、设计态预览与属性面板上传。"""
    from gylapi.health import _load_rehab_html

    html = _load_rehab_html("rehab-forms.html")
    assert html is not None
    for token in (
        "function renderFigureControl(p,mode)",
        "p.type==='figure')html=renderFigureControl",
        "fig-block fig-'",
        "width:'+w+'px'",
        "cap(p.cap_top,'fig-topcap')",
        "cap(p.cap_right,'fig-rightcap fig-cap-r')",
        "p.design_control||p.type==='figure'",
    ):
        assert token in html, f"figure 渲染缺少：{token}"
    # 属性面板：上传、尺寸、对齐、四向说明
    for token in (
        'class="pf-fig-file"', 'class="pf-fig-w"', 'class="pf-fig-h"',
        'class="pf-fig-align"', 'class="pf-fig-cap-t"', 'class="pf-fig-cap-b"',
        'class="pf-fig-cap-l"', 'class="pf-fig-cap-r"',
        "p.figure_src=data;refresh();renderProps()",
    ):
        assert token in html, f"figure 属性面板缺少：{token}"


def test_rehab_modules_have_no_undefined_names() -> None:
    """目录按页面归类后，所有 rehab 模块不得漏导入（如 _TRUE / _valid_common_rows / Mapping）。"""
    import ast
    import builtins

    root = Path(__file__).resolve().parents[1] / "api" / "rehab"
    builtin_names = set(dir(builtins)) | {
        "__name__", "__file__", "__doc__", "__package__", "__spec__", "__annotations__",
    }

    def bound(node: ast.AST) -> set[str]:
        names: set[str] = set()
        for n in ast.walk(node):
            if isinstance(n, ast.Import):
                for a in n.names:
                    names.add(a.asname or a.name.split(".")[0])
            elif isinstance(n, ast.ImportFrom):
                for a in n.names:
                    names.add(a.asname or a.name)
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(n.name)
            elif isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
                names.add(n.id)
            elif isinstance(n, ast.ExceptHandler) and n.name:
                names.add(n.name)
            elif isinstance(n, (ast.Global, ast.Nonlocal)):
                names.update(n.names)
            elif isinstance(n, ast.arg):
                names.add(n.arg)
        return names

    bad: list[str] = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        top = bound(tree)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visible = top | bound(node) | builtin_names
                for n in ast.walk(node):
                    if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id not in visible:
                        bad.append(f"{path.relative_to(root)}:{n.lineno} {n.id}")
    assert not bad, "康复模块存在未定义名：\n" + "\n".join(bad)


def test_form_template_include_deleted_no_nameerror(monkeypatch: pytest.MonkeyPatch) -> None:
    """历史模板按 sheet_code+version+include_deleted 查询不得落到兜底异常。"""
    monkeypatch.setenv("GYL_FEATURE_REHAB", "true")
    client = TestClient(create_app())
    resp = client.get("/rehab/forms/template", params={
        "sheet_code": "10_ebd740ca_s1", "version": "9", "include_deleted": "true",
    })
    assert resp.status_code == 200
    assert resp.json().get("res") != "康复文书服务异常"


def test_edit_log_table_within_paper_and_row_sign_buttons() -> None:
    """编辑态记录单约束在 A4 纸宽内；历史 base 签名不能让未签行丢失「签名」按钮。"""
    from gylapi.health import _load_rehab_html

    html = _load_rehab_html("rehab-forms.html")
    assert html is not None
    # 表格在纸宽内固定列布局，不再 width:max-content 撑破纸张
    assert ".paper .log-table.editable{width:100%;table-layout:fixed}" in html
    assert "width:max-content;min-width:100%" not in html
    assert "' editable cols-'+(cols.length+1)" in html
    # role 驱动签名位，动态行统一 #0..#N，精确匹配签名归属（无 base 回退、无标签猜）
    assert "function isSignControl(p){" in html
    assert "return !!(p&&p.role==='doctor_sign');" in html
    assert "function signRowOf(ctx,key){" in html
    assert "if(signRowOf(ctx,key))return html;" in html
    assert "const key=(keyPrefix!=null&&keyPrefix!=='')?p.key+'#'+keyPrefix:p.key;" in html


def test_rehab_forms_html_single_source() -> None:
    """后端托管页必须与 OA 权威源逐字一致，防止再次出现双份实现漂移。"""
    import os
    from pathlib import Path

    server_html = Path(__file__).resolve().parents[1] / "static" / "rehab-forms.html"
    oa_html = Path(os.environ.get(
        "REHAB_OA_FORMS_HTML",
        str(Path(__file__).resolve().parents[3] / "new-oa" / "src" / "views" / "rehab" / "assets" / "rehab-forms.html"),
    ))
    if not oa_html.is_file():
        pytest.skip("OA 权威源不在本机，跳过跨仓库一致性校验")
    assert server_html.read_bytes() == oa_html.read_bytes()
    server_pager_css = server_html.with_name("rehab-pager.css")
    assert server_pager_css.read_bytes() == oa_html.with_name("rehab-pager.css").read_bytes()
    text = server_html.read_text(encoding="utf-8")
    assert "['治疗师签名','评定人']" not in text
    assert "_DEFAULT_SIGN_FIELD" not in text
    assert "function signRowOf(ctx,key){" in text
    assert "const prefix='rehab-sign:v1:';" in text
    assert "if(!v.startsWith(prefix))return '';" in text
    assert "async function rehabFetchWithTimeout(path,opt){" in text
    assert "controller.abort(),method==='GET'?20000:30000" in text


def test_normalize_keys_short_stable_and_role_driven() -> None:
    """字段 key 统一为 t{模板ID}.f{序号}，引用同步、幂等，签名字段由 role 显式声明。"""
    from gylapi.api.rehab.master import schema as sc

    raw = {
        "schema_version": "1.0",
        "sheet": {
            "code": "5_de3af7a9_cpf93f91_cpec2b50", "name": "测试", "kind": "assessment",
            "period_mode": "assess_time",
            "period_fields": {"initial": "5_de3af7a9_cpf93f91_cpec2b50.r1c1.初期评定.1"},
            "page": {"size": "A4", "margin_mm": [15, 15, 15, 15]},
        },
        "blocks": [{
            "kind": "table", "key": "table", "cols_mm": [80, 80],
            "rows": [{"cells": [
                {"r": 0, "c": 0, "parts": [
                    {"type": "checkbox", "key": "5_de3af7a9_cpf93f91_cpec2b50.r1c1.初期评定.1",
                     "label": "初期评定", "options": []},
                    {"type": "number", "key": "5_de3af7a9_cpf93f91_cpec2b50.r1c1.长文本选项名称非常长非常长.2",
                     "label": "分值", "options": []},
                ]},
                {"r": 0, "c": 1, "parts": [
                    {"type": "computed", "key": "old_total", "label": "总分",
                     "computed": "sum(5_de3af7a9_cpf93f91_cpec2b50.r1c1.初期评定.1,5_de3af7a9_cpf93f91_cpec2b50.r1c1.长文本选项名称非常长非常长.2)",
                     "show_if": "5_de3af7a9_cpf93f91_cpec2b50.r1c1.初期评定.1 != ''"},
                    {"type": "text", "key": "old_sign", "label": "任意改名", "role": "doctor_sign", "options": []},
                ]},
            ]}],
        }],
        "computed": {"old_total": "sum(5_de3af7a9_cpf93f91_cpec2b50.r1c1.长文本选项名称非常长非常长.2)"},
        "show_if": ["5_de3af7a9_cpf93f91_cpec2b50.r1c1.初期评定.1 != ''"],
    }
    tpl = sc.validate_template(raw)
    norm = sc.normalize_keys(tpl, 72)
    keys = [p["key"] for p in sc.iter_fields(norm)]
    assert keys == ["t72.f1", "t72.f2", "t72.f3", "t72.f4"]
    assert all(len(k) <= 16 for k in keys)
    # 公式、条件、顶层 computed、period_fields 全部同步为新 key
    assert norm["blocks"][0]["rows"][0]["cells"][1]["parts"][0]["computed"] == "sum(t72.f1,t72.f2)"
    assert norm["blocks"][0]["rows"][0]["cells"][1]["parts"][0]["show_if"] == "t72.f1 != ''"
    assert norm["computed"] == {"t72.f3": "sum(t72.f2)"}
    assert norm["show_if"] == ["t72.f1 != ''"]
    assert norm["sheet"]["period_fields"] == {"initial": "t72.f1"}
    assert sc.doctor_sign_fields(norm) == {"t72.f4"}
    assert sc.field_key(72, 5) == "t72.f5"
    # 幂等：再次规范化结果不变
    assert sc.normalize_keys(norm, 72) == norm

    bad = sc.validate_template(tpl)
    bad["blocks"][0]["rows"][0]["cells"][1]["parts"][0]["computed"] = "sum(t72.f99)"
    import pytest as _pytest
    with _pytest.raises(sc.FormSchemaError, match="不存在的字段 key"):
        sc.validate_key_refs(bad)


def test_normalize_keys_never_reuses_deleted_sequence() -> None:
    from gylapi.api.rehab.master import schema as sc

    raw = {
        "schema_version": "1.0",
        "sheet": {"code": "SEQ01", "name": "序号测试", "page": {}},
        "blocks": [{"kind": "table", "rows": [{"cells": [{"parts": [
            {"type": "text", "key": "t1.f1", "label": "保留"},
            {"type": "text", "key": "t1.f2", "label": "将删除"},
        ]}]}]}],
        "next_field_seq": 3,
    }
    normalized = sc.normalize_keys(sc.validate_template(raw), 1)
    parts = normalized["blocks"][0]["rows"][0]["cells"][0]["parts"]
    parts.pop(1)
    parts.append({"type": "text", "key": "new_field", "label": "新增"})
    again = sc.normalize_keys(normalized, 1)
    new_key = again["blocks"][0]["rows"][0]["cells"][0]["parts"][-1]["key"]
    assert new_key == "t1.f3"
    assert again["next_field_seq"] == 4


def test_validate_key_refs_allows_decimal_constants() -> None:
    from gylapi.api.rehab.master import schema as sc

    raw = {
        "schema_version": "1.0",
        "sheet": {"code": "DEC01", "name": "小数测试", "page": {}},
        "blocks": [{"kind": "table", "rows": [{"cells": [{"parts": [
            {"type": "number", "key": "t1.f1", "label": "数值"},
            {"type": "computed", "key": "t1.f2", "label": "折半", "computed": "t1.f1 * 0.5"},
        ]}]}]}],
    }
    sc.validate_key_refs(sc.validate_template(raw))


def test_list_patients_returns_treatment_status_and_filters() -> None:
    """患者列表返回治疗状态（active/stopped/none）并支持按状态过滤（参数化）。"""
    from gylapi.api.rehab.master.store import FormStore

    class _PatientDB(_FakeDB):
        def query_one(self, sql, params=None):
            s = " ".join(sql.split())
            self.queries.append((s, params))
            if "SELECT COUNT(*) AS n" in s:
                return {"n": 1}
            return {}

        def query_all(self, sql, params=None):
            self.queries.append((" ".join(sql.split()), params))
            return [
                {"patient_id": "P1", "patient_name": "张三", "active_n": 2, "closed_n": 14,
                 "doc_sessions": 1, "visits": 1, "last_at": "2026-12-25"},
                {"patient_id": "P2", "patient_name": "李四", "active_n": 0, "closed_n": 3,
                 "doc_sessions": 1, "visits": 1, "last_at": "2026-12-24"},
                {"patient_id": "P3", "patient_name": "王五", "active_n": 0, "closed_n": 0,
                 "doc_sessions": 1, "visits": 1, "last_at": "2026-12-23"},
            ]

    db = _PatientDB(draft=None, max_v=1)
    result = FormStore(db).list_patients(page=1, page_size=20, order_status="active")
    assert [p["order_status"] for p in result["patients"]] == ["active", "stopped", "none"]
    assert result["patients"][0]["active_count"] == 2
    assert result["patients"][1]["closed_count"] == 3
    all_sql = " ".join(q[0] for q in db.queries)
    assert "rehab_order" in all_sql and "active_n > 0" in all_sql
    assert "ORDER BY last_at DESC" in all_sql
