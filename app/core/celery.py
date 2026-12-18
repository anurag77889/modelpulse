from celery import Celery

from app.config import settings

celery_app = Celery("ml_monitor")

celery_app.conf.update(
    broker_url=settings.CELERY_BROKER_URL,
    result_backend=settings.CELERY_RESULT_BACKEND,
    task_serializer=settings.CELERY_TASK_SERIALIZER,
    accept_content=settings.CELERY_ACCEPT_CONTENT,
    result_serializer=settings.CELERY_RESULT_SERIALIZER,
    # Queueing a prediction's background job happens inside the request. A
    # broker that stops answering must fail fast so the request can finish
    # (the caller already treats a failed enqueue as non-fatal).
    broker_connection_timeout=settings.REDIS_TIMEOUT_SECONDS,
    broker_transport_options={
        "socket_connect_timeout": settings.REDIS_TIMEOUT_SECONDS,
        "socket_timeout": settings.REDIS_TIMEOUT_SECONDS,
    },
    redis_socket_connect_timeout=settings.REDIS_TIMEOUT_SECONDS,
    redis_socket_timeout=settings.REDIS_TIMEOUT_SECONDS,
    include=("app.tasks.prediction_tasks", "app.tasks.drift_tasks"),
    # Needs a `celery beat` process running to take effect.
    beat_schedule={
        "sweep-unprocessed-predictions": {
            "task": "sweep_unprocessed_predictions",
            "schedule": 300.0,  # every 5 minutes
        },
        "run-drift-checks": {
            "task": "run_drift_checks",
            "schedule": settings.DRIFT_CHECK_INTERVAL_SECONDS,
        },
    },
)
