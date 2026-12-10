"""业务域路由聚合。

每个域由 feature flag 控制是否注册：未开启的域不挂路由，流量仍由旧 Flask 承载。
"""

from __future__ import annotations

from fastapi import FastAPI

from .flags import domain_enabled


def include_domains(app: FastAPI) -> None:
    if domain_enabled("APP_VERSION"):
        from .app_version.router import router as app_version_router

        app.include_router(app_version_router)

    if domain_enabled("DISCHARGE_RISK"):
        from .discharge_risk.response import DrBizError, dr_error_handler
        from .discharge_risk.router import router as dr_router

        app.include_router(dr_router)
        # DR 域失败响应无 data 字段，与全局 LegacyBizError handler 不同。
        # DrBizError 是 LegacyBizError 子类，按 MRO 优先命中本 handler。
        app.add_exception_handler(DrBizError, dr_error_handler)

    if domain_enabled("SHIFT_CHANGE"):
        from .shift_change.router import router as scs_router

        app.include_router(scs_router)

    if domain_enabled("HOSPITAL_CLASS"):
        from .hospital_class.router import router as hosp_class_router

        app.include_router(hosp_class_router)

    if domain_enabled("PRE_HOSPITAL_SYSTEM"):
        from .pre_hospital_system.router import router as phs_router

        app.include_router(phs_router)

    if domain_enabled("REHAB"):
        from .rehab.router import router as rehab_router

        app.include_router(rehab_router)
