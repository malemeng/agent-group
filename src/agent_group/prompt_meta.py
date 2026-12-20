"""Strict, content-free projection of runtime budget reports."""
from typing import Literal

from pydantic import BaseModel, StrictBool, StrictInt

STAGES = ("built", "argv_built", "started")


class Builder(BaseModel):
    budget_chars: StrictInt | None
    raw_chars: StrictInt
    kept_chars: StrictInt
    truncated: StrictBool
    over_budget: StrictBool
    omitted_msg_ids: list[StrictInt]
    omitted_count: StrictInt
    workspace_omitted: StrictBool
    summary_omitted: StrictBool
    kept_msg_ids: list[StrictInt]


class Argv(BaseModel):
    limit_utf16: StrictInt
    truncated: StrictBool
    raw_prompt_chars: StrictInt
    kept_prompt_chars: StrictInt
    kept_argv_utf16: StrictInt
    omitted_chars: StrictInt
    omitted_msg_ids: list[StrictInt]
    partial_msg_id: StrictInt | None
    marker_inserted: StrictBool


class PromptMeta(BaseModel):
    stage: Literal["built", "argv_built", "started"]
    layers: list[Literal["builder", "argv"]]
    session_fallback: StrictBool
    initial_truncated: StrictBool | None
    builder: Builder
    argv: Argv | None
    final_kept_msg_ids: list[StrictInt]

    @classmethod
    def project(cls, report, stage, initial_truncated=None):
        builder = Builder.model_validate(report["builder"], strict=True)
        argv = Argv.model_validate(report["argv"], strict=True) if "argv" in report else None
        complete = set(builder.kept_msg_ids)
        if argv:
            complete.difference_update(argv.omitted_msg_ids)
            complete.discard(argv.partial_msg_id)
        return cls(stage=stage, layers=["builder", "argv"] if argv else ["builder"],
                   session_fallback=initial_truncated is not None, initial_truncated=initial_truncated,
                   builder=builder, argv=argv, final_kept_msg_ids=sorted(complete))
