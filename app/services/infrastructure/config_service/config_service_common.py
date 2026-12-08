"""ConfigService 拆分后的共享模块级符号：logger、候选应用器别名、来源层权威表。

`ConfigCandidateApplier` 的定义点已上移到中性层 `config/contracts.py`（避开 `config`
反向依赖本包成环），本模块只做包内再导出，不再重复定义。
"""

from __future__ import annotations

import logging

from app.services.infrastructure.config.contracts import ConfigCandidateApplier

logger = logging.getLogger(__name__)

_INLINE_SOURCE_KEY = "inline"


__all__ = ["ConfigCandidateApplier", "logger"]
