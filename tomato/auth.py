import os
import time
import jwt
from fastapi import Request


class Unauthorized(Exception):
    pass


class Forbidden(Exception):
    pass


def _secret():
    return os.getenv("JWT_SECRET", "dev-insecure-jwt-secret")


def create_token(actor_id: str, role: str, ttl_seconds: int = 86400 * 7) -> str:
    now = int(time.time())
    payload = {
        "sub": actor_id,
        "role": role,
        "iat": now,
        "exp": now + ttl_seconds,
    }
    return jwt.encode(payload, _secret(), algorithm="HS256")


def decode_token(token: str) -> dict:
    try:
        payload = jwt.decode(token, _secret(), algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        raise Unauthorized("Invalid or expired token") from exc
    if "sub" not in payload or "role" not in payload:
        raise Unauthorized("Invalid token claims")
    return payload


def extract_token(request: Request, allow_query: bool = False) -> str:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        token = header[7:].strip()
        if token:
            return token
    if allow_query:
        token = request.query_params.get("token", "").strip()
        if token:
            return token
    raise Unauthorized("Missing bearer token")


def require_actor(request: Request, roles=None, allow_query: bool = False) -> dict:
    actor = decode_token(extract_token(request, allow_query=allow_query))
    if roles is not None and actor["role"] not in roles:
        raise Forbidden("Insufficient permissions")
    return actor
