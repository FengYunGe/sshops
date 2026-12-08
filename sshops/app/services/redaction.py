"""命令行敏感信息脱敏。

运维平台的历史命令常内联凭据（如 `-p xxx`、`--token=xxx`），读取作业/定时任务
时统一对命令正文做掩码，避免回显密钥。

策略（第十一轮整改：位置型脱敏）：
1. 敏感长选项（--password/--token/--private-key/--bearer/--user 等）一律掩码；
2. 敏感短选项（-p/-u/-i/-U/-W/-k/-F/-P/-R）掩码，但纯数字端口保留；
3. 长选项值分隔符扩展到空格、等号、冒号（覆盖 `--flag:value`）；
4. key=value / "password":"value" / 裸 key=value（pwd、access_token 等）掩码；
5. 短选项紧贴形式（-pSECRET）掩码，纯数字保留；
6. **URL userinfo 掩码**：`scheme://user:pass@host` → `scheme://user:***@host`；
7. **敏感子命令 + 位置参数**：`redis-cli AUTH xxx`、`az login xxx`、`aws ... --auth-token xxx`；
8. **HTTP 认证头值**：`-H 'Authorization: Bearer xxx'`、`-H "Basic xxx"`；
9. 兜底：疑似高熵串（≥12 位且字母+数字混合）掩码。

只在展示层使用，不能用于落库前改写脚本正文（会影响真实执行）。
"""

from __future__ import annotations

import re

_MASK = "***"

