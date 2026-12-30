"""The settings, from Python or from ``UX_RTC_*``."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from typing import Any
from urllib.parse import urlsplit


@dataclass(frozen=True)
class RtcConfig:
    max_peers: int = 8  # everyone sends to everyone, so a room is small
    peer_ttl_s: int = 30  # a browser that is silent this long has left
    ticket_max_age: int = 300  # seconds to enter with a ticket; who is in stays
    rate_per_minute: int = 300  # messages of one ticket: a new peer means about 20
    rate_burst: int = 200
    stun_urls: tuple[str, ...] = ("stun:stun.l.google.com:19302",)
    turn_urls: tuple[str, ...] = ()
    turn_secret: str = field(default="", repr=False)  # ``static-auth-secret`` of coturn
    turn_ttl_s: int = 300
    livekit_url: str = ""  # wss://…, for calls that are too large to go from browser to browser
    livekit_key: str = ""
    livekit_secret: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            if isinstance(item.default, int) and (type(value) is not int or value < 1):
                raise ValueError(f"{item.name} must be a whole number from 1, not {value!r}")
            if isinstance(item.default, tuple) and isinstance(value, str):
                raise TypeError(f"{item.name} takes a list of addresses, not one text")
        if self.max_peers < 2 or self.peer_ttl_s < 3:
            raise ValueError("max_peers must be at least 2, and peer_ttl_s at least 3")
        if self.turn_urls and not self.turn_secret:
            raise ValueError("turn_urls needs turn_secret, the static-auth-secret of that server")
        livekit = self.livekit_url, self.livekit_key, self.livekit_secret
        if any(livekit) and not all(livekit):
            raise ValueError("LiveKit needs all three: livekit_url, livekit_key and livekit_secret")
        url = urlsplit(self.livekit_url)
        here = url.scheme == "ws" and url.hostname in ("localhost", "127.0.0.1", "::1")
        if self.livekit_url and not (url.hostname and (url.scheme == "wss" or here)):
            raise ValueError("livekit_url must start with wss://, or with ws:// for a server on this machine")
        try:
            wrong = url.port == 0 or "@" in url.netloc
        except ValueError:
            wrong = True
        if wrong:  # each browser gets the address
            raise ValueError("livekit_url has a wrong port, or a name or password in it")

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> RtcConfig:
        """``UX_RTC_MAX_PEERS=4``, ``UX_RTC_TURN_URLS=turn:a.example,turns:b.example``, and so on."""
        given: dict[str, Any] = {}
        for item in fields(cls):
            name = f"UX_RTC_{item.name.upper()}"
            if not (text := env.get(name, "").strip()):
                continue
            if isinstance(item.default, tuple):
                given[item.name] = tuple(url.strip() for url in text.split(",") if url.strip())
            elif isinstance(item.default, int):
                try:
                    given[item.name] = int(text)
                except ValueError:
                    raise ValueError(f"{name} must be a whole number, not {text!r}") from None
            else:
                given[item.name] = text
        return cls(**given)
