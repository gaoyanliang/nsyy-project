"""GYL 服务健康检查与指标端点。

- liveness：只反映进程存活，不依赖外部服务，避免 DB 抖动引发无意义重启。
- readiness：反映是否可承接流量，支持注册 DB/Redis 等依赖探针；探针超时 2 秒。
- metrics：Prometheus 文本格式，指标由 RequestContextMiddleware 及各业务模块埋点。
- metrics-metadata：指标中文名称/含义/单位，供通用看板展示。
- dashboard：自包含 HTML 看板，定时抓同源 /metrics。
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from .core.metrics import metric_metadata

try:
    from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest
    from prometheus_client.multiprocess import MultiProcessCollector
except ImportError:  # pragma: no cover - 生产依赖锁中已包含
    CONTENT_TYPE_LATEST = "text/plain; charset=utf-8"
    generate_latest = None  # type: ignore[assignment]
    CollectorRegistry = None  # type: ignore[assignment]
    MultiProcessCollector = None  # type: ignore[assignment]


def _metrics_registry():
    """多进程模式返回聚合所有 worker mmap 文件的 registry；否则返回默认 registry。

    gunicorn 通过 ``PROMETHEUS_MULTIPROC_DIR`` 启用多进程模式；单进程（本地
    uvicorn 直跑、pytest）不设该变量，走 prometheus_client 默认全局 registry。
    """
    mp_dir = os.getenv("PROMETHEUS_MULTIPROC_DIR")
    if not mp_dir or not os.path.isdir(mp_dir):
        return None  # 调用方用默认 registry
    registry = CollectorRegistry()
    MultiProcessCollector(registry, path=mp_dir)
    return registry

SERVICE_NAME = os.getenv("GYL_SERVICE_NAME", "gylapi")
SERVICE_ENV = os.getenv("GYL_ENV", "unknown")
STARTED_AT = time.time()

PROBE_TIMEOUT_SECONDS = 2.0


@dataclass
class ProbeResult:
    name: str
    ok: bool
    detail: str = ""
    latency_ms: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "detail": self.detail,
            "latency_ms": self.latency_ms,
        }


Probe = Callable[[], Awaitable[ProbeResult] | ProbeResult]


class ReadinessRegistry:
    """可插拔的就绪探针注册表。阶段 1 接入 DB/Redis 后在此注册。"""

    def __init__(self) -> None:
        self._probes: dict[str, Probe] = {}

    def register(self, name: str, probe: Probe) -> None:
        self._probes[name] = probe

    def unregister(self, name: str) -> None:
        self._probes.pop(name, None)

    async def check(self) -> tuple[bool, list[ProbeResult]]:
        results: list[ProbeResult] = []
        for name, probe in self._probes.items():
            started = time.perf_counter()
            try:
                value = await asyncio.to_thread(probe)
                if asyncio.iscoroutine(value):
                    value = await asyncio.wait_for(value, timeout=PROBE_TIMEOUT_SECONDS)
                result = value
                result.latency_ms = round((time.perf_counter() - started) * 1000, 2)
            except asyncio.TimeoutError:
                result = ProbeResult(name, False, "probe timeout")
            except Exception as exc:  # 探针自身异常不得导致 readiness 端点 500
                result = ProbeResult(name, False, f"{type(exc).__name__}: {exc}")
            results.append(result)
        return all(item.ok for item in results), results


readiness_registry = ReadinessRegistry()
router = APIRouter(tags=["observability"])


@router.get("/health/liveness", include_in_schema=False)
async def liveness() -> dict[str, Any]:
    return {
        "status": "alive",
        "service": SERVICE_NAME,
        "env": SERVICE_ENV,
        "pid": os.getpid(),
        "uptime_seconds": round(time.time() - STARTED_AT, 2),
    }


@router.get("/health/readiness", include_in_schema=False)
async def readiness() -> Response:
    ok, results = await readiness_registry.check()
    payload = {
        "status": "ready" if ok else "not_ready",
        "service": SERVICE_NAME,
        "env": SERVICE_ENV,
        "checks": [item.as_dict() for item in results],
    }
    return JSONResponse(status_code=200 if ok else 503, content=payload)


@router.get("/metrics", include_in_schema=False)
async def metrics() -> Response:
    if generate_latest is None:
        return Response(
            content="prometheus_client not installed\n",
            status_code=503,
            media_type="text/plain; charset=utf-8",
        )
    registry = _metrics_registry()
    return Response(
        content=generate_latest(registry) if registry is not None else generate_latest(),
        media_type=CONTENT_TYPE_LATEST,
    )


@router.get("/metrics-metadata", include_in_schema=False)
async def metrics_metadata() -> JSONResponse:
    """返回指标中文名称、含义与单位；看板自动读取，无需硬编码。"""
    return JSONResponse(content=metric_metadata())


_DASHBOARD_HTML = Path(__file__).resolve().parent / "static" / "dashboard.html"


@router.get("/dashboard", include_in_schema=False)
async def dashboard() -> Response:
    """自包含指标看板：页面定时抓同源 /metrics，历史存浏览器 localStorage。

    不依赖 Grafana / Prometheus 服务；页面与 /metrics 同源，避免跨域配置。
    """
    if not _DASHBOARD_HTML.is_file():
        return Response(
            content="dashboard.html not found\n",
            status_code=404,
            media_type="text/plain; charset=utf-8",
        )
    return FileResponse(_DASHBOARD_HTML, media_type="text/html; charset=utf-8")


_REHAB_STATIC_DIR = Path(__file__).resolve().parent / "static"

# 统一顶部导航：一处定义，服务端注入到全部康复页面。
# (路径, 名称) 顺序固定；当前页由 current_path 精确匹配高亮。
# 全系统收敛为 4 项：康复排班 / 康复记录 / 康复主数据 / 康复工单。
# 康复记录=历史患者记录（含内嵌评估对比）；模板设计/填单/模板列表并入康复主数据。
_REHAB_NAV_ITEMS = (
    ("/rehab-board", "康复排班"),
    ("/rehab-patient-history", "康复记录"),
    ("/rehab-clinical-admin", "康复主数据"),
    ("/rehab-clinical-workbench", "康复工单"),
)

# 旧地址别名 → 导航高亮目标，保证从任一入口进入都高亮当前主页面。
_REHAB_NAV_ALIASES = {
    "/rehab-forms-board": "/rehab-clinical-admin",
    "/rehab-comparison": "/rehab-patient-history",
    "/rehab-therapist": "/rehab-clinical-workbench",
    "/rehab-assessor": "/rehab-clinical-workbench",
}

# 导航片段自带样式与独立 class（rc-nav），不依赖各页 CSS 变量，全页完全一致。
# 沿用 rehab 页设计语言：橙色 #f45f30 点缀、弹性指示条、focus 环、reduced-motion 兜底。
_REHAB_NAV_CSS = (
    "<style id=\"rc-nav-style\">"
    ".rc-nav{display:flex;gap:2px;background:#fff;border-bottom:2px solid var(--border-l,#e3e8f0);"
    "padding:0 12px;overflow-x:auto}"
    ".rc-nav a{flex:0 0 auto;padding:11px 14px;color:var(--reg,#5b6b7d);text-decoration:none;"
    "font-size:13px;border-bottom:2px solid transparent;margin-bottom:-2px;white-space:nowrap;"
    "transition:color .18s}"
    ".rc-nav a:hover{color:#f45f30}"
    ".rc-nav a.on{color:#f45f30;border-bottom-color:transparent;font-weight:600;position:relative}"
    ".rc-nav a.on::after{content:\"\";position:absolute;left:14px;right:14px;bottom:-2px;height:2px;"
    "border-radius:2px;background:#f45f30;"
    "animation:rc-nav-slide .42s cubic-bezier(.22,1.45,.36,1) both}"
    "@keyframes rc-nav-slide{from{transform:scaleX(0);opacity:0}to{transform:scaleX(1);opacity:1}}"
    "@media(prefers-reduced-motion:reduce){.rc-nav a{transition:none}"
    ".rc-nav a.on::after{animation:none}}"
    "</style>"
)

# 康复系统统一分页工具：独立 JS 文件 + 共享样式，注入到所有康复页面 <head>。
# 网页每页 15 条、手机（<=640px）10 条，支持翻页。样式按语义类 rp-*，不污染业务 CSS。
_REHAB_PAGER_CSS = (
    '<style id="rehab-pager-css">'
    '.rp-pager{display:flex;align-items:center;gap:4px;flex-wrap:wrap;justify-content:flex-end;'
    'margin-top:8px;font-size:12px;color:#606266}'
    '.rp-btn{min-width:30px;height:28px;padding:0 9px;border:1px solid #dcdfe6;background:#fff;'
    'color:#606266;border-radius:4px;cursor:pointer;font-size:12px;transition:border-color .15s,color .15s}'
    '.rp-btn:hover:not(:disabled){border-color:#1890ff;color:#1890ff}'
    '.rp-btn:disabled{opacity:.45;cursor:not-allowed}'
    '.rp-btn.rp-cur{border-color:#1890ff;color:#1890ff;font-weight:600;background:#e8f4ff}'
    '.rp-gap{padding:0 2px;color:#909399}'
    '.rp-info{margin-left:6px;color:#909399}'
    '.rp-jump{margin-left:6px;white-space:nowrap}'
    '.rp-input{width:52px;height:28px;padding:0 6px;border:1px solid #dcdfe6;border-radius:4px;'
    'font-size:12px;color:#606266;outline:none}'
    '.rp-input:focus{border-color:#1890ff}'
    '.rp-size{height:28px;padding:0 6px;border:1px solid #dcdfe6;border-radius:4px;'
    'font-size:12px;color:#606266;background:#fff;outline:none;cursor:pointer}'
    '.rp-size:focus{border-color:#1890ff}'
    '@media(max-width:640px){.rp-pager{justify-content:center}.rp-info,.rp-jump{font-size:11px}}'
    '@media(prefers-reduced-motion:reduce){.rp-btn{transition:none}}'
    '</style>'
)
# 统一注入：自定义弹框组件（替代浏览器 confirm/alert/prompt）+ 分页工具。
_REHAB_PAGER_TAG = ('<script src="/rehab-dialog.js"></script>\n'
                    '<script src="/rehab-pager.js"></script>\n' + _REHAB_PAGER_CSS)

# 匹配新页面现有跨页导航块（整块替换）；各页均为 <nav class="nav">…</nav> 单块。
_RC_NAV_RE = re.compile(r'<nav\s+class="nav"[^>]*>.*?</nav\s*>', re.DOTALL)


def _build_rehab_nav(current_path: str) -> str:
    """生成注入片段：样式 + 4 项导航，当前页加 on 高亮（旧地址归一到主页面）。"""
    active = _REHAB_NAV_ALIASES.get(current_path, current_path)
    links = []
    for path, label in _REHAB_NAV_ITEMS:
        cls = ' class="on"' if path == active else ""
        links.append(f'<a href="{path}"{cls}>{label}</a>')
    return f'<nav class="rc-nav">{"".join(links)}</nav>{_REHAB_NAV_CSS}'


def _inject_rehab_nav(html: str, current_path: str) -> str:
    """把统一导航注入页面：替换已有 .nav 块，或在 .page-wrap 后插入。"""
    nav = _build_rehab_nav(current_path)
    if _RC_NAV_RE.search(html):
        return _RC_NAV_RE.sub(nav, html, count=1)
    # 老页面（排班/文书）原本没有跨页导航：插到 .page-wrap 起始处。
    marker = '<div class="page-wrap">'
    if marker in html:
        return html.replace(marker, marker + "\n" + nav, 1)
    # 兜底：插到 <body> 后。
    return re.sub(r"(<body[^>]*>)", r"\1\n" + nav, html, count=1)


@lru_cache(maxsize=8)
def _read_rehab_html_cached(filename: str, mtime_ns: int, size: int) -> str:
    """按 (文件名, 修改时间, 大小) 缓存静态文本；文件一变缓存键即变，避免页面改完仍返回旧版。"""
    return (_REHAB_STATIC_DIR / filename).read_text(encoding="utf-8")


def _load_rehab_html(filename: str) -> str | None:
    """只读模板缓存：4 worker 各持一份静态文本；页面内容不含进程状态。"""
    path = _REHAB_STATIC_DIR / filename
    if not path.is_file():
        return None
    st = path.stat()
    return _read_rehab_html_cached(filename, st.st_mtime_ns, st.st_size)


# rehab-forms.html 一份 DOM 承载三种入口，服务端只注入 CSS/JS 切换模式：
#   - admin 模式（康复主数据）：保留模板设计/在线填单/模板列表 + 业务主数据，隐藏历史患者；
#   - history 模式（康复记录）：只保留历史患者与内嵌评估对比；
#   - forms 模式：旧地址兼容，等同 admin。
# 管理端已作为 #panel-admin 合并进同一 HTML，作用域 CSS + IIFE 隔离，避免全局名冲突。
_ADMIN_MODE_INJECT = (
    '<style id="rc-admin-mode">'
    '.tabs .tab[data-tab="history"],#panel-history{display:none!important}'
    '</style>'
    '<script>'
    'document.title="康复主数据";'
    'document.addEventListener("DOMContentLoaded",function(){'
    'var h=document.querySelector(".topbar h1");if(h)h.textContent="康复主数据";'
    '});'
    '</script>'
)
_FORMS_MODE_CSS = _ADMIN_MODE_INJECT  # 兼容旧调用名
_HISTORY_MODE_INJECT = (
    '<style id="rc-history-mode">'
    '.tabs{display:none!important}'
    '.panel{display:none!important}'
    '#panel-history{display:block!important}'
    '.rc-nav a[href="/rehab-clinical-admin"]{opacity:.55}'
    '</style>'
    '<script>'
    'document.title="康复记录";'
    'document.addEventListener("DOMContentLoaded",function(){'
    'var h=document.querySelector(".topbar h1");if(h)h.textContent="康复记录";'
    '});'
    '</script>'
)


def _inject_forms_mode(html: str, mode: str) -> str:
    """给 rehab-forms.html 注入模式片段（插在 </head> 前，导航注入之前）。"""
    frag = _HISTORY_MODE_INJECT if mode == "history" else _ADMIN_MODE_INJECT
    if "</head>" in html:
        return html.replace("</head>", frag + "\n</head>", 1)
    return frag + html


def _rehab_page(filename: str, current_path: str, forms_mode: str | None = None) -> Response:
    """统一康复页面入口：注入导航后返回 HTML。forms_mode 仅用于 rehab-forms.html。"""
    raw = _load_rehab_html(filename)
    if raw is None:
        return Response(
            content=f"{filename} not found\n",
            status_code=404,
            media_type="text/plain; charset=utf-8",
        )
    if forms_mode:
        raw = _inject_forms_mode(raw, forms_mode)
    raw = _inject_rehab_nav(raw, current_path)
    # 统一分页工具：所有康复页面可用（网页15/手机10）。
    if "</head>" in raw:
        raw = raw.replace("</head>", _REHAB_PAGER_TAG + "\n</head>", 1)
    return HTMLResponse(content=raw)


@router.get("/rehab-pager.js", include_in_schema=False)
async def rehab_pager_js() -> Response:
    """康复系统统一分页工具脚本（浏览器缓存按文件自动处理）。"""
    path = _REHAB_STATIC_DIR / "rehab-pager.js"
    if not path.is_file():
        return Response(content="", status_code=404)
    return FileResponse(path, media_type="application/javascript; charset=utf-8")


@router.get("/rehab-dialog.js", include_in_schema=False)
async def rehab_dialog_js() -> Response:
    """康复系统统一自定义弹框组件（替代浏览器原生 confirm/alert/prompt）。"""
    path = _REHAB_STATIC_DIR / "rehab-dialog.js"
    if not path.is_file():
        return Response(content="", status_code=404)
    return FileResponse(path, media_type="application/javascript; charset=utf-8")


@router.get("/rehab-board", include_in_schema=False)
async def rehab_board() -> Response:
    """康复排班页面：自包含 HTML，按日期区间查询 /rehab/* 接口。"""
    return _rehab_page("rehab-schedule.html", "/rehab-board")


@router.get("/rehab-forms-board", include_in_schema=False)
async def rehab_forms_board() -> Response:
    """旧地址兼容：等同康复主数据，默认进入模板/主数据视图，导航高亮到康复主数据。"""
    return _rehab_page("rehab-forms.html", "/rehab-forms-board", forms_mode="admin")


@router.get("/rehab-patient-history", include_in_schema=False)
async def rehab_patient_history() -> Response:
    """康复记录：历史患者记录与内嵌评估对比，不再包含模板编辑入口。"""
    return _rehab_page("rehab-forms.html", "/rehab-patient-history", forms_mode="history")


@router.get("/rehab-clinical-workbench", include_in_schema=False)
async def rehab_clinical_workbench() -> Response:
    """康复工单（合并页）：治疗视图 + 评估视图，页内 Tab 切换，移动端自适应。"""
    return _rehab_page("rehab-clinical-workbench.html", "/rehab-clinical-workbench")


@router.get("/rehab-therapist", include_in_schema=False)
async def rehab_therapist() -> Response:
    """旧地址兼容：指向康复工单，默认进入治疗视图。"""
    return _rehab_page("rehab-clinical-workbench.html", "/rehab-therapist")


@router.get("/rehab-assessor", include_in_schema=False)
async def rehab_assessor() -> Response:
    """旧地址兼容：指向康复工单，默认进入评估视图。"""
    return _rehab_page("rehab-clinical-workbench.html", "/rehab-assessor")


@router.get("/rehab-clinical-admin", include_in_schema=False)
async def rehab_clinical_admin() -> Response:
    """康复主数据：业务主数据与模板设计/填单/模板列表在同一页面内 Tab 切换。"""
    return _rehab_page("rehab-forms.html", "/rehab-clinical-admin", forms_mode="admin")


@router.get("/rehab-comparison", include_in_schema=False)
async def rehab_comparison() -> Response:
    """历次评估对比页：同一患者跨住院的量表分数趋势（R17）。"""
    return _rehab_page("rehab-comparison.html", "/rehab-comparison")


# 单条单据只读视图：供「历次评估对比」的单据并排视图用 iframe 加载。
# 复用 rehab-forms.html 的渲染引擎，仅用 CSS 隐藏编辑器外壳与操作按钮，DOM 全保留避免 JS 报错。
# URL 带 ?view_record=<id> 时 rehab-forms.html 的 init() 走精简渲染分支，不初始化编辑器。
_RECORD_VIEW_INJECT = (
    '<style id="rc-record-view">'
    '.topbar,.tabs,main,#cell-quickbar,#cell-ctxmenu,.preview-actions,'
    '.rc-nav,#history-modal{display:none!important}'
    '.preview-shell{position:static!important;display:block!important;padding:0!important;background:#fff!important}'
    '.preview-scroll{overflow:visible!important;padding:0!important;background:#fff!important}'
    '.paper{box-shadow:none!important;margin:0!important}'
    '.page-guide{display:none!important}'
    'body{background:#fff!important}'
    '</style>'
)


def _inject_record_view(html: str) -> str:
    if "</head>" in html:
        return html.replace("</head>", _RECORD_VIEW_INJECT + "\n</head>", 1)
    return _RECORD_VIEW_INJECT + html


@router.get("/rehab-form-view", include_in_schema=False)
async def rehab_form_view() -> Response:
    """单条单据只读渲染页：iframe 内按 view_record 原样展示一张评定单。不注入跨页导航。"""
    raw = _load_rehab_html("rehab-forms.html")
    if raw is None:
        return Response(content="rehab-forms.html not found\n", status_code=404, media_type="text/plain; charset=utf-8")
    return HTMLResponse(content=_inject_record_view(raw))
