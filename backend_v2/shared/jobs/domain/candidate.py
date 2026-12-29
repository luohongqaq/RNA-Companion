"""定义调度器扫描和通知时传递的任务标识。

候选只包含定位与并发控制需要的字段，执行前由任务源重新领取。
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class JobCandidate:
    """一条待领任务的钥匙。

    队列里只放这个，不放任务内容：任务内容会过期（可能已经被作废），
    真正的状态永远从库里读。

    Attributes:
        job_id: 任务标识。
        serial_key: 串行键；同一个串行键上同时在途的任务数有上限。
    """

    job_id: str
    serial_key: str