# URL userinfo：scheme://user:password@host 中的密码部分
# 只掩码 userinfo 里的密码（':' 和 '@' 之间），用户名保留
# 不用 look-behind（需要固定宽度），改用捕获组
_URL_USERINFO = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)([^\s/@:#]+):([^\s/@]+)(?=@)")

# user:password 裸值（不是 URL 形式、不是 host:port、不是 scheme://）
# 匹配：短词 + 冒号 + 8-64 位高熵串
# 位置放在 URL_USERINFO 之后，避免跟 scheme://user:pass@host 冲突
# handler 会进一步校验密码部分是否"像密码"（字母+数字混合 或 含特殊字符）
_USER_PASS_BARE = re.compile(
    r"(?<![\w/])"
    r"(?![\w]+://)"  # 排除 scheme:// 开头的片段（http/https/ftp 等）
    r"([A-Za-z][A-Za-z0-9_.-]{0,31})"  # 用户名（首字母，短）
    r":"
    r"([A-Za-z0-9+=#_.!@#$%^&*()\-]{8,64})"  # 密码候选（不含 / 避免吞掉 URL 路径）
    r"(?![@\d])"  # 后面不是 @（URL 残留）或纯数字（port 映射）
)

# 长选项：--password value / --token=value / --private-key 'value' / --flag:value
# 分隔符：空格、等号、冒号
_LONG_FLAG = re.compile(r"(?i)(?<![\w-])(--[a-z][\w-]*)(\s+|=|:)(\"[^\"]*\"|'[^']*'|[^\s;|&]+)")
# 短选项：-p value / -u=value / -i 'value' / -U value / -W value / -k value 等
_SHORT_FLAG = re.compile(r"(?<![\w-])(-[puiUWFPRk])(\s+|=|:)(\"[^\"]*\"|'[^']*'|[^\s;|&]+)")
# 紧贴短选项：-pSECRET（不含空格）；纯数字视为端口，保留
_SHORT_ATTACHED = re.compile(r"(?<![\w-])(-[puiUWFPRk])([^\s=:;|&]+)")
# key=value / "password":"value" / password=value（裸 key 也匹配，只要 key 在敏感列表里）
# 注意：故意去掉通用词 key / credentials——高频出现于 YAML、grep、echo key:value 等正常语境
# --key value 这类长选项仍由 _LONG_FLAG 处理（查 _SENSITIVE_LONG）
_KV = re.compile(
    r"(?i)(?<![\w-])([\"']?)"
    r"(password|passwd|pass|pwd|token|access[_-]?token|session[_-]?token|secret|secret[_-]?key"
    r"|api[_-]?key|apikey|private[_-]?key|credential|creds|auth|bearer)"
    r"\1(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s;|&,}]+)"
)
# 敏感子命令 + 位置参数：AUTH xxx / LOGIN xxx / signin xxx / authenticate xxx
# 覆盖 redis-cli AUTH、az login、docker login 等。
# 注意：故意不含 password / passwd——这俩词在正常命令中高频出现
# （password policy、password change、passwd user），误杀面太大。
_CMD_ARG = re.compile(r"(?i)(?<![\w.-])(auth|login|signin|authenticate)\s+(\S+)")
# HTTP 认证头值：Authorization: Bearer xxx / Basic xxx / Digest xxx
_AUTH_HEADER = re.compile(r"(?i)(Authorization|authorization)\s*[:=]\s*(Bearer|Basic|Digest|Token|OAuth\s+\S+)\s+(\S+)")
# 独立高熵串（≥12 位，字母+数字混合），低于此阈值容易误伤正常单词
_ENTROPY = re.compile(r"(?<![\w/.:-])([A-Za-z0-9+/=_-]{12,})(?![\w/.:-])")
# 独立全大写词（覆盖 `SECRET` 这类短裸 token）；常见命令词白名单避免误伤
_UPPER_WORD = re.compile(r"(?<![\w/.:-])([A-Z][A-Z0-9_]{5,})(?![\w/.:-])")
_UPPER_ALLOW = {
    "SELECT",
    "INSERT",
    "UPDATE",
    "DELETE",
    "CREATE",
    "DROP",
    "ALTER",
    "GRANT",
    "REVOKE",
    "WHERE",
    "GROUP",
    "ORDER",
    "UNION",
    "VALUES",
    "TABLE",
    "INDEX",
    "VIEW",
    "JOIN",
    "FROM",
    "INTO",
    "SET",
    "NULL",
    "TRUE",
    "FALSE",
    "ERROR",
    "WARNING",
    "INFO",
    "DEBUG",
    "HTTP",
    "HTTPS",
    "SFTP",
    "JSON",
    "YAML",
    "UTF",
    "LINUX",
    "WINDOWS",
    "ENABLED",
    "DISABLED",
    "SUCCESS",
    "FAILED",
    "PENDING",
    "RUNNING",
    "STOPPED",
    "PATH",
    "HOME",
    "SHELL",
    "ENV",
    "USER",
    "HOST",
    "PORT",
    "NAME",
    "VERSION",
    "SYSTEM",
    "SERVER",
    "CLIENT",
    "PROXY",
    "LOCAL",
    "REMOTE",
    "PUBLIC",
    "PRIVATE",
    "DEFAULT",
    "CONFIG",
    "DATA",
    "LOG",
    "CACHE",
    "WORK",
}

_SENSITIVE_LONG = {
    "password",
    "passwd",
    "pass",
    "pwd",
    "token",
    "access-token",
    "access_token",
    "session-token",
    "session_token",
    "secret",
    "secret-key",
    "secret_key",
    "api-key",
    "api_key",
    "apikey",
    "key",
    "auth",
    "auth-token",
    "auth_token",
    "credential",
    "credential-id",
    "credential_id",
    "credential-name",
    "credential_name",
    "credentials",
    "bearer",
    "private-key",
    "private_key",
    "identity",
    "cert",
    "certificate",
    "vault",
    "user",
    "username",
    "api",
    "authkey",
    "auth-key",
    "auth_key",
    "keyfile",
    "key-file",
    "key_file",
    "secretfile",
    "secret-file",
    "secret_file",
    "passphrase",
    "pass-phrase",
    "pass_phrase",
    "cipher",
    "encryption",
    "decryption",
}


def _mask_quoted(value: str) -> str:
    """替换值时保留原引号，避免展示层出现半截引号。"""
    if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
        return f"{value[0]}{_MASK}{value[-1]}"
    return _MASK


def _mask_url_userinfo(match: re.Match[str]) -> str:
    """只掩码 URL userinfo 里的密码部分，scheme 和用户名保留。"""
    scheme = match.group(1)  # scheme://
    user = match.group(2)  # user 或 user:
    return f"{scheme}{user}:{_MASK}"


# 高熵判定：密码候选是否"像密码"
# 字母+数字混合 或 字母+特殊字符混合 或 ≥16 位纯字母/纯数字
def _is_high_entropy(candidate: str) -> bool:
    if len(candidate) < 8:
        return False
    has_alpha = any(c.isalpha() for c in candidate)
    has_digit = any(c.isdigit() for c in candidate)
    has_special = any(not c.isalnum() and c not in "-_" for c in candidate)
    if has_alpha and has_digit:
        return True
    if has_alpha and has_special:
        return True
    if has_digit and has_special:
        return True
    # ≥14 位纯字母/纯数字：长度足以覆盖绝大多数正常单词
    return len(candidate) >= 14


def _mask_user_pass_bare(match: re.Match[str]) -> str:
    """掩码 user:password 裸值中的密码部分（不是 URL 形式）。"""
    password_candidate = match.group(2)
    if not _is_high_entropy(password_candidate):
        return match.group(0)
    return f"{match.group(1)}:{_MASK}"


def _mask_long_flag(match: re.Match[str]) -> str:
    flag, sep = match.group(1), match.group(2)
    if flag.lstrip("-").lower() not in _SENSITIVE_LONG:
        return match.group(0)
    return f"{flag}{sep}{_mask_quoted(match.group(3))}"


def _mask_short_flag(match: re.Match[str]) -> str:
    value = match.group(3)
    # 纯数字或端口格式（如 8080、8080:80、0.0.0.0:8080）保留，避免误伤 -p/-P 的端口映射
    stripped = value.strip("\"'")
    if re.fullmatch(r"\d+", stripped) or re.fullmatch(r"\d+:\d+", stripped) or re.fullmatch(r"[\d.:]+:\d+", stripped):
        return match.group(0)
    return f"{match.group(1)}{match.group(2)}{_mask_quoted(value)}"


def _mask_attached(match: re.Match[str]) -> str:
    value = match.group(2)
    if value.isdigit():
        return match.group(0)
    return f"{match.group(1)}{_MASK}"


def _mask_kv(match: re.Match[str]) -> str:
    quote, key, sep, value = match.group(1), match.group(2), match.group(3), match.group(4)
    return f"{quote}{key}{quote}{sep}{_mask_quoted(value)}"


def _mask_cmd_arg(match: re.Match[str]) -> str:
    """敏感子命令字 后的位置参数掩码，覆盖 redis-cli AUTH xxx 等。"""
    return f"{match.group(1)} {_MASK}"


def _mask_auth_header(match: re.Match[str]) -> str:
    """Authorization 头值掩码：Bearer/Basic/Digest/Token 等。"""
    header, scheme = match.group(1), match.group(2)
    return f"{header}: {scheme} {_MASK}"


def _mask_entropy(match: re.Match[str]) -> str:
    value = match.group(1)
    if value.isdigit():
        return value
    has_alpha = any(c.isalpha() for c in value)
    has_digit = any(c.isdigit() for c in value)
    is_hex = all(c in "0123456789abcdefABCDEF" for c in value) and len(value) >= 24
    if is_hex or (has_alpha and has_digit and len(value) >= 12):
        return _MASK
    return value


def _mask_upper_word(match: re.Match[str]) -> str:
    value = match.group(1)
    return value if value in _UPPER_ALLOW else _MASK


def mask_command_secrets(command: str | None) -> str | None:
    """将命令中的凭据值替换为 ***；None/空串原样返回。

    掩码顺序有依赖：先 URL userinfo（不依赖其他规则），再各类型 flag/KV，
    最后熵值和全大写词兜底。URL userinfo 必须放在第一位，否则冒号分隔的
    long flag 会干扰 scheme:// 的匹配。
    """
    if not command:
        return command
    masked = _URL_USERINFO.sub(_mask_url_userinfo, command)
    masked = _USER_PASS_BARE.sub(_mask_user_pass_bare, masked)
    masked = _AUTH_HEADER.sub(_mask_auth_header, masked)
    masked = _LONG_FLAG.sub(_mask_long_flag, masked)
    masked = _SHORT_FLAG.sub(_mask_short_flag, masked)
    masked = _KV.sub(_mask_kv, masked)
    masked = _CMD_ARG.sub(_mask_cmd_arg, masked)
    masked = _SHORT_ATTACHED.sub(_mask_attached, masked)
    masked = _ENTROPY.sub(_mask_entropy, masked)
    return _UPPER_WORD.sub(_mask_upper_word, masked)
