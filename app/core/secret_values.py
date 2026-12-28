"""跨调试输出与配置导入共用的凭据正文识别，具体隐藏或拒绝策略由调用方决定。"""

import re

SECRET_VALUE_PATTERNS = (
    re.compile(
        r"-----BEGIN[A-Z ]*PRIVATE KEY-----[A-Za-z0-9+/=\s]*"
        r"(?:-----END[A-Z ]*PRIVATE KEY-----)?"
    ),
    re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]+"),
    re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA)[0-9A-Z]{12,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[abopsr]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"\bsk-(?:[A-Za-z0-9_-]+-)?[A-Za-z0-9]{16,}\b"),
    re.compile(r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{10,}\b"),
    re.compile(r"\bnpm_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE),
    re.compile(
        r"\b(?:AccountKey|SharedAccessSignature|Password|Pwd)\s*=\s*"
        r"[^;\s'\"]+",
        re.IGNORECASE,
    ),
)


def looks_like_secret_value(value: str | None) -> bool:
    if not value:
        return False
    return any(pattern.search(value) is not None for pattern in SECRET_VALUE_PATTERNS)
