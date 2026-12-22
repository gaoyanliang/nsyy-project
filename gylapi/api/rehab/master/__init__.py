"""康复主数据页：模板 JSON 化、拖拽设计器后端、评定映射与治疗项目主数据。

文件职责：schema 模板校验 / converter docx 草稿转换 / store 参数化持久化 /
router HTTP 接口（/rehab/forms 与 /rehab/clinical 两段）。模板按版本不可变存储。
"""

from __future__ import annotations
