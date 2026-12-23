import asyncio
import collections
import inspect
from pipecat.frames.frames import (
    AudioRawFrame,
    Frame,
    LLMContextFrame,
    OutputTransportMessageUrgentFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from processors.turn_telemetry import ORIGIN_KEY
from loguru import logger
from cascade_metering import billed_duration, publish_cost


class AudioAccumulator(FrameProcessor):
    def __init__(
        self,
        context,
        *,
        project_id,
        stt_languages=None,
        cost_meter=None,
        enable_parallel_stt=False,
        preroll_frames: int = 15,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._context = context
        self._audio_frames = []
        self._preroll_frames = collections.deque(maxlen=max(1, int(preroll_frames)))
        self._accumulating = False
        self._project_id = project_id
        self._stt_languages = stt_languages or ["en-US"]
        self._stt_client = None
        self._stt_task = None
        self._cascade_meter = cost_meter
        self._enable_parallel_stt = bool(enable_parallel_stt)
        self._last_turn_audio: bytes | None = None
        self._last_turn_sample_rate: int = 16000
        self._push_lock = asyncio.Lock()
        logger.info(
            f"AudioAccumulator initialized (parallel_stt={self._enable_parallel_stt}, languages={self._stt_languages})"
        )

    async def push_frame(self, frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM):
        async with self._push_lock:
            await super().push_frame(frame, direction)

    async def _get_stt_client(self):
        if self._stt_client is None:
            from google.api_core.client_options import ClientOptions
            from google.cloud.speech_v2 import SpeechAsyncClient
            self._stt_client = SpeechAsyncClient(
                client_options=ClientOptions(api_endpoint="us-speech.googleapis.com")
            )
        return self._stt_client

    async def _run_parallel_stt(self, audio_data: bytes, target_msg: dict | None = None):
        meter = self._cascade_meter
        cost_key = None
        received = False
        try:
            from google.cloud.speech_v2.types import cloud_speech

            client = await self._get_stt_client()
            config = cloud_speech.RecognitionConfig(
                explicit_decoding_config=cloud_speech.ExplicitDecodingConfig(
                    encoding=cloud_speech.ExplicitDecodingConfig.AudioEncoding.LINEAR16,
                    sample_rate_hertz=16000,
                    audio_channel_count=1,
                ),
                language_codes=self._stt_languages,
                model="chirp_3",
            )
            request = cloud_speech.RecognizeRequest(
                recognizer=f"projects/{self._project_id}/locations/us/recognizers/_",
                config=config,
                content=audio_data,
            )

            if meter:
                cost_key = meter.begin("stt", "chirp_3", "cloud-speech-v2", "us")
                await publish_cost(self)
            response = await client.recognize(request=request)
            received = True
            if meter:
                seconds = billed_duration(getattr(response, "metadata", None))
                meter.update(cost_key, complete=True, in_flight=False, usage={"billed_seconds": seconds})
                await publish_cost(self)

            transcription = ""
            for result in response.results:
                if result.alternatives:
                    transcription += result.alternatives[0].transcript

            if transcription.strip():
                clean_tx = transcription.strip()
                logger.info(f"Parallel STT result: {len(clean_tx)} characters")
                # Keep context.messages strictly append-only (never overwrite target_msg["content"]):
                # mutating prior audio turns into text invalidates Gemini implicit prefix caching on
                # subsequent turns. Only update the UI transcript bubble.
                del target_msg
                await self.push_frame(OutputTransportMessageUrgentFrame(message={
                    "label": "rtvi-ai",
                    "type": "server-message",
                    "data": {
                        'type': 'transcription_replace',
                        'participant': 'User',
                        'text': clean_tx
                    }
                }))
            else:
                logger.warning("Parallel STT returned empty transcription")
        except asyncio.CancelledError:
            logger.debug("Parallel STT task cancelled")
        except Exception as e:
            logger.error(f"Parallel STT error: {e}")
        finally:
            if meter and cost_key and not received:
                meter.update(cost_key, in_flight=False, issue="Background transcript request ended without billed duration")
                await publish_cost(self)

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if isinstance(frame, VADUserStartedSpeakingFrame):
            logger.info("AudioAccumulator: VAD User Started (broadcasting interruption)")
            if self._stt_task and not self._stt_task.done():
                self._stt_task.cancel()
            self._audio_frames = list(self._preroll_frames)
            self._preroll_frames.clear()
            self._accumulating = True

            # Interrupt any in-flight LLM/TTS generation on the server
            await self.broadcast_interruption()
            await self.push_frame(UserStartedSpeakingFrame())

            # Flush client WebAudio playback queue and show immediate VAD listening indicator
            await self.push_frame(OutputTransportMessageUrgentFrame(message={
                "label": "rtvi-ai",
                "type": "server-message",
                "data": {
                    "type": "metrics",
                    "payload": {"type": "interruption", "count": 1},
                },
            }))
            await self.push_frame(OutputTransportMessageUrgentFrame(message={
                "label": "rtvi-ai",
                "type": "server-message",
                "data": {
                    "type": "interim_transcription",
                    "participant": "User",
                    "text": "🎤 Listening...",
                },
            }))
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            logger.info(f"AudioAccumulator: VAD User Stopped (accumulated {len(self._audio_frames)} frames)")
            self._accumulating = False
            await self.push_frame(UserStoppedSpeakingFrame())
            if self._audio_frames:
                logger.info(f"AudioAccumulator: Sending {len(self._audio_frames)} audio frames to LLM")

                audio_data = b''.join([f.audio for f in self._audio_frames])
                self._last_turn_audio = audio_data
                self._last_turn_sample_rate = getattr(self._audio_frames[0], "sample_rate", 16000) or 16000

                maybe_coro = self._context.add_audio_frames_message(
                    audio_frames=self._audio_frames,
                    text="Listen carefully to the user's spoken audio and directly answer or respond to what they just said before continuing:"
                )
                if inspect.iscoroutine(maybe_coro):
                    await maybe_coro
                target_msg = self._context.messages[-1] if getattr(self._context, "messages", None) else None
                self._audio_frames = []

                # Emit User transcription frame FIRST so pipecat-session.ts creates the User bubble
                # and resets turnStarted=false before the Bot's first LLM text chunk arrives.
                # When parallel STT is off (Skip STT), keep context.messages append-only so
                # multi-turn LLM memory stays intact and Gemini implicit prefix caching caches prior audio turns.
                dur_s = len(audio_data) / 32000.0
                bubble_label = "🎤 Audio Message" if self._enable_parallel_stt else f"🎤 Audio Message ({dur_s:.1f}s)"
                tx_payload = {
                    'type': 'transcription',
                    'participant': 'User',
                    'text': bubble_label,
                }
                emo_obs = getattr(self, "_emotion_observer", None)
                utt_id = int(
                    getattr(
                        emo_obs,
                        "transcript_utterance_id",
                        getattr(emo_obs, "current_utterance_id", 0),
                    )
                    or 0
                )
                if utt_id > 0:
                    tx_payload['utterance_id'] = utt_id
                    record_fn = getattr(emo_obs, "record_transcribed_utterance", None)
                    if callable(record_fn):
                        record_fn(utt_id)
                await self.push_frame(OutputTransportMessageUrgentFrame(message={
                    "label": "rtvi-ai",
                    "type": "server-message",
                    "data": tx_payload,
                }))

                ctx_frame = LLMContextFrame(self._context)
                turn_origin = frame.metadata.get(ORIGIN_KEY)
                if turn_origin is not None and getattr(turn_origin, "status", None) is None:
                    ctx_frame.metadata[ORIGIN_KEY] = turn_origin
                    ctx_frame.metadata["turn_id"] = turn_origin.turn_id
                await self.push_frame(ctx_frame)

                if self._enable_parallel_stt:
                    self._stt_task = asyncio.create_task(
                        self._run_parallel_stt(audio_data, target_msg=target_msg)
                    )
        elif isinstance(frame, AudioRawFrame):
            if self._accumulating:
                self._audio_frames.append(frame)
            else:
                self._preroll_frames.append(frame)

        await self.push_frame(frame, direction)
