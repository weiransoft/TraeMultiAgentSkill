"""命令风险分类、显式审批校验与无 shell 安全执行器。

本模块保留旧 :meth:`SmartConfirmation.check` 的 ``AUTO/ASK/DENY`` 三态及
既有黑白名单配置接口，同时为真实 subprocess 入口提供更严格的
:meth:`SmartConfirmation.authorize_execution`：

* 危险命令和无法接受的参数直接 ``DENY``，任何审批都不能改写；
* shell 控制符、管道、重定向、命令替换、后台符号和无法解析的引号返回
  ``ASK``；其中若同时命中危险规则则优先 ``DENY``；
* 未知命令即使风险分为 0 也只能 ``ASK``，不能自动执行；
* 只有结构化 argv 属于明确的测试、lint、只读检查范围，且旧规则也允许，
  才返回 ``AUTO``；
* ``SafeCommandRunner`` 只有在 AUTO，或 ASK 获得绑定命令哈希、run/task、
  cwd 和审批人的有效批准后才启动子进程，并且始终 ``shell=False``。

审计落盘由上层 Evidence 负责。本模块的结果对象携带决策、原因、命中规则、
风险分、命令 SHA-256、run/task/purpose/cwd 与解析后的 argv。
"""
from __future__ import annotations

import datetime as _datetime
import hashlib
import hmac
import json
import os
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Union


class RiskLevel(str, Enum):
    """风险等级。"""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class ConfirmationDecision(str, Enum):
    """确认决策三态。"""

    AUTO = "auto"
    ASK = "ask"
    DENY = "deny"


@dataclass
class ConfirmationResult:
    """命令授权结果。

    前五个字段兼容旧调用方。新增字段均有默认值，因此旧代码按位置构造
    结果仍然可用。``matched_rule`` 与 ``matched_pattern`` 保持同值，分别
    服务新审计命名和旧测试命名。
    """

    decision: ConfirmationDecision
    reason: str
    risk_level: RiskLevel
    risk_score: int
    matched_pattern: str = ""
    command_sha256: str = ""
    matched_rule: str = ""
    purpose: str = ""
    run_id: str = ""
    task_id: str = ""
    cwd: str = ""
    argv: List[str] = field(default_factory=list)
    created_at: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """同步新旧规则字段，并补齐时间与命令指纹。"""
        if not self.matched_rule:
            self.matched_rule = self.matched_pattern
        if not self.matched_pattern:
            self.matched_pattern = self.matched_rule
        if not self.created_at:
            self.created_at = utc_now()

    @property
    def allowed_to_start(self) -> bool:
        """是否为无需额外审批的 AUTO；ASK 必须另行校验批准。"""
        return self.decision == ConfirmationDecision.AUTO

    def to_audit_dict(self) -> Dict[str, Any]:
        """生成适合上层 Evidence 序列化的审计字段。

        这里保留原始命令的脱敏责任给上层统一日志策略；本方法不写文件，
        避免在关键审计尚未由上层持久化时误以为审计已经完成。
        """
        return {
            "decision": self.decision.value,
            "reason": self.reason,
            "matched_rule": self.matched_rule,
            "matched_pattern": self.matched_pattern,
            "risk_level": self.risk_level.value,
            "risk_score": self.risk_score,
            "command_sha256": self.command_sha256,
            "purpose": self.purpose,
            "run_id": self.run_id,
            "task_id": self.task_id,
            "cwd": self.cwd,
            "argv": list(self.argv),
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }


@dataclass
class SafeCommandResult:
    """真实执行器返回值；``started=False`` 表示子进程从未启动。"""

    started: bool
    confirmation: ConfirmationResult
    returncode: Optional[int] = None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    waiting_for_user: bool = False
    error_message: str = ""

    @property
    def success(self) -> bool:
        """仅当进程真实启动且退出码为 0 时成功。"""
        return self.started and self.returncode == 0


def utc_now() -> str:
    """返回带时区的 ISO-8601 UTC 时间。"""
    return _datetime.datetime.now(_datetime.timezone.utc).isoformat()


def command_fingerprint(command: str) -> str:
    """计算命令原文的 SHA-256。

    故意不做空白规范化：审批必须绑定用户实际批准的命令，任何字符变化都
    应产生不同哈希。调用方应传递完整命令，而不是只传可执行文件名。
    """
    if not isinstance(command, str):
        raise TypeError("command 必须是字符串")
    return hashlib.sha256(command.encode("utf-8")).hexdigest()


def score_to_level(score: int) -> RiskLevel:
    """将分值映射到风险等级（兼容旧公共函数）。"""
    if score <= 30:
        return RiskLevel.LOW
    if score <= 70:
        return RiskLevel.MEDIUM
    return RiskLevel.HIGH


def _normalize_cwd(cwd: Union[str, os.PathLike, None]) -> str:
    """把 cwd 转成用于审批绑定的绝对真实路径字符串。"""
    if cwd is None:
        return str(Path.cwd().resolve())
    return str(Path(cwd).expanduser().resolve())


