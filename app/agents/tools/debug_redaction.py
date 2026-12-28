from __future__ import annotations

import re
from collections.abc import Mapping

from app.core.secret_values import SECRET_VALUE_PATTERNS, looks_like_secret_value

REDACTION_PLACEHOLDER = "<redacted: possible secret>"
REDACTION_NOTICE = (
    "部分值因变量名或内容疑似凭据而被隐藏；请改用类型、长度或空值判断完成调试。"
)

_SENSITIVE_NAMES = frozenset(
    {
        "accesskey",
        "accesskeyid",
        "accesstoken",
        "accountkey",
        "adminpassword",
        "anthropicapikey",
        "apikey",
        "apikeys",
        "apisecret",
        "apitoken",
        "authorization",
        "auth",
        "awssessiontoken",
        "awssecretaccesskey",
        "bearer",
        "bearertoken",
        "clientsecret",
        "connectionstring",
        "connstr",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "dbpass",
        "dbpasswd",
        "dbpassword",
        "githubtoken",
        "ghtoken",
        "idtoken",
        "jwt",
        "masterkey",
        "npmtoken",
        "oauthtoken",
        "openaiapikey",
        "otp",
        "pass",
        "passphrase",
        "passwd",
        "password",
        "passwords",
        "personalaccesstoken",
        "privatekey",
        "pwd",
        "refreshtoken",
        "rootpassword",
        "sastoken",
        "secret",
        "secretaccesskey",
        "secretkey",
        "secrets",
        "sessionid",
        "sessionkey",
        "sessiontoken",
        "signingkey",
        "slacktoken",
        "sshkey",
        "token",
        "tokens",
        "userpassword",
    }
)

_TRIVIAL_VALUES = frozenset(
    {
        "",
        "none",
        "null",
        "nil",
        "undefined",
        "nan",
        "true",
        "false",
        "0",
        "-1",
        "[]",
        "{}",
        "()",
        "empty",
        "<empty>",
    }
)


def _normalize_name(name: str) -> str:
    return re.sub(r"[\s_-]", "", name.lower())


def _unwrap(value: str) -> str:
    text = value.strip()
    while len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"`":
        text = text[1:-1].strip()
    return text


def is_sensitive_name(name: str | None) -> bool:
    return bool(name) and _normalize_name(name) in _SENSITIVE_NAMES


def expression_mentions_sensitive_name(expression: str) -> bool:
    identifiers = re.findall(r"[A-Za-z_][A-Za-z0-9_-]*", expression)
    return any(is_sensitive_name(identifier) for identifier in identifiers)


def redact_variable_value(name: str | None, value: object) -> tuple[str, bool]:
    text = "" if value is None else str(value)
    if not text or _unwrap(text).lower() in _TRIVIAL_VALUES:
        return text, False
    if is_sensitive_name(name) or looks_like_secret_value(text):
        return REDACTION_PLACEHOLDER, True
    return text, False


def redact_expression_value(expression: str, value: object) -> tuple[str, bool]:
    text = "" if value is None else str(value)
    if not text or _unwrap(text).lower() in _TRIVIAL_VALUES:
        return text, False
    if expression_mentions_sensitive_name(expression) or looks_like_secret_value(text):
        return REDACTION_PLACEHOLDER, True
    return text, False


def redact_free_text(value: str) -> tuple[str, bool]:
    redacted = value
    for pattern in SECRET_VALUE_PATTERNS:
        redacted = pattern.sub(REDACTION_PLACEHOLDER, redacted)
    return redacted, redacted != value


def contains_redaction(value: object) -> bool:
    if isinstance(value, str):
        return REDACTION_PLACEHOLDER in value
    if isinstance(value, Mapping):
        return any(contains_redaction(item) for item in value.values())
    if isinstance(value, list):
        return any(contains_redaction(item) for item in value)
    return False
