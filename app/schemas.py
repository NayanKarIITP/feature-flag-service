from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

SlugKey = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")]
FlagType = Literal["boolean", "string", "number", "json"]
Operator = Literal["equals", "in", "not_in", "contains", "starts_with", "gt", "lt"]
TOTAL_ROLLOUT_WEIGHT = 100_000


def _is_valid_variation_value(flag_type: FlagType, value: Any) -> bool:
    if flag_type == "boolean":
        return isinstance(value, bool)
    if flag_type == "string":
        return isinstance(value, str)
    if flag_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return True


class ProjectCreate(BaseModel):
    key: SlugKey
    name: str = Field(min_length=1, max_length=120)


class ProjectOut(BaseModel):
    id: UUID
    key: str
    name: str
    created_at: datetime


class EnvironmentCreate(BaseModel):
    key: SlugKey
    name: str = Field(min_length=1, max_length=120)


class EnvironmentOut(BaseModel):
    id: UUID
    project_id: UUID
    key: str
    name: str
    version: int
    created_at: datetime


class ApiKeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    role: Literal["admin", "sdk"]
    environment_key: str | None = None

    @model_validator(mode="after")
    def check_role_scope(self) -> "ApiKeyCreate":
        if self.role == "sdk" and not self.environment_key:
            raise ValueError("environment_key is required for sdk keys")
        if self.role == "admin" and self.environment_key is not None:
            raise ValueError("admin keys cannot be scoped to an environment")
        return self


class ApiKeyOut(BaseModel):
    id: UUID
    name: str
    key_prefix: str
    role: Literal["admin", "sdk"]
    project_id: UUID | None
    environment_id: UUID | None
    revoked_at: datetime | None
    created_at: datetime


class ApiKeyCreatedOut(ApiKeyOut):
    raw_key: str


class Variation(BaseModel):
    key: SlugKey
    value: Any


class RolloutSlice(BaseModel):
    variation: str
    weight: int = Field(ge=0, le=TOTAL_ROLLOUT_WEIGHT)


class ServeRule(BaseModel):
    variation: str | None = None
    rollout: list[RolloutSlice] | None = None

    @model_validator(mode="after")
    def check_target_mode(self) -> "ServeRule":
        has_variation = self.variation is not None
        has_rollout = self.rollout is not None
        if has_variation == has_rollout:
            raise ValueError("Provide exactly one of 'variation' or 'rollout'")
        if self.rollout is not None:
            if not self.rollout:
                raise ValueError("rollout must not be empty")
            total = sum(s.weight for s in self.rollout)
            if total != TOTAL_ROLLOUT_WEIGHT:
                raise ValueError(f"rollout weights must sum to {TOTAL_ROLLOUT_WEIGHT}, got {total}")
        return self


class Clause(BaseModel):
    attribute: str = Field(min_length=1, max_length=120)
    operator: Operator
    value: Any

    @model_validator(mode="after")
    def check_operator_value(self) -> "Clause":
        if self.operator in ("in", "not_in") and not isinstance(self.value, list):
            raise ValueError(f"operator '{self.operator}' requires a list value")
        if self.operator in ("contains", "starts_with") and not isinstance(self.value, str):
            raise ValueError(f"operator '{self.operator}' requires a string value")
        if self.operator in ("gt", "lt"):
            if isinstance(self.value, bool) or not isinstance(self.value, (int, float)):
                raise ValueError(f"operator '{self.operator}' requires a numeric value")
        return self


class TargetingRule(ServeRule):
    id: str | None = None
    clauses: list[Clause] = Field(min_length=1)


class FlagEnvironmentConfigUpdate(BaseModel):
    enabled: bool
    off_variation: str
    targets: dict[str, list[str]] = Field(default_factory=dict)
    rules: list[TargetingRule] = Field(default_factory=list)
    default_rule: ServeRule


class FlagEnvironmentConfigOut(FlagEnvironmentConfigUpdate):
    environment_key: str
    updated_at: datetime


