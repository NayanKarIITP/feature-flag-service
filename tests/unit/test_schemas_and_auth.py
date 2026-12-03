import pytest
from pydantic import ValidationError
from starlette.requests import Request

from app.auth import extract_api_key, generate_api_key, hash_api_key
from app.schemas import (
    FlagCreate,
    FlagEnvironmentConfigUpdate,
    ServeRule,
    TargetingRule,
    validate_flag_env_against_variations,
)


def _make_request(headers: dict[str, str]) -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    return Request(scope)


def test_generate_and_hash_api_key():
    raw_adm, prefix_adm, hash_adm = generate_api_key("admin")
    raw_sdk, prefix_sdk, hash_sdk = generate_api_key("sdk")

    assert raw_adm.startswith("ff_adm_")
    assert raw_sdk.startswith("ff_sdk_")
    assert raw_adm.startswith(prefix_adm)
    assert raw_sdk.startswith(prefix_sdk)
    assert hash_adm == hash_api_key(raw_adm)
    assert hash_sdk == hash_api_key(raw_sdk)
    assert raw_adm != raw_sdk


def test_extract_api_key_headers():
    assert extract_api_key(_make_request({"Authorization": "Bearer secret_123"})) == "secret_123"
    assert extract_api_key(_make_request({"X-API-Key": "secret_456"})) == "secret_456"
    assert extract_api_key(_make_request({})) is None


def test_flag_create_rejects_bool_for_number_type():
    with pytest.raises(ValidationError):
        FlagCreate(
            key="discount-rate",
            name="Discount Rate",
            flag_type="number",
            variations=[{"key": "a", "value": True}, {"key": "b", "value": 10}],
            off_variation="a",
            default_variation="b",
        )


def test_flag_create_rejects_unknown_off_variation():
    with pytest.raises(ValidationError):
        FlagCreate(
            key="new-checkout",
            name="New Checkout",
            flag_type="boolean",
            variations=[{"key": "on", "value": True}, {"key": "off", "value": False}],
            off_variation="missing",
            default_variation="on",
        )


def test_rollout_weights_must_sum_to_100000():
    with pytest.raises(ValidationError):
        ServeRule(rollout=[{"variation": "on", "weight": 50_000}])

    valid = ServeRule(
        rollout=[
            {"variation": "on", "weight": 10_000},
            {"variation": "off", "weight": 90_000},
        ]
    )
    assert len(valid.rollout) == 2


def test_clause_operator_validation():
    with pytest.raises(ValidationError):
        TargetingRule(
            clauses=[{"attribute": "city", "operator": "in", "value": "Mumbai"}],
            variation="on",
        )
    with pytest.raises(ValidationError):
        TargetingRule(
            clauses=[{"attribute": "age", "operator": "gt", "value": True}],
            variation="on",
        )


def test_validate_flag_env_rejects_duplicate_targeted_user():
    config = FlagEnvironmentConfigUpdate(
        enabled=True,
        off_variation="off",
        targets={"on": ["user-1"], "off": ["user-1"]},
        rules=[],
        default_rule={"variation": "off"},
    )
    with pytest.raises(ValueError, match="targeted by multiple variations"):
        validate_flag_env_against_variations(config, {"on", "off"})
