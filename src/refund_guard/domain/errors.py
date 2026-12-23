"""练习用领域异常。数据库故障和程序错误应原样暴露。"""


class LabError(Exception):
    """预期的业务拒绝。"""


class NotFound(LabError, LookupError):
    """指定的订单、工单或审批任务不存在。"""


class Forbidden(LabError):
    """审批人角色不符合要求。"""


class StaleRequest(LabError):
    """请求版本已过期。"""


class DecisionConflict(LabError):
    """已有不同的决定。"""


class NotApproved(LabError):
    """没有与当前工单版本一致的有效批准。"""


class InvalidAmount(LabError):
    """金额不是正整数分，或与申请不一致。"""


class IdempotencyConflict(LabError):
    """同键异参，或同工单尝试换键再次退款。"""


class InsufficientBalance(LabError):
    """剩余可退金额不足。"""
