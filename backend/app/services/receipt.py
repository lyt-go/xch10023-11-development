"""完成回执领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

签收回执是否推进结案由独立核对凭证决定，具体校验在资源路由与
``app.review`` 中完成，本模块只保留通用骨架。
"""
from __future__ import annotations

from app.services.base import BaseModuleService


class ReceiptService(BaseModuleService):
    MODULE = "receipt"
    ENTITY = "完成回执"
    OPERATION_TERM = "签收回执"
    ACTION_HOLD = None
    LIST_FIELDS = ["投递编号", "回执内容", "确认时刻", "登记编号", "负责人", "生效版本", "附注"]
    REQUIRED_FIELDS = ["投递编号", "回执内容", "确认时刻"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"签收回执": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
