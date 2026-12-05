"""hospital_class（院内讲座）域。

单路由 ``POST /gyl/hosp_class/v1``，以 body 的 ``type`` 字段分发 12 种操作。
从老 ``gylmodules/hospital_class/`` 迁移，SQL 全部参数化，业务状态无进程内缓存。
"""
