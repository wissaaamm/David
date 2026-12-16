"""Model providers for a single engineering task."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol


ToolCall = Callable[[str, dict], object]


@dataclass(frozen=True)
class Model:
    id: str
    name: str
    effort: str | None = None

    @property
    def family(self):
        return self.id.removesuffix(f"-{self.effort}") if self.effort else self.id


@dataclass(frozen=True)
class ModelResult:
    summary: str
    tool_calls: int
    input_tokens: int
    output_tokens: int
    reported_models: tuple[str, ...] = ()


class Provider(Protocol):
    async def list_models(self) -> list[Model]: ...

    async def check_model(self, model: str) -> None: ...

    async def run(self, model: str, task: str, call: ToolCall) -> ModelResult: ...


def select_model(models: list[Model], requested: str, effort: str | None = None) -> str:
    if not requested:
        raise ValueError("Choose an explicit model ID with --model or engineering.local.toml")
    if effort is not None:
        for model in models:
            if requested in (model.id, model.family) and effort == model.effort:
                return model.id
        raise ValueError(f"Unsupported model and effort: {requested!r}, {effort!r}. Check --list-models.")
    if not any(model.id == requested for model in models):
        if any(model.family == requested for model in models):
            raise ValueError(f"Choose --effort for {requested!r}. Check --list-models.")
        if [model.id for model in models] == ["auto"]:
            raise ValueError(f"Your account offers only --model auto. Cannot select {requested!r}.")
        raise ValueError(f"Unavailable model {requested!r}. Check --list-models for valid IDs.")
    return requested
