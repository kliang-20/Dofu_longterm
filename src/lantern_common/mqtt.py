from __future__ import annotations
import json, logging, asyncio
from aiomqtt import Client, MqttError
from .config import load

log = logging.getLogger("lantern.mqtt")
_CFG = load("mqtt")

# ---------------------------------------------------------------------------
# Persistent publisher — one TCP connection shared by all mqtt_publish callers.
# Opens on first publish, reconnects automatically on drop.
# ---------------------------------------------------------------------------

_pub_queue: asyncio.Queue | None = None


async def _ensure_publisher() -> None:
    global _pub_queue
    if _pub_queue is not None:
        return
    _pub_queue = asyncio.Queue(maxsize=512)
    asyncio.create_task(_publisher_loop(), name="mqtt-publisher")


async def _publisher_loop() -> None:
    while True:
        try:
            async with Client(
                _CFG.get("host", "localhost"),
                port=_CFG.get("port", 1883),
                keepalive=60,
            ) as client:
                log.info("MQTT publisher connected")
                while True:
                    topic, payload, qos, retain = await _pub_queue.get()
                    await client.publish(topic, payload, qos=qos, retain=retain)
        except MqttError as e:
            log.warning("MQTT publisher reconnect in 3s: %s", e)
            await asyncio.sleep(3)


async def mqtt_publish(topic: str, obj: dict,
                       qos: int = 0, retain: bool = False) -> None:
    await _ensure_publisher()
    payload = json.dumps(obj, separators=(",", ":")).encode()
    try:
        _pub_queue.put_nowait((topic, payload, qos, retain))
    except asyncio.QueueFull:
        log.warning("MQTT publish queue full, dropping %s", topic)


# ---------------------------------------------------------------------------
# Subscriber — its own long-lived connection, reconnects on MqttError.
# ---------------------------------------------------------------------------

async def mqtt_subscribe(topic_filter: str):
    """Async generator yielding (topic:str, obj:dict). Reconnects on drop."""
    while True:
        try:
            async with Client(
                _CFG.get("host", "localhost"),
                port=_CFG.get("port", 1883),
                keepalive=60,
            ) as c:
                await c.subscribe(topic_filter)
                async for msg in c.messages:
                    if msg.topic is None:
                        continue
                    topic_str = str(msg.topic)
                    try:
                        obj = json.loads(msg.payload.decode())
                        log.debug("MQTT msg on %s: %s", topic_str, obj)
                        yield topic_str, obj
                    except json.JSONDecodeError:
                        log.error("Bad JSON on %s", topic_str)
        except MqttError as e:
            log.warning("MQTT subscriber reconnect in 3s: %s", e)
            await asyncio.sleep(3)