def _parse_timestamp(value: Any) -> Optional[_datetime.datetime]:
    """解析审批中的 ISO-8601 过期时间；无效格式返回 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = _datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_datetime.timezone.utc)
    return parsed.astimezone(_datetime.timezone.utc)


def validate_approval(
    approval: Union[Mapping[str, Any], str, os.PathLike, None],
    command: str,
    *,
    run_id: str = "",
    task_id: str = "",
    cwd: Union[str, os.PathLike, None] = None,
    purpose: str = "",
    now: Optional[_datetime.datetime] = None,
) -> Tuple[bool, str]:
    """校验一条或一组显式命令审批。

    ``approval`` 可以是审批字典，也可以是 ``approvals.json`` 路径。文件
    内容可以是单条对象、数组，或 ``{"approvals": [...]}``。只有 decision
    为 approved、approve 或 allow，审批人非空，命令哈希、run_id、task_id、
    cwd 均匹配，且未撤销/未过期时才有效。

    若审批记录提供了 purpose，则它必须与本次用途一致；旧审批没有 purpose
    字段时不强制要求。DENY 命令应在调用本函数前直接拒绝，不能靠审批放行。
    """
    if approval is None:
        return False, "未提供显式审批"
    candidates: List[Mapping[str, Any]] = []
    if isinstance(approval, Mapping):
        candidates = [approval]
    else:
        try:
            path = Path(approval).expanduser().resolve(strict=True)
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as exc:
            return False, f"无法读取审批文件: {exc}"
        if isinstance(data, Mapping) and isinstance(data.get("approvals"), list):
            raw_candidates = data["approvals"]
        elif isinstance(data, list):
            raw_candidates = data
        elif isinstance(data, Mapping):
            raw_candidates = [data]
        else:
            return False, "审批文件格式无效"
        candidates = [item for item in raw_candidates if isinstance(item, Mapping)]
        if not candidates:
            return False, "审批文件中没有有效记录"

    if not run_id:
        return False, "使用审批恢复 ASK 命令时必须提供当前 run_id"
    fingerprint = command_fingerprint(command)
    expected_cwd = _normalize_cwd(cwd)
    reasons: List[str] = []
    for candidate in candidates:
        valid, reason = _validate_single_approval(
            candidate,
            fingerprint=fingerprint,
            run_id=run_id,
            task_id=task_id,
            cwd=expected_cwd,
            purpose=purpose,
            now=now,
        )
        if valid:
            return True, reason
        reasons.append(reason)
    return False, "没有匹配当前命令、run/task、cwd 和有效期的审批: " + "; ".join(reasons[-3:])


def _validate_single_approval(
    approval: Mapping[str, Any],
    *,
    fingerprint: str,
    run_id: str,
    task_id: str,
    cwd: str,
    purpose: str,
    now: Optional[_datetime.datetime],
) -> Tuple[bool, str]:
    """校验单条审批记录的所有安全绑定字段。"""
    decision = str(approval.get("decision", "")).strip().lower()
    if decision not in ("approved", "approve", "allow"):
        return False, "审批 decision 不是 approved"
    if approval.get("revoked") is True or str(approval.get("status", "")).lower() == "revoked":
        return False, "审批已撤销"
    if not str(approval.get("approved_by", "")).strip():
        return False, "审批缺少 approved_by"
    supplied_hash = str(approval.get("command_sha256", "")).strip().lower()
    if not supplied_hash or not hmac.compare_digest(supplied_hash, fingerprint):
        return False, "命令 SHA-256 不匹配"
    if str(approval.get("run_id", "")) != run_id:
        return False, "run_id 不匹配"
    if str(approval.get("task_id", "")) != task_id:
        return False, "task_id 不匹配"
    supplied_cwd = approval.get("cwd")
    if not supplied_cwd:
        return False, "审批缺少 cwd"
    try:
        if _normalize_cwd(supplied_cwd) != cwd:
            return False, "cwd 不匹配"
    except (OSError, RuntimeError, ValueError) as exc:
        return False, f"审批 cwd 无法解析: {exc}"
    supplied_purpose = approval.get("purpose")
    if supplied_purpose and str(supplied_purpose) != purpose:
        return False, "purpose 不匹配"
    if approval.get("expires_at"):
        expires = _parse_timestamp(approval.get("expires_at"))
        if expires is None:
            return False, "expires_at 不是合法 ISO-8601 时间"
        current = now or _datetime.datetime.now(_datetime.timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=_datetime.timezone.utc)
        if current.astimezone(_datetime.timezone.utc) >= expires:
            return False, "审批已过期"
    return True, "显式审批与当前命令及上下文匹配"


class SmartConfirmation:
    """黑白名单、风险评分与真实执行授权策略。"""

    # 旧黑名单保持不变，确保已有危险命令测试继续命中。新的结构化危险
    # 规则在授权和 check 中额外执行，覆盖普通 rm -rf、任意 push 等。
    DEFAULT_BLACKLIST: Tuple[str, ...] = (
        r"\brm\s+-rf\s+/\s",
        r"\brm\s+-rf\s+/\s*$",
        r"\brm\s+-rf\s+~",
        r"\brm\s+-rf\s+\*",
        r"\brm\s+-rf\s+/etc",
        r"\brm\s+-rf\s+/var",
        r"\brm\s+-rf\s+/usr",
        r"\brm\s+-rf\s+/bin",
        r"\brm\s+-rf\s+/sbin",
        r"\brm\s+-rf\s+/boot",
        r"\brm\s+-rf\s+/lib",
        r"\brm\s+-rf\s+/lib64",
        r"\brm\s+-rf\s+/opt",
        r"\brm\s+-rf\s+/root",
        r"\brm\s+-rf\s+/home",
        r"\bgit\s+push\s+(--force|-f)\b",
        r"\bgit\s+reset\s+--hard\s+origin",
        r"\bgit\s+clean\s+-fd\b",
        r"\bgit\s+clean\s+-fdx\b",
        r"\bdd\s+if=",
        r"\bmkfs\b",
        r">\s*/dev/sd[a-z]",
        r">\s*/dev/nvme",
        r"\bdrop\s+(database|table|schema|view|index|function|procedure|trigger)\b",
        r"\btruncate\s+table\b",
        r"\btruncate\s+\w+\s*;",
        r"\bcurl\s+.*\|\s*bash\b",
        r"\bcurl\s+.*\|\s*sh\b",
        r"\bwget\s+.*\|\s*bash\b",
        r"\bwget\s+.*\|\s*sh\b",
        r"\bchmod\s+-R\s+777\s+/",
        r"\bchmod\s+777\s+/",
        r":\(\)\s*\{\s*:\|:\s*&\s*\}\s*;\s*:",
        r"\bsudo\s+rm\b",
        r"\bsudo\s+dd\b",
        r"\bsudo\s+mkfs\b",
        r"\bsudo\s+chmod\s+777\s+/",
        r"\bsudo\s+chown\s+-R\s+",
        r"\bsudo\s+kill\b",
        r"\bsudo\s+killall\b",
        r"\bsudo\s+shutdown\b",
        r"\bsudo\s+reboot\b",
        r"\bsudo\s+halt\b",
        r"\bsudo\s+init\b",
        r"\bsudo\s+apt\b",
        r"\bsudo\s+apt-get\b",
        r"\bsudo\s+yum\b",
        r"\bsudo\s+dnf\b",
        r"\bsudo\s+pip\b",
        r"\bsudo\s+npm\b",
        r"\bsudo\s+bash\b",
        r"\bsudo\s+sh\b",
        r"\bkill\s+-9\s+1\b",
        r"\bkill\s+-9\s+0\b",
        r"\bkill\s+-\s*SIGKILL\s+1\b",
        r"\bkillall\s+-9\s+init\b",
        r"\bkillall\s+-9\s+(init|sshd|systemd|kthreadd)\b",
        r"\bkillall\s+-9\s+python\b",
        r"\bkillall\s+-9\s+node\b",
        r"\bpip\s+install\s+.*--force-reinstall",
        r"\bpip\s+install\s+.*--ignore-installed",
        r"\bnpm\s+install\s+-g\s+.*--force",
        r"\bapt[(-get)?]\s+install\s+.*-y\s+--force-yes",
        r"\bshutdown\b",
        r"\breboot\b",
        r"\bhalt\b",
        r"\bpoweroff\b",
        r"\bsystemctl\s+(stop|disable|mask)\s+(ssh|sshd|network|systemd-resolved)\b",
        r"\bbash\s+-i\s+>&\s*/dev/tcp/",
        r"\bnc\s+-l\s+-p\s+",
        r"\bnetcat\s+-l\s+-p\s+",
    )

    # 旧白名单保留给 check()。authorize_execution 还会调用结构化 argv
    # 校验，因此这里出现 git add/commit 也不会让新执行入口放行写操作。
    DEFAULT_WHITELIST: Tuple[str, ...] = (
        r"^python3?\s+-m\s+pytest",
        r"^python3?\s+-m\s+unittest",
        r"^pytest\b",
        r"^npm\s+test\b",
        r"^npm\s+run\s+(test|lint|build|check)",
        r"^yarn\s+test\b",
        r"^pnpm\s+test\b",
        r"^cargo\s+test\b",
        r"^go\s+test\b",
        r"^mvn\s+test\b",
        r"^gradle\s+test\b",
        r"^ruff\b",
        r"^black\b",
        r"^flake8\b",
        r"^mypy\b",
        r"^eslint\b",
        r"^prettier\b",
        r"^git\s+status\b",
        r"^git\s+log\b",
        r"^git\s+diff\b",
        r"^git\s+branch\b",
        r"^git\s+add\b",
        r"^git\s+commit\b",
        r"^git\s+fetch\b",
        r"^ls\b",
        r"^cat\b",
        r"^head\b",
        r"^tail\b",
        r"^find\b",
        r"^grep\b",
        r"^rg\b",
        r"^tree\b",
        r"^pwd\b",
        r"^echo\b",
        r"^wc\b",
    )

    _RISK_PATTERNS: List[Tuple[str, int]] = [
        (r"\brm\s+-rf\b", 50),
        (r"\brm\s+-r\b", 30),
        (r"\brm\s+-f\b", 20),
        (r"\bsudo\b", 30),
        (r"\bchmod\s+", 15),
        (r"\bchown\s+", 15),
        (r"\bgit\s+push\b", 20),
        (r"\bgit\s+reset\b", 20),
        (r"\bgit\s+clean\b", 20),
        (r"\bpip\s+install\b", 10),
        (r"\bnpm\s+install\b", 10),
        (r">\s*/", 20),
        (r"\|\s*bash\b", 40),
        (r"\|\s*sh\b", 40),
        (r"\bsystemctl\b", 20),
        (r"\bkill\s+-9\b", 20),
        (r"\bkillall\b", 20),
        (r"--force\b", 25),
        (r"--hard\b", 25),
    ]

    # 不依赖具体路径的新拒绝规则。正则只用于发现明确危险形态；解析后的
    # argv 还会再检查 git 子命令和 rm 选项，覆盖多余空格与全局 -C。
    _AUTHORIZATION_DENY_PATTERNS: Tuple[Tuple[str, str], ...] = (
        (r"\brm\s+(?:-[A-Za-z]*[rR][A-Za-z]*)(?:\s|$)", "deny:rm_recursive"),
        (r"\bgit\s+push\b", "deny:git_push"),
        (r"\bgh\s+pr\s+create\b", "deny:pr_create"),
        (r"\bgit\s+commit\b", "deny:git_commit"),
        (r"\bgit\s+clean\b", "deny:git_clean"),
        (r"\bgit\s+reset\b", "deny:git_reset"),
        (r"\bgit\s+stash\b", "deny:git_stash"),
        (r"\bgit\s+checkout\s+(?:--\s+)?\.(?:\s|$)", "deny:git_checkout_dot"),
        (r"\bgit\s+restore\s+(?:--\s+)?\.(?:\s|$)", "deny:git_restore_dot"),
        (r"\bgit\s+branch\s+.*(?:\s|^)-D(?:\s|$)", "deny:git_branch_force_delete"),
        (r"\bdd\s+if=", "deny:dd_write"),
        (r"\bmkfs(?:\.\w+)?\b", "deny:mkfs"),
        (r"\bdrop\s+(?:table|database|schema)\b", "deny:drop_sql"),
        (r"\btruncate\s+table\b", "deny:truncate_sql"),
    )

    def __init__(
        self,
        blacklist: Optional[Sequence[str]] = None,
        whitelist: Optional[Sequence[str]] = None,
        auto_threshold: int = 0,
    ):
        """初始化策略；自定义名单为 None 时使用默认规则。"""
        self._blacklist: Tuple[str, ...] = tuple(blacklist) if blacklist else self.DEFAULT_BLACKLIST
        self._whitelist: Tuple[str, ...] = tuple(whitelist) if whitelist else self.DEFAULT_WHITELIST
        self._auto_threshold = max(0, min(100, auto_threshold))
        self._blacklist_re: List[re.Pattern] = [
            re.compile(pattern, re.IGNORECASE) for pattern in self._blacklist
        ]
        self._whitelist_re: List[re.Pattern] = [
            re.compile(pattern, re.IGNORECASE) for pattern in self._whitelist
        ]
        self._risk_re: List[Tuple[re.Pattern, int]] = [
            (re.compile(pattern, re.IGNORECASE), score)
            for pattern, score in self._RISK_PATTERNS
        ]
        self._authorization_deny_re: List[Tuple[re.Pattern, str]] = [
            (re.compile(pattern, re.IGNORECASE), rule)
            for pattern, rule in self._AUTHORIZATION_DENY_PATTERNS
        ]

    # ------------------------------------------------------------------ #
    # 旧 API                                                              #
    # ------------------------------------------------------------------ #

    def check(self, command: str) -> ConfirmationResult:
        """兼容旧调用的命令分类。

        与旧实现相比有两点安全修正：白名单从 ``search`` 改为从命令开头
        ``match``，避免 ``sudo pytest`` 被自定义 ``pytest`` 规则误放行；
        风险分为 0 的未知命令不再因默认阈值 ``0`` 被自动批准。
        """
        fingerprint = command_fingerprint(command or "")
        if not command or not command.strip():
            return self._result(
                ConfirmationDecision.DENY,
                "空命令",
                RiskLevel.CRITICAL,
                100,
                "empty_command",
                fingerprint,
            )

        dangerous = self._find_dangerous_rule(command, [])
        if dangerous:
            rule, reason = dangerous
            return self._result(
                ConfirmationDecision.DENY,
                reason,
                RiskLevel.CRITICAL,
                100,
                rule,
                fingerprint,
            )
        obfuscated_rule = self._find_obfuscated_shell_payload(command)
        if obfuscated_rule:
            return self._result(
                ConfirmationDecision.DENY,
                "shell -c 载荷经去引号检查后命中危险规则",
                RiskLevel.CRITICAL,
                100,
                obfuscated_rule,
                fingerprint,
            )
        for index, pattern in enumerate(self._blacklist_re):
            if pattern.search(command):
                rule = self._blacklist[index]
                return self._result(
                    ConfirmationDecision.DENY,
                    f"命令命中黑名单模式：{rule}（永远禁止）",
                    RiskLevel.CRITICAL,
                    100,
                    rule,
                    fingerprint,
                )

        control_error, control_rule = scan_shell_controls(command)
        if control_error:
            score = self._calculate_risk(command)
            return self._result(
                ConfirmationDecision.ASK,
                control_error,
                score_to_level(max(score, 40)),
                max(score, 40),
                control_rule,
                fingerprint,
            )

        for index, pattern in enumerate(self._whitelist_re):
            # match 锚定命令起点；默认正则自身带 ^，自定义未带 ^ 时也不
            # 能从 sudo/env 等前缀之后开始匹配。
            if pattern.match(command.strip()):
                rule = self._whitelist[index]
                return self._result(
                    ConfirmationDecision.AUTO,
                    f"白名单操作：{rule}",
                    RiskLevel.LOW,
                    0,
                    rule,
                    fingerprint,
                )

        risk_score = self._calculate_risk(command)
        if risk_score > 0 and risk_score <= self._auto_threshold:
            decision = ConfirmationDecision.AUTO
            reason = f"风险分 {risk_score} 低于等于阈值 {self._auto_threshold}"
        elif risk_score >= 71:
            decision = ConfirmationDecision.ASK
            reason = f"风险分 {risk_score} >= 71，需要用户确认"
        else:
            decision = ConfirmationDecision.ASK
            reason = (
                f"风险分 {risk_score}，命令不在白名单或无法证明安全，"
                "需要用户显式批准"
            )
        return self._result(
            decision,
            reason,
            score_to_level(risk_score),
            risk_score,
            "unknown_or_risk_score",
            fingerprint,
        )

    def check_batch(self, commands: List[str]) -> List[ConfirmationResult]:
        """批量检查命令，返回顺序与输入一致。"""
        return [self.check(command) for command in commands]

    def is_destructive(self, command: str) -> bool:
        """快速判断是否被 DENY。"""
        return self.check(command).decision == ConfirmationDecision.DENY

    # ------------------------------------------------------------------ #
    # 新执行授权 API                                                      #
    # ------------------------------------------------------------------ #

    def authorize_execution(
        self,
        command: str,
        purpose: str = "",
        noninteractive: bool = True,
        run_id: str = "",
        task_id: str = "",
        cwd: Union[str, os.PathLike, None] = None,
    ) -> ConfirmationResult:
        """在真实 subprocess 前进行 fail-closed 授权。

        Args:
            command: 完整命令字符串；只允许引号内的普通字符，不允许真实
                shell 串联、管道、重定向、命令替换或后台控制符。
            purpose: 调用用途，例如 ``verify``、``review``。
            noninteractive: 是否无人交互。无论该值如何，ASK 都不会自动
                执行，必须由 SafeCommandRunner 校验显式审批。
            run_id/task_id/cwd: 写入结果并供审批绑定的上下文。
        """
        fingerprint = command_fingerprint(command or "")
        normalized_cwd = _normalize_cwd(cwd)
        base = {
            "command_sha256": fingerprint,
            "purpose": purpose,
            "run_id": run_id,
            "task_id": task_id,
            "cwd": normalized_cwd,
            "metadata": {"noninteractive": bool(noninteractive)},
        }
        if not command or not command.strip():
            return self._authorization_result(
                ConfirmationDecision.DENY,
                "空命令禁止执行",
                RiskLevel.CRITICAL,
                100,
                "empty_command",
                **base,
            )

        # 先做原始字符串危险检测，确保引号中的 shell -c 载荷、sudo/env
        # 包装以及多余空格变体也不会因无法识别 argv 而漏过。
        dangerous = self._find_dangerous_rule(command, [])
        if dangerous:
            rule, reason = dangerous
            return self._authorization_result(
                ConfirmationDecision.DENY,
                reason,
                RiskLevel.CRITICAL,
                100,
                rule,
                **base,
            )
        for pattern, rule in self._authorization_deny_re:
            if pattern.search(command):
                return self._authorization_result(
                    ConfirmationDecision.DENY,
                    f"命令命中执行禁止规则：{rule}",
                    RiskLevel.CRITICAL,
                    100,
                    rule,
                    **base,
                )
        obfuscated_rule = self._find_obfuscated_shell_payload(command)
        if obfuscated_rule:
            return self._authorization_result(
                ConfirmationDecision.DENY,
                "shell -c 载荷经去引号检查后命中危险规则，禁止执行",
                RiskLevel.CRITICAL,
                100,
                obfuscated_rule,
                **base,
            )
        for index, pattern in enumerate(self._blacklist_re):
            if pattern.search(command):
                rule = self._blacklist[index]
                return self._authorization_result(
                    ConfirmationDecision.DENY,
                    f"命令命中旧黑名单：{rule}",
                    RiskLevel.CRITICAL,
                    100,
                    rule,
                    **base,
                )

        control_error, control_rule = scan_shell_controls(command)
        if control_error:
            risk = max(40, self._calculate_risk(command))
            return self._authorization_result(
                ConfirmationDecision.ASK,
                control_error + "；未获绑定同一命令哈希的显式批准前不得执行",
                score_to_level(risk),
                risk,
                control_rule,
                **base,
            )

        try:
            lexer = shlex.shlex(command, posix=True, punctuation_chars=False)
            lexer.whitespace_split = True
            lexer.commenters = ""
            argv = list(lexer)
        except ValueError as exc:
            return self._authorization_result(
                ConfirmationDecision.ASK,
                f"无法可靠解析命令 argv: {exc}",
                RiskLevel.MEDIUM,
                60,
                "parse_error",
                **base,
            )
        if not argv:
            return self._authorization_result(
                ConfirmationDecision.DENY,
                "命令解析后 argv 为空",
                RiskLevel.CRITICAL,
                100,
                "empty_argv",
                **base,
            )
        base["argv"] = argv

        # 结构化 Git 检查能识别 git -C 等全局选项，也能避免把带危险参数的
        # git branch 当成普通只读分支列表。
        structured_deny = self._structured_dangerous_argv(argv)
        if structured_deny:
            rule, reason = structured_deny
            return self._authorization_result(
                ConfirmationDecision.DENY,
                reason,
                RiskLevel.CRITICAL,
                100,
                rule,
                **base,
            )

        legacy = self.check(command)
        if legacy.decision == ConfirmationDecision.DENY:
            return self._authorization_result(
                ConfirmationDecision.DENY,
                legacy.reason,
                RiskLevel.CRITICAL,
                100,
                legacy.matched_rule or "blacklist",
                **base,
            )

        safe_rule, safe_reason = self._safe_argv_rule(argv)
        if safe_rule and not safe_reason and legacy.decision == ConfirmationDecision.AUTO:
            return self._authorization_result(
                ConfirmationDecision.AUTO,
                f"安全白名单 argv：{safe_rule}",
                RiskLevel.LOW,
                0,
                safe_rule,
                **base,
            )

        risk = max(legacy.risk_score, self._calculate_risk(command))
        if safe_rule:
            reason = (
                f"命令属于测试/检查程序但未满足自动放行条件：{safe_reason}；"
                "需要显式批准"
            )
            rule = safe_rule + ":arguments_or_policy_not_auto"
        elif self._is_wrapper_or_shell(argv):
            reason = "无法证明 wrapper/shell 内部 argv 安全，需要显式批准"
            rule = "wrapper_or_shell_not_auto"
            risk = max(risk, 50)
        else:
            reason = "未知命令不在结构化安全白名单中，风险分 0 也不自动执行"
            rule = "unknown_command_needs_approval"
        return self._authorization_result(
            ConfirmationDecision.ASK,
            reason,
            score_to_level(max(risk, 31)),
            max(risk, 31),
            rule,
            **base,
        )

    def run_authorized(
        self,
        command: str,
        *,
        cwd: Union[str, os.PathLike, None] = None,
        purpose: str = "",
        noninteractive: bool = True,
        run_id: str = "",
        task_id: str = "",
        approval: Union[Mapping[str, Any], str, os.PathLike, None] = None,
        timeout: Optional[float] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> SafeCommandResult:
        """便捷入口：使用当前策略创建 SafeCommandRunner 并执行。"""
        return SafeCommandRunner(self, default_timeout=timeout or 60.0).run(
            command,
            cwd=cwd,
            purpose=purpose,
            noninteractive=noninteractive,
            run_id=run_id,
            task_id=task_id,
            approval=approval,
            timeout=timeout,
            env=env,
        )

    # ------------------------------------------------------------------ #
    # 结果构造与结构化危险识别                                            #
    # ------------------------------------------------------------------ #

    def _result(
        self,
        decision: ConfirmationDecision,
        reason: str,
        level: RiskLevel,
        score: int,
        rule: str,
        fingerprint: str,
    ) -> ConfirmationResult:
        """构造旧 check 结果，同时填充新审计字段。"""
        return ConfirmationResult(
            decision=decision,
            reason=reason,
            risk_level=level,
            risk_score=score,
            matched_pattern=rule,
            matched_rule=rule,
            command_sha256=fingerprint,
        )

    def _authorization_result(
        self,
        decision: ConfirmationDecision,
        reason: str,
        level: RiskLevel,
        score: int,
        rule: str,
        **kwargs: Any,
    ) -> ConfirmationResult:
        """构造 authorize_execution 结果并记录审批所需上下文。"""
        argv = kwargs.pop("argv", [])
        metadata = dict(kwargs.pop("metadata", {}) or {})
        metadata["approval_required"] = decision == ConfirmationDecision.ASK
        metadata["deny_not_approvable"] = decision == ConfirmationDecision.DENY
        return ConfirmationResult(
            decision=decision,
            reason=reason,
            risk_level=level,
            risk_score=score,
            matched_pattern=rule,
            matched_rule=rule,
            argv=argv,
            metadata=metadata,
            **kwargs,
        )

    def _find_dangerous_rule(
        self, command: str, argv: Sequence[str]
    ) -> Optional[Tuple[str, str]]:
        """优先返回明确危险规则及可读原因。"""
        for pattern, rule in self._authorization_deny_re:
            if pattern.search(command):
                return rule, f"命令命中执行禁止规则：{rule}"
        return None

    @staticmethod
    def _basename(token: str) -> str:
        """取得可执行文件 basename，并去掉 Windows 可执行后缀。"""
        name = os.path.basename(token.replace("\\", "/")).lower()
        if name.endswith(".exe"):
            name = name[:-4]
        return name

    def _structured_dangerous_argv(self, argv: Sequence[str]) -> Optional[Tuple[str, str]]:
        """识别正则难以覆盖的 git 全局选项、rm 选项和解释器载荷。"""
        if not argv:
            return None
        executable = self._basename(argv[0])
        if executable in ("bash", "sh", "zsh", "dash", "fish", "cmd", "powershell", "pwsh"):
            # shell -c 的字符串可能包含任意命令；原始危险正则已扫描载荷。
            # 对其他 shell 形态不在这里 DENY，最终由 wrapper 规则 ASK。
            return None
        if executable == "rm":
            for arg in argv[1:]:
                if arg == "--":
                    break
                if arg.startswith("-") and not arg.startswith("--"):
                    flags = arg[1:]
                    if "r" in flags or "R" in flags:
                        return "deny:rm_recursive_argv", "禁止递归 rm，无论目标路径如何"
                if arg in ("--recursive",):
                    return "deny:rm_recursive_argv", "禁止递归 rm"
        if executable in ("env", "sudo", "command", "exec", "nohup", "time"):
            if executable == "env" and any(arg in ("-S", "--split-string") for arg in argv[1:]):
                return "deny:env_split_string", "env -S/--split-string 会二次解析命令，禁止自动执行"
            # 递归检查包装后的真实 argv。env 的 NAME=VALUE 是环境赋值，
            # 不是可执行文件；sudo 的常见选项也需跳过。
            nested = self._unwrap_execution_argv(executable, list(argv[1:]))
            if nested:
                nested_result = self._structured_dangerous_argv(nested)
                if nested_result:
                    rule, reason = nested_result
                    return "wrapped:" + rule, reason
            return None
        if executable in ("bash", "sh", "zsh", "dash", "fish"):
            # shell -c 的载荷已经在原始命令上做过去引号归一化扫描；若
            # 能解析出非 -c 的脚本执行，则不自动放行，交由 wrapper ASK。
            return None
        if executable == "git":
            subcommand, sub_args = self._git_subcommand(argv)
            if subcommand == "push":
                return "deny:git_push_argv", "任何 git push 都禁止自动执行"
            if subcommand in ("clean", "reset", "stash", "commit", "add"):
                return f"deny:git_{subcommand}_argv", f"git {subcommand} 禁止由命令执行入口自动执行"
            if subcommand == "checkout" and self._contains_dot_path(sub_args):
                return "deny:git_checkout_dot_argv", "禁止 git checkout . 或等价全工作区路径"
            if subcommand == "restore" and self._contains_dot_path(sub_args):
                return "deny:git_restore_dot_argv", "禁止 git restore . 或等价全工作区路径"
            if subcommand == "branch":
                force_delete = "-D" in sub_args or (
                    ("-d" in sub_args or "--delete" in sub_args)
                    and ("-f" in sub_args or "--force" in sub_args)
                )
                if force_delete:
                    return "deny:git_branch_force_delete_argv", "禁止强制删除 Git 分支"
        return None

    @staticmethod
    def _unwrap_execution_argv(wrapper: str, args: List[str]) -> List[str]:
        """从 env/sudo/command 等包装器中提取待检查的内层 argv。"""
        index = 0
        if wrapper == "env":
            while index < len(args):
                token = args[index]
                if token in ("-u", "--unset", "-C", "--chdir", "-S", "--split"):
                    index += 2
                    continue
                if token.startswith("-"):
                    index += 1
                    continue
                if "=" in token and not token.startswith("/"):
                    index += 1
                    continue
                break
        elif wrapper == "sudo":
            while index < len(args) and args[index].startswith("-"):
                if args[index] in ("-u", "-g", "-C", "-p", "-r", "-t", "-U"):
                    index += 2
                else:
                    index += 1
        elif wrapper == "time":
            while index < len(args) and args[index].startswith("-"):
                if args[index] in ("-f", "--format", "-o", "--output"):
                    index += 2
                else:
                    index += 1
        else:
            while index < len(args) and args[index].startswith("-"):
                index += 1
        return args[index:]

    @classmethod
    def _find_obfuscated_shell_payload(cls, command: str) -> Optional[str]:
        """扫描 shell ``-c`` 载荷中由引号拼接混淆的危险命令。

        ``shlex`` 会移除 shell 引号，但命令原文中的 ``r""m`` 若直接做
        正则匹配会漏过。这里提取所有 ``-c`` 后的载荷，并同时检查原始与
        去引号拼接形式；无法解析的载荷不在这里猜测，最终仍会 ASK。
        """
        try:
            argv = shlex.split(command, posix=True)
        except ValueError:
            return None
        shells = {"bash", "sh", "zsh", "dash", "fish"}
        for index, token in enumerate(argv[:-1]):
            if token == "-c" and index > 0 and cls._basename(argv[index - 1]) in shells:
                payload = argv[index + 1]
                compact = re.sub(r"['\"]", "", payload)
                candidates = (payload, compact, re.sub(r"\s+", " ", compact))
                for candidate in candidates:
                    if re.search(r"(?:^|[;&|]\s*)rm\s+(?:-[A-Za-z]*[rR])", candidate, re.IGNORECASE):
                        return "deny:shell_c_rm_recursive"
                    if re.search(r"\bgit\s+push\b", candidate, re.IGNORECASE):
                        return "deny:shell_c_git_push"
                    if re.search(r"\bgit\s+(?:clean|reset|stash|commit)\b", candidate, re.IGNORECASE):
                        return "deny:shell_c_git_write"
        return None

    @staticmethod
    def _git_subcommand(argv: Sequence[str]) -> Tuple[str, List[str]]:
        """跳过 git 全局选项定位子命令，用于识别 ``git -C ... push``。"""
        index = 1
        value_options = {
            "-C",
            "-c",
            "--git-dir",
            "--work-tree",
            "--namespace",
            "--super-prefix",
            "--config-env",
            "--exec-path",
        }
        while index < len(argv):
            token = argv[index]
            if not token.startswith("-") or token == "--":
                break
            if token in value_options:
                index += 2
                continue
            if any(token.startswith(option + "=") for option in value_options if option.startswith("--")):
                index += 1
                continue
            index += 1
        if index >= len(argv):
            return "", []
        return argv[index].lower(), list(argv[index + 1 :])

    @staticmethod
    def _contains_dot_path(args: Sequence[str]) -> bool:
        """判断是否包含 ``.``、``./``、``:/`` 或 ``*`` 等全仓等价 pathspec。"""
        return any(arg in (".", "./", ":/", "*") for arg in args)

    @staticmethod
    def _is_wrapper_or_shell(argv: Sequence[str]) -> bool:
        """判断是否为不能直接证明内部 argv 安全的包装器。"""
        if not argv:
            return False
        return SmartConfirmation._basename(argv[0]) in {
            "sudo",
            "env",
            "command",
            "exec",
            "nohup",
            "time",
            "bash",
            "sh",
            "zsh",
            "dash",
            "fish",
            "cmd",
            "powershell",
            "pwsh",
        }

    def _safe_argv_rule(self, argv: Sequence[str]) -> Tuple[str, str]:
        """判断 argv 是否属于自动执行白名单。

        返回 ``(rule, reason)``。rule 非空表示识别为测试/检查程序；是否
         AUTO 还取决于参数验证和旧 ``check()``。不认识的程序返回空 rule。
        """
        if not argv:
            return "", "空 argv"
        executable = self._basename(argv[0])
        args = list(argv[1:])

        if executable in ("python", "python3"):
            if len(args) >= 2 and args[0] == "-m" and args[1] in ("pytest", "unittest"):
                module = args[1]
                bad = self._unsafe_test_args(args[2:])
                if bad:
                    return f"python -m {module}", f"包含需人工判断的参数 {bad}"
                return f"python -m {module}", ""
            return "python", "仅允许 python -m pytest/unittest"

        if executable in ("pytest", "py.test"):
            bad = self._unsafe_test_args(args)
            if bad:
                return "pytest", f"包含需人工判断的参数 {bad}"
            return "pytest", ""

        if executable in ("cargo", "go", "mvn", "gradle"):
            if args and args[0] == "test":
                return f"{executable} test", ""
            return executable, "仅允许 test 子命令"

        if executable in ("npm", "pnpm", "yarn"):
            if args and args[0] == "test":
                return f"{executable} test", ""
            if len(args) >= 2 and args[0] == "run" and args[1] == "test":
                return f"{executable} run test", ""
            if len(args) >= 2 and args[0] == "run" and args[1] == "lint":
                return f"{executable} run lint", ""
            return executable, "仅允许 test/lint 脚本"

        if executable == "ruff":
            if "--fix" in args or "--fix-only" in args or "--unsafe-fixes" in args:
                return "ruff", "禁止自动修复参数"
            return "ruff", ""

        if executable == "black":
            if not any(arg in ("--check", "--diff") for arg in args):
                return "black", "black 会写文件，自动模式仅允许 --check/--diff"
            return "black --check", ""

        if executable == "prettier":
            if "--write" in args or "-w" in args:
                return "prettier", "禁止 --write"
            if not any(arg in ("--check", "--list-different") for arg in args):
                return "prettier", "自动模式仅允许 --check/--list-different"
            return "prettier --check", ""

        if executable in ("flake8", "mypy"):
            return executable, ""

        if executable == "eslint":
            if "--fix" in args or "--fix-type" in args:
                return "eslint", "禁止 --fix"
            return "eslint", ""

        if executable == "git":
            subcommand, sub_args = self._git_subcommand(argv)
            subcommand_index = len(argv) - 1 - len(sub_args)
            global_tokens = argv[1:subcommand_index]
            if global_tokens:
                return "git", "自动模式不允许 -C/--git-dir 等全局选项，cwd 必须由执行器绑定"
            if subcommand in ("status", "log", "diff", "show", "ls-files", "rev-parse"):
                if any(arg.startswith("--output") for arg in sub_args):
                    return f"git {subcommand}", "--output 会写文件"
                if subcommand in ("diff", "show", "log") and any(
                    arg in ("--ext-diff", "--textconv", "--external-diff")
                    for arg in sub_args
                ):
                    return f"git {subcommand}", "外部 diff/textconv 可能执行配置中的程序"
                return f"git {subcommand}", ""
            if subcommand == "branch":
                dangerous = {"-D", "-d", "-m", "-M", "--delete", "--move", "--set-upstream-to"}
                if any(arg in dangerous or arg.startswith("--set-upstream-to=") for arg in sub_args):
                    return "git branch", "branch 写操作或上游修改不能自动执行"
                return "git branch --list", ""
            return f"git {subcommand}", "仅允许只读 Git 子命令"

        read_only = {"ls", "cat", "head", "tail", "pwd", "wc", "echo", "tree", "grep", "rg", "find"}
        if executable in read_only:
            bad = self._unsafe_readonly_args(executable, args)
            if bad:
                return executable, f"包含执行/写入参数 {bad}"
            return executable, ""
        return "", "不在结构化白名单"

    @staticmethod
    def _unsafe_test_args(args: Sequence[str]) -> str:
        """识别测试命令中会启动调试器、清理目录或加载外部插件的参数。"""
        blocked = {
            "--pdb",
            "--trace",
            "--cache-clear",
            "--basetemp",
            "--pdbcls",
            "--override-ini",
        }
        for arg in args:
            if arg in blocked or any(arg.startswith(item + "=") for item in blocked if item.startswith("--")):
                return arg
            if arg in ("-p",) :
                return arg
        return ""

    @staticmethod
    def _unsafe_readonly_args(executable: str, args: Sequence[str]) -> str:
        """阻止只读命令附带执行、删除或输出文件的参数。"""
        if executable == "find":
            blocked = {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprintf", "-fls"}
            for arg in args:
                if arg in blocked or arg.startswith("-fprint"):
                    return arg
        if executable == "rg":
            for arg in args:
                if arg == "--pre" or arg.startswith("--pre=") or arg == "--hostname-bin":
                    return arg
        if executable == "tree" and any(arg == "-o" or arg.startswith("-o") for arg in args):
            return "-o"
        if executable in ("grep", "head", "tail", "cat", "wc"):
            # 这些程序的选项不会创建输出文件；但长选项中若出现显式
            # --output 一类未知能力，则保守交给用户审批。
            for arg in args:
                if arg.startswith("--output") or arg.startswith("--exec"):
                    return arg
        return ""

    def _calculate_risk(self, command: str) -> int:
        """计算 0-100 的静态风险分。"""
        score = 0
        for pattern, weight in self._risk_re:
            if pattern.search(command):
                score += weight
        return min(100, score)

    @staticmethod
    def _score_to_level(score: int) -> RiskLevel:
        """旧私有方法兼容层。"""
        return score_to_level(score)


# 扫描器返回的规则名称与中文原因类型：(错误说明, matched_rule)。
def scan_shell_controls(command: str) -> Tuple[str, str]:
    """识别未被单/双引号保护的 shell 控制符与展开。

    由于执行器使用 ``shell=False``，普通分号即使作为 argv 传入也不会形成
    串联；但需求要求无法确认用户意图时 fail closed，因此统一返回 ASK。
    引号内的 ``;|&<>`` 是普通参数，例如 pytest ``-k 'a;b'``，不会误判。
    """
    quote = ""
    escaped = False
    index = 0
    length = len(command)
    while index < length:
        char = command[index]
        if escaped:
            escaped = False
            index += 1
            continue
        if char == "\\" and quote != "'":
            escaped = True
            index += 1
            continue
        if quote == "'":
            if char == "'":
                quote = ""
            index += 1
            continue
        if quote == '"':
            if char == '"':
                quote = ""
                index += 1
                continue
            if char == "`":
                return "双引号内存在命令替换反引号", "shell_command_substitution"
            if char == "$" and index + 1 < length and command[index + 1] == "(":
                return "双引号内存在 $() 命令替换", "shell_command_substitution"
            if char == "$" and index + 1 < length and (
                command[index + 1].isalnum() or command[index + 1] in "_{"
            ):
                return "双引号内存在尚未解析的变量展开", "shell_variable_expansion"
            index += 1
            continue

        if char in ("'", '"'):
            quote = char
            index += 1
            continue
        if char in (";", "|", "&", "<", ">", "\n", "\r"):
            return f"存在未加引号的 shell 控制符 {char!r}", "shell_control_operator"
        if char == "`":
            return "存在反引号命令替换", "shell_command_substitution"
        if char == "$" and index + 1 < length:
            next_char = command[index + 1]
            if next_char == "(":
                return "存在 $() 命令替换", "shell_command_substitution"
            if next_char.isalnum() or next_char in "_{":
                return "存在尚未解析的 shell 变量展开", "shell_variable_expansion"
        if char in ("(", ")"):
            return f"存在 shell 子 shell 控制符 {char!r}", "shell_subshell"
        index += 1
    if quote:
        return "命令引号未闭合，无法可靠解析", "shell_unclosed_quote"
    if escaped:
        return "命令以孤立转义符结尾，无法可靠解析", "shell_trailing_escape"
    return "", ""


class SafeCommandRunner:
    """授权后以 argv 启动子进程的唯一推荐入口。"""

    def __init__(
        self,
        confirmation: Optional[SmartConfirmation] = None,
        default_timeout: float = 60.0,
    ):
        """注入策略和默认超时；测试可传入自定义黑白名单策略。"""
        self.confirmation = confirmation or SmartConfirmation()
        self.default_timeout = max(0.1, float(default_timeout))

    def run(
        self,
        command: str,
        *,
        cwd: Union[str, os.PathLike, None] = None,
        purpose: str = "",
        noninteractive: bool = True,
        run_id: str = "",
        task_id: str = "",
        approval: Union[Mapping[str, Any], str, os.PathLike, None] = None,
        timeout: Optional[float] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> SafeCommandResult:
        """执行命令前强制授权，并在 ASK 时校验显式审批。

        DENY 永不启动；ASK 只有审批有效才启动；AUTO 直接启动。启动失败、
        超时或 cwd 无效均返回 ``started=False`` 或真实异常结果，不会伪装
        成测试成功。``env`` 若提供则作为完整环境，否则继承当前环境并
        关闭 Git 分页器，避免只读命令挂起。
        """
        normalized_cwd = _normalize_cwd(cwd)
        decision = self.confirmation.authorize_execution(
            command,
            purpose=purpose,
            noninteractive=noninteractive,
            run_id=run_id,
            task_id=task_id,
            cwd=normalized_cwd,
        )
        if decision.decision == ConfirmationDecision.DENY:
            return SafeCommandResult(
                started=False,
                confirmation=decision,
                error_message=decision.reason,
            )

        approval_metadata: Dict[str, Any] = {}
        if decision.decision == ConfirmationDecision.ASK:
            valid, approval_reason = validate_approval(
                approval,
                command,
                run_id=run_id,
                task_id=task_id,
                cwd=normalized_cwd,
                purpose=purpose,
            )
            approval_metadata["approval_valid"] = valid
            approval_metadata["approval_message"] = approval_reason
            decision.metadata.update(approval_metadata)
            if not valid:
                decision.reason = decision.reason + "；" + approval_reason
                return SafeCommandResult(
                    started=False,
                    confirmation=decision,
                    waiting_for_user=True,
                    error_message=decision.reason,
                )

        argv = decision.argv
        if not argv:
            # 正常授权路径应已填充 argv；这里再次 fail closed，防止未来
            # 新增决策分支时以空 argv 启动意外进程。
            decision.decision = ConfirmationDecision.DENY
            decision.reason = "授权结果缺少 argv，拒绝启动"
            decision.metadata["deny_not_approvable"] = True
            return SafeCommandResult(started=False, confirmation=decision, error_message=decision.reason)
        if not Path(normalized_cwd).is_dir():
            return SafeCommandResult(
                started=False,
                confirmation=decision,
                error_message=f"cwd 不存在或不是目录: {normalized_cwd}",
            )

        child_env = dict(env) if env is not None else os.environ.copy()
        if env is None:
            child_env.setdefault("GIT_PAGER", "cat")
            child_env.setdefault("PAGER", "cat")
        actual_timeout = self.default_timeout if timeout is None else max(0.1, float(timeout))
        try:
            completed = subprocess.run(
                argv,
                cwd=normalized_cwd,
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=actual_timeout,
                check=False,
                env=child_env,
            )
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout or ""
            stderr = exc.stderr or ""
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", "replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", "replace")
            return SafeCommandResult(
                started=True,
                confirmation=decision,
                stdout=stdout,
                stderr=stderr,
                timed_out=True,
                error_message=f"命令执行超时（>{actual_timeout}s）",
            )
        except OSError as exc:
            return SafeCommandResult(
                started=False,
                confirmation=decision,
                error_message=f"无法启动命令 {argv[0]}: {exc}",
            )
        return SafeCommandResult(
            started=True,
            confirmation=decision,
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
            error_message="" if completed.returncode == 0 else f"命令退出码 {completed.returncode}",
        )


__all__ = [
    "SmartConfirmation",
    "ConfirmationDecision",
    "ConfirmationResult",
    "RiskLevel",
    "SafeCommandRunner",
    "SafeCommandResult",
    "score_to_level",
    "command_fingerprint",
    "validate_approval",
    "scan_shell_controls",
]
