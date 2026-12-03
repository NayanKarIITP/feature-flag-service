import hashlib
from dataclasses import dataclass
from typing import Any

TOTAL_BUCKETS = 100_000


@dataclass(frozen=True)
class EvaluationContext:
    key: str
    attributes: dict[str, Any]


@dataclass(frozen=True)
class EvaluationResult:
    flag_key: str
    variation: str
    value: Any
    reason: str


def bucket_for_user(flag_key: str, user_key: str) -> int:
    """Return a deterministic bucket in [0, 100_000) using SHA-1."""
    digest = hashlib.sha1(f"{flag_key}:{user_key}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % TOTAL_BUCKETS


def _safe_equals(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a is b
    return a == b


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _match_clause(clause: dict[str, Any], ctx: EvaluationContext) -> bool:
    attr_name = clause["attribute"]
    if attr_name == "key" and "key" not in ctx.attributes:
        attr_val: Any = ctx.key
    else:
        attr_val = ctx.attributes.get(attr_name)

    if attr_val is None:
        return False

    op = clause["operator"]
    target = clause["value"]

    if op == "equals":
        return _safe_equals(attr_val, target)
    if op == "in":
        return isinstance(target, list) and any(_safe_equals(attr_val, item) for item in target)
    if op == "not_in":
        return isinstance(target, list) and not any(
            _safe_equals(attr_val, item) for item in target
        )
    if op == "contains":
        return isinstance(attr_val, str) and isinstance(target, str) and target in attr_val
    if op == "starts_with":
        return (
            isinstance(attr_val, str) and isinstance(target, str) and attr_val.startswith(target)
        )
    if op == "gt":
        return _is_number(attr_val) and _is_number(target) and attr_val > target
    if op == "lt":
        return _is_number(attr_val) and _is_number(target) and attr_val < target
    return False


def _pick_rollout_variation(
    flag_key: str,
    user_key: str,
    rollout: list[dict[str, Any]],
) -> str:
    bucket = bucket_for_user(flag_key, user_key)
    cursor = 0
    for slice_item in rollout:
        cursor += int(slice_item["weight"])
        if bucket < cursor:
            return slice_item["variation"]
    return rollout[-1]["variation"]


def _resolve_serve_rule(
    flag_key: str,
    user_key: str,
    serve_rule: dict[str, Any],
    variations_by_key: dict[str, Any],
    reason: str,
) -> EvaluationResult:
    if serve_rule.get("variation") is not None:
        var_key = serve_rule["variation"]
    else:
        var_key = _pick_rollout_variation(flag_key, user_key, serve_rule["rollout"])
    return EvaluationResult(
        flag_key=flag_key,
        variation=var_key,
        value=variations_by_key[var_key],
        reason=reason,
    )


def evaluate_flag(flag: dict[str, Any], ctx: EvaluationContext) -> EvaluationResult:
    """Evaluate a single flag config for a user context in strict order:
    1. Flag off -> off_variation
    2. Individual targets -> matched variation
    3. Ordered attribute rules -> first matching rule's variation or rollout
    4. Default rule -> variation or rollout
    """
    flag_key = flag["key"]
    variations_by_key = {v["key"]: v["value"] for v in flag["variations"]}

    if not flag["enabled"]:
        off_key = flag["off_variation"]
        return EvaluationResult(
            flag_key=flag_key,
            variation=off_key,
            value=variations_by_key[off_key],
            reason="OFF",
        )

    for var_key, user_ids in (flag.get("targets") or {}).items():
        if ctx.key in user_ids:
            return EvaluationResult(
                flag_key=flag_key,
                variation=var_key,
                value=variations_by_key[var_key],
                reason="TARGET_MATCH",
            )

    for idx, rule in enumerate(flag.get("rules") or []):
        clauses = rule.get("clauses") or []
        if clauses and all(_match_clause(c, ctx) for c in clauses):
            rule_label = rule.get("id") or str(idx)
            return _resolve_serve_rule(
                flag_key,
                ctx.key,
                rule,
                variations_by_key,
                reason=f"RULE_MATCH:{rule_label}",
            )

    return _resolve_serve_rule(
        flag_key,
        ctx.key,
        flag["default_rule"],
        variations_by_key,
        reason="DEFAULT_RULE",
    )


def evaluate_all_flags(
    flags: list[dict[str, Any]],
    ctx: EvaluationContext,
) -> dict[str, EvaluationResult]:
    return {flag["key"]: evaluate_flag(flag, ctx) for flag in flags}
