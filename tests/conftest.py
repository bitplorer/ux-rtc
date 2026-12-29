"""A real server and real browsers. Camera and microphone are the ones that Chrome makes up."""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import fakeredis
import pytest
import redis
import uvicorn
from websockets.sync.client import connect

from scripts import chrome_floor

SECRET = "only-for-the-tests-0123456789abcdef"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in ("REDIS_URL", "UXCOMPOSE_STATE_STORE", "UX_RTC_TURN_URLS", "UX_RTC_TURN_SECRET"):
        monkeypatch.delenv(name, raising=False)


def until(check, what: str, seconds: float = 15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if found := check():
            return found
        time.sleep(0.02)
    raise AssertionError(f"never: {what}")


@pytest.fixture
def serve():
    """Runs an ASGI app and returns its address."""
    running = []

    def start(app) -> str:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", timeout_graceful_shutdown=2)
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        running.append((server, thread))
        until(lambda: server.started, "the server started")
        return f"http://127.0.0.1:{port}"

    yield start
    for server, thread in running:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def fake_redis(monkeypatch):
    server = fakeredis.FakeServer()

    def from_url(_url, **options):
        assert options["socket_timeout"] and options["socket_connect_timeout"]
        return fakeredis.FakeRedis(server=server, decode_responses=options.get("decode_responses", False))

    monkeypatch.setattr(redis.Redis, "from_url", from_url)


class Chrome:
    def __init__(self) -> None:
        assert chrome_floor.main(["chrome_floor"]) == 0, "Chrome 155 or newer is needed"
        self.profile = tempfile.mkdtemp(prefix="ux-rtc-")
        self.proc = subprocess.Popen(
            [chrome_floor.find_chrome(), "--headless=new", "--disable-gpu", "--no-sandbox", "--disable-dev-shm-usage",
             "--no-first-run", "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
             # Two tabs of one machine find each other without a STUN server or mDNS.
             "--disable-features=WebRtcHideLocalIpsWithMdns", "--autoplay-policy=no-user-gesture-required",
             "--remote-debugging-port=0", f"--user-data-dir={self.profile}", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        port_file = Path(self.profile, "DevToolsActivePort")
        port, path = until(lambda: port_file.is_file() and len(lines := port_file.read_text().split()) == 2 and lines,
                           "Chrome opened its port", 60)
        self.ws = connect(f"ws://127.0.0.1:{port}{path}", max_size=8_000_000)
        self.last = 0
        self.contexts: list[str] = []

    def call(self, method: str, session: str | None = None, **params):
        self.last += 1
        where = {"sessionId": session} if session else {}
        self.ws.send(json.dumps({"id": self.last, "method": method, "params": params, **where}))
        while (message := json.loads(self.ws.recv(timeout=30))).get("id") != self.last:
            pass
        assert "error" not in message, message
        return message["result"]

    def open(self, url: str, before: str = "") -> Tab:
        context = self.call("Target.createBrowserContext")["browserContextId"]
        self.contexts.append(context)
        target = self.call("Target.createTarget", url="about:blank", browserContextId=context)["targetId"]
        tab = Tab(self, target, self.call("Target.attachToTarget", targetId=target, flatten=True)["sessionId"])
        tab.call("Page.enable")
        if before:
            tab.call("Page.addScriptToEvaluateOnNewDocument", source=before)
        tab.call("Page.navigate", url=url)
        tab.until("location.href !== 'about:blank' && document.readyState === 'complete'")
        return tab

    def tidy(self) -> None:
        while self.contexts:
            self.call("Target.disposeBrowserContext", browserContextId=self.contexts.pop())

    def close(self) -> None:
        try:
            self.call("Browser.close")
            self.ws.close()
            self.proc.wait(timeout=10)
        except Exception as error:  # the browser must not outlive the tests
            print("Chrome did not close by itself:", error, file=sys.stderr)
            self.proc.kill()
            self.proc.wait(timeout=10)
        shutil.rmtree(self.profile, ignore_errors=True)


class Tab:
    def __init__(self, chrome: Chrome, target: str, session: str) -> None:
        self.chrome, self.target, self.session = chrome, target, session

    def call(self, method: str, **params):
        return self.chrome.call(method, self.session, **params)

    def ev(self, expression: str):
        found = self.call("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True)
        assert "exceptionDetails" not in found, (expression, found)
        return found["result"].get("value")

    def until(self, expression: str, seconds: float = 15) -> None:
        try:
            until(lambda: self.ev(f"(async () => !!({expression}))()"), expression, seconds)
        except AssertionError as error:
            raise AssertionError(f"{error}; seen: {self.ev('JSON.stringify(window.seen ?? null)')}") from None

    def close(self) -> None:
        """As a visitor does it."""
        self.chrome.call("Target.closeTarget", targetId=self.target)


@pytest.fixture(scope="session")
def browser():
    chrome = Chrome()
    try:
        yield chrome
    finally:
        chrome.close()


@pytest.fixture
def chrome(browser):
    yield browser
    browser.tidy()
