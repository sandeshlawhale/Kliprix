"""The contextual clipping engine (D-050): from highlight candidates to coherent clips.

    candidate -> context reconstruction -> moment template -> boundary resolution
              -> validation -> deterministic repair -> ranking -> final check (D-083)

Every chosen clip passed the quality gate; clips that cannot be repaired are rejected, and
fewer good clips beat a full set of broken ones.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field, replace

from app.config import (
    CLIP_EXTENDED_MAX_S,
    CLIP_MIN_GAP_S,
    CLIP_SCORE_MIN,
    CRITIC_EDGE_SLACK_S,
    CRITIC_ENABLED,
    CRITIC_MAX_CLIPS,
    CRITIC_ROUNDS,
    DUPLICATE_WORD_SHARE,
    MONTAGE_GAP_MIN_S,
    MONTAGE_SETUP_MAX_S,
    MONTAGE_SETUP_REACH_S,
    UTTERANCE_PAUSE_S,
)
from app.llm.client import LlmClient
from app.pipeline.context.boundaries import Core, Hints, Limits, Resolution, find_core, resolve
from app.pipeline.context.critic import CheckClip, Verdict, critique
from app.pipeline.context.montage import plan
from app.pipeline.context.quality import Defect, Issue, Repaired, repair
from app.pipeline.context.scoring import Factors, factors, word_overlap
from app.pipeline.context.strategies import GameStrategy, MomentTemplate
from app.pipeline.context.timeline import (
    Boundary,
    ClipContext,
    EventIds,
    build_context,
    rows_from_evidence,
    zone_for,
)
from app.pipeline.context.utterances import UtteranceIndex, segment
from app.pipeline.parts import Part, total
from app.pipeline.review import ClipAnalysis
from app.pipeline.screen import ScreenFile
from app.pipeline.screen_text import ScreenText
from app.pipeline.sound import SoundEvents
from app.pipeline.transcribe import Word

logger = logging.getLogger(__name__)

# Without LLM ids, a clip keeps at least this share of the LLM's draft window.
DRAFT_KEEP_SHARE = 0.6


def _kept(fixed: Repaired, moment: Moment) -> float:
    length = moment.end - moment.start
    if length <= 0:
        return 1.0
    return max(0.0, min(fixed.end, moment.end) - max(fixed.start, moment.start)) / length


@dataclass(frozen=True)
class FinalCheck:
    """What the final check (D-083) decided about one clip, for the selection trace."""

    key: int
    start: float
    end: float
    passed: bool
    note: str


@dataclass(frozen=True)
class MomentRefs:
    """What the LLM named by id (D-050)."""

    setup: str | None = None
    core: tuple[str, ...] = ()
    payoff: str | None = None
    end_after: str | None = None
    multi_round: bool = False


@dataclass(frozen=True)
class Moment:
    """One candidate clip for the engine. `key` is the caller's index; `group` orders the
    editorial choice (0 kept by the reviewer or written by the LLM, 1 filled, 2 dropped by
    the reviewer: used only when nothing else is usable)."""

    key: int
    start: float
    end: float
    llm_score: float
    limits: Limits
    moment_type: str = ""
    refs: MomentRefs = MomentRefs()
    group: int = 0
    analysis: ClipAnalysis | None = None
    # A setup line said well before the clip (D-051), source seconds: joined as a first part.
    setup_at: float | None = None


@dataclass
class Placed:
    moment: Moment
    start: float
    end: float
    template: MomentTemplate
    resolution: Resolution
    ctx: ClipContext
    issues: list[Issue]
    factors: Factors
    score: float
    notes: list[str] = field(default_factory=list)
    # Montage parts (D-051), source seconds; () when the clip is one piece.
    parts: tuple[Part, ...] = ()

    @property
    def defects(self) -> set[Defect]:
        return {issue.defect for issue in self.issues}

    def summary(self) -> list[str]:
        """Short quality notes kept with the clip in selection.json."""
        found = [f"{issue.defect.value}: {issue.detail}" for issue in self.issues]
        return (self.notes + found)[:8]


class ContextEngine:
    """One per selection: utterances and event ids are shared by all clips of the video."""

    def __init__(
        self,
        strategy: GameStrategy,
        words: Sequence[Word],
        duration_s: float,
        *,
        screen: ScreenFile | None = None,
        events: SoundEvents | None = None,
        text: ScreenText | None = None,
    ) -> None:
        self.strategy = strategy
        self.duration_s = duration_s
        self.utterances: UtteranceIndex = segment(words)
        self.ids = EventIds()
        self._screen, self._events, self._text = screen, events, text
        self._contexts: dict[tuple[float, float, int], ClipContext] = {}
        # Every final-check decision of this selection, in order (D-082 trace).
        self.final_checks: list[FinalCheck] = []

    # ----- context -----

    def context(
        self, start: float, end: float, analysis: ClipAnalysis | None = None
    ) -> ClipContext:
        """The context around [start, end): from the draft's close analysis when there is
        one (cached per analysis), else from the whole-video evidence (cached per zone)."""
        if analysis is not None:
            zone = (analysis.zone_start, analysis.zone_end)
        else:
            zone = zone_for(start, end, self.duration_s)
        key = (zone[0], zone[1], id(analysis) if analysis is not None else 0)
        cached = self._contexts.get(key)
        if cached is not None:
            return cached
        rows = (
            analysis.rows
            if analysis is not None and analysis.rows
            else rows_from_evidence(
                zone[0],
                zone[1],
                screen=self._screen,
                events=self._events,
                text=self._text,
                utterances=self.utterances,
            )
        )
        ctx = build_context(
            zone[0], zone[1], self.duration_s, rows, self.strategy, self.utterances, self.ids
        )
        if analysis is not None and self.strategy.generic_scene_ends:
            known = {round(b.t) for b in ctx.boundaries}
            ctx.boundaries += [
                Boundary(t, "scene", why) for t, why in analysis.scene_ends if round(t) not in known
            ]
            ctx.boundaries.sort(key=lambda b: b.t)
        self._contexts[key] = ctx
        return ctx

    # ----- one clip -----

    def _from_refs(
        self, refs: MomentRefs, ctx: ClipContext
    ) -> tuple[Core | None, float | None, float | None, list[str]]:
        notes: list[str] = []
        unknown: list[str] = []

        def span(ref: str | None) -> tuple[float, float] | None:
            if not ref:
                return None
            utterance = ctx.utterances.get(ref)
            if (
                utterance is not None
                and utterance.end > ctx.zone_start
                and utterance.start < ctx.zone_end
            ):
                return utterance.start, utterance.end
            event = ctx.event(ref)
            if event is not None:
                return event.t, event.end
            unknown.append(ref[:12])
            return None

        spans = [s for s in (span(ref) for ref in refs.core) if s is not None]
        core = (
            Core(min(s[0] for s in spans), max(s[1] for s in spans), exact=True) if spans else None
        )
        setup = span(refs.setup)
        ends = [s[1] for s in (span(refs.payoff), span(refs.end_after)) if s is not None]
        if unknown:
            notes.append("unknown ids ignored: " + ", ".join(unknown))
        return core, setup[0] if setup else None, max(ends) if ends else None, notes

    def place(self, moment: Moment) -> Placed | None:
        """Resolve, validate and repair one moment; None when it cannot be made coherent."""
        ctx = self.context(moment.start, moment.end, moment.analysis)
        template = self.strategy.template(moment.moment_type)
        core, setup_at, end_at, notes = self._from_refs(moment.refs, ctx)
        named = core is not None
        if core is None:
            core = find_core(ctx, template, moment.start, moment.end)
            hints = Hints(
                start=moment.start,
                end=moment.end,
                setup_at=setup_at,
                end_at=end_at,
                multi_round=moment.refs.multi_round,
            )
        else:
            notes.append("core from the LLM's ids")
            hints = Hints(setup_at=setup_at, end_at=end_at, multi_round=moment.refs.multi_round)
        resolution, fixed = self._resolved(ctx, template, core, moment, hints)
        if not named and core.exact and fixed.ok and _kept(fixed, moment) < DRAFT_KEEP_SHARE:
            # Events moved the clip away from what the LLM chose: keep its window instead.
            plain = find_core(ctx, template, moment.start, moment.end, events=False)
            other, other_fixed = self._resolved(ctx, template, plain, moment, hints)
            if other_fixed.ok and _kept(other_fixed, moment) > _kept(fixed, moment):
                resolution, fixed = other, other_fixed
                notes.append("kept the LLM's window (the events pointed elsewhere)")
        if not fixed.ok:
            logger.info(
                "context rejected %s %.1f-%.1f: %s",
                moment.key,
                moment.start,
                moment.end,
                "; ".join(f"{i.defect.value} ({i.detail})" for i in fixed.hard)[:200],
            )
            return None
        notes += resolution.notes + fixed.log + ctx.notes
        score_factors = factors(
            fixed.start, fixed.end, resolution, ctx, fixed.issues, moment.llm_score
        )
        logger.info(
            "context placed %s %s/%s %.1f-%.1f -> %.1f-%.1f score %.2f issues %s",
            moment.key,
            self.strategy.name,
            template.name,
            moment.start,
            moment.end,
            fixed.start,
            fixed.end,
            score_factors.total(),
            ",".join(i.defect.value for i in fixed.issues) or "none",
        )
        placed = Placed(
            moment=moment,
            start=fixed.start,
            end=fixed.end,
            template=template,
            resolution=resolution,
            ctx=ctx,
            issues=fixed.issues,
            factors=score_factors,
            score=round(score_factors.total(), 3),
            notes=notes,
        )
        self.plan_parts(placed)
        return placed

    # ----- montage (D-051) -----

    def plan_parts(self, placed: Placed) -> None:
        """Set the clip's montage parts: quiet gaps skipped, and a far setup line joined in
        front when the LLM named one and nothing structural lies between."""
        limits = placed.moment.limits
        parts = plan(placed.start, placed.end, placed.template, placed.ctx, limits.min_s)
        body: tuple[Part, ...] = parts or ((placed.start, placed.end),)
        setup, note = self._setup_part(placed, total(body))
        if note:
            placed.notes.append(note)
        if setup is not None:
            body = (setup, *body)
        placed.parts = body if len(body) > 1 else ()
        if parts:
            skipped = (placed.end - placed.start) - total(parts)
            placed.notes.append(f"montage: {len(parts)} parts, {skipped:.0f} s of quiet skipped")

    def _setup_part(self, placed: Placed, kept: float) -> tuple[Part | None, str | None]:
        at = placed.moment.setup_at
        start, template, limits = placed.start, placed.template, placed.moment.limits
        if not template.montage or at is None:
            return None, None
        if not start - MONTAGE_SETUP_REACH_S <= at < start - MONTAGE_GAP_MIN_S:
            return None, None
        first = next((u for u in self.utterances.utterances if u.end > at), None)
        if first is None or first.end > start - MONTAGE_GAP_MIN_S:
            return None, None
        part_start, part_end = first.start, first.end
        following = self.utterances.following(first)
        while (
            following is not None
            and following.start - part_end <= UTTERANCE_PAUSE_S
            and following.end - part_start <= MONTAGE_SETUP_MAX_S
            and following.end < start - MONTAGE_GAP_MIN_S
        ):
            part_end = following.end
            following = self.utterances.following(following)
        if part_end - part_start > MONTAGE_SETUP_MAX_S:
            return None, f"setup {first.id} not joined: longer than {MONTAGE_SETUP_MAX_S:.0f} s"
        if kept + part_end - part_start > limits.max_s:
            return None, f"setup {first.id} not joined: the clip would be too long"
        if not placed.resolution.cross_allowed:
            between = self.context(part_end, start)
            edges = [
                b
                for b in between.boundaries
                if b.kind in ("round", "terminal") and part_end < b.t < start
            ]
            if edges:
                return None, f"setup {first.id} not joined: {edges[0].reason} lies between"
        part = (round(part_start, 2), round(part_end, 2))
        return part, f"setup {first.id} joined from {start - part_end:.0f} s earlier"

    def _resolved(
        self,
        ctx: ClipContext,
        template: MomentTemplate,
        core: Core,
        moment: Moment,
        hints: Hints,
    ) -> tuple[Resolution, Repaired]:
        resolution = resolve(ctx, template, core, moment.limits, hints)
        fixed = repair(resolution, ctx, moment.limits)
        if not fixed.ok:
            # The draft's own edges, repaired, as a second chance.
            second = repair(resolution, ctx, moment.limits, moment.start, moment.end)
            if second.ok:
                fixed = second
        return resolution, fixed

    # ----- the set -----

    def _words(self, start: float, end: float) -> list[str]:
        return [w.text.strip().lower() for w in self.utterances.words if start <= w.start < end]

    def pick(
        self,
        placed: Sequence[Placed],
        count: int,
        taken: Sequence[tuple[float, float]] = (),
        already: Sequence[Placed] = (),
    ) -> list[Placed]:
        """At most `count` clips: editorial group first, then score; no overlap, no clip
        within the minimum gap of another, of `taken` or of a clip `already` chosen, no
        duplicates, no clip under CLIP_SCORE_MIN. Clips the reviewer dropped (group 2) are
        never used, and open slots stay open (D-071, replaces D-060's fill)."""
        chosen: list[Placed] = []
        pool = sorted((p for p in placed if p.moment.group in (0, 1)), key=_rank)
        for item in pool:
            if len(chosen) >= count:
                break
            others = [*already, *chosen]
            windows = [(c.start, c.end) for c in others] + list(taken)
            if any(
                item.start < high + CLIP_MIN_GAP_S and item.end > low - CLIP_MIN_GAP_S
                for low, high in windows
            ):
                continue
            words = self._words(item.start, item.end)
            overlap = max(
                (word_overlap(words, self._words(c.start, c.end)) for c in others), default=0.0
            )
            if overlap >= DUPLICATE_WORD_SHARE:
                logger.info("context duplicate dropped %s", item.moment.key)
                continue
            if overlap > 0:
                item.factors = factors(
                    item.start,
                    item.end,
                    item.resolution,
                    item.ctx,
                    item.issues,
                    item.moment.llm_score,
                    novelty=1 - overlap,
                )
                item.score = round(item.factors.total(), 3)
            if item.score < CLIP_SCORE_MIN:
                logger.info("context low score dropped %s (%.2f)", item.moment.key, item.score)
                continue
            chosen.append(item)
        return chosen

    def select(
        self,
        moments: Sequence[Moment],
        count: int,
        taken: Sequence[tuple[float, float]] = (),
        client: LlmClient | None = None,
        title: str = "",
        reserve: Sequence[Moment] = (),
        floor: int = 0,
    ) -> list[Placed]:
        """The clips, best first. `reserve` moments (under the quality bar) are used only to
        keep at least `floor` clips. With a `client`, every chosen clip passes the final check
        (D-083): a clip whose setup or payoff lies outside it gets its edges moved there by
        id, or is dropped and the next clip is checked in its place (at most CRITIC_ROUNDS
        calls); a clip not worth sharing is dropped. A failed call changes nothing."""
        placed = [p for p in (self.place(m) for m in moments) if p is not None]
        spare = [p for p in (self.place(m) for m in reserve) if p is not None]
        chosen = self._refill(placed, spare, [], set(), count, floor, taken)
        if client is None or not CRITIC_ENABLED:
            return chosen
        checked: set[int] = set()
        dropped: set[int] = set()
        for _ in range(CRITIC_ROUNDS):
            todo = [p for p in chosen if p.moment.key not in checked]
            if not todo:
                break
            checked |= {p.moment.key for p in todo}
            failed = self._check(client, title, todo, chosen, taken)
            if not failed:
                continue
            dropped |= failed
            kept = [p for p in chosen if p.moment.key not in dropped]
            chosen = kept + self._refill(placed, spare, kept, dropped, count, floor, taken)
        unchecked = [p for p in chosen if p.moment.key not in checked]
        if unchecked:
            logger.info("final check: %s clip(s) left unchecked, not used", len(unchecked))
            chosen = [p for p in chosen if p.moment.key in checked]
        if dropped:
            logger.info("final check dropped %s", sorted(dropped))
        return sorted(chosen, key=_rank)

    def _refill(
        self,
        placed: Sequence[Placed],
        spare: Sequence[Placed],
        kept: Sequence[Placed],
        dropped: set[int],
        count: int,
        floor: int,
        taken: Sequence[tuple[float, float]],
    ) -> list[Placed]:
        """Clips for the slots `kept` leaves open: the regular ones first, then the reserve
        only up to `floor` (D-081)."""
        used = {p.moment.key for p in kept} | dropped
        more = self.pick(
            [p for p in placed if p.moment.key not in used], count - len(kept), taken, kept
        )
        missing = min(floor, count) - len(kept) - len(more)
        if missing > 0 and spare:
            more += self.pick(
                [p for p in spare if p.moment.key not in used], missing, taken, [*kept, *more]
            )
        return more

    def _check(
        self,
        client: LlmClient,
        title: str,
        todo: Sequence[Placed],
        chosen: Sequence[Placed],
        taken: Sequence[tuple[float, float]],
    ) -> set[int]:
        """Judge `todo` (D-083) and return the keys of the clips to drop. Edges move where the
        check asks and the rules allow; a clip whose edges moved into another clip, or into a
        clip already made, gives way to the better one."""
        failed: set[int] = set()
        moved: set[int] = set()
        for first in range(0, len(todo), CRITIC_MAX_CLIPS):
            batch = todo[first : first + CRITIC_MAX_CLIPS]
            verdicts = critique(
                client,
                title,
                self.strategy.guidance,
                [
                    CheckClip(
                        p.moment.key, p.start, p.end, p.parts, p.template.shape,
                        [f"{i.defect.value}: {i.detail}" for i in p.issues], p.ctx,
                    )
                    for p in batch
                ],
            )  # fmt: skip
            for item in batch:
                verdict = verdicts.get(item.moment.key)
                if verdict is None:
                    self._record(item, True, "not judged (no answer), kept")
                    continue
                start, end = item.start, item.end
                setup_fixed, payoff_fixed = self._apply(item, verdict)
                if (item.start, item.end) != (start, end):
                    moved.add(item.moment.key)
                item.notes += [f"critic: {issue}" for issue in verdict.issues]
                reasons = []
                if not verdict.worth_sharing:
                    reasons.append("not worth sharing")
                if verdict.setup_ok is False and not setup_fixed:
                    reasons.append("setup outside the clip")
                if verdict.payoff_ok is False and not payoff_fixed:
                    reasons.append("payoff outside the clip")
                if reasons:
                    failed.add(item.moment.key)
                    item.notes.append("final check dropped it: " + ", ".join(reasons))
                    self._record(item, False, "dropped: " + ", ".join(reasons))
                else:
                    fixed = [
                        name
                        for name, done in (("setup", setup_fixed), ("payoff", payoff_fixed))
                        if done
                    ]
                    self._record(
                        item, True, "passed" + (f" after moving to the {' and '.join(fixed)}"
                                                if fixed else "")
                    )  # fmt: skip
        if moved:
            windows = list(taken)
            for item in sorted(chosen, key=_rank):
                if item.moment.key in failed:
                    continue
                if any(
                    item.start < high + CLIP_MIN_GAP_S and item.end > low - CLIP_MIN_GAP_S
                    for low, high in windows
                ):
                    failed.add(item.moment.key)
                    # It may have passed the check this round: only the drop is kept.
                    self.final_checks = [
                        c for c in self.final_checks if c.key != item.moment.key or not c.passed
                    ]
                    self._record(item, False, "dropped: touches another clip after an edge move")
                    continue
                windows.append((item.start, item.end))
        return failed

    def _apply(self, item: Placed, verdict: Verdict) -> tuple[bool, bool]:
        """Move the clip's edges where the check asked, through the rules (up to the extended
        length: a clip may grow to hold its setup). Returns whether the start now reaches
        back to the setup and the end on to the payoff."""
        if verdict.start is None and verdict.end is None:
            return False, False
        start, end = item.start, item.end
        limits = replace(
            item.moment.limits, max_s=max(item.moment.limits.max_s, CLIP_EXTENDED_MAX_S)
        )
        again = repair(
            item.resolution,
            item.ctx,
            limits,
            verdict.start if verdict.start is not None else start,
            verdict.end if verdict.end is not None else end,
        )
        if not again.ok:
            item.notes.append("critic's edge move refused by the rules")
            return False, False
        item.start, item.end, item.issues = again.start, again.end, again.issues
        item.notes.append("edges moved by the critic")
        self.plan_parts(item)
        item.factors = factors(
            item.start, item.end, item.resolution, item.ctx, item.issues, item.moment.llm_score
        )
        item.score = round(item.factors.total(), 3)
        setup_fixed = (
            verdict.start is not None
            and again.start < start - 0.5
            and again.start <= verdict.start + CRITIC_EDGE_SLACK_S
        )
        payoff_fixed = (
            verdict.end is not None
            and again.end > end + 0.5
            and again.end >= verdict.end - CRITIC_EDGE_SLACK_S
        )
        return setup_fixed, payoff_fixed

    def _record(self, item: Placed, passed: bool, note: str) -> None:
        self.final_checks.append(FinalCheck(item.moment.key, item.start, item.end, passed, note))


def _rank(item: Placed) -> tuple[int, float, int]:
    """The editorial order: group, then score, then the caller's order."""
    return item.moment.group, -item.score, item.moment.key
