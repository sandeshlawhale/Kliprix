"""The final check (D-083, was the D-050 clip critic): one LLM call judges the chosen clips as
a stranger scrolling Shorts would see them.

Each clip is shown with what comes before it, in it and after it. The answer says, strictly,
whether the setup and the payoff are inside the clip and whether it is worth sharing, and may
move an edge to a listed id; every move goes through the same repair and validation as the
rules, so the check can never bypass the boundary checks or set free timestamps. A failed
call changes nothing.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass

from app.config import LLM_SELECT_TEMPERATURE
from app.core.errors import AppError
from app.llm.client import LlmClient
from app.llm.prompts import CriticClip, critic_budget, critic_system, critic_user
from app.llm.schemas import CritiqueAnswer, CritiqueClip
from app.pipeline.context.timeline import ClipContext, describe_for_check
from app.pipeline.parts import Part, total

logger = logging.getLogger(__name__)

EDGE_ACTIONS = ("expand_start_to", "trim_start_to", "extend_end_to", "trim_end_to")


@dataclass(frozen=True)
class CheckClip:
    """One clip for the check: its id, span, played parts, kind of moment, rule findings."""

    id: int
    start: float
    end: float
    parts: tuple[Part, ...]
    shape: str
    problems: list[str]
    ctx: ClipContext


@dataclass(frozen=True)
class Verdict:
    worth_sharing: bool
    valid: bool
    issues: list[str]
    # (new start or None, new end or None) from the id-based repairs.
    start: float | None
    end: float | None
    # D-083: None when the answer did not judge them.
    setup_ok: bool | None = None
    payoff_ok: bool | None = None


def edges_from_repairs(
    clip: CritiqueClip, ctx: ClipContext, start: float, end: float
) -> tuple[float | None, float | None]:
    """The critic's edge moves turned into times through the context ids; unknown ids and
    moves in the wrong direction are ignored (logged)."""
    new_start: float | None = None
    new_end: float | None = None
    for item in clip.repairs:
        action = item.action.strip().lower()
        utterance = ctx.utterances.get(item.ref)
        event = ctx.event(item.ref)
        if action not in EDGE_ACTIONS or (utterance is None and event is None):
            logger.info("critic repair ignored: %s %s", item.action[:30], item.ref[:12])
            continue
        if utterance is not None:
            low, high = utterance.start, utterance.end
        elif event is not None:
            low, high = event.t, event.end
        else:
            continue
        if not ctx.zone_start <= low <= ctx.zone_end:
            continue
        if (action == "expand_start_to" and low < start) or (
            action == "trim_start_to" and start < low < end
        ):
            new_start = low
        elif (action == "extend_end_to" and high > end) or (
            action == "trim_end_to" and start < high < end
        ):
            new_end = high
    return new_start, new_end


def critique(
    client: LlmClient, title: str, guidance: str, clips: Sequence[CheckClip]
) -> dict[int, Verdict]:
    """Verdicts by clip id; {} when the call fails."""
    if not clips:
        return {}
    budget = critic_budget(len(clips))
    items = [
        CriticClip(
            id=c.id, start=c.start, end=c.end, moment=c.shape, problems=c.problems,
            context=describe_for_check(c.ctx, c.start, c.end, c.parts, budget),
            plays_s=total(c.parts) if c.parts else 0.0,
        )
        for c in clips
    ]  # fmt: skip
    try:
        answer = client.complete_json(
            critic_system(guidance),
            critic_user(title, items),
            CritiqueAnswer,
            LLM_SELECT_TEMPERATURE,
        )
    except AppError as exc:
        logger.warning("critic call failed: %s", exc.code)
        return {}
    if not isinstance(answer, CritiqueAnswer):
        return {}
    by_id = {c.id: c for c in clips}
    verdicts: dict[int, Verdict] = {}
    for clip in answer.clips:
        if clip.id not in by_id or clip.id in verdicts:
            continue
        item = by_id[clip.id]
        new_start, new_end = edges_from_repairs(clip, item.ctx, item.start, item.end)
        verdicts[clip.id] = Verdict(
            worth_sharing=clip.worth_sharing,
            valid=clip.valid,
            issues=[issue.strip()[:80] for issue in clip.issues if issue.strip()][:5],
            start=new_start,
            end=new_end,
            setup_ok=clip.setup_ok,
            payoff_ok=clip.payoff_ok,
        )
    logger.info("critic clips=%s answered=%s", len(clips), len(verdicts))
    return verdicts