class FlagCreate(BaseModel):
    key: SlugKey
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    flag_type: FlagType
    variations: list[Variation] = Field(min_length=1)
    off_variation: str
    default_variation: str

    @model_validator(mode="after")
    def validate_variations(self) -> "FlagCreate":
        keys: set[str] = set()
        for v in self.variations:
            if v.key in keys:
                raise ValueError(f"Duplicate variation key '{v.key}'")
            keys.add(v.key)
            if not _is_valid_variation_value(self.flag_type, v.value):
                raise ValueError(
                    f"Variation '{v.key}' value does not match flag_type '{self.flag_type}'"
                )
        if self.off_variation not in keys:
            raise ValueError(f"off_variation '{self.off_variation}' not found in variations")
        if self.default_variation not in keys:
            raise ValueError(
                f"default_variation '{self.default_variation}' not found in variations"
            )
        return self


class FlagOut(BaseModel):
    id: UUID
    project_id: UUID
    key: str
    name: str
    description: str
    flag_type: FlagType
    variations: list[Variation]
    created_at: datetime
    updated_at: datetime
    environments: list[FlagEnvironmentConfigOut] = Field(default_factory=list)


class SdkFlagOut(BaseModel):
    key: str
    flag_type: FlagType
    variations: list[Variation]
    enabled: bool
    off_variation: str
    targets: dict[str, list[str]]
    rules: list[TargetingRule]
    default_rule: ServeRule


class SdkConfigOut(BaseModel):
    project_key: str
    environment_key: str
    version: int
    flags: list[SdkFlagOut]


class EvaluateRequest(BaseModel):
    key: str = Field(min_length=1, max_length=256)
    attributes: dict[str, Any] = Field(default_factory=dict)
    flag_keys: list[str] | None = None


class EvaluatedFlagOut(BaseModel):
    variation: str
    value: Any
    reason: str


class EvaluateResponse(BaseModel):
    project_key: str
    environment_key: str
    version: int
    flags: dict[str, EvaluatedFlagOut]


class StaleFlagEnvOut(BaseModel):
    environment_key: str
    state: Literal["off", "uniform", "targeted"]
    serving: str | None = Field(
        default=None,
        description="Variation every user receives when state is 'off' or 'uniform'.",
    )


class StaleFlagOut(BaseModel):
    key: str
    name: str
    flag_type: FlagType
    last_changed: datetime
    days_unchanged: int
    environments: list[StaleFlagEnvOut]
    removable: bool
    suggestion: str


class AuditLogOut(BaseModel):
    id: UUID
    project_id: UUID
    environment_id: UUID | None
    actor_key_id: UUID | None
    actor_label: str
    entity_type: str
    entity_key: str
    action: str
    before_state: dict[str, Any] | None
    after_state: dict[str, Any] | None
    created_at: datetime


def validate_flag_env_against_variations(
    config: FlagEnvironmentConfigUpdate,
    variation_keys: set[str],
) -> None:
    """Verify every variation key referenced by off_variation, targets, rules, and default_rule exists."""
    if config.off_variation not in variation_keys:
        raise ValueError(f"Unknown off_variation '{config.off_variation}'")

    seen_users: set[str] = set()
    for var_key, user_ids in config.targets.items():
        if var_key not in variation_keys:
            raise ValueError(f"Unknown target variation '{var_key}'")
        for uid in user_ids:
            if uid in seen_users:
                raise ValueError(f"User '{uid}' is targeted by multiple variations")
            seen_users.add(uid)

    def _check_serve(serve: ServeRule, label: str) -> None:
        if serve.variation is not None and serve.variation not in variation_keys:
            raise ValueError(f"Unknown variation '{serve.variation}' in {label}")
        if serve.rollout is not None:
            for slice_item in serve.rollout:
                if slice_item.variation not in variation_keys:
                    raise ValueError(f"Unknown variation '{slice_item.variation}' in {label}")

    for idx, rule in enumerate(config.rules):
        _check_serve(rule, f"rule[{idx}]")
    _check_serve(config.default_rule, "default_rule")
