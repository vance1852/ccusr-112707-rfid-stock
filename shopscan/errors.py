"""业务异常。"""


class ProtocolError(ValueError):
    """现场帧不符合 site.json 中登记的协议口径。"""


class StoreOperationError(RuntimeError):
    """门店履约操作违反不变量（重复锁货、取走错件等）。"""


class PickupMismatch(StoreOperationError):
    """柜台要求取走的实物与订单锁定件不一致。"""
