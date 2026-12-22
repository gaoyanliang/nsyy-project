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
        # 4 个页面各一个路由模块；同一页面的多个前缀分别注册，URL 与原实现一致。
        from .rehab.schedule.router import router as rehab_router
        from .rehab.workbench.router import router as workbench_router
        from .rehab.master.router import router as forms_router
        from .rehab.master.router import clinical_router as master_clinical_router
        from .rehab.record.router import router as clinical_router
        from .rehab.record.router import forms_router as record_forms_router
        from .rehab.record.comparison_router import router as comparison_router

        app.include_router(rehab_router)
        # 电子文书与排班共用开关；单独注册避免嵌套路由在 FastAPI 下不参与匹配。
        app.include_router(forms_router)
        app.include_router(master_clinical_router)
        # 临床业务（Phase 1-3）与历次评估对比（Phase 4）同开关，单独注册。
        app.include_router(clinical_router)
        app.include_router(record_forms_router)
        app.include_router(workbench_router)
        app.include_router(comparison_router)

    # 内联签名服务：替代已下线的 192.168.3.45:8087，供其他模块/外部调用方
    # 走 HTTP；交接班内部走 service 直调，不经过路由。始终注册，无迁移开关。
    from .signing.router import router as signing_router

    app.include_router(signing_router)
