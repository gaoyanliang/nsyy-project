"""康复电子文书子模块：模板 JSON 化、拖拽设计器后端与在线填单。

文件职责：schema 模板校验 / converter docx 草稿转换 / store 参数化持久化 /
router HTTP 接口。模板按版本不可变存储，填写值与模板分离。
"""

from __future__ import annotations
