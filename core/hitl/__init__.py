"""人工干预：输出修订、审批改单。

与 gate 的区别：gate 管"能不能做"，这里管"人怎么把机器结论改成可执行的结论"。
"""

from core.hitl.revision import (
    apply_revision,
    current_revision_no,
    diff_between,
    list_revisions,
    to_dict,
)

__all__ = ["apply_revision", "current_revision_no", "diff_between", "list_revisions", "to_dict"]
