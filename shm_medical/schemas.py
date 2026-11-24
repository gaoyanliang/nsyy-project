"""Pydantic 请求/响应模型。"""
from datetime import datetime
from typing import Optional, List, Any
from pydantic import BaseModel, Field


# ---------- 认证 ----------
class RegisterRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=50, description="登录账号")
    password_encrypted: str = Field(
        ..., min_length=1, max_length=4096, description="RSA 加密后的密码（Base64）"
    )
    pers_name: str = Field(..., min_length=1, max_length=50, description="姓名")
    comp_name: str = Field(..., min_length=1, max_length=100, description="所属公司")
    location: Optional[str] = Field(None, max_length=100, description="所在地")
    mobile: Optional[str] = Field(None, max_length=20, description="手机号")


class LoginRequest(BaseModel):
    username: str
    password_encrypted: str = Field(
        ..., min_length=1, max_length=4096, description="RSA 加密后的密码（Base64）"
    )


class UserOut(BaseModel):
    pers_id: str
    username: str
    pers_name: str
    comp_name: str
    location: Optional[str] = None
    mobile: Optional[str] = None
    is_admin: bool = False
    created_at: Optional[datetime] = None


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


# ---------- 语音 ----------
class VoiceSaveRequest(BaseModel):
    customer_name: str = Field(..., max_length=100)
    id_card: str = Field(..., max_length=18)
    transcript: str = Field("", description="转写全文")
    audio_key: Optional[str] = Field(None, description="录音文件 storage key")
    duration_seconds: int = Field(0, ge=0)


# ---------- 报告 ----------
class ReportInterpretation(BaseModel):
    report_type: Optional[str] = None
    summary: Optional[str] = None
    findings: Optional[str] = None
    abnormal_items: Optional[List[str]] = None
    recommendations: Optional[str] = None
    raw_text: Optional[str] = None


# ---------- 历史 ----------
class HistoryQuery(BaseModel):
    keyword: Optional[str] = None
    customer_name: Optional[str] = None
    id_card: Optional[str] = None
    page: int = Field(1, ge=1)
    page_size: int = Field(10, ge=1, le=100)


class PageResult(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[dict]
