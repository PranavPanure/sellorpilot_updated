import functools
import inspect
from typing import Any, Callable
from slowapi import Limiter
from slowapi.util import get_remote_address
from starlette.requests import Request

from core.config import settings


def get_session_rate_key(request: Request) -> str:
    session_id = getattr(request.state, "rate_session_id", "missing-session")
    return f"{settings.TENANT_ID}:{session_id}"


def get_tenant_rate_key(request: Request) -> str:
    from db.tenant_scope import current_tenant_id
    tenant = current_tenant_id.get() or settings.TENANT_ID
    return f"tenant:{tenant}"


class SafeLimiter(Limiter):
    """Limiter that safely bypasses rate limiting when an endpoint is called directly as a Python function in unit tests without a Starlette Request."""

    def limit(self, *limit_args: Any, **limit_kwargs: Any) -> Callable:
        orig_decorator = super().limit(*limit_args, **limit_kwargs)

        def decorator(func: Callable) -> Callable:
            wrapped = orig_decorator(func)

            if inspect.iscoroutinefunction(func):
                @functools.wraps(func)
                async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                    req = kwargs.get("request")
                    if req is None and not any(isinstance(a, Request) for a in args):
                        return await func(*args, **kwargs)
                    return await wrapped(*args, **kwargs)

                return async_wrapper
            else:
                @functools.wraps(func)
                def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
                    req = kwargs.get("request")
                    if req is None and not any(isinstance(a, Request) for a in args):
                        return func(*args, **kwargs)
                    return wrapped(*args, **kwargs)

                return sync_wrapper

        return decorator


limiter = SafeLimiter(
    key_func=get_remote_address,
    storage_uri=settings.RATE_LIMIT_STORAGE_URI,
    headers_enabled=False,
)
