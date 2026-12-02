"""
A Redis that stops answering (rather than refusing connections) used to hang
every request that touched it. These tests point the app's real Redis
clients at a server that accepts connections and then says nothing, which is
what a blackholed network path looks like once connected.
"""

import socket
import threading
import time

import pytest
from redis import Redis
from redis.connection import ConnectionPool
from redis.exceptions import RedisError

from app.config import settings
from app.core.celery import celery_app
from app.core.redis import redis_client
from app.limiter import limiter

# Generous: the point is "gives up in seconds", not "hangs for minutes".
MAX_SECONDS = settings.REDIS_TIMEOUT_SECONDS * 3 + 2


@pytest.fixture
def silent_server():
    """Accepts connections and never replies. Yields its port."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(16)
    held = []
    stop = threading.Event()

    def accept_forever():
        server.settimeout(0.2)
        while not stop.is_set():
            try:
                held.append(server.accept()[0])
            except (socket.timeout, OSError):
                continue

    thread = threading.Thread(target=accept_forever, daemon=True)
    thread.start()
    yield server.getsockname()[1]
    stop.set()
    thread.join(timeout=2)
    for conn in held:
        conn.close()
    server.close()


def _same_client_pointed_at(client: Redis, port: int) -> Redis:
    """A client built from the app client's own connection settings."""
    kwargs = {
        **client.connection_pool.connection_kwargs,
        "host": "127.0.0.1",
        "port": port,
    }
    return Redis(connection_pool=ConnectionPool(**kwargs))


@pytest.mark.parametrize(
    "name,client",
    [
        ("app cache client", lambda: redis_client),
        ("rate limiter storage", lambda: limiter._storage.storage),
    ],
)
class TestSilentRedis:
    def test_timeouts_are_configured(self, name, client):
        kwargs = client().connection_pool.connection_kwargs
        assert kwargs["socket_timeout"] == settings.REDIS_TIMEOUT_SECONDS
        assert kwargs["socket_connect_timeout"] == settings.REDIS_TIMEOUT_SECONDS

    def test_a_silent_server_fails_fast_instead_of_hanging(
        self, name, client, silent_server
    ):
        pointed = _same_client_pointed_at(client(), silent_server)

        started = time.monotonic()
        with pytest.raises(RedisError):
            pointed.ping()
        assert time.monotonic() - started < MAX_SECONDS


class TestCeleryBroker:
    def test_timeouts_are_configured(self):
        conf = celery_app.conf
        timeout = settings.REDIS_TIMEOUT_SECONDS
        assert conf.broker_connection_timeout == timeout
        assert conf.broker_transport_options["socket_timeout"] == timeout
        assert conf.broker_transport_options["socket_connect_timeout"] == timeout
        assert conf.redis_socket_timeout == timeout
        assert conf.redis_socket_connect_timeout == timeout

    def test_enqueue_to_a_silent_broker_fails_fast(self, silent_server):
        """Queueing a prediction's job happens inside POST /predictions.
        prediction_service treats a failed enqueue as non-fatal, but only once
        it fails: with no broker timeout it never did, and the request hung.

        Runs in a thread so a regression fails here instead of hanging CI."""
        from app.tasks.prediction_tasks import process_prediction_task

        broker = f"redis://127.0.0.1:{silent_server}/0"
        outcome: dict = {}

        def enqueue():
            started = time.monotonic()
            try:
                process_prediction_task.apply_async(
                    args=[1], connection=celery_app.connection_for_write(broker)
                )
            except Exception as error:
                outcome["error"] = error
            outcome["seconds"] = time.monotonic() - started

        thread = threading.Thread(target=enqueue, daemon=True)
        thread.start()
        thread.join(timeout=MAX_SECONDS * 2)

        assert not thread.is_alive(), "enqueue is still hanging on a silent broker"
        assert "error" in outcome, "enqueue should fail, not succeed, here"
        assert outcome["seconds"] < MAX_SECONDS * 2
