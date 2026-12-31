# Changelog

## 0.2.0

The first number with a changelog. It needs ux-channel `f207b12` and ux-dom `4251606`, as ux-compose does.

- Calls between browsers: rooms, tickets, routes and the script. With `ux-rtc[redis]` for more than one worker.
- Larger calls over a LiveKit server.
- A connection that Chrome refuses at the start is tried up to three times. One that does not open within 15 seconds is `"failed"`.
- **Breaking, from ux-channel:** a Channel starts with `Channel(app)`; `Channel.boot(app)` is gone.
