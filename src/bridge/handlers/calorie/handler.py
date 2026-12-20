"""Calorie handler: photo or text in, one model call, a pending meal with buttons out."""

import logging
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from bridge.core.config import ConfigError
from bridge.core.model import Image, ModelError
from bridge.core.updates import Edit, Incoming, Notice, Outgoing, Reply
from bridge.handlers.base import HandlerDeps, ScheduledJob
from bridge.handlers.calorie import render
from bridge.handlers.calorie.estimate import (
    Clarify,
    MealDraft,
    OutOfScope,
    configured_intents,
    decide,
    estimate,
    estimate_schema,
)
from bridge.handlers.calorie.photos import PhotoError, fetch
from bridge.storage.calorie_repo import CalorieRepository, Meal, MealStatus, NewMeal, User

log = logging.getLogger(__name__)

AUTO_CONFIRM_EVERY = timedelta(minutes=1)

_ACTION_STATUS: dict[str, MealStatus] = {
    render.ACTION_SAVE: "confirmed",
    render.ACTION_CORRECT: "deleted",
    render.ACTION_CANCEL: "deleted",
}


def _utcnow() -> datetime:
    return datetime.now(UTC)


class CalorieHandler:
    def __init__(self, deps: HandlerDeps, now: Callable[[], datetime] = _utcnow) -> None:
        group = deps.group
        if group.db is None:
            raise ConfigError(f"groups.{group.name}.db: required for the calorie handler")
        self._deps = deps
        self._settings = group.calorie
        self._schema = estimate_schema(configured_intents(group))
        self._model_id = deps.config.model_for(group)
        self._now = now
        # Its own file only: the handler never sees core.db or another handler's database.
        self._repo = CalorieRepository.open(group.db)

    async def handle_message(self, message: Incoming) -> Sequence[Outgoing]:
        if message.user_id is None or message.message_id is None:
            return []
        has_media = bool(message.photos) or bool(message.documents)
        text = (message.text or "").strip()
        if not has_media and not text:
            return []
        if not has_media and text.startswith("/"):
            # Commands are not meals; answered without spending a model call.
            return [Reply(render.OUT_OF_SCOPE_TEXT, message.message_id)]
        user = self._repo.ensure_user(
            message.user_id,
            message.user_name,
            self._settings.daily_target_kcal,
            self._deps.group.tz,
        )
        stored = self._repo.meal_by_source(message.chat_id, message.message_id)
        if stored is not None and self._repo.revive_unseen(stored.id, self._now()):
            # Auto-confirm dropped it because its reply never went out: offer it again, fresh.
            log.info("calorie.unseen_revived", extra={"meal_id": stored.id})
            stored = replace(stored, status="pending")
        if stored is not None:
            # Replayed after a crash between saving and completing: reply without a second call.
            log.info("calorie.replayed", extra={"meal_id": stored.id})
            return [self._meal_reply(stored, user, message.message_id)]
        return [await self._estimate_reply(message, user, message.message_id)]

    async def _estimate_reply(self, message: Incoming, user: User, reply_to: int) -> Reply:
        """The message's single model call, and the reply rendered from its outcome."""
        try:
            images, file_id = await self._photos(message)
            est = await estimate(
                self._deps.model,
                model_id=self._model_id,
                schema=self._schema,
                text=(message.text or "").strip() or None,
                images=images,
            )
        except PhotoError as exc:
            log.info("calorie.photo_rejected", extra={"reason": exc.reason})
            return Reply(render.PHOTO_TEXT[exc.reason], reply_to)
        except ModelError as exc:
            log.warning("calorie.estimate_failed", extra={"error": type(exc).__name__})
            return Reply(render.ESTIMATE_FAILED_TEXT, reply_to)
        decision = decide(est, self._settings.min_confidence)
        log.info(
            "calorie.estimated",
            extra={
                "decision": type(decision).__name__,
                "items": len(est.items),
                "confidence": est.confidence,
                "photos": len(images),
            },
        )
        match decision:
            case OutOfScope():
                return Reply(render.OUT_OF_SCOPE_TEXT, reply_to)
            case Clarify(topic):
                return Reply(render.CLARIFY_TEXT[topic], reply_to)
            case MealDraft():
                meal = self._save(decision, message, reply_to, user.telegram_id, file_id)
                return self._meal_reply(meal, user, reply_to)

    async def _photos(self, message: Incoming) -> tuple[Sequence[Image], str | None]:
        if not message.photos and not message.documents:
            return (), None
        photos = await fetch(self._deps.files, message, self._settings.photo_max_side_px)
        return photos.images, photos.file_id

    def _save(
        self,
        draft: MealDraft,
        message: Incoming,
        source_message_id: int,
        telegram_id: int,
        file_id: str | None,
    ) -> Meal:
        now = self._now()
        return self._repo.add_meal(
            NewMeal(
                telegram_id=telegram_id,
                chat_id=message.chat_id,
                eaten_at=message.sent_at or now,
                items=draft.items,
                assumptions=draft.assumptions,
                total_kcal=draft.total_kcal,
                protein_g=draft.protein_g,
                carbs_g=draft.carbs_g,
                fat_g=draft.fat_g,
                confidence=draft.confidence,
                photo_file_id=file_id,
                source_message_id=source_message_id,
            ),
            now,
        )

    def _meal_reply(self, meal: Meal, user: User, reply_to: int) -> Reply:
        if meal.status != "pending":
            return Reply(self._text(meal, user, render.SAVED_HEADER), reply_to)
        header = render.pending_header(self._settings.auto_confirm_after_min)
        return Reply(
            self._text(meal, user, header),
            reply_to,
            buttons=render.buttons(meal.id),
            on_sent=lambda message_id: self._repo.set_bot_message(meal.id, message_id),
        )

    def _text(self, meal: Meal, user: User, header: str) -> str:
        tz = ZoneInfo(user.tz)
        day = meal.eaten_at.astimezone(tz).date()
        return render.meal_text(
            meal,
            header=header,
            day_total_kcal=self._repo.day_total_kcal(user.telegram_id, day, tz, plus_meal=meal.id),
            target_kcal=user.daily_target_kcal,
        )

    async def handle_callback(self, callback: Incoming) -> Sequence[Outgoing]:
        parsed = render.parse_callback(callback.callback_data)
        meal = self._repo.meal(parsed[1]) if parsed else None
        if parsed is None or meal is None or callback.message_id is None:
            return [Notice(render.UNKNOWN_BUTTON_TEXT)]
        if meal.bot_message_id != callback.message_id:
            # Buttons on an older copy (a replayed reply) or crafted callback data for another meal.
            log.info("calorie.callback_rejected", extra={"reason": "wrong_message"})
            return [Notice(render.UNKNOWN_BUTTON_TEXT)]
        if callback.user_id != meal.telegram_id:
            log.info("calorie.callback_rejected", extra={"reason": "not_owner"})
            return [Notice(render.NOT_OWNER_TEXT)]
        action = parsed[0]
        status = _ACTION_STATUS[action]
        if not self._repo.set_status(meal.id, status, expected="pending"):
            current = self._repo.meal(meal.id) or meal
            return self._already_done(callback.message_id, current, action)
        log.info("calorie.meal_updated", extra={"meal_id": meal.id, "status": status})
        updated = replace(meal, status=status)
        if action == render.ACTION_CORRECT:
            return [
                Notice(render.ACTION_NOTICE[action]),
                Edit(callback.message_id, render.CORRECT_TEXT),
            ]
        return [
            Notice(render.ACTION_NOTICE[action]),
            self._final_edit(callback.message_id, updated),
        ]

    def _already_done(self, message_id: int, current: Meal, action: str) -> Sequence[Outgoing]:
        # Refreshed every time, so buttons left by a failed edit go away on the next press.
        if current.status == "deleted" and action == render.ACTION_CORRECT:
            # A second Koreksi keeps the correction prompt instead of turning it into "cancelled".
            return [Notice(render.ALREADY_DONE_TEXT), Edit(message_id, render.CORRECT_TEXT)]
        return [Notice(render.ALREADY_DONE_TEXT), self._final_edit(message_id, current)]

    def _final_edit(self, message_id: int, meal: Meal, header: str = render.SAVED_HEADER) -> Edit:
        if meal.status == "deleted":
            return Edit(message_id, render.CANCELLED_TEXT)
        user = self._repo.user(meal.telegram_id)
        if user is None:
            raise LookupError("meal without a user row")
        return Edit(message_id, self._text(meal, user, header))

    def scheduled_jobs(self) -> Sequence[ScheduledJob]:
        return (ScheduledJob("auto_confirm", AUTO_CONFIRM_EVERY, self.auto_confirm),)

    async def auto_confirm(self) -> Sequence[Outgoing]:
        cutoff = self._now() - timedelta(minutes=self._settings.auto_confirm_after_min)
        out: list[Outgoing] = []
        # Only this group's chat: edits go there, and meals from a chat it migrated away from
        # point at messages that no longer exist in it.
        for meal in self._repo.stale_pending(cutoff, self._deps.group.chat_id):
            try:
                out.extend(self._settle(meal))
            except Exception:
                # One bad meal must not hold back the others; it is retried on the next tick.
                log.exception("calorie.auto_confirm_failed", extra={"meal_id": meal.id})
        return out

    def _settle(self, meal: Meal) -> Sequence[Outgoing]:
        if meal.bot_message_id is None:
            # Its reply never reached the chat, so the user never saw or kept it.
            if self._repo.set_status(meal.id, "deleted", expected="pending"):
                log.info("calorie.unseen_deleted", extra={"meal_id": meal.id})
            return []
        # Built before confirming: a failure here leaves the meal pending, never saved with buttons.
        edit = self._final_edit(
            meal.bot_message_id, replace(meal, status="confirmed"), render.AUTO_SAVED_HEADER
        )
        if not self._repo.set_status(meal.id, "confirmed", expected="pending"):
            return []  # pressed between the select and now
        log.info("calorie.auto_confirmed", extra={"meal_id": meal.id})
        return [edit]
