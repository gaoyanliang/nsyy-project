"""深港医疗融合模块路由聚合。

main_mz 只需 include 本模块的 router，即可获得 /mz/shm/api 下的全部接口。
"""
from fastapi import APIRouter

from . import auth, history, report, usage, voice

router = APIRouter(prefix="/mz/shm/api")

router.include_router(auth.router)
router.include_router(voice.router)
router.include_router(report.router)
router.include_router(history.router)
router.include_router(usage.router)


@router.get("/health", tags=["系统"], summary="深港医疗融合模块健康检查")
def health():
    return {"status": "ok", "app": "深港医疗融合 主动健康实践基地"}


__all__ = ["router"]
