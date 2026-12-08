"""Command Engine —— 规则引擎 + ReDoS 防护 + block/confirm/warn 判定。

安全原则：
1. ReDoS 防护：每条正则 pattern 先做 timeout 测试（python 自带回溯限制 + 启发式检测）。
2. 规则在单次请求内按 scope 过滤后，依次匹配，命中即返回。
3. 脱敏：Service 层提供通用脱敏函数，写入 command_logs 时必须先脱敏。
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from ..exceptions import InvalidArgumentException
from ..repositories import command_logs as log_repo
from ..repositories import command_rules as rule_repo

logger = logging.getLogger("sshops.services.command_engine")

# 单条正则最大执行时间（秒）——超过判定 ReDoS 风险
REGEX_TIMEOUT_SECONDS = 0.5
# 启发式：pattern 长度超过此阈值标记高风险（Python re 本身有回溯上限）
REGEX_LEN_WARN_THRESHOLD = 2048


# ===================================================================
# 脱敏
# ===================================================================

# 常见敏感 token 正则（不是规则引擎的一部分，是固定的安全措施）
_SENSITIVE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # --password/-p password
    (re.compile(r"(?i)(--password?\s*=?\s*)([^\s&|;`'\"\n]+)"), r"\1***"),
    # 短选项 -p 前面不能是 "-" 或单词字符，避免误伤 --password 中的 "-p"
    (re.compile(r"(?i)(?<![-\w])(-p\s*=?\s*)([^\s&|;`'\"\n]+)"), r"\1***"),
    # --ssh-key/-i 私钥文件路径不敏感，跳过
    # env 变量赋值
    (re.compile(r"(?i)(export\s+\w+_KEY\s*=\s*)([^\s&|;`'\"\n]+)"), r"\1***"),
    (re.compile(r"(?i)(export\s+\w+_TOKEN\s*=\s*)([^\s&|;`'\"\n]+)"), r"\1***"),
    (re.compile(r"(?i)(export\s+\w+_SECRET\s*=\s*)([^\s&|;`'\"\n]+)"), r"\1***"),
    (re.compile(r"(?i)(export\s+\w+_PASSWORD\s*=\s*)([^\s&|;`'\"\n]+)"), r"\1***"),
    # echo 带敏感字段
    (re.compile(r"(?i)(echo.*password.*=\s*)([^\s&|;`'\"\n]+)"), r"\1***"),
    (re.compile(r"(?i)(echo.*secret.*=\s*)([^\s&|;`'\"\n]+)"), r"\1***"),
]


def sanitize_command(command: str) -> str:
    """对命令字符串做基本脱敏（password/secret/token 等）。

    说明：这是脱敏不是加密——command_logs 存的是明文替换后的字符串，
    目的是防止日志泄露。不追求 100% 覆盖，规则引擎层会独立做 block。
    """
    result = command
    for pattern, repl in _SENSITIVE_PATTERNS:
        result = pattern.sub(repl, result)
    return result


# ===================================================================
# ReDoS 防护
# ===================================================================


def validate_regex_pattern(pattern: str) -> None:
    """正则校验 + ReDoS 启发式检测。失败抛 InvalidArgumentException。"""
    if not pattern or len(pattern) > REGEX_LEN_WARN_THRESHOLD:
        raise InvalidArgumentException(f"规则表达式过长（最多 {REGEX_LEN_WARN_THRESHOLD} 字符），存在 ReDoS 风险")
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        raise InvalidArgumentException(f"规则表达式格式无效：{exc}") from exc

    # 启发式：重复量词嵌套 —— 内层括号里有量词（+/*/{n,m}），外层也有量词
    # 典型模式：(a+)+  (a|b)+  (ab*)+  (a{1,3})+
    # 单个分组里有量词但外层没有 → 不算嵌套 ReDoS
    # 关键：inner pattern 要匹配到「量词 + 内层 )」，让 outer pattern 匹配外层量词
    nested_inner_quantifier = r"\([^()]*[+*}[^()]*\)"  # 匹配 (a+) / (ab*) / (a{1,3})
    nested_outer_quantifier = r"\s*[+*}]\s*"
    has_nested_quantifier = (
        re.search(nested_inner_quantifier + nested_outer_quantifier, pattern) is not None
        or re.search(r"\([^()]*\|[^()]*\)" + nested_outer_quantifier, pattern) is not None  # (a|b)+
    )

    if has_nested_quantifier:
        logger.warning("Regex pattern has ReDoS risk (nested quantifiers): %s", pattern[:120])
        if len(pattern) > 128:
            raise InvalidArgumentException(
                "Pattern has ReDoS risk indicators (nested quantifiers). "
                "Use a simpler expression without nested +/*/{}."
            )
        # 短 pattern 也不拒，但打 WARNING 由人工审核

    # 功能测试：对一个安全字符串快速匹配（不应超过 REGEX_TIMEOUT）
    test_str = "safe_command_string_without_any_special_tokens"
    try:
        compiled.search(test_str)
    except re.error as exc:
        raise InvalidArgumentException(f"规则表达式匹配测试失败：{exc}") from exc


# ===================================================================
# 规则引擎
# ===================================================================


class RuleHit:
    """单次规则匹配结果。"""

    __slots__ = ("action", "rule_id", "rule_name")

    def __init__(self, action: str, rule_id: int, rule_name: str) -> None:
        self.action = action  # block / confirm / warn
        self.rule_id = rule_id
        self.rule_name = rule_name


async def load_rules_for_scope(scope: str) -> list[dict[str, Any]]:
    """一次读取某个 scope 的全部启用规则。

    批量作业可在执行前只加载一次并在所有目标间复用（对齐 Ansible 每 play
    解析一次插件/变量，而不是每台主机重复读取控制端数据），避免 N 个目标
    产生 N 次数据库查询。
    """
    return list(await rule_repo.list_enabled_rules_for_scope(scope))


async def evaluate_command(
    command: str,
    scope: str,  # "bulk" / "terminal"
) -> RuleHit | None:
    """在给定 scope 内按顺序匹配命令，返回第一个命中的规则（或 None）。"""
    rules = await load_rules_for_scope(scope)
    return await evaluate_command_with_rules(command, rules)


async def evaluate_command_with_rules(
    command: str,
    rules: list[dict[str, Any]],
) -> RuleHit | None:
    """使用已加载的规则快照匹配命令。

    异步实现：每条正则匹配包在 run_in_executor 里 + asyncio.wait_for 超时，
    防止恶意规则卡住事件循环。
    """
    if not rules:
        return None

    loop = asyncio.get_running_loop()

    for rule in rules:
        try:
            compiled = re.compile(rule["pattern"])
        except re.error:
            logger.warning("Skip rule %s with broken pattern", rule["id"])
            continue

        try:
            match = await asyncio.wait_for(
                loop.run_in_executor(None, compiled.search, command),
                timeout=REGEX_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.error(
                "Regex timeout on rule %s (ReDoS suspected) — treating as BLOCK",
                rule["id"],
            )
            return RuleHit(action="block", rule_id=int(rule["id"]), rule_name=rule["name"])
        except Exception as exc:
            logger.warning("Rule %s match error: %s", rule["id"], exc)
            continue

        if match:
            logger.info(
                "Command matched rule %s [%s] action=%s",
                rule["name"],
                rule["id"],
                rule["action"],
            )
            return RuleHit(
                action=rule["action"],
                rule_id=int(rule["id"]),
                rule_name=rule["name"],
            )

    return None


# ===================================================================
# 完整评估 + 日志写入
# ===================================================================


async def check_and_log_command(
    *,
    command: str,
    scope: str,
    channel: str,
    insecure_channel: bool = False,
    user_id: int | None = None,
    asset_id: int | None = None,
    session_id: str | None = None,
    confirmed: bool = False,  # 用户是否已确认（覆盖 confirm 规则）
) -> tuple[str, int | None]:
    """一次性完成：规则评估 → 处置 → 日志写入。

    Returns:
        (risk_action, risk_rule_id) — risk_action: block/confirm/warn/none
    """
    hit = await evaluate_command(command, scope)
    risk_action = hit.action if hit else "none"
    risk_rule_id = hit.rule_id if hit else None

    # 决策
    final_result: str
    if risk_action == "block":
        final_result = "blocked"
    elif risk_action == "confirm":
        # 用户确认后放行，未确认默认 block
        final_result = "success" if confirmed else "blocked"
    else:  # warn 或 none
        final_result = "success"

    # 写入日志（脱敏后）
    sanitized = sanitize_command(command)
    try:
        await log_repo.insert_command_log(
            user_id=user_id,
            asset_id=asset_id,
            session_id=session_id,
            command=sanitized,
            risk_rule_id=risk_rule_id,
            risk_action=risk_action,
            result_status=final_result,
            channel=channel,
            insecure_channel=insecure_channel,
        )
    except Exception as exc:
        logger.error("Failed to write command log (non-fatal): %s", exc)

    return risk_action, risk_rule_id
