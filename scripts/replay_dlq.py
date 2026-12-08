import asyncio
import logging
import os
import sys
import pathlib

# Add project root to sys.path
root_dir = pathlib.Path(__file__).parent.parent.resolve()
sys.path.append(str(root_dir))

import aio_pika
from bookings_service.events.bus import (
    EXCHANGE_NAME,
    DEAD_LETTER_QUEUE,
    declare_consumer_topology,
)

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)

async def replay_dlq():
    rabbitmq_url = os.getenv("RABBITMQ_URL", "amqp://app:app@rabbitmq:5672/")
    
    logger.info("Connecting to RabbitMQ at %s", rabbitmq_url)
    try:
        connection = await aio_pika.connect_robust(rabbitmq_url)
    except Exception as e:
        logger.error("Failed to connect to RabbitMQ: %s", e)
        sys.exit(1)

    async with connection:
        channel = await connection.channel()
        
        # 1. Declare the main topic exchange
        exchange = await channel.declare_exchange(
            EXCHANGE_NAME, aio_pika.ExchangeType.TOPIC, durable=True
        )
        
        # 2. Declare the DLX and the DLQ
        # Note: declare_consumer_topology also declares the DLX.
        _, dlq = await declare_consumer_topology(channel, DEAD_LETTER_QUEUE, ("dummy",))
        
        logger.info("Connected. Listening on %s. Press Ctrl+C to stop.", DEAD_LETTER_QUEUE)
        
        async with dlq.iterator() as messages:
            async for message in messages:
                async with message.process():
                    logger.info("Replaying message: %s (ID: %s)", 
                                message.body.decode(), 
                                message.message_id)
                    
                    # Determine routing key from message type or body
                    routing_key = message.type or "replayed.event"
                    
                    # Re-publish to the main topic exchange
                    await exchange.publish(
                        aio_pika.Message(
                            body=message.body,
                            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                            message_id=message.message_id,
                            type=message.type,
                            headers=message.headers,
                        ),
                        routing_key=routing_key,
                    )
                    logger.info("Successfully replayed message %s to %s", message.message_id, routing_key)

if __name__ == "__main__":
    try:
        asyncio.run(replay_dlq())
    except KeyboardInterrupt:
        logger.info("Replay stopped by user.")
    except Exception as e:
        logger.error("Replay failed: %s", e)
        sys.exit(1)
