"""Shared user-idle timeout processor for Gemini Live and Cascade pipelines."""
from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable, Optional

from loguru import logger
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    CancelFrame,
    EndFrame,
    Frame,
    StartFrame,
    TextFrame,
    TranscriptionFrame,
    UserSpeakingFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor


class UserIdleProcessor(FrameProcessor):
    """Triggers ``callback(self, retry_count)`` after ``timeout`` idle seconds."""

    def __init__(
        self,
        callback: Callable[["UserIdleProcessor", int], Awaitable[bool]],
        timeout: float = 10.0,
    ) -> None:
        super().__init__()
        self.callback = callback
        self.timeout = timeout
        self._base_timeout = timeout
        self.retry_count = 0
        self.timer_task: Optional[asyncio.Task[None]] = None
        self.last_activity = time.monotonic()
        self._bot_speaking = False

    async def _idle_timer(self) -> None:
        try:
            while True:
                await asyncio.sleep(0.2)
                if self._bot_speaking:
                    self.last_activity = time.monotonic()
                    continue
                if time.monotonic() - self.last_activity >= self.timeout:
                    self.retry_count += 1
                    logger.info(
                        "[UserIdleProcessor] Idle timeout fired, retry_count={}",
                        self.retry_count,
                    )
                    try:
                        should_continue = await self.callback(self, self.retry_count)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.warning(
                            "[UserIdleProcessor] Idle callback failed (retry_count={}): {}",
                            self.retry_count,
                            exc,
                        )
                        should_continue = True
                    if not should_continue:
                        break
                    self.last_activity = time.monotonic()
        except asyncio.CancelledError:
            pass

    async def start_timer(self) -> None:
        self.cancel_timer()
        self.last_activity = time.monotonic()
        self.timer_task = asyncio.create_task(self._idle_timer())

    def cancel_timer(self) -> None:
        if self.timer_task:
            self.timer_task.cancel()
            self.timer_task = None

    async def cleanup(self) -> None:
        self.cancel_timer()
        await super().cleanup()

    async def process_frame(
        self,
        frame: Frame,
        direction: FrameDirection = FrameDirection.DOWNSTREAM,
    ) -> None:
        if isinstance(frame, StartFrame):
            await self.start_timer()
        elif isinstance(frame, (EndFrame, CancelFrame)):
            self.cancel_timer()

        if isinstance(frame, BotStartedSpeakingFrame):
            self._bot_speaking = True
            self.last_activity = time.monotonic()
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self._bot_speaking = False
            self.last_activity = time.monotonic()
            logger.info("[UserIdleProcessor] Bot finished speaking. Starting silence countdown.")

        if isinstance(
            frame,
            (
                VADUserStartedSpeakingFrame,
                VADUserStoppedSpeakingFrame,
                UserStartedSpeakingFrame,
                UserStoppedSpeakingFrame,
                UserSpeakingFrame,
                TextFrame,
                TranscriptionFrame,
            ),
        ):
            self.last_activity = time.monotonic()
            if isinstance(
                frame,
                (VADUserStartedSpeakingFrame, UserStartedSpeakingFrame, TranscriptionFrame),
            ):
                if self.retry_count > 0:
                    logger.info(
                        "[UserIdleProcessor] User speech activity detected ({}). "
                        "Resetting idle retry counter from {} to 0.",
                        frame.name,
                        self.retry_count,
                    )
                self.retry_count = 0
                self.timeout = self._base_timeout

        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)
