"""Validated configuration for recorded strategy experiments."""

from calendar import monthrange
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ExperimentWindow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: date
    end: date

    @model_validator(mode="after")
    def ordered(self):
        if self.start >= self.end:
            raise ValueError("window start must precede end")
        return self


class WalkForwardFold(BaseModel):
    model_config = ConfigDict(extra="forbid")

    training: ExperimentWindow
    validation: ExperimentWindow
    test: ExperimentWindow

    @model_validator(mode="after")
    def ordered(self):
        if self.training.end >= self.validation.start or self.validation.end >= self.test.start:
            raise ValueError("training, validation and test must be strictly ordered within each fold")
        return self


class WalkForwardSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    folds: list[WalkForwardFold] = Field(min_length=2)
    train_top_k: int = Field(ge=1, strict=True)

    @model_validator(mode="after")
    def chronological(self):
        for previous, current in zip(self.folds, self.folds[1:]):
            if current.test.start <= previous.test.end:
                raise ValueError("walk-forward test windows must be in chronological order without overlap")
            for old, new in ((previous.training, current.training), (previous.validation, current.validation)):
                if new.start < old.start or new.end <= old.end:
                    raise ValueError("training and validation windows must move forward in each fold")
        return self


class RollingCalendar(BaseModel):
    """Plan full calendar months without consuming data or starting jobs."""

    model_config = ConfigDict(extra="forbid")

    start: date
    end: date
    training_months: int = Field(gt=0, strict=True)
    validation_months: int = Field(gt=0, strict=True)
    test_months: int = Field(gt=0, strict=True)
    step_months: int = Field(gt=0, strict=True)
    candidate_count: int = Field(ge=1, le=32, strict=True)
    train_top_k: int = Field(ge=1, strict=True)

    def plan(self) -> dict:
        if self.start.day != 1:
            raise ValueError("start must be the first day of a month")
        if self.step_months < self.test_months:
            raise ValueError("step_months would cause overlapping test windows")
        if self.train_top_k > self.candidate_count:
            raise ValueError("train_top_k exceeds candidate_count")
        months = (self.end.year - self.start.year) * 12 + self.end.month - self.start.month
        if self.end.day == monthrange(self.end.year, self.end.month)[1]:
            months += 1
        width = self.training_months + self.validation_months + self.test_months
        count = 1 + (months - width) // self.step_months
        if count < 2:
            raise ValueError("date range must contain at least two complete folds")
        trials = count * (self.candidate_count + self.train_top_k + 1)
        if trials > 1000:
            raise ValueError("plan exceeds the 1000-trial experiment limit")

        def window(offset: int, length: int) -> ExperimentWindow:
            first = self.start.year * 12 + self.start.month - 1 + offset
            year, month = divmod(first, 12)
            last_year, last_month = divmod(first + length - 1, 12)
            last_day = monthrange(last_year, last_month + 1)[1]
            return ExperimentWindow(
                start=date(year, month + 1, 1), end=date(last_year, last_month + 1, last_day)
            )

        folds = []
        for index in range(count):
            train = index * self.step_months
            validation = train + self.training_months
            test = validation + self.validation_months
            folds.append(WalkForwardFold(
                training=window(train, self.training_months),
                validation=window(validation, self.validation_months),
                test=window(test, self.test_months),
            ))
        walk = WalkForwardSpec(folds=folds, train_top_k=self.train_top_k)
        return {"walk_forward": walk.model_dump(mode="json"), "max_trials": trials}


class ExperimentSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,63}$")
    strategy_id: str = Field(default="main", pattern=r"^[a-z][a-z0-9_]{0,63}$")
    base_revision: int = Field(ge=1)
    validation_revision: int = Field(ge=1)
    candidates: list[dict[str, dict[str, Any]]] = Field(min_length=1, max_length=32)
    training: ExperimentWindow | None = None
    validation: ExperimentWindow | None = None
    test: ExperimentWindow | None = None
    walk_forward: WalkForwardSpec | None = None
    selection_metric: Literal["sharpe", "total_return"] = "sharpe"
    selection_direction: Literal["maximize", "minimize"] = "maximize"
    tie_break: Literal["candidate_order"] = "candidate_order"
    max_trials: int = Field(ge=2, le=1000)
    max_concurrency: Literal[1] = 1
    max_runtime_seconds: int | None = Field(default=None, gt=0, strict=True)
    data_manifest_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def validate_protocol(self):
        if self.walk_forward is not None:
            if any(window is not None for window in (self.training, self.validation, self.test)):
                raise ValueError("walk_forward defines its own windows")
            if self.data_manifest_id is None:
                raise ValueError("walk-forward experiments require a pinned data snapshot")
            if self.walk_forward.train_top_k > len(self.candidates):
                raise ValueError("train_top_k exceeds the number of candidates")
            trials_per_fold = len(self.candidates) + self.walk_forward.train_top_k + 1
            if self.max_trials < len(self.walk_forward.folds) * trials_per_fold:
                raise ValueError("budget must cover training, validation and one test trial in each fold")
        else:
            if self.validation is None or self.test is None:
                raise ValueError("validation and test windows are required")
            if self.training and self.training.end >= self.validation.start:
                raise ValueError("training must finish before validation starts")
            if self.validation.end >= self.test.start:
                raise ValueError("validation must finish before test starts")
            if self.max_trials < len(self.candidates) + 1:
                raise ValueError("budget must cover every validation trial and one test trial")
        if any(candidate == previous for index, candidate in enumerate(self.candidates)
               for previous in self.candidates[:index]):
            raise ValueError("duplicate candidates are not allowed")
        return self
