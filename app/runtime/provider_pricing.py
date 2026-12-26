"""将本地 LiteLLM 目录中已确认的费率用于同一次请求。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal, localcontext
from hashlib import sha256
from typing import TYPE_CHECKING, cast

from app.runtime.litellm_runtime import load_litellm, local_model_catalog

if TYPE_CHECKING:
    from litellm.types.utils import ModelInfo

    from app.services.infrastructure.provider_usage.models import UsageAttempt


def price_usage(
    row: UsageAttempt, workspace_id: str, *, service_tier: str | None
) -> None:
    if row.status != "succeeded" or service_tier not in {None, "default", "standard"}:
        return
    catalog = local_model_catalog(owner_key=workspace_id)
    entry = catalog.get(f"openai/{row.model}", catalog.get(row.model))
    mode = "embedding" if row.purpose == "embedding" else "chat"
    if not isinstance(entry, Mapping) or entry.get("litellm_provider") != "openai":
        return
    if entry.get("mode") not in (
        {"chat", "responses"} if mode == "chat" else {"embedding"}
    ) or any(
        type(entry.get(key)) not in {int, float}
        for key in ("input_cost_per_token", "output_cost_per_token")
    ):
        return
    quantities = row.quantities
    inputs = quantities.get("input_tokens")
    outputs = quantities.get("output_tokens", 0 if mode == "embedding" else None)
    cached = quantities.get("cache_read_tokens")
    reasoning = quantities.get("reasoning_tokens")
    if (
        inputs is None
        or outputs is None
        or quantities.get("cache_write_tokens")
        or any(
            key in quantities
            for key in (
                "input_audio_tokens",
                "output_audio_tokens",
                "input_image_tokens",
                "output_image_tokens",
            )
        )
    ):
        return
    if (
        mode == "chat"
        and entry.get("supports_prompt_caching") is True
        and cached is None
    ):
        return
    if any("cost_per_reasoning_token" in key for key in entry) and reasoning is None:
        return
    if (cached or 0) > inputs or (reasoning or 0) > outputs:
        return

    load_litellm()
    from litellm.cost.shared.token_cost import get_billed_token_rates
    from litellm.types.utils import Usage

    rates = get_billed_token_rates(
        model=row.model,
        custom_llm_provider="openai",
        model_info=cast("ModelInfo", dict(entry)),
        usage=Usage(
            prompt_tokens=inputs,
            completion_tokens=outputs,
            total_tokens=inputs + outputs,
            prompt_tokens_details={"cached_tokens": cached or 0},
            completion_tokens_details={"reasoning_tokens": reasoning or 0},
        ),
        service_tier=service_tier,
        current_time=datetime.fromisoformat(row.started_at),
    )
    if rates is None:
        return
    parts = (
        (inputs - (cached or 0), rates.input_cost_per_token),
        (cached or 0, rates.cache_read_input_token_cost),
        (outputs - (reasoning or 0), rates.output_cost_per_token),
        (reasoning or 0, rates.output_cost_per_reasoning_token),
    )
    with localcontext() as context:
        context.prec = 80
        amount = sum((count * Decimal(str(rate)) for count, rate in parts), Decimal(0))
    if amount.is_finite() and amount >= 0:
        row.reference["USD"] = format(amount, "f")
        source = json.dumps(dict(entry), sort_keys=True, separators=(",", ":")).encode()
        row.reference_source = "litellm:" + sha256(source).hexdigest()
