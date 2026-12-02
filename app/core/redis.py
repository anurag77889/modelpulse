from redis import Redis

from app.config import settings

redis_client = Redis.from_url(
    settings.REDIS_URL,
    decode_responses=True,
    socket_connect_timeout=settings.REDIS_TIMEOUT_SECONDS,
    socket_timeout=settings.REDIS_TIMEOUT_SECONDS,
)
