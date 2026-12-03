import pytest

from app.evaluator import EvaluationContext, bucket_for_user, evaluate_flag


def _bool_flag(**overrides):
    base = {
        "key": "new-checkout",
        "flag_type": "boolean",
        "variations": [
            {"key": "on", "value": True},
            {"key": "off", "value": False},
        ],
        "enabled": True,
        "off_variation": "off",
        "targets": {},
        "rules": [],
        "default_rule": {"variation": "off"},
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize(
    "name,flag_overrides,user_key,attrs,expected_var,expected_val,expected_reason",
    [
        (
            "flag_disabled_returns_off_even_if_targeted",
            {
                "enabled": False,
                "targets": {"on": ["u-1"]},
                "default_rule": {"variation": "on"},
            },
            "u-1",
            {"city": "Pune"},
            "off",
            False,
            "OFF",
        ),
        (
            "individual_target_beats_rules",
            {
                "targets": {"on": ["u-beta"]},
                "rules": [
                    {
                        "id": "block-pune",
                        "clauses": [{"attribute": "city", "operator": "equals", "value": "Pune"}],
                        "variation": "off",
                    }
                ],
            },
            "u-beta",
            {"city": "Pune"},
            "on",
            True,
            "TARGET_MATCH",
        ),
        (
            "rule_equals_matches",
            {
                "rules": [
                    {
                        "id": "city-eq",
                        "clauses": [{"attribute": "city", "operator": "equals", "value": "Pune"}],
                        "variation": "on",
                    }
                ]
            },
            "u-2",
            {"city": "Pune"},
            "on",
            True,
            "RULE_MATCH:city-eq",
        ),
        (
            "rule_in_and_not_in",
            {
                "rules": [
                    {
                        "id": "in-tiers",
                        "clauses": [
                            {"attribute": "tier", "operator": "in", "value": ["pro", "ent"]},
                            {"attribute": "country", "operator": "not_in", "value": ["RU", "KP"]},
                        ],
                        "variation": "on",
                    }
                ]
            },
            "u-3",
            {"tier": "pro", "country": "IN"},
            "on",
            True,
            "RULE_MATCH:in-tiers",
        ),
        (
            "rule_contains_and_starts_with",
            {
                "rules": [
                    {
                        "id": "email-check",
                        "clauses": [
                            {"attribute": "email", "operator": "contains", "value": "@acme."},
                            {"attribute": "email", "operator": "starts_with", "value": "eng-"},
                        ],
                        "variation": "on",
                    }
                ]
            },
            "u-4",
            {"email": "eng-alice@acme.com"},
            "on",
            True,
            "RULE_MATCH:email-check",
        ),
        (
            "rule_gt_and_lt",
            {
                "rules": [
                    {
                        "id": "age-window",
                        "clauses": [
                            {"attribute": "age", "operator": "gt", "value": 18},
                            {"attribute": "age", "operator": "lt", "value": 30},
                        ],
                        "variation": "on",
                    }
                ]
            },
            "u-5",
            {"age": 24},
            "on",
            True,
            "RULE_MATCH:age-window",
        ),
        (
            "missing_attribute_does_not_match_not_in",
            {
                "rules": [
                    {
                        "id": "not-blocked",
                        "clauses": [
                            {"attribute": "country", "operator": "not_in", "value": ["US"]}
                        ],
                        "variation": "on",
                    }
                ]
            },
            "u-6",
            {},
            "off",
            False,
            "DEFAULT_RULE",
        ),
        (
            "bool_true_does_not_equal_int_one",
            {
                "rules": [
                    {
                        "id": "num-check",
                        "clauses": [{"attribute": "count", "operator": "equals", "value": 1}],
                        "variation": "on",
                    }
                ]
            },
            "u-7",
            {"count": True},
            "off",
            False,
            "DEFAULT_RULE",
        ),
        (
            "first_matching_rule_wins",
            {
                "rules": [
                    {
                        "id": "first",
                        "clauses": [{"attribute": "plan", "operator": "equals", "value": "pro"}],
                        "variation": "off",
                    },
                    {
                        "id": "second",
                        "clauses": [{"attribute": "plan", "operator": "equals", "value": "pro"}],
                        "variation": "on",
                    },
                ],
                "default_rule": {"variation": "on"},
            },
            "u-8",
            {"plan": "pro"},
            "off",
            False,
            "RULE_MATCH:first",
        ),
        (
            "attribute_key_falls_back_to_context_key",
            {
                "rules": [
                    {
                        "id": "staff-prefix",
                        "clauses": [
                            {"attribute": "key", "operator": "starts_with", "value": "staff_"}
                        ],
                        "variation": "on",
                    }
                ]
            },
            "staff_42",
            {},
            "on",
            True,
            "RULE_MATCH:staff-prefix",
        ),
    ],
)
def test_evaluate_flag_table(
    name, flag_overrides, user_key, attrs, expected_var, expected_val, expected_reason
):
    flag = _bool_flag(**flag_overrides)
    res = evaluate_flag(flag, EvaluationContext(key=user_key, attributes=attrs))
    assert res.variation == expected_var, name
    assert res.value == expected_val, name
    assert res.reason == expected_reason, name


def test_rollout_is_deterministic_sticky_and_monotonic():
    users = [f"user-{i}" for i in range(1000)]

    flag_10 = _bool_flag(
        default_rule={
            "rollout": [
                {"variation": "on", "weight": 10_000},
                {"variation": "off", "weight": 90_000},
            ]
        }
    )
    flag_20 = _bool_flag(
        default_rule={
            "rollout": [
                {"variation": "on", "weight": 20_000},
                {"variation": "off", "weight": 80_000},
            ]
        }
    )

    on_at_10_run1 = {
        u for u in users if evaluate_flag(flag_10, EvaluationContext(u, {})).variation == "on"
    }
    on_at_10_run2 = {
        u for u in users if evaluate_flag(flag_10, EvaluationContext(u, {})).variation == "on"
    }
    on_at_20 = {
        u for u in users if evaluate_flag(flag_20, EvaluationContext(u, {})).variation == "on"
    }

    assert on_at_10_run1 == on_at_10_run2
    assert 65 <= len(on_at_10_run1) <= 135
    assert 155 <= len(on_at_20) <= 245
    # Raising 10% -> 20% keeps every user who was already in the 10% group.
    assert on_at_10_run1.issubset(on_at_20)


def test_different_flag_keys_produce_independent_buckets():
    users = [f"user-{i}" for i in range(500)]
    buckets_a = [bucket_for_user("flag-alpha", u) for u in users]
    buckets_b = [bucket_for_user("flag-beta", u) for u in users]
    assert buckets_a != buckets_b
    assert all(0 <= b < 100_000 for b in buckets_a)
