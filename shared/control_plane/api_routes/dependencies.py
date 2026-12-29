"""Shared dependencies and request normalization for Control Plane routes."""

from collections.abc import AsyncGenerator, Callable
from typing import Any

from ..store_factory import ControlPlaneStores
from ..unit_of_work import ControlPlaneUnitOfWork

StoresDependency = Callable[[], AsyncGenerator[ControlPlaneStores, None]]
UnitOfWorkDependency = Callable[[], AsyncGenerator[ControlPlaneUnitOfWork, None]]
CompanyResolver = Callable[[str | None], str]


def clean_string(value: Any) -> str:
    return str(value or "").strip()


def clean_optional_string(value: Any) -> str | None:
    if value is None:
        return None
    return str(value).strip() or None


def clean_actor_id(value: Any) -> str:
    return str(value or "api").strip() or "api"


def clean_string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise ValueError("must be a list")
    return [str(item).strip() for item in value if str(item).strip()]
