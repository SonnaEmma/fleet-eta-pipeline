import asyncio, os
from azure.eventhub import TransportType
from azure.eventhub.aio import EventHubConsumerClient

CONN = os.environ.get("EVENTHUB_CONN", "")   # enthält EntityPath=...

async def on_event(ctx, event):
    print(f"Partition {ctx.partition_id}: {event.body_as_str()[:100]}", flush=True)

async def on_error(ctx, error):
    print("FEHLER:", error, flush=True)

async def on_partition_initialize(ctx):
    print(f"Partition {ctx.partition_id} gestartet", flush=True)

async def heartbeat():
    n = 0
    while True:
        await asyncio.sleep(10)
        n += 10
        print(f"... {n}s gewartet, bisher keine neue Nachricht", flush=True)

async def main():
    client = EventHubConsumerClient.from_connection_string(
        CONN,
        consumer_group="$Default",
        transport_type=TransportType.AmqpOverWebsocket,
    )
    async with client:
        props = await client.get_eventhub_properties()
        print("Verbindung OK. Partitionen:", props["partition_ids"], flush=True)
        for pid in props["partition_ids"]:
            p = await client.get_partition_properties(pid)
            print(f"  Partition {pid}: letzte Sequenznummer = {p['last_enqueued_sequence_number']}, "
                  f"leer = {p['is_empty']}", flush=True)
        asyncio.create_task(heartbeat())
        await client.receive(on_event=on_event, on_error=on_error,
                             on_partition_initialize=on_partition_initialize,
                             starting_position="-1")

asyncio.run(main())