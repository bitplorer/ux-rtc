/* ux-rtc: calls between browsers. Everyone in a room has a connection to everyone else.
   The server only passes on what the browsers need to find each other. */
(() => {
  "use strict";

  const SOCKET_WAIT_MS = 5000, POLL_MS = 1000, POLLS = 20, WAIT_MAX_MS = 15000, OPEN_WAIT_MS = 15000, TRIES = 3;
  const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

  const post = (path, ticket, body, keepalive = false) => fetch(path, {
    method: "POST",
    credentials: "same-origin",
    keepalive,
    headers: { "Content-Type": "application/json", "X-Channel": "1", Authorization: `Bearer ${ticket}` },
    body: JSON.stringify(body),
  });

  class Room {
    /* What the page may give; see the README. */
    constructor({ ticket, path = "/ux-channel/calls", onPeers, onStream, onMessage, onState, onError, onEnd }) {
      Object.assign(this, { path, onPeers, onStream, onMessage, onState, onError, onEnd });
      this.askTicket = typeof ticket === "function" ? ticket : null;
      this.ticket = this.askTicket ? null : ticket;
      this.tab = Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
      this.id = null;
      this.peers = [];
      this.stream = null;
      this.turn = 0; // of start() and stop(): the last one counts
      this.muted = new Set();
      this.out = new MediaStream(); // what the others know it as: it stays when the camera changes
      this.links = new Map(); // peer id -> its connection
      this.since = 0;
      this.entered = null;
      this.ice = [];
      this.alive = true;
      this.sending = Promise.resolve();
      this.inside = new Promise((yes, no) => Object.assign(this, { yes, no }));
    }

    tell(name, ...args) {
      try {
        this[name]?.(...args);
      } catch (error) {
        console.error("ux-rtc:", name, error); // a mistake of the page must not end the call
      }
    }

    // --- to the server -------------------------------------------------------

    async renew() {
      if (this.askTicket) this.ticket = await this.askTicket();
      return !!this.askTicket;
    }

    post(body, keepalive = false) {
      return post(this.path, this.ticket, body, keepalive);
    }

    async run() {
      let wait = 500, renewed = false;
      while (this.alive) {
        let status = 0;
        try {
          if (!this.ticket) await this.renew();
          if (await this.overSocket()) [wait, renewed] = [500, false];
          for (let i = 0; this.alive && i < POLLS; i++) {
            const answer = await this.post({ op: "enter", tab: this.tab, since: this.since });
            status = answer.status;
            if (!answer.ok) break;
            this.update(await answer.json());
            if (i === 0) this.again();
            [wait, renewed] = [500, false];
            await sleep(POLL_MS);
          }
          if (!this.alive || status === 200) continue;
          if (status === 401 && !renewed && (await this.renew())) {
            renewed = true;
            continue;
          }
          if (status === 401 || status === 409) return this.end(status === 409 ? "full" : "ticket");
          if (status < 500 && status !== 429) return this.end("refused");
          this.tell("onError", new Error(`the server answered ${status}`));
        } catch (error) {
          this.tell("onError", error); // no network, or the page got no new ticket
        }
        await sleep(wait);
        wait = Math.min(wait * 2, WAIT_MAX_MS);
      }
    }

    /** Until the socket closes. False if it never opened: a proxy may not let it through. */
    overSocket() {
      return new Promise((done) => {
        const url = new URL(`${this.path}/ws`, location.href);
        url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
        url.search = new URLSearchParams({ ticket: this.ticket });
        const socket = new WebSocket(url);
        const late = setTimeout(() => socket.close(), SOCKET_WAIT_MS);
        let open = false;
        socket.onopen = () => socket.send(JSON.stringify({ tab: this.tab, since: this.since }));
        socket.onmessage = ({ data }) => {
          const message = JSON.parse(data);
          if (message.error) {
            if (message.status !== 404) this.tell("onError", new Error(message.error)); // 404: that peer just left
            return;
          }
          clearTimeout(late);
          this.update(message);
          if (open) return;
          open = true;
          this.socket = socket;
          this.again();
        };
        socket.onclose = () => {
          clearTimeout(late);
          this.socket = null;
          done(open);
        };
        this.closing = socket;
      });
    }

    signal(to, kind, payload) {
      if (this.socket?.readyState === WebSocket.OPEN) {
        this.socket.send(JSON.stringify({ to, kind, payload }));
        return;
      }
      // One after the other: the order counts. What gets lost here, again() repairs.
      this.sending = this.sending
        .then(() => this.alive && this.post({ op: "signal", tab: this.tab, to, kind, payload }))
        .catch(() => {});
    }

    /** The way to the server is there again: an offer may have been lost with the old one. */
    again() {
      for (const [id, { pc }] of this.links) {
        if (pc.signalingState === "have-local-offer") this.signal(id, "offer", pc.localDescription);
      }
    }

    // --- from the server -----------------------------------------------------

    update({ peer, peers, signals, iceServers }) {
      if (!this.alive) return;
      this.ice = iceServers;
      const me = peers.find(({ id }) => id === peer);
      if (this.entered !== me.entered) for (const id of [...this.links.keys()]) this.drop(id); // we were away
      Object.assign(this, { id: peer, entered: me.entered });
      const others = new Map(peers.filter(({ id }) => id !== peer).map((other) => [other.id, other]));
      for (const [id, link] of [...this.links]) if (others.get(id)?.entered !== link.entered) this.drop(id);
      const before = JSON.stringify(this.peers);
      this.peers = [...others.values()].map(({ id, name }) => ({ id, name }));
      if (JSON.stringify(this.peers) !== before || this.yes) this.tell("onPeers", this.peers);
      for (const [id, { entered }] of others) if (!this.links.has(id)) this.link(id, entered);
      for (const link of this.links.values()) {
        if (!link.failed) continue;
        link.failed = false;
        link.pc.setConfiguration({ iceServers });
        link.pc.restartIce();
      }
      for (const signal of signals) {
        if (signal.id <= this.since) continue;
        this.since = signal.id;
        const link = this.links.get(signal.from);
        if (link) link.work = link.work.then(() => this.hear(signal.from, link, signal)).catch((error) => this.tell("onError", error));
      }
      this.yes?.(this);
      this.yes = null;
    }

    // --- to the other browsers -----------------------------------------------

    /** "Perfect negotiation" of the WebRTC standard: if both offer at once, the polite one gives way. */
    link(id, entered) {
      const link = { entered, polite: this.id > id, offering: false, ignored: false, tries: 0, work: Promise.resolve() };
      this.links.set(id, link);
      this.connect(id, link);
      setTimeout(() => { // on both sides: who waits for an offer does not hear that there will be none
        if (this.links.get(id) === link && link.data.readyState !== "open") this.tell("onState", id, "failed");
      }, OPEN_WAIT_MS);
    }

    connect(id, link) {
      const pc = link.pc = new RTCPeerConnection({ iceServers: this.ice });
      link.tries++;
      pc.onnegotiationneeded = async () => {
        // The first offer is for one side only: Chrome cannot take back one with a data channel.
        // The browser asks again after the answer if there is more to say.
        if (link.polite && !pc.remoteDescription) return;
        try {
          link.offering = true;
          await pc.setLocalDescription();
          this.signal(id, pc.localDescription.type, pc.localDescription);
        } catch (error) {
          this.anew(id, link, pc, error);
        } finally {
          link.offering = false;
        }
      };
      pc.onicecandidate = ({ candidate }) => this.signal(id, "ice", candidate);
      pc.ontrack = ({ streams: [stream] }) => {
        stream.onremovetrack = () => stream.getTracks().length || this.tell("onStream", id, null);
        this.tell("onStream", id, stream);
      };
      pc.onconnectionstatechange = () => {
        this.tell("onState", id, pc.connectionState);
        if (pc.connectionState !== "failed") return;
        // update() starts it again, with a new password for TURN. Over HTTP it comes by itself.
        link.failed = true;
        if (this.socket?.readyState === WebSocket.OPEN) this.socket.send(JSON.stringify({ op: "look" }));
      };
      // Both sides make it, with the same number, so it is there from the start.
      link.data = pc.createDataChannel("ux-rtc", { negotiated: true, id: 0 });
      link.data.onopen = () => this.tell("onState", id, "open");
      link.data.onmessage = ({ data }) => {
        let message;
        try {
          message = JSON.parse(data);
        } catch {
          return; // not from this library
        }
        this.tell("onMessage", id, message);
      };
      this.show(pc);
    }

    /** Chrome sometimes refuses the first description of a new connection, and a refused one stays silent.
        True if another connection has taken its place. */
    anew(id, link, pc, error) {
      if (this.links.get(id)?.pc !== pc) return false;
      this.tell("onError", error);
      if (pc.localDescription || link.tries >= TRIES) return false;
      pc.close();
      this.connect(id, link);
      return true;
    }

    /** Sends what there is over the lines that are there: a new line for each start() would never go away. */
    show(pc) {
      const tracks = this.stream?.getTracks() ?? [];
      for (const line of pc.getTransceivers()) {
        const at = tracks.findIndex(({ kind }) => kind === line.receiver.track.kind);
        const track = at < 0 ? null : tracks.splice(at, 1)[0];
        line.sender.replaceTrack(track).catch((error) => pc.signalingState === "closed" || this.tell("onError", error));
        line.direction = track ? "sendrecv" : "recvonly";
        if (track) line.sender.setStreams(this.out);
      }
      for (const track of tracks) pc.addTrack(track, this.out);
    }

    async hear(id, link, { kind, payload }) {
      const { pc } = link;
      if (pc.signalingState === "closed") return;
      if (kind === "ice") {
        try {
          await pc.addIceCandidate(payload ?? undefined);
        } catch (error) {
          if (!link.ignored) throw error;
        }
        return;
      }
      const both = kind === "offer" && (link.offering || pc.signalingState !== "stable");
      link.ignored = both && !link.polite;
      if (link.ignored || (kind === "answer" && pc.signalingState !== "have-local-offer")) return;
      await pc.setRemoteDescription(payload);
      if (kind !== "offer") return;
      try {
        await pc.setLocalDescription();
      } catch (error) {
        return this.anew(id, link, pc, error) ? this.hear(id, link, { kind, payload }) : undefined;
      }
      this.signal(id, "answer", pc.localDescription);
    }

    drop(id) {
      this.links.get(id)?.pc.close();
      this.links.delete(id);
      this.tell("onState", id, "left");
    }

    // --- for the page --------------------------------------------------------

    /** Turns the camera and the microphone on. A second call replaces what is sent. */
    async start(media = { audio: true, video: true }) {
      if (!navigator.mediaDevices) throw new Error("the camera and the microphone need https or localhost");
      const turn = ++this.turn;
      const stream = media instanceof MediaStream ? media : await navigator.mediaDevices.getUserMedia(media);
      if (!this.alive) {
        for (const track of stream.getTracks()) track.stop();
        throw new Error("the call has ended");
      }
      if (turn !== this.turn) { // while the browser asked the user
        for (const track of stream.getTracks()) track.stop();
        throw new DOMException("a later start() or stop() took its place", "AbortError");
      }
      this.change(stream);
      return stream;
    }

    stop() {
      this.turn++;
      if (this.stream) this.change(null);
    }

    change(stream) {
      const kept = stream?.getTracks() ?? [];
      for (const track of this.stream?.getTracks() ?? []) if (!kept.includes(track)) track.stop();
      this.stream = stream;
      for (const kind of this.muted) this.mute(kind);
      for (const { pc } of this.links.values()) this.show(pc);
    }

    /** mute("audio"), mute("video", false). It also holds for the next start(). */
    mute(kind, off = true) {
      this.muted[off ? "add" : "delete"](kind);
      for (const track of this.stream?.getTracks() ?? []) if (track.kind === kind) track.enabled = !off;
    }

    /** JSON to everyone, or to one peer. Returns to how many it went: those whose state was "open". */
    send(message, to = null) {
      const text = JSON.stringify(message);
      let count = 0;
      for (const [id, { data }] of this.links) {
        if ((to !== null && id !== to) || data.readyState !== "open") continue;
        try {
          data.send(text);
          count++;
        } catch (error) {
          this.tell("onError", error); // too large, or too much is waiting for this one
        }
      }
      return count;
    }

    leave() {
      if (!this.alive) return;
      const bye = { op: "leave", tab: this.tab };
      if (this.socket?.readyState === WebSocket.OPEN) this.socket.send(JSON.stringify(bye));
      else this.post(bye, true).catch(() => {});
      this.close();
      this.no(new Error("left"));
    }

    close() {
      this.alive = false;
      this.closing?.close();
      for (const id of [...this.links.keys()]) this.drop(id);
      this.stop();
    }

    /** The server ends it: "ticket", "full" or "refused". */
    end(why) {
      this.close();
      this.no(Object.assign(new Error(`the call ended: ${why}`), { why }));
      if (!this.yes) this.tell("onEnd", why);
    }
  }

  /** Resolves when you are in the room; rejects if the server does not let you in. */
  const join = (options) => {
    const room = new Room(options);
    room.run();
    addEventListener("pagehide", () => room.leave());
    return room.inside;
  };

  // livekit-client 2.26.3, with the hash that jsDelivr publishes for this file.
  const LIVEKIT = "https://cdn.jsdelivr.net/npm/livekit-client@2.26.3/dist/livekit-client.umd.js";
  const LIVEKIT_HASH = "sha256-2C2dIHX9Cw37KNPwDy5hSZMvLwQonwDCnwu7GMwkbqw=";
  let loading = null;

  /** The livekit-client that the page has loaded, or else the file above. */
  const livekitClient = () => {
    const there = () => typeof window.LivekitClient?.Room === "function" && window.LivekitClient;
    if (there()) return Promise.resolve(there());
    return loading ??= new Promise((yes, no) => {
      const script = Object.assign(document.createElement("script"), {
        src: LIVEKIT, integrity: LIVEKIT_HASH, crossOrigin: "anonymous",
        onload: () => yes(there()),
        onerror: () => {
          loading = null;
          no(new Error("livekit-client was not loaded"));
        },
      });
      document.head.append(script);
    });
  };

  /** Resolves with the connected Room of livekit-client; rejects if the server does not let you in. */
  const livekit = async ({ ticket, path = "/ux-channel/calls", options, onRoom }) => {
    const client = await livekitClient(); // first, because the token is good for seconds
    const answer = await post(`${path}/livekit`, typeof ticket === "function" ? await ticket() : ticket, {});
    if (!answer.ok) {
      const why = answer.status === 401 ? "ticket" : answer.status < 500 && answer.status !== 429 ? "refused" : "later";
      throw Object.assign(new Error(`the server answered ${answer.status}`), { why });
    }
    const { url, token } = await answer.json();
    const room = new client.Room(options);
    onRoom?.(room, client); // before it connects, or the page misses the first events
    await room.connect(url, token);
    return room;
  };

  window.uxRtc ??= { join, livekit };
})();
