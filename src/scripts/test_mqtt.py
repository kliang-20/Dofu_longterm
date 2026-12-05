import asyncio
from lantern_common.mqtt import mqtt_publish, mqtt_subscribe

async def test_publish():
    print("Publishing test message...")
    await mqtt_publish(
        topic="lantern/test",
        obj={"test": True, "message": "Hello, Lantern!"},
        qos=1,
        retain=False,
    )
    print("✅ Published.")

async def test_subscribe():
    print("Subscribing to topic `lantern/test`... (waiting for a message)")
    async for topic, obj in mqtt_subscribe("lantern/test"):
        print(f"📥 Received on {topic}: {obj}")
        break

async def main():
    await test_publish()
    await test_subscribe()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("🛑 Exiting.")