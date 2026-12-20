"""Observe raw SDK frames only when a tool call or run verdict needs verification."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from threading import Lock


_install_lock = Lock()
_active = ContextVar("response_frames", default=None)


class _Frames:
    def __init__(self, client, stream):
        self.client = client
        self.stream = stream
        self.attempt = None
        self.error = ""

    def observe(self, data):
        self.stream.observe(self.attempt, data)


def _install(client):
    # Instance-local hooks. A retry starts a fresh sequence, never a continuation.
    with _install_lock:
        prepare = client._prepare_request
        process = client._process_response_data

        @wraps(prepare)
        def prepare_request(*args, **kwargs):
            frames = _active.get()
            if frames is not None and frames.client is client:
                frames.attempt = object()
            return prepare(*args, **kwargs)

        @wraps(process)
        def process_response_data(*args, **kwargs):
            frames = _active.get()
            if frames is not None and frames.client is client:
                try:
                    frames.observe(kwargs["data"])
                except Exception as error:
                    frames.error = f"无法核验模型响应。{error}"
            return process(*args, **kwargs)

        if not getattr(prepare, "_aic_frames", False):
            prepare_request._aic_frames = True
            client._prepare_request = prepare_request
        if not getattr(process, "_aic_frames", False):
            process_response_data._aic_frames = True
            client._process_response_data = process_response_data


@contextmanager
def observe_response(client, stream):
    if stream is not None:
        _install(client)
    frames = _Frames(client, stream) if stream is not None else None
    token = _active.set(frames)
    try:
        yield
    finally:
        _active.reset(token)
        if frames is not None and frames.error:
            stream.error = frames.error
