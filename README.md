# ux-rtc

Audio, video and data calls between browsers, for a [ux-channel](https://github.com/bitplorer/ux-channel)
or [ux-compose](https://github.com/bitplorer/ux-compose) app. Sound, picture and messages go from
browser to browser (WebRTC). Your server only decides who may enter a room and passes on what the
browsers need to find each other.

Everyone in a room sends to everyone else, so this is for small rooms: 8 people, unless you set
another number. For larger calls it lets people into rooms of a [LiveKit](https://livekit.io) server,
see [below](#larger-calls-livekit). It has no recording and no media server of its own.

## Install

Python 3.14 or newer. Not on PyPI. Take `<commit>` from the
[list of commits](https://github.com/bitplorer/ux-rtc/commits/main):

```bash
pip install "ux-rtc @ git+https://github.com/bitplorer/ux-rtc.git@<commit>"
```

With more than one worker, take `ux-rtc[redis]`.

## On the server

```python
import ux_rtc
from fastapi import FastAPI, HTTPException
from ux_channel import Channel

app = FastAPI()
ch = Channel.boot(app)
rtc = ux_rtc.attach(app, ch)


@app.post("/call-ticket")
def call_ticket() -> dict:
    user = current_user()  # yours
    if not may_enter(user, "team"):  # yours
        raise HTTPException(403)
    return {"ticket": rtc.ticket("team", sub=user.id, name=user.name)}
```

In ux-compose, take both from `built = build(...)`: `ux_rtc.attach(built.asgi, built.app.channel)`.
Load the script in `document.py`:

```python
document.use(ux_rtc.script())
```

**A ticket is the only thing that opens a room.** Check who asks before you make one.

- It is good for one room, and for 5 minutes to enter with.
- `sub` is your id of the person. Give it whenever you know who it is: then the limits count for
  the person and not for each ticket. One person can be in a room with three tabs.
- **To put someone out, first take the right away, then call `ch.revoke_subject(sub)`.** The page
  asks for a new ticket by itself, so your route above has to say no by then. The others drop the
  connection when the person leaves their list: at once, or after up to 30 seconds without a
  WebSocket.
- `name` is what the others see. Room, sub and name can be read in the ticket.

## In the page

```js
const room = await uxRtc.join({
  // A function, so that the page gets a new one when the old one has ended.
  ticket: async () => (await (await fetch("/call-ticket", { method: "POST" })).json()).ticket,
  onPeers: (peers) => {},           // [{ id, name }], without you
  onStream: (id, stream) => {},     // video.srcObject = stream; null when the peer sends nothing more
  onMessage: (id, message) => {},   // what the peer sent
  onState: (id, state) => {},       // "open": messages go through; "left"; or that of the connection.
                                    // "failed": it broke, or it is not open after 15 seconds
  onError: (error) => {},           // it goes on trying
  onEnd: (why) => {},               // "ticket", "full" or "refused": it does not
});

video.srcObject = await room.start();   // camera and microphone; or start({ audio: true })
room.mute("audio");                     // until room.mute("audio", false), also after another start()
room.send({ text: "hello" });           // to all; room.send(message, id) to one
room.stop();                            // camera and microphone off, still in the room
room.leave();
```

- `join` rejects with `error.why` if the server does not let you in.
- `start` also takes a `MediaStream`, such as one of `getDisplayMedia` for the screen. A second
  `start` takes the place of the first. If `stop` or another `start` comes while the browser still
  asks the user, the earlier `start` rejects with an `AbortError`, and its camera stays off.
- `send` returns to how many it went. It keeps nothing for later.
- `ticket` can be a text too. Then the call ends when the ticket is too old and the page needs it
  again: after a break of the line, or at any time without a WebSocket.
- **A name and a message come from the other browser or its user. Show them as text**
  (`textContent`), never as HTML.
- The camera needs https, or localhost.
- The path is `/ux-channel/calls`. If your Channel has another path, give `path: "/yours/calls"`.

If the WebSocket does not get through, the page asks once a second over HTTP.

If one person loses the way to the server, their call goes on for up to 30 seconds (`peer_ttl_s`).
Then the others take them for gone, and connect again when they are back. A restart of the server
with rooms in memory connects everyone anew.

## Larger calls: LiveKit

Each browser sends once, to a LiveKit server, which passes it on. That server is yours or LiveKit
Cloud; ux-rtc decides who gets in, and puts people out. Set `livekit_url`, `livekit_key` and
`livekit_secret`, then:

```python
ticket = rtc.livekit_ticket("town-hall", sub=user.id, name=user.name, publish=user.is_speaker)
```

```js
const room = await uxRtc.livekit({
  ticket,                       // or a function, as for join
  onRoom: (room, LiveKit) => {  // before it connects
    room.on(LiveKit.RoomEvent.TrackSubscribed, (track) => videos.append(track.attach()));
  },
  options: {},                  // for LiveKit's Room
});
await room.localParticipant.enableCameraAndMicrophone();   // with publish=True
await room.disconnect();
```

- The room is that of [livekit-client](https://docs.livekit.io/reference/client-sdk-js/), with all it
  can do. Its script comes from jsDelivr when you first call `uxRtc.livekit`, and only if its hash is
  right. If your page has loaded a livekit-client as `window.LivekitClient`, that one is used.
- `uxRtc.livekit` rejects with `error.why`: `"ticket"`, `"refused"`, or `"later"`.
- **Only with `publish=True` may the person send** sound, picture and messages. Everyone may listen.
- A ticket for LiveKit does not open `/calls`, where everyone sends, nor the other way round.
- A person is in a room once. A second tab takes the place of the first.
- LiveKit sees the names that you give, but your ids and room names only as a hash.
- The Content-Security-Policy has to allow the server:
  `Csp.prod(connect_src=["'self'", "wss://calls.example", "https://calls.example"])`.

**To put someone out, first take the right away, then call `ch.revoke_subject(sub)`**, as above.
ux-rtc then tells the LiveKit server to remove them. Know its limits:

- The process where you call it does that. It needs a way to the LiveKit server, and `attach` with
  the same settings, also when it only revokes.
- LiveKit Cloud then refuses their old token. **A server of your own does not:** with a changed
  browser they could come back, and get a newer token each time. So the process looks about every
  30 seconds, for as long as it runs, and removes them again. They may see and hear the call in
  between, and longer if the LiveKit server answers slowly. If the process ends, nobody looks any
  more. To shut everybody out for good, give the LiveKit server a new key and secret.
- Do not change the `metadata` of a person through LiveKit's own API. It says when they signed in. With
  another value somebody may stay after a revoke, or be put out again after they signed in anew.
  The person cannot change it: the token does not allow that.
- If the LiveKit server cannot be reached, that is logged and tried again after about 30 seconds.

## Settings

`ux_rtc.attach(app, ch, ux_rtc.RtcConfig(max_peers=4))`, or from the environment:

| Setting | Variable | Default | |
|---------|----------|---------|---|
| `max_peers` | `UX_RTC_MAX_PEERS` | 8 | in one room |
| `peer_ttl_s` | `UX_RTC_PEER_TTL_S` | 30 | who is silent this long has left |
| `ticket_max_age` | `UX_RTC_TICKET_MAX_AGE` | 300 | seconds to enter with a ticket |
| `rate_per_minute` | `UX_RTC_RATE_PER_MINUTE` | 300 | requests and signals of one person |
| `rate_burst` | `UX_RTC_RATE_BURST` | 200 | how many of them at once |
| `stun_urls` | `UX_RTC_STUN_URLS` | a server of Google | with commas between them |
| `turn_urls` | `UX_RTC_TURN_URLS` | none | with commas between them |
| `turn_secret` | `UX_RTC_TURN_SECRET` | none | `static-auth-secret` of coturn |
| `turn_ttl_s` | `UX_RTC_TURN_TTL_S` | 300 | how long a TURN password is good |
| `livekit_url` | `UX_RTC_LIVEKIT_URL` | none | `wss://…`, or `ws://` on this machine |
| `livekit_key` | `UX_RTC_LIVEKIT_KEY` | none | the API key |
| `livekit_secret` | `UX_RTC_LIVEKIT_SECRET` | none | the API secret, which stays on the server |

**For users outside your own network, run a TURN server.** Without one, some of them cannot
connect: their network lets no direct connection through. ux-rtc makes short-lived passwords for
[coturn](https://github.com/coturn/coturn) with `use-auth-secret`; the secret stays on the server.
Everyone in a room gets one, so in coturn close your private networks with `denied-peer-ip`, and
set `total-quota`.

A STUN server learns the address of each visitor. For none, give `stun_urls=()` in Python.
The people in a room learn each other's address: that is how a direct connection works.

**With more than one worker** set `REDIS_URL`, as for ux-channel. Without it each worker has rooms
of its own, and `ch.doctor()` says so. The clocks of the workers must agree to a few seconds.

**Logs:** a browser cannot send a header with a WebSocket, so the ticket of `/calls/ws` is in the
address. Keep the query of that path out of the logs of your proxy.

## What belongs here

| What | Where |
|------|-------|
| Rooms, tickets for calls, the script of the page | here |
| Tickets, limits, signed actions, live regions | [ux-channel](https://github.com/bitplorer/ux-channel) |
| Buttons and video tiles | [ux-components](https://github.com/bitplorer/ux-components), or your app |

## License

[MIT](LICENSE)
