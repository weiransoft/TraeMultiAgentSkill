"""融合工程的轻量契约、统一证据与独立双轴评审。

只导出公共数据类型和主要服务；导入本包不会加载任何现有插件、控制器、
DocCodeConsistencyChecker 或外部 LLM SDK。
"""

from .contracts import (
    EXIT_CANCELLED,
    EXIT_FAILED,
    EXIT_FAILURE,
    EXIT_NEEDS_INFO,
    EXIT_OK,
    EXIT_STOP_WHEN,
    EXIT_SUCCESS,
    EXIT_USAGE,
    EXIT_USAGE_ERROR,
    EXIT_USER_CANCELLED,
    EXIT_WAITING,
    EXIT_WAITING_FOR_USER,
    AgentCallResult,
    AttemptContext,
    EvidenceRecord,
    ReviewBundle,
    ReviewFinding,
    ReviewVerdict,
    RunContext,
)
from .evidence import EvidenceStore
from .review import ReviewBundleBuilder, ReviewService

__all__ = [
    "EXIT_OK",
    "EXIT_FAILED",
    "EXIT_USAGE",
    "EXIT_STOP_WHEN",
    "EXIT_WAITING",
    "EXIT_CANCELLED",
    "EXIT_SUCCESS",
    "EXIT_FAILURE",
    "EXIT_USAGE_ERROR",
    "EXIT_NEEDS_INFO",
    "EXIT_WAITING_FOR_USER",
    "EXIT_USER_CANCELLED",
    "RunContext",
    "AttemptContext",
    "AgentCallResult",
    "EvidenceRecord",
    "ReviewFinding",
    "ReviewBundle",
    "ReviewVerdict",
    "EvidenceStore",
    "ReviewBundleBuilder",
    "ReviewService",
]
