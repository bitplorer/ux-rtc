# Security

Report a problem in a
[GitHub Security Advisory](https://github.com/bitplorer/ux-rtc/security/advisories/new)
or to **bitplorer@outlook.com**, not in a public issue.

Before 1.0 only the newest commit gets fixes.

- Who may enter a room is decided by your code, before it calls `rtc.ticket`.
- A ticket is signed, is good for one room, ends, and can be revoked.
- The server makes the id of a peer from the ticket and a secret of the tab. A browser cannot
  take that of another.
- After a revoke, a password for TURN is good until it ends (`turn_ttl_s`), and who came without
  a WebSocket stays in the list for up to `peer_ttl_s`.
- Over LiveKit, a token to enter is good for 10 seconds, and LiveKit allows a minute more. After a
  revoke the person is removed. On a LiveKit server of your own they could come back with a changed
  browser, and are then removed within about 30 seconds, while the process runs that revoked them;
  see the README.
- A LiveKit server can see and hear the calls that go over it.
- WebRTC encrypts sound, picture and messages between the browsers. The keys are exchanged
  through your server, so the people in a call trust it.
- People in a room learn each other's IP address.
- Names and messages come from users. Show them as text.
