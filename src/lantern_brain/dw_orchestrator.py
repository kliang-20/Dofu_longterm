"""Simple DW orchestrator

This lightweight orchestrator listens for touch "hold" gestures and triggers
the full meditation session. It intentionally omits MQTT/config complexity
and focuses solely on the single behavior requested.

Run as:
    python -m lantern_brain.dw_orchestrator

It expects the project's `lantern_common.mqtt` helpers to be available.
"""

import asyncio
import logging
from typing import Optional

from lantern_common.mqtt import mqtt_subscribe


log = logging.getLogger("dw_orchestrator")


class DwOrchestrator:
    """Minimal orchestrator that starts a MeditationSession on a 'hold' gesture."""

    def __init__(self) -> None:
        self._session_task: Optional[asyncio.Task] = None

    async def _start_session(self) -> None:
        """Start a meditation session if one is not already running."""
        if self._session_task is not None and not self._session_task.done():
            log.info("Meditation session already running; ignoring hold")
            return

        async def _run():
            try:
                log.info("Starting full meditation session")
                # Import locally to avoid circular imports during startup
                from lantern_brain.meditation_session import MeditationSession

                session = MeditationSession(kind="macro")
                await session.run()
                log.info("Meditation session finished")
            except asyncio.CancelledError:
                log.info("Meditation session task cancelled")
            except Exception:
                log.exception("Meditation session failed")
            finally:
                self._session_task = None

        self._session_task = asyncio.create_task(_run())

    async def run(self) -> None:
        """Main loop: subscribe to touch sensor events and trigger on 'hold'."""
        log.info("DW Orchestrator started - listening for hold gestures")

        try:
            async for topic, msg in mqtt_subscribe("lantern/sensor/#"):
                # topic may be an object; coerce to string
                topic_str = (
                    getattr(topic, "topic", None)
                    or getattr(topic, "name", None)
                    or str(topic)
                )

                # We're interested in touch gestures
                if topic_str.endswith("/touch/gesture") or topic_str.endswith("/touch"):
                    try:
                        if isinstance(msg, dict) and msg.get("gesture") == "hold":
                            log.info("Hold gesture detected (topic=%s)", topic_str)
                            await self._start_session()
                    except Exception:
                        log.exception("Error handling touch message")

        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("DW orchestrator loop failed")
        finally:
            # Ensure any running session is cancelled on shutdown
            if self._session_task is not None and not self._session_task.done():
                self._session_task.cancel()
                try:
                    await self._session_task
                except asyncio.CancelledError:
                    pass


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    orchestrator = DwOrchestrator()
    try:
        await orchestrator.run()
    except KeyboardInterrupt:
        log.info("Shutting down DW orchestrator")


if __name__ == "__main__":
    asyncio.run(main())
