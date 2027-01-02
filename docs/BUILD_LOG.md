# HTTP/2 From Scratch — Build Log

The chronological working notes / build history for this stack: every feature,
the design decisions behind it, the edge cases found along the way, and how each
was verified. Extracted from `CLAUDE.md` (2026-07-20) to keep the
agent-instructions file lean. For the architecture, conventions, and a
current-state summary see [`../CLAUDE.md`](../CLAUDE.md); for a reader-facing
feature/RFC reference see the [`../README.md`](../README.md) reference sections.

## State as of 2026-07-18 (verified with `dotnet build` + live HTTP/2 clients)

*A snapshot, not the current state — this is a chronological log, and everything
below this heading records where the stack stood on that date. For where it
stands now see [`../CLAUDE.md`](../CLAUDE.md).*

**Working:** frame header parse/serialize, reserved-bit masking, SETTINGS
handshake (server preface → client SETTINGS → ACK), HPACK decode incl. dynamic
table, stream state machine, flow control, **decoupled read/write loops with
real multiplexing** (former TODO items 1+2, done 2026-07-16):

- Request handlers + response sending run on their own tasks
  (`HTTP2Connection.StartRequestHandler`); the frame read loop never blocks
  on application logic.
- The DATA send path reserves window space via `ReserveSendWindowAsync` —
  signal-based (a `TaskCompletionSource` pulsed by the WINDOW_UPDATE /
  SETTINGS / RST_STREAM handlers), no polling. Window accounting is guarded
  by `flowLock` since concurrent response tasks share the connection window.
- HEADERS+CONTINUATION sequences are written atomically under the write lock
  (RFC 9113 §4.3: header blocks must be contiguous).
- Peer RST_STREAM wakes a waiting sender, which then abandons the response.

**Flood hardening** (former TODO item 1, done 2026-07-16) — all abort the
connection with `GOAWAY ENHANCE_YOUR_CALM`:

- Header-block accumulation is bounded against the advertised
  `MAX_HEADER_LIST_SIZE` (checked after every HEADERS/CONTINUATION fragment in
  `EnforceHeaderBufferLimit`) — the CONTINUATION-flood / CVE-2024-27316 class.
- The number of CONTINUATION frames per header block is capped
  (`MaxContinuationFrames = 64`), which also stops the *empty*-CONTINUATION
  variant that never grows the buffer.
- PING/SETTINGS floods are counted (`CountUnproductiveFrame`,
  `MaxUnproductiveFrames = 1000`); the counter resets on any HEADERS/DATA, so
  only control frames with no request progress accumulate.
- `SendGoAwayAsync` now drains inbound data briefly (bounded 250 ms / 256 KiB,
  `DrainForCloseAsync`) so the peer actually receives the GOAWAY instead of a
  TCP RST swallowing it when a flood's tail is left unread (RFC 9113 §6.8).

**Request validation** (RFC 9113 §8, done 2026-07-17) —
enforced in `ValidateRequestHeaders`, called right after HPACK-decoding a
completed header block (the HPACK dynamic table is connection-wide state, so
decoding always runs to completion first — even for a request that turns out
malformed — or the peer's encoder and our decoder desync for every later
header block on the connection). Malformed requests are a **stream** error
(`RST_STREAM`/`PROTOCOL_ERROR`), not a connection error — one bad request
doesn't take down other streams:

- Pseudo-headers (`:method`, `:scheme`, `:authority`, `:path`) must precede
  regular headers, must be from the allowed request set, and must not repeat
  (§8.1.1).
- `:method`, `:scheme`, `:path` are mandatory and `:path` must be non-empty.
  (Superseded 2026-07-18 by Track B: plain CONNECT is now the one case where
  `:scheme`/`:path` are *not* mandatory — see the CONNECT entry below.)
- Regular header field names must be lowercase (§8.2.1).
- Connection-specific headers (`connection`, `keep-alive`, `proxy-connection`,
  `transfer-encoding`, `upgrade`) are rejected; `te` is allowed only with the
  value `trailers` (§8.2.2).

**Trailers & implicit stream closure** (RFC 9113 §5.1.1/§8.1, done 2026-07-17):

- A second `HEADERS` block on a stream that's still expecting body/trailer
  data (state `Open`/`HalfClosedLocal`, recognized in `HandleHeaders` by the
  stream object already existing) is now treated as trailers instead of
  crashing at `stream.Open()`. Trailers must set `END_STREAM` and must not
  contain pseudo-header fields (§8.1); decoded into the new `HTTP2Stream.Trailers`
  property (kept separate from `RequestHeaders`, not yet plumbed into
  `HTTP2RequestHandler` — no consumer needs it yet). Field-level rules
  (lowercase names, no connection-specific headers, `te: trailers` only) are
  shared with request-header validation via `ValidateRegularHeaderField`.
- Clients must use odd-numbered stream IDs (§5.1.1); a HEADERS frame opening
  an even stream ID is now a connection error instead of being silently
  accepted by `GetOrCreateStream`.
- `HTTP2StreamManager.IsIdle` distinguishes a genuinely idle stream (never
  touched, ID higher than any the peer has opened) from one that's
  *implicitly closed* (ID lower than `LastPeerStreamId` but never itself
  opened, skipped over by a later HEADERS). DATA/WINDOW_UPDATE/RST_STREAM on a
  genuinely idle stream is now a connection `PROTOCOL_ERROR` (§5.1: idle
  streams only accept HEADERS/PRIORITY); the same frames on an
  implicitly-closed stream keep their existing closed-stream semantics
  (`STREAM_CLOSED` for DATA, silently ignored for WINDOW_UPDATE/RST_STREAM per
  §6.9 — unchanged from before, now just reached via the correct branch).

**Closed-stream pruning** (done 2026-07-17): `HTTP2StreamManager.PruneClosedStreams()`
existed but was never called, so the per-connection stream dictionary grew
unboundedly over a long-lived connection. Now called from `HandleHeaders`
whenever a genuinely new (non-trailers) stream is opened — the streams
dictionary is only ever touched from the frame read loop (response tasks run
in the background via `StartRequestHandler` and only mutate a stream's own
`State`/window fields under `stateLock`/`flowLock`, never the dictionary), so
calling it there needs no extra locking. Tying the sweep to "a new stream just
arrived" keeps dictionary size proportional to live + in-flight streams
instead of growing with total requests ever served, with no arbitrary
frame-count threshold.

Verified end-to-end against **both** .NET's `HttpClient` (strict) and a raw
frame-level test client: `GET /`, `POST /echo`, `/large` (128 KiB — the old
deadlock case), `/slow` + `/` + `/large` concurrently on one connection (fast
streams complete in ~15 ms while `/slow` pends), and 4× `/large` concurrently
(connection-window sharing). A raw attack client confirms all four flood
mitigations fire (empty-CONTINUATION flood, oversized header block, PING flood,
SETTINGS flood) while a legit request on a fresh connection still returns 200.
A second raw client drove 11 malformed-request cases (missing/empty/duplicate
pseudo-headers, uppercase header name, `connection`/bad-`te` headers, pseudo
header after a regular header, unknown pseudo-header) — each got
`RST_STREAM`/`PROTOCOL_ERROR` while the connection stayed usable for a
follow-up request; a `te: trailers` request (the one legal `te` value) still
returned 200. A third raw client drove trailers (valid trailers -> 200;
pseudo-header in trailers and missing `END_STREAM` -> `RST_STREAM`/
`PROTOCOL_ERROR`) and implicit-closure cases (even stream ID and a
genuinely-idle stream referenced by DATA/WINDOW_UPDATE -> connection-wide
`GOAWAY`/`PROTOCOL_ERROR`; the same frames on an implicitly-closed stream ->
`STREAM_CLOSED`/silently-ignored respectively, connection still usable
afterward) — all matched expectations. An isolated unit test against
`HTTP2StreamManager` (no network) confirmed `PruneClosedStreams` itself:
closed/reset streams removed, open ones kept, `LastPeerStreamId` and the
"reject a re-used stream ID" check unaffected by pruning, and
`AdjustAllStreamWindows` only touching the survivors. Live: 200 sequential
requests on one connection (stream IDs 1..399) all returned 200 with no
errors, and multiplexed concurrent requests (`/`, `/large`, `/slow` together;
4× `/large`) were unaffected by pruning running alongside in-flight streams.

**Certificate loading API** (done 2026-07-17): `Program.cs`'s
`CreateSelfSignedCertificate` now loads the PFX round-trip via
`X509CertificateLoader.LoadPkcs12(...)` instead of the obsolete
`new X509Certificate2(byte[], ...)` constructor (`SYSLIB0057`). The originally
planned `X509KeyStorageFlags.EphemeralKeySet` turned out to be a dead end on
Windows: `SslStream.AuthenticateAsServerAsync` failed every handshake with
*"Authentication failed because the platform does not support ephemeral
keys"* — SChannel-backed server auth needs the private key in a CAPI/CNG key
container, not just in memory (Linux's OpenSSL-backed implementation doesn't
have this restriction, which is presumably why the original TODO recommended
it). Switched to `X509KeyStorageFlags.UserKeySet` instead: it persists to the
current user's key store, so it needs no elevated rights (unlike the
`MachineKeySet` it replaced) and isn't shared machine-wide, while working
unchanged on Linux (key-storage flags are largely no-ops there). Verified live
against a strict client (.NET `HttpClient`, which rejected the ephemeral-key
cert outright before the fix) — `GET /`, `POST /echo`, multiplexing, 50
sequential requests, and trailers all still pass.

**Per-stream RST_STREAM cancellation** (done 2026-07-17): `HTTP2RequestHandler`
now takes a `CancellationToken` (4th parameter — a breaking signature change,
`Program.cs`'s handler updated accordingly). `HTTP2Stream` owns a
`CancellationTokenSource`, cancelled from `Reset()` — which already ran on
both "peer sent RST_STREAM" and "we're resetting due to our own error," so no
new call site was needed, just wiring the token through. `DispatchRequestAsync`
passes `Stream.CancellationToken` into the handler call; a new
`catch (OperationCanceledException) { throw; }` ahead of the existing
catch-all stops it from being swallowed into a wasted "send a 500" attempt on
a stream the peer already walked away from. Deliberately scoped to
RST_STREAM only — connection-level teardown (`connectionCts`) still does not
cancel in-flight handlers, which is intentional: graceful shutdown (see next
item) needs in-flight streams to keep running, not be aborted. The demo's
`/slow` handler now passes the token to its `Task.Delay` and logs elapsed time
on cancellation, which doubles as a live demonstration.

**Graceful shutdown** (done 2026-07-17): `HTTP2Server.Stop()` is now
`async Task StopAsync()`. It sends each active connection a best-effort GOAWAY
(`NO_ERROR`, current `LastPeerStreamId`) via the new
`HTTP2Connection.InitiateGracefulShutdownAsync()`, waits up to 2 s for those
writes to land, then cancels as before. `HTTP2Server` tracks live connections
in a `ConcurrentDictionary` (added/removed around `HTTP2Connection.RunAsync()`
in `HandleConnectionAsync`) so `StopAsync` has something to notify.
`InitiateGracefulShutdownAsync` deliberately does *not* reuse the existing
internal `SendGoAwayAsync` (which also drains the socket): that drain reads
from the same `SslStream` the connection's own frame-read loop may still be
blocked reading from, and `SslStream` doesn't support two concurrent reads —
reusing it would race. This is a single best-effort GOAWAY, not RFC 9113
§6.8's full two-phase sequence (initial "stop opening streams" notice, one RTT
wait, then a final GOAWAY) — a client could in principle still race a new
stream into the brief window before `StopAsync`'s subsequent cancellation
takes effect. `Program.cs` now wires `Console.CancelKeyPress` to `StopAsync()`
on both listeners, so the existing "Press Ctrl+C to stop" banner is now true —
previously nothing called `Stop()` at all.

Verified with a standalone harness driving `HTTP2Server` directly (own
self-signed cert, its own port): a baseline request completes normally, then
`StopAsync()` — a GOAWAY (`NO_ERROR`, correct `lastStreamId`) arrived in 7 ms,
`StopAsync()` itself completed in 14 ms, and `RunAsync()` returned (listener
actually stopped) well within the 3 s check window. Per-stream cancellation
was verified against the live demo server: a raw client opened `/slow`, sent
`RST_STREAM(CANCEL)` at the 307 ms mark, and the server log confirms the
handler unwound at 293 ms elapsed (not the full 2000 ms) with no response sent
for that stream, while a follow-up request on a fresh stream over the same
connection still returned 200 (RST_STREAM stayed stream-scoped, exactly as
`HTTP2StreamException`-driven resets already did before this change).

**Huffman decoder** (done 2026-07-18): `HuffmanDecoder.Decode` in `HPACK.cs`
was O(n×257) — for every symbol it linearly scanned all 257 table entries,
retried at shrinking bit-lengths. Replaced with a bit-level trie
(`TrieNode` with `Zero`/`One` children, built once into a `static readonly
Root` from the existing 257-entry `HuffmanTable`): each decode step is one
array-lookup per *bit* instead of one 257-entry scan per *symbol*. Using
1-bit steps (rather than byte- or nibble-sized table chunks) is deliberate:
HPACK's shortest codeword is 5 bits, so a single bit can never complete two
codewords at once, meaning each step resolves at most one symbol — this
sidesteps the "multiple symbols per table entry" bookkeeping that byte-at-a-
time Huffman table designs (e.g. Go's `hpack` package) need. Measured 8.1×
faster on realistic (printable-ASCII) input; the theoretical worst case
(all rare/control-byte symbols, 20-30 bit codes) is still meaningfully
faster since it's O(bits) per symbol instead of O(257) regardless of length.

`BuildTrie` doubles as a self-check of the hardcoded 257-entry `HuffmanTable`:
inserting a symbol whose code is a prefix of (or has as a prefix) an
already-inserted symbol's code now throws `InvalidOperationException`
immediately at class-init time. **This caught real, pre-existing bugs in the
literal table**, latent since whenever this file was first written — four
symbols had the wrong hex code:

- Symbol 123 (`'{'`): was `0x7fffe` (19 bits), correct is `0x7ffe` (15 bits)
  — this one produced a hard *prefix collision* with 16 other codes and
  crashed `BuildTrie` outright the moment it ran.
- Symbols 228, 232, 233: transposed by one in the low hex digit relative to
  the correct values — these didn't collide structurally, so they'd have
  silently mis-decoded specific rare byte values forever without ever
  throwing. (An earlier attempted fix for these three, based on a bulk
  WebFetch-summarized copy of the RFC table, turned out to be wrong in the
  *opposite* direction — LLM-summarized transcription of a long repetitive
  table is not reliable. What actually nailed it down: RFC 7541's Huffman
  code is a canonical Huffman code, meaning the exact codes are fully
  determined by the bit-*lengths* alone via the standard DEFLATE-style
  assignment algorithm (RFC 1951 §3.2.2). Bit-lengths are far shorter/less
  error-prone to transcribe than 6-8 hex-digit codes, so three independent
  small verbatim-quote fetches of length-only data — internally consistent
  at every chunk boundary — were used to reconstruct all 257 codes
  mathematically and diff them against the file. That reconstruction now
  matches the file exactly for all 257 entries.)

Verified: the RFC 7541 Appendix B "www.example.com" worked example decodes
correctly; 5000-round fuzz test round-trips random strings (full byte range,
using a from-scratch reference Huffman *encoder* built for the test) through
`Decode` with zero mismatches; explicit RFC §5.2 padding-edge-case tests
(valid all-1s padding, corrupted non-1s padding → `COMPRESSION_ERROR`,
>7 leftover bits → `COMPRESSION_ERROR`, explicit EOS codeword →
`COMPRESSION_ERROR`, empty input → empty string) all pass. A differential
comparison against the *old* algorithm (restricted to printable-ASCII input)
also agreed in all 2000 cases — but the old algorithm turned out to have its
*own* separate latent bug outside that restricted range: its `uint` bit
buffer accumulates via unbounded left-shifts, silently losing high bits once
enough consecutive long (20-30 bit) codes pile up past 32 bits before
resolving — caught by fuzzing with the full byte range rather than
printable-ASCII-only input, and not something the replacement (which has no
fixed-width buffer at all) is susceptible to.

Fixed the padding-*validation* gap noted in the original TODO wording along
the way: the old code only checked the leftover bit *count* (`> 7` bits ⇒
error) but never checked the bit *value* — RFC 7541 §5.2 requires padding to
be all 1s specifically (a valid prefix of the EOS codeword), and a
crafted input with non-1s trailing bits was silently accepted before. Also
added the explicit-EOS-codeword rejection required by the same section,
which the old code only enforced by accident (its symbol-matching loop
happened to exclude symbol 256 from consideration).

**Stream-management hardening** (Roadmap Track A, done 2026-07-18) — three
independent fixes, RFC 9113 §5:

- **HTTP/2 Rapid Reset mitigation (CVE-2023-44487).** A peer that opens a
  stream and immediately `RST_STREAM`s it, over and over, never triggers the
  existing CONTINUATION/PING/SETTINGS flood counters (HEADERS resets
  `unproductiveFrames`, since it *is* real request progress each cycle) and
  never counts against `MAX_CONCURRENT_STREAMS` (a `Closed` stream doesn't
  count in `GetOrCreateStream`'s `openCount`) — yet each cycle still costs a
  stream slot, HPACK decode work, and a dispatched handler task. New
  `CheckRapidReset` tracks `streamsOpenedByPeer` vs. `peerResetStreams`; once
  at least 20 streams have been opened (`MinStreamsForResetRatioCheck` — too
  small a sample makes a ratio meaningless), a peer-reset ratio over 50%
  (`MaxPeerResetRatio`) aborts the connection with `GOAWAY ENHANCE_YOUR_CALM`.
  Deliberately a connection-lifetime ratio, not a sliding time window — simple
  and effective for this server's threat model, but a very long-lived
  connection with a naturally high organic cancellation rate could in
  principle still trip it eventually.
- **Stream-ID exhaustion (§5.1.1).** Stream IDs are a 31-bit field
  (`HTTP2StreamManager.MaxStreamId = 0x7FFFFFFF`); once
  `LastPeerStreamId` is within 1000 of that ceiling
  (`IsNearStreamIdExhaustion`), `HandleHeaders` now proactively sends a
  best-effort `GOAWAY NO_ERROR` exactly once (reusing
  `InitiateGracefulShutdownAsync` from the graceful-shutdown work) and
  refuses every further new stream with a stream-level `RST_STREAM
  REFUSED_STREAM` — the connection keeps serving already-open streams instead
  of running to the hard wall, where the next stream ID would otherwise fail
  the existing "must be greater than the last one" check as an abrupt
  connection-level `PROTOCOL_ERROR`.
- **Outbound `MAX_HEADER_LIST_SIZE` (§6.5.2, audit item).** Inbound
  enforcement already existed (`EnforceHeaderBufferLimit`, part of the
  CONTINUATION-flood hardening); `SendResponseAsync` only ever split by the
  peer's `MAX_FRAME_SIZE`, never checked its advertised header-list limit at
  all. New `EnforceOutboundHeaderListSize` computes the uncompressed size
  (name + value bytes + 32 per field — the same accounting HPACK's dynamic
  table uses) and throws if it exceeds what the peer said it'll accept; the
  throw is caught by `DispatchRequestAsync`'s existing catch-all, which falls
  back to the (much smaller, safely-under-any-sane-limit) 500 response instead
  of spending a round trip on headers the peer already said it would reject.

Verified with a raw attack client: `rapidreset` (30× open+immediate-reset,
never completing a request) → `GOAWAY ENHANCE_YOUR_CALM` after exactly the
20th reset (log: `"Too many streams reset by peer (20/20)"`), confirming the
ratio check fires as soon as the minimum sample is reached rather than
waiting for all 30. `streamid-exhaustion` (stream IDs only need to be
monotonically increasing, not consecutive, so the test jumps straight to
`0x7FFFFFFF - 1000` instead of opening ~2^31 streams): a stream exactly at the
margin still succeeds (200), the next one past it is refused
(`RST_STREAM REFUSED_STREAM`) alongside a proactive `GOAWAY NO_ERROR`, and a
third attempt afterward is *also* just refused rather than killing the
connection outright — confirming this stays a per-stream refusal, not a
teardown. `outbound-headerlimit` (client advertises `MAX_HEADER_LIST_SIZE=150`
in its own SETTINGS): the demo's normal `/` response (213 uncompressed bytes,
logged exactly) gets swapped for the 500 fallback (96 bytes, under the limit)
instead of being sent anyway. Regression: normal `HttpClient` requests,
multiplexing, and 100 sequential non-reset requests on one connection (which
must *not* trip the new reset-ratio check) all still pass, as do all the
existing flood/validation/trailers/idle-stream/RST_STREAM-cancellation attack
scenarios from earlier work.

**CONNECT + extended CONNECT + WebSocket** (Roadmap Track B, done 2026-07-18)
— the full three-RFC stack in one pass:

- **RFC 9113 §8.5 — plain CONNECT.** `ValidateRequestHeaders` now branches on
  `:method == CONNECT`: `:scheme`/`:path` MUST be *absent* and `:authority`
  (the tunnel target) MUST be present — the opposite of every other request.
  A new `HTTP2ConnectHandler` delegate (parallel to `HTTP2RequestHandler`)
  decides accept/reject *before* anything is sent, so it can inspect
  `:authority` first; `HTTP2Connection`'s constructor takes an optional one,
  threaded through `HTTP2Server`. No handler registered → a well-formed
  CONNECT still gets a proper `501`, not a framing-level error (that's a "we
  don't implement this" business decision, not a protocol violation).
- **RFC 8441 — extended CONNECT.** Adds the `:protocol` pseudo-header (now in
  `RequestPseudoHeaders`, but only legal on a CONNECT request, and only if a
  connect handler is registered — checked as `PROTOCOL_ERROR` otherwise, since
  using a pseudo-header we never advertised support for is a genuine framing
  violation, unlike plain CONNECT's "unsupported method" case). Unlike plain
  CONNECT, extended CONNECT *requires* `:scheme` and `:path` (RFC 8441 §4
  explicitly differs from §8.5 here — easy to get backwards). We advertise
  `SETTINGS_ENABLE_CONNECT_PROTOCOL = 1` (added to `HTTP2SettingsParameter`,
  value `0x08`) in the server preface, but only when a connect handler is
  actually registered.
- **Accepted-tunnel plumbing.** `HTTP2Stream.IsConnectTunnel` +
  `TunnelInbound` (an unbounded `Channel<byte[]>`) replace the normal
  "buffer a body, dispatch once END_STREAM" flow for these streams:
  `HandleDataAsync` routes DATA payloads straight into the channel as they
  arrive instead of `RequestBody`, since a tunnel (especially a WebSocket) has
  no defined end until the peer says so. `HTTP2Tunnel` (a small public class)
  wraps that channel for reads and reuses `ReserveSendWindowAsync` for writes
  — a tunnel write is flow-controlled exactly like an ordinary response body,
  not privileged. `SendResponseAsync`'s HEADERS(+CONTINUATION)-splitting logic
  was factored out into `SendHeaderBlockAsync` so the new CONNECT response
  path (`SendConnectResponseAsync`) reuses it instead of duplicating it.
  Tunnels run on their own background task (`StartConnectHandler`, mirroring
  `StartRequestHandler`) so a long-lived one (a WebSocket can stay open
  indefinitely) never blocks the frame read loop from servicing other streams.
- **RFC 6455 — WebSocket framing**, in the new `WebSocket.cs`, layered on top
  of `HTTP2Tunnel` with no separate HTTP/1.1-style Upgrade handshake needed
  (RFC 8441's `:protocol` already established the tunnel). `WebSocketConnection`
  handles masking (server frames unmasked out, client frames MUST be masked
  in — enforced, not just assumed), fragmentation reassembly, automatic
  ping→pong, and the close handshake (echo the peer's close frame back per
  §5.5.1). A small internal buffered reader (`ReadExactAsync`) exists because
  WebSocket frame boundaries have no relationship to HTTP/2 DATA frame
  boundaries — a single tunnel chunk can hold a fraction of one WS frame or
  several at once.
- **Demo** (`Program.cs`): `HandleConnect` routes extended CONNECT with
  `:protocol=websocket` at `/ws-echo` to a WebSocket echo loop, and plain
  CONNECT to a raw byte-loopback echo (proving the tunnel framing itself
  works, independent of any protocol on top — a real proxy would open a TCP
  connection to `:authority` and splice the two instead). Anything else gets
  `404`.

Verified with a new raw client (`h2connect`) covering the full stack: our
SETTINGS correctly advertises `ENABLE_CONNECT_PROTOCOL=1`; a plain-CONNECT
loopback tunnel echoes three round trips (including a UTF-8/emoji payload)
byte-for-byte; an extended-CONNECT WebSocket session round-trips a text
message, a binary message, a 3-frame fragmented text message (reassembled
correctly), an unsolicited ping (answered with a matching pong), and a
client-initiated close (echoed back, tunnel ends via `END_STREAM` shortly
after); an unknown `:protocol`/`:path` gets `404` with the connection staying
alive for a follow-up request (an app-level refusal, not a framing error);
`RST_STREAM` mid-tunnel leaves the connection usable for a follow-up request,
same as the existing per-stream cancellation behavior. Six malformed-header
cases (`:scheme`/`:path` present on plain CONNECT, missing `:authority`,
missing `:scheme`/`:path` on extended CONNECT, `:protocol` on a non-CONNECT
request) each get `RST_STREAM`/`PROTOCOL_ERROR` with the connection staying
alive. Multiplexing: a WebSocket tunnel left open on stream 1 does not delay
ordinary requests on streams 3/5 on the same connection (both completed in
single-digit milliseconds), and the tunnel is still fully responsive
afterward. Full regression (HttpClient GET/echo/multiplexing incl. `/large`,
50 sequential requests, all flood/validation/trailers/idle-stream/RST_STREAM-
cancellation/rapid-reset/stream-exhaustion/header-limit attack scenarios from
earlier work) still passes.

**Test-client gotcha found during verification, not a server bug:** an early
version of the multiplexing test used `/large` (128 KiB) alongside the open
WebSocket tunnel and hung indefinitely. Root cause was the raw test client
itself — unlike `HttpClient`, it never sends `WINDOW_UPDATE`, so once `/large`
exhausted the default 64 KiB *connection-level* send window, the server
correctly blocked in `ReserveSendWindowAsync` waiting for window space that
would never come — and since the tunnel write shares that same connection
window, it silently stalled too. Confirmed via the server log (the WebSocket
handler's "echoing" line was logged — meaning the message was received and
the echo attempted — but the bytes never made it out). Fixed by using a small
endpoint in that test instead; the real flow-control path for large responses
is already covered separately by `HttpClient`'s multiplexing test.

Builds cleanly: 0 errors (at the time, 1 warning — the unused field
`prefaceReceived`, a write-only dead-code leftover; removed 2026-07-18, so the
solution now builds with 0 warnings). Fixed on first build: three `CS1739`
named-argument casing errors, and a protocol bug where the SETTINGS **ACK**
was sent before our own SETTINGS frame — RFC 9113 §3.4 requires the server
preface (a non-ACK SETTINGS) to be the *first* frame the server sends; strict
clients (e.g. .NET `HttpClient`) terminated the connection with
`PROTOCOL_ERROR` on that. curl/nghttp2 tolerated it, which is why `GET /`
appeared to work before.

**Gotcha found during verification:** the demo host originally listened on
127.0.0.1 only; clients resolving `localhost` try `::1` first and paid a ~2 s
connect-timeout penalty per connection before falling back to IPv4 — which
masqueraded as a multiplexing failure. The demo now listens on both loopbacks.

**RFC 9218 prioritization + priority-aware multiplexed writer** (Roadmap
Track C, done 2026-07-18) — both halves the roadmap note called for: the RFC
9218 signaling itself, and the "multiplexed-writer rework" needed to actually
act on it (before this, DATA was sent first-come-first-served straight from
whichever response/tunnel task got there first, under one write lock — no
signal could have changed send order even if it existed):

- **Signaling.** `HTTP2SettingsParameter.NO_RFC7540_PRIORITIES` (`0x09`) is
  advertised unconditionally in the server preface — accurate unconditionally,
  since RFC 7540 priority (the `PRIORITY` frame, and `HEADERS`' `PRIORITY`
  flag) was already parsed-and-ignored before this track and still is.
  `HTTP2FrameType.PRIORITY_UPDATE` (`0x10`) is a new connection-level frame
  (RFC 9218 §7.1: its own Stream Identifier is always 0; the *target* stream
  is a "Prioritized Stream ID" inside the payload) — handled by
  `HandlePriorityUpdate`, which silently ignores a target stream that's
  unknown or already closed (RFC 9218 explicitly allows this: reordering
  between a `PRIORITY_UPDATE` and its target's own `HEADERS`, or one arriving
  after its target already finished, are both expected outcomes of ordinary
  network reordering, not protocol violations) and otherwise counts it via
  `CountUnproductiveFrame()` — same flood-defense treatment as PING/SETTINGS,
  since a `PRIORITY_UPDATE` flood costs a lookup+parse without any request
  progress. The `priority` **request** header field (a Structured Fields
  Dictionary, RFC 8941) is parsed in `CompleteHeaders` right after
  `RequestHeaders` is populated; a **response** header of the same name is
  also honored (RFC 9218 §5 lets the origin server reprioritize relative to
  what the client asked for) via `ApplyResponsePriorityOverride` in
  `SendResponseAsync` — applied locally *and* still sent to the client
  unmodified. Both paths, plus `PRIORITY_UPDATE`, share one parser
  (`ParsePriority`) for the `u=<0-7>, i` grammar. Deliberately lenient per RFC
  9218 §4: an unknown key, a malformed value, or an out-of-range urgency
  falls back to that parameter's default (`u=3`, `i=false`) rather than
  raising a stream/connection error — a bad priority hint is a hint gone
  wrong, not a protocol violation.
- **The writer loop.** `HTTP2Stream` gained an `OutboundQueue`
  (`HTTP2OutboundQueue`, `HTTP2Stream.cs`) — a per-stream FIFO of body/tunnel
  bytes. `SendResponseAsync` and `SendTunnelDataAsync` no longer reserve
  window and call `SendFrameAsync` themselves; they just
  `EnqueueOutboundAsync` the whole payload (awaiting completion, so
  write-completion backpressure — e.g. for a slow WebSocket peer — is
  preserved) and return. One new background task per connection,
  `DataWriterLoopAsync` (started in `RunAsync` alongside `FrameLoopAsync`, so
  a slow writer never blocks the read loop or vice versa), is now the *sole*
  place that reserves flow-control window and calls `SendFrameAsync` for
  DATA — it scans `HTTP2StreamManager.GetSendableStreams()` each turn and
  picks via `ComparePriority`: lower urgency number first; within the same
  urgency, non-incremental preferred over incremental (RFC 9218's "send as a
  single unit" vs. "fine to interleave"); ties beyond that broken
  round-robin-fairly by `HTTP2Stream.LastServedSequence` (least-recently-
  served first). This is a deliberate simplification of the RFC's
  non-incremental guidance — a strict reading favors draining one
  non-incremental stream to completion before starting the next at the same
  urgency, whereas same-urgency non-incremental streams here still round-robin
  fairly rather than head-of-line-blocking one behind another; reasonable for
  a learning implementation, and arguably a fairer outcome for concurrent
  equal-urgency responses either way.
- **A starvation bug caught and fixed before it ever shipped:** the first
  draft of `PickNextStreamToSend` picked the single best-priority candidate
  first and only *then* checked whether it had window — discarding the whole
  turn if it didn't, even when a lower-priority candidate needing no window at
  all (e.g. a tunnel's zero-length closing marker, which needs no
  flow-control budget) was sitting right there ready to go. Since the
  discarded high-priority pick would be re-selected as "best" on every
  subsequent turn too, this could starve the low-priority window-free
  candidate indefinitely, not just delay it. Fixed by folding the
  window-availability check into candidacy itself (`PickNextStreamToSend`
  now takes the current connection send window and excludes window-blocked
  streams from consideration *before* comparing priority), so a lower-priority
  but immediately-sendable stream is correctly chosen instead.
- **Locking.** `HTTP2StreamManager`'s `streams` dictionary previously had an
  informal single-writer invariant (only ever touched from the connection's
  frame read loop). `DataWriterLoopAsync` breaks that by enumerating streams
  from a second, concurrently-running task, so the dictionary is now guarded
  by its own `dictLock`, separate from the connection's existing `flowLock`
  (send-window accounting) — consistent nesting order (`flowLock` outer,
  `dictLock` inner, only in `ApplyRemoteSettings`'s `AdjustAllStreamWindows`
  call) rules out deadlock. `GetSendableStreams()` returns a snapshot rather
  than live enumeration specifically so the priority comparison itself runs
  outside `dictLock` entirely.
- **Backpressure/cancellation on teardown.** `HTTP2OutboundQueue.EnqueueAsync`
  returns a `Task` completed when the writer loop actually drains that item
  (or `AbandonAll()` runs). Two teardown paths, complementary: an individual
  `RST_STREAM`'d stream (connection otherwise alive) is handled by
  `HTTP2Stream.Reset()` now also calling `OutboundQueue.AbandonAll()`, so a
  producer awaiting a chunk that will now never be sent isn't left hanging;
  a whole-connection teardown (no per-stream `Reset()` involved) is handled by
  `EnqueueOutboundAsync` wrapping its wait in `.WaitAsync(cancellationToken)`
  against the connection's own token, the same pattern the old
  `ReserveSendWindowAsync` already used. `ReserveSendWindowAsync` itself is
  now dead code (both former call sites route through the queue) and was
  deleted rather than left unused. `SignalWindowChange` was renamed
  `SignalWriterWakeup` — its purpose outgrew "a send window changed" once it
  also became the wakeup for "new data was enqueued" and "a priority changed".

Verified with a new raw client (`h2priority`) plus the full existing
regression suite: `settings` confirms `NO_RFC7540_PRIORITIES=1` is advertised;
`urgency-header` opens two concurrent `/large` requests (one `priority: u=7`,
one `priority: u=0`) with the client deliberately never sending
`WINDOW_UPDATE` (so the initial ~64 KiB connection-window burst is a
deterministic, not just timing-based, cutoff) — once the `u=0` stream's first
frame appears, every remaining frame in that burst is exclusively its own
(zero interleaving from the `u=7` stream once both are contending);
`priority-update` opens two default-priority (`u=3`) requests, lets them
contend to a window-blocked stall, then sends `PRIORITY_UPDATE` promoting one
to `u=0` plus a window top-up — the promoted stream reaches `END_STREAM`
before the other receives one further byte; `priority-update-unknown-stream`
confirms a `PRIORITY_UPDATE` for a never-opened stream is silently ignored,
connection still usable; `malformed-priority` confirms `priority: u=99, i=?1`
(out-of-range urgency) still returns 200 instead of a protocol error. Full
regression: `HttpClient` GET/echo/multiplexing (incl. `/large` and 4×
concurrent `/large` sharing the connection window, and 100 sequential
requests on one connection), all `h2attack` scenarios (flood/malformed-
request/trailers/idle-stream/RST_STREAM-cancellation/rapid-reset/stream-
exhaustion/outbound-header-limit), all `h2connect` scenarios (plain CONNECT,
extended CONNECT WebSocket incl. fragmentation/ping/close, 6 malformed-CONNECT
cases, multiplexing alongside an open tunnel), and the standalone graceful-
shutdown harness (confirms `DataWriterLoopAsync` being awaited in `RunAsync`'s
`finally` doesn't delay shutdown: GOAWAY in 5 ms, `StopAsync()` in 6 ms) all
still pass with zero regressions.

**RFC 9110 "core mechanics" + content negotiation** (Roadmap Track D, done
2026-07-18; content negotiation added later the same day) — the app-semantics
layer above framing, in a new `HTTPSemantics.cs` that deliberately never
touches `HTTP2Connection.cs`, frames, streams, or HPACK: RFC 9110 is
version-independent, so this file (and the demo routes wired to it) is proof
that the layering the roadmap note described actually holds, not just an
assertion. Scoped to the parts of RFC 9110 with a single, directly
wire-testable correct behavior; a generic auth challenge framework and RFC
9111 caching semantics remain deliberately out (see the Track D roadmap note
below for why):

- **The seam.** `HTTPResourceHandler` (`Task<HTTPResource?> (path, headers,
  cancellationToken)`) is the one thing a single-representation app
  implements — "what is this resource's current representation, or null for
  404." `HTTPSemantics.Wrap` turns that into an ordinary
  `HTTP2RequestHandler`, so it plugs into `HTTP2Connection`/`HTTP2Server` (or
  a hypothetical future H1/H3 sibling) exactly like a raw handler would.
  `HTTPResource` carries `Body`, `ContentType`, optional
  `ContentEncoding`/`Language` (the negotiation axes, see below), and optional
  `ETag`/`LastModified` — if `ETag` is omitted, one is derived from a SHA-256
  hash of the body (stable for as long as the body doesn't change, which is
  all a strong validator promises; conveniently this also gives two negotiated
  variants distinct ETags for free, keeping conditional requests correct
  across them). A parallel `HTTPVariantHandler` returns *several* `HTTPResource`s
  for content negotiation; the single-resource `Wrap` overload is just a thin
  adapter over the multi-variant one (null → empty list, resource →
  one-element list).
- **Method semantics (RFC 9110 §9).** GET and HEAD share one code path (HEAD
  runs the same resource lookup + conditional/precondition logic, then omits
  the body while still reporting the real `Content-Length` — RFC 9110 §9.3.2).
  OPTIONS returns `204` + `Allow: GET, HEAD, OPTIONS` without invoking the
  resource handler at all. Anything else (POST/PUT/DELETE/PATCH/...) is
  `405 Method Not Allowed` with `Allow` (§15.5.6 requires the header on a
  405) — this "core mechanics" slice takes no position on resource
  creation/mutation semantics.
- **Proactive content negotiation (§12).** A front stage that runs *before*
  the conditional/Range pipeline and just picks which variant feeds it — so
  everything downstream is byte-identical to the single-representation case
  (that's why adding it disturbed none of the earlier checks). Three
  independent axes: media type (`Accept`, §12.5.1, with
  exact > `type/*` > `*/*` specificity ranking), content coding
  (`Accept-Encoding`, §12.5.3, with the `identity`-acceptable-by-default
  special case), and language (`Accept-Language`, §12.5.4). Language matching
  is prefix-in-*either*-direction on a subtag boundary — `de` matches a
  `de-DE` variant (basic filtering) *and* a `de-AT` request matches a plain
  `de` variant (lookup-style truncation, RFC 4647 §3.4 — a friendlier choice
  than strict basic filtering, which §12.5.4 explicitly permits). All three
  share one weighted-list parser (`q` defaults to 1, `q=0` = explicit
  rejection). The **406-vs-default policy** (§12.1 leaves this to the server)
  is the subtle part: a variant explicitly forbidden by a `q=0` on any axis is
  never served, but a variant that merely fails to positively match (client
  wanted a language we don't have, without forbidding ours) is still eligible
  as a last-resort default — i.e. we *disregard* an unsatisfiable `Accept`
  rather than answer 406 (the friendlier of the two RFC-sanctioned behaviors),
  and only fall through to a genuine `406 Not Acceptable` when *every* variant
  is hard-forbidden. **`Vary` (§12.5.5)** is emitted on every negotiated
  response — including 304 and 406 — listing exactly the axes the variants
  actually differ on (so a cache keys correctly), and `Content-Language` /
  `Content-Encoding` describe the chosen representation on the 200/206 that
  carry it. Media-range parameters beyond `q` (e.g. `text/html;level=1`) are
  the documented simplification. (On-the-fly compression — negotiating a
  content coding and gzip/brotli-ing an identity body on demand — was later
  added as an opt-in; see the "On-the-fly content coding" entry below.)
  `Accept-Charset` is deliberately unimplemented (deprecated in §12.5.2).
- **Conditional requests (§13).** `If-Match`/`If-Unmodified-Since` (strong
  comparison, §13.1.1/§13.1.3) and `If-None-Match`/`If-Modified-Since` (weak
  comparison, §13.1.2/§13.1.4) are evaluated in the exact precedence order
  §13.2.2 mandates — If-Match short-circuits Unmodified-Since, and
  If-None-Match short-circuits Modified-Since — short-circuiting to `412
  Precondition Failed` or (for GET/HEAD specifically) `304 Not Modified`.
  `*` in If-Match/If-None-Match means "any current representation" (trivially
  true/false once a resource is known to exist). HTTP-dates are compared at
  1-second granularity (HTTP-date has no sub-second precision) via a small
  parser built on .NET's `"r"` (RFC 1123) format specifier plus a lenient
  fallback.
- **Range requests (§14).** Single-range `Range: bytes=first-last` /
  `bytes=first-` / `bytes=-suffixLength` → `206 Partial Content` +
  `Content-Range`; a syntactically valid but unsatisfiable range (start at or
  past the resource's length) → `416 Range Not Satisfiable` +
  `Content-Range: bytes */length`; garbage / unknown units are simply ignored,
  falling back to an ordinary `200` — all explicit, distinct RFC 9110 §14.2
  outcomes, not the same "give up" path. `If-Range` (§13.1.5) gates whether
  Range is honored at all: an entity-tag uses strong comparison (a weak
  validator can never safely resume a partial download), a date uses exact
  1-second-granularity equality; a mismatch silently ignores Range and returns
  the full `200`. Every successful GET/HEAD/206 response advertises
  `Accept-Ranges: bytes`. (Multi-range `multipart/byteranges` responses were
  originally the one documented gap here; they were added later — see the
  "Multi-range requests" entry below.)
- **The demo.** `Program.cs` wires two routes: a single static resource at
  `/files/resource.txt` (via the `HTTPResourceHandler` overload — routing by
  `/files/` *prefix* means `/files/missing.txt` exercises `HTTPSemantics`'
  *own* 404, distinct from `HandleRequest`'s unrelated default-case 404), and
  a content-negotiated `/files/greeting` (via the `HTTPVariantHandler`
  overload) offering the same greeting as three variants — English and German
  `text/plain`, plus an English `application/json` — so `Accept` /
  `Accept-Language` actually select a representation and the response carries a
  matching `Vary`.

**A pre-existing silent-failure gap found and fixed along the way, unrelated
to this feature but caught while chasing down what first looked like a
Track-D bug:** `RunAsync`'s `finally` block (added in Track C to await
`DataWriterLoopAsync`) wrapped that await in a bare `catch { }` — any
unexpected exception from the writer loop would vanish with no log line at
all, unlike every other error path in this class. Now logs via
`Console.Error.WriteLine` before swallowing, same as everywhere else. (The
actual Track-D symptom that led here — a fresh `HttpClient` connection
getting reset in `h2semantics`, the new raw test client, with the server log
showing an ALPN mismatch — turned out to be a bug in the *test client*, not
the server: `HttpRequestMessage.SendAsync` doesn't inherit `HttpClient`'s
`DefaultRequestVersion`/`DefaultVersionPolicy` the way `GetAsync`/`PostAsync`
do, so unset `Version`/`VersionPolicy` on manually-constructed request
messages silently fell back to HTTP/1.1's ALPN offer. Fixed by setting both
explicitly on every constructed request.)

Verified with a new `HttpClient`-based test client (`h2semantics`;
strict-client verification is the natural fit here since RFC 9110
conditional/range/negotiation logic operates purely on headers, not
framing-level edge cases): 51 checks, all passing — baseline GET (status,
ETag, Last-Modified, Accept-Ranges, body), HEAD (matching Content-Length,
empty body), OPTIONS (204 + Allow), POST (405 + Allow), 404 via
`HTTPSemantics` itself for an unmatched path under `/files/`, If-None-Match
(matching ETag → 304 with no body; mismatched → 200; `*` → 304),
If-Match (matching → 200; mismatched → 412), If-Modified-Since (future →
304; past → 200), If-Unmodified-Since (past → 412; future → 200), Range
(`bytes=0-9` → 206 with correct 10-byte slice and Content-Range; suffix
`bytes=-10` → 206 with correct tail; out-of-bounds → 416 with `Content-Range:
bytes */length`), Range + If-Range (matching ETag → 206; mismatched →
full 200 body), and — against `/files/greeting` — content negotiation:
no-Accept baseline picks the server-default (en `text/plain`) with
`Vary: accept, accept-language`; `Accept-Language: de` selects the German body
with `Content-Language: de`; `de;q=0.3, en;q=0.9` picks English on q;
`de-AT` matches the `de` variant (lookup truncation); `Accept: application/json`
selects the JSON variant, `text/*` a text one, and `text/*;q=0.3,
application/json;q=0.9` picks JSON on q; `text/plain;q=0, application/json`
falls to JSON rather than 406 (disregard policy for a non-forbidden miss)
while `*/*;q=0` correctly yields a 406 that still carries `Vary`;
`Accept-Language: fr` (unsatisfiable, not forbidden) falls back to the default
rather than 406; and the en/de variants carry distinct ETags. (One check
initially failed — `de-AT` expecting the `de` variant — which surfaced that
the first draft did *strict* RFC 4647 basic filtering, where a range must be a
prefix of the tag; fixed to prefix-in-either-direction so lookup-style
truncation works, which is the friendlier §12.5.4-permitted behavior.) Full
regression — `HttpClient` GET/echo/multiplexing (incl.
`/large`, 4× concurrent `/large`, 100 sequential requests), a representative
sweep of `h2attack` (flood/malformed/trailers/idle-stream/RST_STREAM-
cancellation/rapid-reset/stream-exhaustion/outbound-header-limit),
`h2connect` (SETTINGS advertisement, plain CONNECT loopback, WebSocket echo,
multiplexing alongside an open tunnel), and `h2priority` (SETTINGS
advertisement, urgency-header ordering, PRIORITY_UPDATE mid-flight
promotion) — all still pass with zero regressions, confirming the new
HTTP2Connection.cs change (the exception-logging fix) altered no behavior.

**HTTP/2 client + stream-manager generalization** (Roadmap Track E, phases
1–3 done 2026-07-18; the physical project split — phase 4 — is the remaining
piece) — the project's first move from server-only toward its stated
shared-lib + server + client shape. Two sub-parts:

- **Generalized the stream layer out of its server-role assumptions (in
  place, zero server behavior change).** `HTTP2StreamManager` had two
  hardcoded server facts — "peer-initiated streams are odd" and "we never
  initiate/push (so every even ID is idle)". Both are now driven by a new
  `HTTP2Role` (Server/Client, defaulting to Server so every existing call site
  is untouched): `PeerInitiatedParity`/`LocalInitiatedParity` replace the
  literal `% 2 == 1` checks in `GetOrCreateStream` and `IsIdle`, and a new
  `CreateLocalStream()` allocates the next locally-initiated odd stream ID
  (the client's request streams) with its own concurrency + 31-bit-exhaustion
  guards. For the server (local parity = even, push disabled)
  `LastLocalStreamId` stays 0, so `IsIdle` is byte-identical to before —
  verified by re-running the idle-stream / stream-exhaustion attack cases
  (unchanged: even-stream/idle-data/idle-windowupdate → connection
  `PROTOCOL_ERROR`; implicit-close cases → `STREAM_CLOSED`/silently-ignored;
  exhaustion → proactive `GOAWAY` + `REFUSED_STREAM`).
- **Built the client** — `HTTP2ClientConnection.cs` (the client-role mirror of
  `HTTP2Connection`) + `HTTP2Client.cs` (the dialing counterpart of
  `HTTP2Server`, doing the TCP connect + TLS/ALPN `h2` handshake). The client
  *sends* the connection preface (magic + its SETTINGS) first, then reads the
  server's SETTINGS (the inverse of the server's read-then-send order),
  allocates its own odd stream IDs via `CreateLocalStream`, sends requests
  (HEADERS [+ flow-controlled DATA]) and assembles responses (HEADERS [+ DATA],
  into an `HTTP2Response`). Real client-side multiplexing: `SendRequestAsync`
  is thread-safe with concurrent in-flight requests, serializing only the
  atomic "allocate ID + HPACK-encode + write HEADERS" start (RFC 9113 §5.1.1
  wants opens in increasing-ID order, and the HPACK encoder's dynamic table is
  stateful). Reuses the shared, direction-neutral code unchanged — frames,
  HPACK (both directions), the stream state machine, flow control (the client
  replenishes its receive window per DATA frame exactly as the server does, so
  large responses don't stall — the mirror of the flow-control gotcha noted in
  the CONNECT work). Handles SETTINGS/WINDOW_UPDATE/PING(→ACK)/RST_STREAM/GOAWAY
  and rejects an unsolicited PUSH_PROMISE (we advertise `ENABLE_PUSH=0`).

Verified with a new interop test (`h2clienttest`) — **14 checks, all
passing** — that runs the client against *both* sides of the interop rule:
against **our own server** in-process (GET → 200 + exact body; POST /echo
byte-exact incl. a UTF-8/emoji payload; GET /large → 128 KiB, exercising send
flow control; and multiplexing — `/`, `/large`, `/slow` fired together, the
fast ones completing in single-digit ms while `/slow` pends ~1.5 s), and
against a **real .NET Kestrel HTTP/2 server** (HTTP/2-only listener, TLS,
self-signed cert): GET → 200 with the body and `content-type` correctly
HPACK/Huffman-decoded from Kestrel's *real* encoder (a strong test of our
decoder against a production encoder), POST /echo byte-exact, GET /big → 64 KiB
under flow control against Kestrel's own windowing, 3 concurrent requests all
200, and an unknown path → 404. The full server regression (h2semantics 51/51,
h2priority, h2connect, h2attack) still passes unchanged — the generalization
touched only server-identical code paths.

**Physical project split** (Track E phase 4, done 2026-07-18): the flat `src/`
project is now four — `Core` (shared library), `Server`, `Client`, `Demo`
(solution `HTTP2.slnx`; see the Architecture section). As anticipated it was
*not* a pure file move: `HTTP2Settings` and the `HTTP2RequestHandler` delegate
were extracted from `HTTP2Connection.cs` into `Core` (the latter because
`HTTPSemantics`, also in `Core`, produces it), and `WebSocket.cs` moved to
`Core` behind a new transport-agnostic `IHTTP2Tunnel` interface so it no longer
depends on the server's concrete `HTTP2Tunnel` (which now implements the
interface). Project references enforce the dependency direction structurally —
`Core` compiles with no reference to `Server`/`Client`, proving the boundary is
real. The raw-frame test harnesses switched from `<Compile Include>` of
individual files to a `<ProjectReference>` on `Core` (or `Server`/`Client`) —
cleaner and robust to file moves. The namespace was then renamed from the
provisional `HTTP2Server` to the Vanaheimr/Hermod-convention
`org.GraphDefined.Vanaheimr.Hermod.HTTP2` across all four assemblies and every
test harness (a mechanical `namespace`/`using` sweep; it also dissolved the old
`HTTP2Server` namespace-vs-class name collision that had forced `using`-alias
workarounds in two harnesses). Verified: the full solution builds clean (0
errors), the demo runs from `Demo/`, and the entire regression re-run against
the split + renamed build passes unchanged — h2semantics 51/51, h2attack
(flood/malformed/idle), h2priority, h2connect (WebSocket + multiplex),
h2shutdowntest, and the client interop 14/14 (our server + Kestrel).

**Authentication: RFC 9110 §11 framework + Basic + Bearer + mTLS** (Track D
auth slice, done 2026-07-18) — two independent layers, deliberately kept
separate:

- **The HTTP-layer framework** (`HTTPAuthentication.cs`, in `Core` next to
  `HTTPSemantics`): the generic RFC 9110 §11 challenge/credential plumbing.
  `HTTPAuthenticator` reads the `Authorization` header, dispatches to a matching
  registered `IHTTPAuthenticationScheme` (case-insensitive scheme match), and —
  when there are no credentials, the scheme is unsupported, or validation fails
  — answers `401` with one `WWW-Authenticate` challenge per registered scheme
  (§11.6.1 multiple-challenges). It never validates anything itself: each scheme
  decodes its credential form and defers the actual "valid?" decision to an
  app-supplied validator delegate, so `Core` stays BCL-only and free of any
  credential store (no password DB, no JWT library). Concrete schemes ship:
  **Basic** (RFC 7617 — `base64(user:password)`, split on the *first* colon,
  `charset="UTF-8"` in the challenge), **Bearer** (RFC 6750 — opaque token handed
  straight to the validator), **Digest** (RFC 7616 — see the separate Digest
  entry below), and **Token** (non-standard but common — see the Token entry
  below). Multiple schemes deliberately — it proves the abstraction is genuinely
  scheme-agnostic, not Basic-hardwired.
  `HTTPAuthentication.RequireAuthentication(authenticator, innerHandler)` wraps
  an identity-aware handler into an ordinary `HTTP2RequestHandler` (401 on
  failure, otherwise pass through with the `HTTPAuthenticatedIdentity`), so it
  composes in front of the server or an `HTTPSemantics`-wrapped handler
  unchanged. Demo: a `/secret` route accepting Basic `alice:secret` or Bearer
  `valid-token-123`.
- **mTLS (mutual TLS) — transport layer**, orthogonal to the above. `HTTP2Server`
  gained optional `RequireClientCertificate` + a `ValidateClientCertificate`
  callback (wired into `SslServerAuthenticationOptions.ClientCertificateRequired`
  / `RemoteCertificateValidationCallback`); a client presenting no/invalid cert
  is rejected at the TLS handshake, before any HTTP/2 frame. The validated
  client certificate is surfaced to request handlers as a synthetic,
  server-injected `x-client-cert-subject` header (like a reverse proxy's
  `X-Forwarded-*` — not something the peer sent). `HTTP2Client.ConnectAsync`
  gained an optional `ClientCertificate` to present, so the client is a
  first-class mTLS peer too. mTLS is *not* part of the §11 framework — it's a
  separate authentication mechanism at a lower layer — but the two combine
  (require a client cert *and* a bearer token).

Verified (`h2authtest`, 18/18): the auth framework driven by both .NET
`HttpClient` and our own client — no credentials → 401 advertising Basic +
Bearer; Basic `alice:secret` → 200 with the identity surfaced; wrong/malformed
Basic → 401; Bearer valid → 200, invalid → 401; an unsupported scheme (Digest)
→ 401. mTLS: `HttpClient`/our-client *with* a client cert → 200 with the cert
subject (`CN=test-client`) surfaced, *without* a cert → TLS handshake rejected
(both clients). (curl on this box is a Schannel build with no HTTP/2 — the
documented limitation — so the strict-client legs stand in for it; an
nghttp2-backed curl would additionally cover `curl -u`.) Full regression
(h2semantics 51/51, h2clienttest 14/14) still green — the mTLS additions are
opt-in and the client-cert header injection only fires on an mTLS connection,
so non-mTLS behavior is unchanged.

**RFC 9111 HTTP caching — client-side cache + shared-cache semantics** (Track D
caching slice, done 2026-07-18) — the last unimplemented Track-D piece, and the
client/consumer counterpart of the server-side conditional-request handling in
`HTTPSemantics`: a cache is precisely what *generates* the
If-None-Match/If-Modified-Since revalidations that `HTTPSemantics` answers.
Split the same way as the earlier RFC 9110 work — direction-neutral *logic* in
`Core`, wiring in the role:

- **`HTTPCaching.cs` (Core):** the reusable caching brain, no store or transport.
  `HTTPCacheControl.Parse` handles the full `Cache-Control` grammar (request +
  response directives: no-store/no-cache/private/public/max-age/s-maxage/
  must-revalidate/immutable/only-if-cached/max-stale/min-fresh, plus RFC 5861
  stale-while-revalidate/stale-if-error). `HTTPCache` computes current age (the
  §4.2.3 apparent-age/corrected-age arithmetic), freshness lifetime
  (s-maxage→max-age→Expires→heuristic 10%-of-Last-Modified, §4.2.1/4.2.2),
  storability (§3, including the cacheable-status set and the shared-cache
  `private`/authenticated-request rules of §3.5), the fresh/stale/revalidate
  decision (`Evaluate`, weaving request+response directives together),
  conditional revalidation headers + the §3.2 304-merge, and `Vary` keying
  (§4.1). An `HTTPCacheMode` (Private/Shared) drives the mode-specific behavior.
- **`HTTP2CachingClient.cs` (Client):** an RFC 9111 cache in front of a
  single-origin `HTTP2ClientConnection` — the store (keyed by `:path`, with
  per-path `Vary`-selected variants) plus the "when do I go to the origin?"
  flow. Serves fresh hits with no round trip (stamping the computed `Age`),
  revalidates stale entries with a conditional request (304 → refresh + serve
  cached; 200 → replace), serves stale within `max-stale`/stale-while-revalidate
  (the latter fires a background refresh), returns `504` for `only-if-cached`
  misses (§5.2.1.7), and invalidates a path on a successful unsafe method
  (§4.4). Exposes `Hits`/`Misses`/`Revalidations` counters.

Verified (`h2cachetest`, 23/23) against an origin server that counts per-path
fetches (so a cache hit is *provably* a no-origin-round-trip) and answers
conditionals with 304: `max-age` (MISS then HIT, second served fresh with an
`Age` header); `max-age=0` revalidation (origin contacted with a conditional,
304, body served from cache); `no-store` (fetched every time); `Vary` (en/de
variants cached and served independently); heuristic freshness from
`Last-Modified`; `only-if-cached` with nothing stored → 504; invalidation
(cached, then a POST re-opens the origin); stale-while-revalidate (stale served
immediately, origin refreshed in the background); and the shared/private split —
a `private` response stored by a Private but not a Shared cache, `s-maxage`
honored by Shared but ignored by Private, and an authenticated response not
stored by a Shared cache (§3.5). Full regression (h2semantics 51/51,
h2clienttest 14/14, h2authtest 18/18) still green — the caching code is purely
additive (new Core + Client files, no changes to existing code).

**Client-side RFC 9218 priority signaling** (post-roadmap polish, done
2026-07-18) — the mirror of the Track C server-side work: the server already
*acts on* priority (its writer loop schedules response DATA); this lets the
**client** *emit* the signals. Three pieces:

- **The `priority` request header, typed.** `SendRequestAsync` (and the new
  `StartRequestAsync`) take an optional `HTTP2Priority`, encoded onto the
  request via `HTTP2Priority.ToHeaderValue()` (the RFC 9218 §4 / RFC 8941
  `u=<n>, i` grammar — the exact string the server's `ParsePriority` reads).
  Skipped if the caller already put a `priority` in `ExtraHeaders`.
- **`PRIORITY_UPDATE`, for mid-flight reprioritization.** New
  `HTTP2Frame.CreatePriorityUpdate(streamId, value)` factory (type `0x10`,
  stream 0, payload = 31-bit target stream ID + ASCII field value) and
  `HTTP2ClientConnection.UpdatePriorityAsync(streamId, priority)`. To get the
  stream ID of an in-flight request, `SendRequestAsync` was refactored to
  return via a new `StartRequestAsync` that hands back an `HTTP2RequestHandle`
  (`StreamId` + the `Response` task) the moment HEADERS are on the wire —
  `SendRequestAsync` is now the thin `await (await StartRequestAsync(...)).Response`
  wrapper. So a caller can start a request, grab its stream ID, and promote it
  while awaiting the response.
- **`SETTINGS_NO_RFC7540_PRIORITIES=1`** now advertised in the client preface
  too (the server already did), accurate since the client only uses the modern
  scheme.

Verified (`h2clientpriority`, 15/15): the `CreatePriorityUpdate` factory
round-trips (type/stream-0/target-ID/value bytes) and `ToHeaderValue()` encodes
`u=0, i` / `u=5`; against our own server the typed `Priority` lands as the exact
`priority` header value the server receives (`u=0, i`, `u=5`, and absent when
unset), `StartRequestAsync` exposes the odd stream ID, and a mid-flight
`UpdatePriorityAsync` completes the request 200 with the connection staying
healthy afterward (a malformed PRIORITY_UPDATE would have drawn a GOAWAY);
against **.NET Kestrel**, a priority-hinted request and a client
`PRIORITY_UPDATE` are both accepted (200, connection healthy) — the signals
interoperate with a production server. The server *acting on* these signals
(reordering) stays covered by `h2priority`; this test covers correct *emission*.
Full regression (h2semantics 51/51, h2clienttest 14/14, h2authtest 18/18,
h2cachetest 23/23, h2priority) still green after the `SendRequestAsync` refactor.

**Test suite moved into the repo + h2spec conformance baseline** (done
2026-07-18): every harness that had lived only in the session scratchpad is now
committed under `tests/` (13 projects, added to `HTTP2.slnx`, `ProjectReference`
paths relativized), plus a `tests/run-tests.ps1` runner and `tests/README.md`.
The runner builds the solution, runs the self-contained harnesses (which spin up
their own server/Kestrel on private ports 9443–9449), then starts the Demo host
on `:8443` once and drives the demo-dependent raw-frame harnesses against it
(one process per scenario, scanning stdout for the harness's own ✗ marks), and
prints a pass/fail summary. Baseline: **55/55 harness runs pass** (h2semantics
51/51, h2clienttest 14/14, h2authtest 18/18, h2cachetest 23/23,
h2clientpriority 15/15, plus the h2attack/h2connect/h2priority scenario
matrices and the huffman/stream/shutdown unit harnesses). Two PS-5.1 gotchas
fixed in the runner: the script needs a UTF-8 BOM (else 5.1 mis-decodes the
non-ASCII ✓/✗ literals as Windows-1252 and fails to parse), and
`$ErrorActionPreference` must be `Continue` not `Stop` (the harnesses log to
stderr on normal shutdown — a GOAWAY notice — which 5.1 otherwise promotes to a
terminating `NativeCommandError`).

Then ran [h2spec](https://github.com/summerwind/h2spec) 2.6.0 (the canonical
RFC 9113 + RFC 7541 conformance suite — an external binary, kept in the
scratchpad, not vendored) against the Demo host over TLS
(`h2spec -t -k -h localhost -p 8443 -P /echo`): initial score **136 / 146**.

**h2spec conformance track — 146/146** (done 2026-07-18): closed all 10 initial
failures, in six groups. All server-side (`HTTP2Connection.cs`) except the HPACK
ones, which are in `Core/HPACK.cs` and so benefit the client's decoder too:

1. **PRIORITY-frame envelope validation (§6.3) — 2 tests.** We still don't *act*
   on deprecated RFC 7540 priority, but the frame is no longer blindly ignored:
   `HandlePriority` now rejects a PRIORITY frame on stream 0 (connection
   `PROTOCOL_ERROR`) and one whose length ≠ 5 octets (stream `FRAME_SIZE_ERROR`),
   and counts a well-formed one against the unproductive-frame flood budget.
2. **HPACK dynamic-table-size-update bounds (§4.2 / §6.3) — 2 tests.** The
   decoder now tracks whether a header field has been emitted and rejects a size
   update that appears anywhere but the *start* of a header block (§4.2), and
   rejects one exceeding the advertised `SETTINGS_HEADER_TABLE_SIZE` (new
   `HPACKDecoder.HeaderTableSizeLimit`, default 4096) — both `COMPRESSION_ERROR`.
3. **content-length vs. DATA length (§8.1.2.6) — 2 tests.** `CompleteHeaders`
   parses `content-length` into `HTTP2Stream.ExpectedContentLength` (a malformed
   or self-conflicting value is itself a stream `PROTOCOL_ERROR`); the summed
   DATA payload length is checked against it at END_STREAM (and the no-body case
   rejects a non-zero declared length). CONNECT tunnels are exempt (no body
   semantics).
4. **HEADERS on a closed stream (§5.1) — 1 test.** The nuance the note flagged:
   a HEADERS after the peer's clean END_STREAM is now a *connection*
   `STREAM_CLOSED`, but one after an RST_STREAM close stays a *stream* error (a
   peer racing frames past a reset it hasn't seen). Distinguished by a new
   `HTTP2Stream.WasReset` flag (set in `Reset()`), so both the RFC's cases are
   honored rather than collapsing to one.
5. **Inbound PUSH_PROMISE from a client (§8.2) — 1 test.** A dispatch-loop case
   now rejects it with a connection `PROTOCOL_ERROR` (only servers push, and we
   advertise `ENABLE_PUSH=0`) instead of falling through to the ignore-unknown
   default and timing out.
6. **RFC 7540 self-dependency (§5.3.1) — 2 tests.** Originally called
   out-of-scope, but closed anyway since it's cheap and structurally correct: a
   HEADERS-with-PRIORITY or a PRIORITY frame whose stream dependency equals its
   own stream ID is now a stream `PROTOCOL_ERROR`. This validates the *frame*
   (a stream genuinely can't depend on itself) without walking back the
   `NO_RFC7540_PRIORITIES=1` stance — we still ignore the priority *semantics*,
   we just reject a structurally-invalid frame, same spirit as the §6.3 envelope
   checks.

Verified: h2spec re-run → **146 tests, 146 passed, 0 skipped, 0 failed.** Full
regression (`tests/run-tests.ps1`) still **55/55** — the content-length check
doesn't disturb `HttpClient`'s well-formed POST /echo (declared length matches
body), and the closed-stream/PRIORITY changes leave every existing
attack/trailers/idle scenario green.

**Full HPACK encoder — static + dynamic table + Huffman** (done 2026-07-18):
the encoder was the last half-implemented piece of RFC 7541 (the decoder has
long been complete). Previously it knew only 15 of the 61 static-table entries,
sent every literal with incremental indexing while *never* referencing the
dynamic table it thereby built (pure overhead for both peers), and never
Huffman-coded a string. All three are now real, entirely in `Core/HPACK.cs`
(both roles benefit — server responses and client requests share the encoder):

- **Full static table.** The 61-entry table is no longer duplicated: the
  decoder's `StaticTable` is now `internal`, and the encoder builds its
  exact-`(name,value)` and name-only reverse indices from it — so common fields
  (`content-type`, `date`, `etag`, `server`, …) get a proper static reference
  instead of a full literal.
- **Per-connection dynamic table.** The encoder keeps its own dynamic table,
  mirroring `HPACKDecoder.AddToDynamicTable` byte-for-byte (same 32-byte
  per-entry overhead, same eviction), so a repeated header field collapses to a
  one-byte index on reuse (measured: a repeated `x-custom-header` went 28 B → 1
  B). A small denylist keeps volatile values (`:path`, `date`, `etag`,
  `content-length`, …) out of the table (indexing them just churns it) via
  "literal without indexing", and sensitive fields (`authorization`, `cookie`,
  …) use "literal never indexed" (RFC 7541 §7.1.3) so their values never enter
  a compression-based side channel.
- **Huffman encoding.** New `HuffmanEncoder` (mirror of the existing
  `HuffmanDecoder`, encoding from the same now-`internal` canonical 257-entry
  table — MSB-first, final byte padded with 1-bits per §5.2); string literals
  use it whenever it's strictly shorter than raw, chosen per-string via
  `EncodedByteLength` without double-encoding.
- **Table-size signaling.** `SetMaxDynamicTableSize` (wired from the peer's
  `SETTINGS_HEADER_TABLE_SIZE` on both roles) bounds our table to what the
  peer's decoder will keep, evicting and queuing a dynamic table size update
  (emitted at the next block start, §6.3) — so a peer advertising a smaller (or
  zero) table never desyncs us.

**The ordering constraint this introduced, and the fix:** a stateful encoder
means the order header blocks are *encoded* MUST equal the order they hit the
wire (the decoder replays that order against its shared dynamic table). The
server previously HPACK-encoded a response *outside* the write lock (fine for a
stateless encoder) while multiple response tasks run concurrently — two could
encode in one order and write in another, desyncing the peer. Fixed by folding
the encode into the write-locked section: the former `SendHeaderBlockAsync`
(byte-block in) was split into a pure `BuildHeaderFrames` helper and a new
`SendHeaderListAsync` that takes the write lock, *then* encodes and writes as
one unit. The client was already correct here — it encodes + writes HEADERS
atomically under its existing `requestStartLock`.

Verified: a new `h2hpackenc` unit harness (21/21) — 5000-round Huffman
encode→decode round trip, exact static index (`:method GET` → the single byte
`0x82`), dynamic-table reuse collapsing to one byte, multi-block encoder/decoder
sync across a connection, the never-index/no-index policy (authorization and
content-length stay literal on repeat), size-update signaling on shrink-to-0
and grow-back, and a realistic 8-field request compressing 174 B → 69 B — all
round-trip through our own decoder. The real interop proof is the existing
suite, now exercising the new encoder against *production* decoders: h2clienttest
(our client's Huffman/dynamic-table requests decoded by **Kestrel**, 14/14),
h2semantics + h2authtest (our server's responses decoded by **.NET
`HttpClient`**, 51/51 + 18/18). Full regression **56/56** (h2hpackenc added) and
h2spec still **146/146** — the changed response encoding decodes cleanly across
the whole conformance suite.

**Slowloris / timeout hardening** (done 2026-07-18): the flood defenses stop a
peer sending *too much*; these stop a peer sending *too little* — trickling or
withholding bytes to tie up a connection cheaply, the Slowloris class. All
driven by a new `HTTP2Timeouts` record (`Handshake`/`Preface`/`SettingsAck`/
`Idle`/`InProgress`, generous defaults 10/10/10/120/10 s), injectable via the
`HTTP2Server` and `HTTP2Connection` constructors so tests can use short values:

- **TLS handshake timeout** (`HTTP2Server`). A client that opens the TCP
  connection but stalls the TLS handshake is dropped after `Handshake` — the
  handshake at the very edge, before any HTTP/2 exists, was previously
  unbounded.
- **Read-based frame timeouts** (`HTTP2Connection`). `ReadExactAsync` now takes
  a *whole-operation* deadline (a single `CancelAfter` spanning the entire
  read, so a byte-at-a-time trickle can't reset it) plus the error code to
  raise. Two tiers: the **idle** timeout (generous `Idle`, `NO_ERROR` — a clean
  close of a genuinely abandoned but reused-eligible connection) applies while
  waiting for the *next* frame to begin; the tight **in-progress** timeout
  (`InProgress`, `ENHANCE_YOUR_CALM`) applies to a frame's payload once its
  header has arrived, and to the wait for the *next* frame while a header block
  is mid-flight (CONTINUATION pending) — i.e. a HEADERS-without-END_HEADERS
  followed by silence, or a frame header whose payload never arrives, both now
  abort promptly. The `Preface` timeout bounds the magic string + first
  SETTINGS after TLS.
- **SETTINGS ACK timeout** (RFC 9113 §6.5.3). A background
  `EnforceSettingsAckTimeoutAsync` races the peer's ACK of our SETTINGS against
  `SettingsAck`; on timeout it sends `GOAWAY SETTINGS_TIMEOUT` and cancels. It's
  a deliberately **write-only** GOAWAY (unlike `SendGoAwayAsync`, which also
  drains inbound): the frame read loop is still the sole reader, and `SslStream`
  forbids two concurrent reads, so draining here would race it — the same
  reasoning `InitiateGracefulShutdownAsync` already documents. This is a "MAY"
  in the spec (hence the generous 10 s default): our own raw attack harnesses
  legitimately never ACK, and the 10 s window is well clear of every test's
  runtime.

Verified with a new `h2timeout` harness (7/7) driving a server configured with
short (1–2 s) timeouts: a stalled preface, a HEADERS-without-END_HEADERS then
silence, a frame header whose 100-byte payload never arrives, and a raw TCP
connection that never starts TLS are each reclaimed within their respective
window (with the expected `ENHANCE_YOUR_CALM` where applicable); withholding the
SETTINGS ACK draws a `GOAWAY SETTINGS_TIMEOUT`; and a normal GET returns 200
both before and after the abuse (short timeouts don't harm legitimate traffic).
Full regression **57/57** — notably every `h2attack` scenario still passes
despite those harnesses never ACKing our SETTINGS (they all finish well inside
the 10 s default) — and h2spec still **146/146** (all its timeouts are shorter
than our 10 s windows, so the hardening never interferes). The client
(`HTTP2ClientConnection`) is deliberately unchanged — Slowloris is a server-side
concern; client-side "server went silent" timeouts belong with the separate
client-robustness work.

**Client robustness** (done 2026-07-18): the client was functional but naive —
it now recovers from the failure modes a real client meets. All driven by a new
`HTTP2ClientOptions` record threaded through `HTTP2Client.ConnectAsync`, plus a
shared-library `HTTP2RequestNotProcessedException` (in `Core`) marking a request
the peer provably never processed (safe to retry verbatim):

- **REFUSED_STREAM auto-retry (RFC 9113 §8.1).** A `RST_STREAM`/`REFUSED_STREAM`
  guarantees the server didn't process the request, so the client now re-issues
  it — verbatim, on a fresh stream of the *same* connection — up to
  `MaxRefusedStreamRetries` (default 2) before giving up with
  `HTTP2RequestNotProcessedException`. This required splitting the request-issue
  path: `StartRequestAsync` builds a `ClientExchange` that carries the full
  request definition (headers/body/token/retry count) and reuses one
  `Completion` TCS across attempts; the reusable `IssueOnNewStreamAsync` does the
  actual "allocate stream + send HEADERS (+ spawn body send)" and is called again
  by `RetryExchangeAsync` from the RST_STREAM handler. The handle's `StreamId`
  reflects the first attempt (a stale ID after a retry only affects a moot
  PRIORITY_UPDATE) — the priority feature's `StartRequestAsync`/`UpdatePriorityAsync`
  seam is otherwise unchanged.
- **GOAWAY retry-safety (§6.8).** Streams above a GOAWAY's Last-Stream-ID were
  definitely not processed; they now fail with the same
  `HTTP2RequestNotProcessedException` (was a generic `HTTP2ConnectionException`),
  so a caller or a future connection pool can re-issue them on a new connection
  without risking duplicate side effects.
- **MAX_CONCURRENT_STREAMS gating.** `CreateLocalStream` still *throws*
  `REFUSED_STREAM` at the limit as a backstop, but the client no longer reaches
  it: `IssueOnNewStreamAsync` first `WaitForStreamSlotAsync`es until fewer than
  the server's advertised limit are in flight (tracked as `exchanges.Count`,
  woken by a `streamSlotFreed` signal pulsed on every exchange removal). So
  firing more concurrent requests than the server allows now *queues* them
  instead of failing — verified with a server advertising
  `MAX_CONCURRENT_STREAMS=1` and three concurrent requests (the client never
  opened a second stream, all three completed).
- **PING keepalive / liveness.** Opt-in (`KeepAliveInterval`, default
  `Zero` = off): after that much inbound silence the client sends a PING with
  random opaque data and, if no matching ACK returns within `KeepAliveTimeout`,
  tears the connection down (failing in-flight requests) instead of hanging on a
  silently-dead socket. The read loop stamps `lastActivityTicks` on every frame;
  `HandlePingAsync` now also correlates an inbound PING ACK against the pending
  probe.
- **Client-side flood bounds.** The CONTINUATION-flood / oversized-header-block
  defenses (CVE-2024-27316 class) were server-only; the client now mirrors them
  against a hostile/buggy *server* — a per-block CONTINUATION cap
  (`MaxContinuationFrames`, default 64) and a running header-buffer bound against
  our advertised `MAX_HEADER_LIST_SIZE`.

Deliberately scoped to a *single* connection: auto-retry and gating act within
the existing connection; GOAWAY/exhaustion across connections is surfaced (via
the retry-safe exception) for a connection pool to act on, but no pool is built
here. Verified with a new `h2clientrobust` harness (8/8) driving the client
against a purpose-built raw HTTP/2 *mock server* that misbehaves on cue: it
refuses stream 1 and the client transparently succeeds on the retried stream 3;
persistent refusal and a GOAWAY each surface `HTTP2RequestNotProcessedException`;
`MAX_CONCURRENT_STREAMS=1` holds the client to one open stream across three
concurrent requests; and a silent server is detected by keepalive in ~1 s rather
than hanging. Full regression **58/58** — critically, the request-path
restructure left `h2clienttest` (14/14, our server *and* Kestrel),
`h2clientpriority` (15/15), and `h2cachetest` (23/23, the caching wrapper over
the client) all green — and h2spec still **146/146** (the server is untouched
beyond a new `HTTP2Frame.CreatePing` factory).

**Streaming bodies + response trailers** (done 2026-07-18): the biggest
architectural gap closed — the `HTTP2RequestHandler` seam was fully buffered
(whole request body in, whole response body out), which rules out
server-streaming, SSE, large up/downloads without O(body) memory, and — the
headline — **bidirectional streaming (gRPC)**, whose `grpc-status` lives in
response *trailers* the buffered seam couldn't emit. A new streaming seam sits
alongside the buffered one (the buffered path is untouched and still the default):

- **The seam (Core, `HTTP2Streaming.cs`).** `HTTP2StreamingHandler` receives an
  `IHTTP2RequestStream` (request headers; `ReadAsync` pulls body chunks as DATA
  arrives, returning null at END_STREAM; then `Trailers`) and an
  `IHTTP2ResponseStream` (`WriteHeadersAsync` once, then any number of
  `WriteAsync` body chunks, then `CompleteAsync(trailers?)`). Both directions
  flow concurrently — the handler is dispatched at **HEADERS-complete**, not at
  END_STREAM, so it can read request chunks and write response chunks at the
  same time (true bidi). Returning without completing auto-completes; throwing
  before headers falls back to 500, otherwise resets.
- **Server plumbing.** `HTTP2Connection`/`HTTP2Server` take an optional
  `HTTP2StreamingHandler`; when registered, non-CONNECT requests take the
  streaming path — `CompleteHeaders` sets up an unbounded `RequestBodyChannel`
  and dispatches immediately (`StartStreamingHandler`), and `HandleDataAsync`
  routes DATA into that channel (tracking `ReceivedBodyLength` for the §8.1.2.6
  content-length check) instead of buffering into `RequestBody`. This
  generalizes the CONNECT tunnel's inbound-channel pattern to ordinary requests.
  The impls (`HTTP2RequestStream`/`HTTP2ResponseStream`, `HTTP2StreamAdapters.cs`)
  reuse the existing HEADERS/DATA machinery, so a *streamed* response is
  byte-identical on the wire to a buffered one — flow-controlled and prioritized
  through the same writer loop.
- **Response trailers (RFC 9113 §8.1).** The per-stream `HTTP2OutboundQueue`
  now carries optional trailers on its end-of-stream item; the writer loop, on
  reaching it, sends the last DATA frame *without* END_STREAM and then the
  trailing HEADERS block *with* END_STREAM (HPACK-encoded under the write lock,
  so encode-order == wire-order holds). Trailers are validated (`ValidateOutboundTrailers`:
  no pseudo-headers, lowercase names). Inbound request trailers, already parsed
  into `HTTP2Stream.Trailers`, are now finally consumed — surfaced to the
  streaming handler via `IHTTP2RequestStream.Trailers` (the buffered seam still
  can't expose them, by design).

Deliberately additive: with no streaming handler registered the connection is
byte-for-byte the old buffered server, so every existing test and the whole
h2spec run are unaffected. The demo stays buffered; streaming is exercised in
its own harness. Verified (`h2streaming`, 8/8) against **both** roles: our own
client (server-streaming response assembles correctly; a streamed request body
is echoed; response trailers `grpc-status=0`/`x-checksum` are exposed via
`HTTP2Response.Trailers`; a 200 KB streamed request body is counted correctly,
exercising flow control on the streaming *input* path) and — the real interop
proof — **.NET `HttpClient`** (reads a server-streamed response incrementally;
exposes the response trailers via `HttpResponseMessage.TrailingHeaders`, i.e.
gRPC-style trailers work against a production client; and a chunked,
unknown-length streamed request body is echoed). Full regression **59/59** (the
buffered demo path — h2semantics 51/51, all attack/connect/priority scenarios —
untouched) and h2spec still **146/146**.

**WebSocket / CONNECT-capable client** (done 2026-07-18) — the mirror of the
server's Track B tunneling, so both ends of a CONNECT tunnel (and a WebSocket
over it) are now hand-rolled. Two parts:

- **`WebSocketConnection` is now direction-aware** (`WebSocketRole`, default
  `Server` so the existing server usage is untouched). A **client** masks every
  frame it sends with a random 4-byte key (RFC 6455 §5.3) and requires the
  frames it receives to be *unmasked*; a **server** does the exact opposite
  (§5.1). Masking direction is the only thing that differs — opcodes,
  fragmentation reassembly, ping→pong, and the close handshake are shared. The
  `SendFrameAsync`/`ReadRawFrameAsync` paths branch on the role.
- **Client-side CONNECT** (`HTTP2ClientConnection`): `OpenTunnelAsync` sends a
  CONNECT (plain: `:method`+`:authority`; extended per RFC 8441:
  `+:protocol`+`:scheme`+`:path`) as a HEADERS block *without* END_STREAM —
  keeping the request side open — and awaits the response `:status`; a 2xx
  marks the stream a tunnel (`IsConnectTunnel`, reusing the shared
  `HTTP2Stream.TunnelInbound` channel the server already had) and returns an
  `HTTP2ClientTunnel : IHTTP2Tunnel` (read the inbound DATA channel; write
  flow-controlled DATA that never sets END_STREAM; `CloseAsync` sends the
  zero-length END_STREAM). The read loop routes tunnel-stream DATA into the
  channel (`HandleDataAsync`) exactly as the server does. `OpenWebSocketAsync`
  is the thin convenience: extended CONNECT with `:protocol=websocket`,
  returning a client-role `WebSocketConnection` over the tunnel. A tunnel
  exchange is never auto-retried and doesn't use the buffered-response
  `Completion` — a `ClientExchange.IsTunnel`/`TunnelStatus` pair carries the
  accept/reject signal instead.

Reuses the shared, transport-agnostic seam unchanged: `IHTTP2Tunnel` +
`WebSocketConnection` (Core) work over the client's `HTTP2ClientTunnel` with no
duplication of the framing layer — exactly what the `IHTTP2Tunnel` note
anticipated ("a client-side tunnel could implement the same interface and reuse
the framing unchanged"). Verified (`h2wsclient`, 10/10) against **our own
server** (which implements the server side of CONNECT / extended CONNECT / RFC
6455): plain-CONNECT byte loopback (three round trips incl. a UTF-8/emoji
payload); a full WebSocket session — text, binary, a 1000-byte message
(exercising the 16-bit length path *and* client masking), and a client-initiated
close handshake (`ReceiveAsync` → null after the server echoes the close); and a
rejected extended CONNECT to an unknown path surfacing as an exception with the
connection still usable for an ordinary request afterward. Full regression
**60/60** — the server-side WebSocket scenarios (`h2connect` ws-echo/
fragmented/ping/close) still pass with the role parameter defaulting to
`Server` (byte-identical behavior) — and h2spec still **146/146**.

**WINDOW_UPDATE batching + larger flow-control windows** (done 2026-07-18) — a
throughput/efficiency pass on the receive side, symmetric on both roles. Two
changes:

- **Batched replenish.** Both `HandleDataAsync` paths used to emit *two*
  WINDOW_UPDATEs (stream + connection) for *every* DATA frame, immediately
  returning what was consumed. Now a new `ReplenishReceiveWindowsAsync`
  accumulates consumed bytes per-stream (`HTTP2Stream.PendingRecvUpdate`) and
  connection-wide (`connectionPendingRecvUpdate`) and emits a WINDOW_UPDATE only
  once the accumulated amount crosses **half** the respective window — so a
  transfer smaller than half the window sends *none at all*, and a large one
  sends O(size / halfWindow) instead of O(DATA-frames). The server still
  decrements + enforces its receive window (a peer exceeding it is a
  `FLOW_CONTROL_ERROR`); the client, which never tracked a receive window, just
  batches the emission.
- **Larger windows.** `HTTP2Settings.InitialWindowSize` is now **1 MiB** (was
  the RFC-default 65535), advertised in both roles' SETTINGS, with the stream
  manager's `LocalInitialWindowSize` kept in sync so new streams' receive
  windows match. Since `SETTINGS_INITIAL_WINDOW_SIZE` only governs *stream*
  windows, each role also raises its *connection* receive window to 1 MiB at
  startup with a single initial `WINDOW_UPDATE(0, …)` right after its SETTINGS
  (the connection window otherwise starts at the fixed 65535). Combined with
  batching, a large multiplexed transfer now flows with only a handful of
  flow-control frames instead of one per DATA frame.

Deliberately receive-side only: this changes how *we* return window to the peer,
not how we schedule our own sends (that's the RFC 9218 writer loop, untouched) —
so the send-side behavior the priority tests rely on (the ~64 KiB burst against
a raw client that advertises the default window) is unaffected. Verified with a
new `h2flowbatch` harness (4/4): a raw client uploads 800 KiB as 50×16 KiB DATA
frames and the server answers with just **2** WINDOW_UPDATEs (vs. ~100 under the
old two-per-frame strategy) while the upload still succeeds (200), and the
server's startup connection-window bump (`+983041` = 1 MiB − 65535) is observed.
Full regression **61/61** — the large-transfer paths (`h2semantics` /large,
`h2clienttest` /large + 4× concurrent /large, `h2streaming`'s 200 KB streamed
body) all still pass, confirming the deeper windows and batched replenish don't
stall or miscount — and h2spec still **146/146** (its flow-control §6.9 tests
pass with the larger windows and the initial connection-window WINDOW_UPDATE).

**On-the-fly content coding (gzip / brotli / deflate)** (done 2026-07-18) —
closes the "we negotiate among pre-provided variants but don't compress on
demand" gap the Track-D content-negotiation note documented. Entirely in
`Core/HTTPSemantics.cs` (BCL-only, `System.IO.Compression`); the framing layer
is untouched, as ever:

- **Opt-in** via a new `CompressResponses` flag on both `HTTPSemantics.Wrap`
  overloads (default off — it's a transport optimization, and it never fires
  unless the client positively lists a compression coding). Applied as a pure
  **post-processing step** after the negotiate → conditional → Range pipeline,
  so that pipeline is entirely unaffected: it always runs on the identity
  representation, and only the final full-200 body is (maybe) compressed.
- **Coding selection** (§12.5.3): among the codings we can produce
  (`br > gzip > deflate`, server preference), the highest positive-q one the
  request's `Accept-Encoding` accepts wins; absent/none → identity (never
  compress a client that didn't ask). Skipped for a non-200, a HEAD/304/206/
  bodiless response, a body under 256 B, a non-compressible media type (only
  `text/*` and text-like structured types like `application/json`), an
  already-`content-encoding`'d response (an app-provided pre-encoded variant —
  don't double-encode), or when compression didn't actually shrink it.
- **Correctness details.** The `ETag` is **weakened** (`"abc"` → `W/"abc"`,
  §8.8.1) when we compress — the bytes now differ from the identity
  representation the strong tag named, but they're semantically equivalent,
  which is exactly what a weak validator means and keeps conditional
  revalidation (weak comparison, already implemented) correct across the
  identity and compressed variants of the same URL. `content-encoding` is set,
  `content-length` updated to the compressed size, and `accept-encoding` merged
  into `Vary` so a cache keys on it.

Verified (`h2compress`, 11/11) against **both** roles: our own client — with
exact control over `Accept-Encoding` — confirms gzip (630 B → 74 B, decodes
back to the original), brotli, the `br>gzip>deflate` preference (deflate+gzip
offered → gzip), identity fallback when `Accept-Encoding` is absent or forbids
our codings (`gzip;q=0`), the tiny-body skip, the weak `ETag`, `Vary:
accept-encoding`, and a conditional revalidation against the weak ETag → 304;
and **.NET `HttpClient`** with `AutomaticDecompression` transparently sends
`Accept-Encoding`, receives the compressed response, and decompresses it back to
the original body — the production-client interop proof. Deliberately opt-in and
not enabled on the demo, so full regression **62/62** (h2semantics 51/51
unaffected) and h2spec **146/146** are untouched.

**1xx interim responses — `Expect: 100-continue` + 103 Early Hints** (done
2026-07-18): a stream can now carry one or more interim (1xx) HEADERS blocks
before the final response (RFC 9110 §15.2 / RFC 8297), on both roles:

- **Automatic `100 Continue` (server, RFC 9110 §10.1.1).** A client that sends a
  body but wants to be told to proceed first sets `Expect: 100-continue` and
  waits before sending DATA. `CompleteHeaders` now sends an interim `:status 100`
  (a HEADERS block without END_STREAM) as soon as the initial headers of a
  body-bearing request with that expectation arrive; the final response follows
  normally after the body. We always accept, so an unsupported expectation is
  just ignored and the request processed (the §10.1.1 "MAY 417" is declined).
  This required threading `async` through `HandleHeaders`/`HandleContinuation`/
  `CompleteHeaders` (previously sync) so the interim send can be awaited from the
  read loop — a mechanical change verified by the whole attack/idle/trailers
  suite still passing unchanged.
- **103 Early Hints (server, handler-driven, RFC 8297).** A new
  `IHTTP2ResponseStream.WriteInterimResponseAsync(status, headers)` on the
  streaming seam lets a handler emit any number of 1xx responses (e.g. a 103
  with `Link: rel=preload` hints) before `WriteHeadersAsync` — each a HEADERS
  block that doesn't end the stream. Validates the 1xx range and that the final
  headers haven't gone out yet; reuses the same write-locked `SendHeaderListAsync`
  as every other header block, so encode-order == wire-order holds across the
  interim + final blocks. (The buffered seam can't express interim responses by
  design — it's the streaming seam's job, same as trailers.)
- **Client (RFC 9110 §15.2).** `CompleteHeaderBlock` now recognizes a 1xx
  response as *interim*: it records it and keeps waiting for the final response,
  instead of mistaking the first HEADERS for the final one (which would then
  have treated the real final response as trailers). Collected interim responses
  are surfaced on `HTTP2Response.InformationalResponses` (status + headers, in
  order), so a caller can read a 103's `Link` hints or confirm a 100.

Verified (`h2interim`, 7/7): our own client — a POST with `expect: 100-continue`
gets an interim 100 surfaced in `InformationalResponses` and the body echoed
(and a request *without* the header gets no 100); a streaming handler's 103
Early Hints (two `Link` preload headers) arrives before the final 200 and is
surfaced with its hints intact. And **.NET `HttpClient`** with
`ExpectContinue = true` completes the 100-continue handshake and round-trips a
POST — the production-client interop proof. Full regression **63/63** (the async
`HandleHeaders`/`CompleteHeaders` refactor left every existing request/attack
path unchanged) and h2spec still **146/146**.

**h2c — cleartext HTTP/2 with prior knowledge** (done 2026-07-18): HTTP/2 over
plain TCP with no TLS and no ALPN — the client is expected to have prior
knowledge and sends the connection preface directly (RFC 9113 §3.3). The RFC
7540 `Upgrade: h2c` negotiation was **removed** in RFC 9113 §3.1 and is
deliberately not implemented — only prior-knowledge. Chiefly useful behind a
TLS-terminating proxy, on a trusted internal hop, or for local
tooling/testing. The whole change hangs off one observation: `HTTP2Connection`
and `HTTP2ClientConnection` only ever use the `Stream` base API
(`ReadAsync`/`WriteAsync`/`FlushAsync`), so nothing below the transport had to
change:

- **Transport generalization.** Both connections' transport field was retyped
  `SslStream` → `Stream` (renamed `sslStream` → `transportStream`) and their
  constructors now take a `Stream`. TLS passes an `SslStream` exactly as
  before; h2c passes the raw `NetworkStream`. No other connection code changed
  — framing, HPACK, flow control, the writer loop, streaming, tunnels all run
  identically over either transport.
- **Server.** `HTTP2Server` gained a `Cleartext` flag (and its `Certificate`
  parameter became nullable, guarded: a non-cleartext server still requires a
  cert). When set, `HandleConnectionAsync` skips the `SslStream`/ALPN branch
  entirely and runs the connection straight over the `NetworkStream` (mTLS is
  unavailable — there's no TLS layer). The TLS and cleartext paths share a new
  `RunConnectionAsync` helper (connection construction + `activeConnections`
  tracking for graceful shutdown), so both get GOAWAY-on-stop for free.
- **Client.** `HTTP2Client.ConnectAsync` gained a `Cleartext` flag: it opens a
  plain TCP connection and hands `tcp.GetStream()` straight to
  `HTTP2ClientConnection` (the TLS-only `ValidateServerCertificate` /
  `ClientCertificate` params are ignored in this mode). Cleartext requests use
  `:scheme = http`.
- **Demo.** Now also serves cleartext h2c on port 8080 (both loopbacks,
  `Certificate: null, Cleartext: true`), alongside the TLS listener on 8443 —
  so the demo itself demonstrates h2c and tools like curl
  (`--http2-prior-knowledge`) and h2spec can drive it without TLS.

**A pre-existing HPACK robustness bug found and fixed along the way** (in
`Core/HPACK.cs`, unrelated to h2c but surfaced by running h2spec against the
new cleartext listener with the demo's log actually drained): a truncated
header block — one that ends exactly where an integer prefix byte or a string
literal's length byte is expected — made `DecodeInteger`/`DecodeString`
dereference `Data[Offset]` one past the end and throw an unhandled
`IndexOutOfRangeException` (caught only by the connection's catch-all, so it
was logged as an "Unexpected error" and closed the connection with the wrong
signal). Both now bounds-check first and raise a proper connection
`COMPRESSION_ERROR`, the RFC-correct response to a truncated block. Being in
`Core`, the fix hardens the client's decoder too. (This was latent behind the
same class of malformed input h2spec exercises; TLS h2spec had been hitting it
all along, swallowed by the catch-all — it never failed a conformance test,
just produced the wrong error type and log line.)

**Test-run gotcha, not a bug:** driving h2spec against the demo while its
stdout/stderr is *not* being drained (e.g. `Start-Process -WindowStyle Hidden`
with no redirect) can deadlock the demo — h2spec's flood of malformed cases
makes the demo log thousands of lines, the OS console pipe buffer fills with no
reader, and the demo blocks in `Console.WriteLine` and stops accepting, which
looks exactly like a server crash (later connections time out, especially the
IPv6 `::1` ones). Redirect the demo's output to a file when running h2spec.

Verified with a new self-contained `h2c` harness (12/12) covering all three
interop legs, mirroring the TLS paths: our client → our server (both cleartext:
GET, POST /echo byte-exact incl. a UTF-8/emoji payload, GET /large — 128 KiB
under flow control with no TLS, and 3-way multiplexing); **.NET `HttpClient`**
in prior-knowledge mode (`http://` + exact HTTP/2) → our server (GET/POST, the
production-client interop proof for cleartext); and our client →
**.NET Kestrel** configured for cleartext h2c (`HttpProtocols.Http2` with no
`UseHttps`): GET (Kestrel's real HPACK/Huffman decoded), POST /echo byte-exact,
concurrent requests. h2spec was additionally run over the demo's cleartext
listener: **146/146** (equal to the TLS run), with zero `IndexOutOfRange`
occurrences after the HPACK fix. Full regression **64/64** (h2c added) and
h2spec over TLS still **146/146** — the transport generalization left the TLS
path byte-identical.

**Cross-platform verification (Linux/WSL, done 2026-07-18):** the whole thing
was re-verified under WSL/Debian with .NET 10 — the solution builds clean
(0/0), the `h2c` harness passes 12/12 (incl. the Kestrel-h2c leg), and — the
Linux-native bonus the Windows side can't do — the distro `curl` (built against
**nghttp2**) drives both listeners directly: `curl --http2-prior-knowledge
http://localhost:8080/` and `curl --http2 -k https://localhost:8443/` both
return HTTP/2 200 (Windows' Schannel curl has no HTTP/2). h2spec 2.6.0 scores
**146/146 over both transports** on Linux too. For running h2spec there,
`tests/h2spec.sh` is the bash mirror of `tests/h2spec.ps1` (build → start demo
with drained output → h2spec both transports → stop); the h2spec walkthrough in
`tests/TestingAgainst_h2spec.md` is cross-platform. Two bash-specific gotchas
worth remembering, both fixed in the script: run the built **DLL directly**
rather than `dotnet run` (whose forked child a plain `kill` would orphan,
leaving the port bound for the next run — the equivalent of the PowerShell
runner's kill-by-port-owner), and probe readiness with a **bare TCP connect**
(bash `/dev/tcp`), not an HTTP request — a plain HTTP/1.1 curl to the h2c port
is rejected (prior-knowledge only), so it's a false negative for "is it up?".

**RFC polish: flow-control accounting + cookie reassembly (RFC 9113
§6.1/§6.9/§8.2.3)** (done 2026-07-18) — three MUST-level deviations found in a
fresh-eyes RFC review, none of them covered by h2spec (which tests neither
multi-frame window *arithmetic* over time nor the app-facing header surface):

- **Padding counts against flow control (§6.1).** Both roles accounted (and
  replenished) only the padding-*stripped* DATA length; §6.1 says "the entire
  DATA frame payload is included in flow control, including the Pad Length and
  Padding fields". A padding-sending peer would slowly desync its window view
  from ours (it debits the full payload, we credited back less). Fixed in both
  `HandleDataAsync`s: a `flowLength = Frame.Payload.Length` drives window
  enforcement *and* `ReplenishReceiveWindowsAsync`; `StripPadding` now only
  decides what reaches the request body. (The §8.1.2.6 content-length check
  correctly keeps using the stripped length — that one is about the body.)
- **DATA on a closed stream must still be accounted (§6.9).** The server threw
  the `STREAM_CLOSED` stream error *before* any window accounting — but a
  stream error leaves the connection alive, and §6.9 demands closed-stream DATA
  be counted against (and thus eventually returned to) the connection window
  ("MUST always account … unless … a connection error"). The peer charged its
  connection send window for those bytes; never crediting them back leaks the
  window shut — and the race is *ordinary*: our own RST_STREAM cancellation
  meets in-flight DATA all the time. The client already did this right
  (straggler DATA → connection-only replenish); the server now matches:
  connection window decremented + `FLOW_CONTROL_ERROR` enforced + credited
  back via `ReplenishReceiveWindowsAsync(null, …)` (the `Stream` parameter is
  now nullable, mirroring the client), *then* the same `STREAM_CLOSED` stream
  error as before. Companion hardening: closed-stream DATA now counts against
  the unproductive-frame flood budget instead of resetting it — now that
  window is dutifully handed back, an endless closed-stream DATA spray would
  otherwise be free (previously the peer's shrinking view of our window
  self-limited it).
- **Cookie crumbs are reassembled (§8.2.3).** Clients split the `cookie`
  header into multiple field lines for HPACK efficiency ("crumbling" — real
  browsers do); before reaching "a generic HTTP server application" they MUST
  be concatenated with `"; "`. Handlers saw the raw split list. New
  `CombineCookieFields` in `CompleteHeaders` (after validation, before
  `RequestHeaders` is set) joins them in original order at the position of the
  first crumb; zero/one cookie lines and all other fields are untouched.

Verified with a new `h2rfcpolish` harness (8/8), designed so the *first*
WINDOW_UPDATE's increment discriminates old vs. new arithmetic: 33 padded DATA
frames (16128 data + 256 padding overhead = exactly 16384 payload each) cross
the half-window replenish threshold (524288) at frame 32 on padded bytes but
only at frame 33 (532224) on stripped bytes — both the stream and connection
WINDOW_UPDATE arrive with increment 524288, and the upload still gets its 200
(content-length vs. stripped body intact). Closed-stream spray: a cleanly
finished stream 1 is hit with 33×16 KiB DATA → 33 `RST_STREAM/STREAM_CLOSED`,
a connection WINDOW_UPDATE crediting 524288 back, and a follow-up request on
stream 3 still answers 200. Cookie: our client sends `cookie: a=1` +
`cookie: b=2` as separate lines, the handler sees exactly one
`cookie: a=1; b=2` (a single line stays untouched). Full regression **65/65**
(h2rfcpolish added) and h2spec still **146/146 over both transports** — the
`HandleDataAsync` restructuring (idle/closed checks now ahead of the
happy-path accounting, flood-counter reset moved after them) changed no
h2spec-visible behavior.

**Consumption-driven backpressure + bounded buffered body (RFC 9113 §5.2/§6.9)**
(done 2026-07-18) — closes the last flow-control gap: the flood defenses stop a
peer sending *too much*, the Slowloris timeouts stop it sending *too little*,
but a peer sending *faster than the application consumes* could still pin
unbounded memory. Flow control's actual job — the third axis — was previously
unused on the receive side: the server replenished the window on *receipt*
(WINDOW_UPDATE emitted as DATA arrived), so the peer's send window never
reflected whether the handler was keeping up, and both inbound channels
(`RequestBodyChannel`, `TunnelInbound`) were unbounded with no backpressure
signal to honor. Two complementary fixes, entirely server-side:

- **Streaming + CONNECT-tunnel: replenish on consumption, not receipt.** The
  receive window for body/tunnel bytes is now returned only as the *handler*
  reads each chunk (`HTTP2RequestStream.ReadAsync` / `HTTP2Tunnel.ReadAsync` →
  new `ReplenishConsumedAsync`), never when the read loop enqueues it. This is
  real backpressure: a handler that hasn't read leaves the peer's window
  depleted, forcing it to stop — and because the window is never replenished
  ahead of consumption, the unbounded channel can hold at most one window's
  worth (per-stream + connection) before the peer is blocked, regardless of how
  fast it sends. The receive window *is* the memory bound. `HandleDataAsync`
  still replenishes the discarded **padding** overhead (`flowLength -
  dataLength`) immediately — no consumer ever reads it, so its §6.1-owed window
  is returned at once — and only the data proper waits for the consumer.
  (A same-urgency tradeoff worth noting: the connection window is a shared pool
  sized equal to the stream window here — 1 MiB each — so a single stalled
  streaming consumer can in principle hold down the whole connection window; a
  production server would size the connection window a multiple of the stream
  window. Correct backpressure semantics either way.)
- **Buffered path: bounded by `MaxRequestBodySize`.** The default handler seam
  hands the whole body over at END_STREAM, so it has no incremental consumer to
  drive backpressure — it's bounded by a cap instead (default 16 MiB,
  configurable via the new `HTTP2Server`/`HTTP2Connection` constructor
  parameter). An over-cap body — declared up front in `content-length`
  (refused in `CompleteHeaders` before buffering most of it) or discovered as
  DATA accumulates (`HandleDataAsync`) — resets the stream with
  `RST_STREAM/ENHANCE_YOUR_CALM` while the connection stays usable; the DATA
  frame that trips the cap still credits the connection window back first
  (§6.9, same reasoning as the closed-stream path).
- **Concurrency.** The receive-window fields (`RecvWindow`,
  `PendingRecvUpdate`, `ConnectionRecvWindow`, `connectionPendingRecvUpdate`)
  were touched only from the single frame read loop and needed no lock;
  consumption-driven replenish now mutates them from handler tasks too, so a
  new `recvLock` guards every receive-window mutation. It's the read loop's
  decrement vs. the handlers' increments — never held across the WINDOW_UPDATE
  send (`ReplenishReceiveWindowsAsync` computes the plan under the lock, then
  emits outside it), and never nested with `writeLock`/`flowLock`, so no
  deadlock. The client is deliberately unchanged — a server sending faster than
  a client consumes is the same class of concern, but out of scope for this
  server-side pass (the client already batches its own receive replenish).

Verified with a new `h2backpressure` harness (6/6): an in-process streaming
handler held shut by a gate consumes nothing while a raw client uploads 544 KiB
(past the 512 KiB half-window mark, under the 1 MiB full window so the client
needs no WINDOW_UPDATE to send it) — and **zero** WINDOW_UPDATEs come back
(under the old replenish-on-receipt strategy the accumulator would have crossed
the half-window mark and emitted one), proving the window is genuinely withheld;
once the gate opens and the handler drains, exactly 1 MiB is credited back
(512 KiB stream + 512 KiB connection, batched) and the request completes 200.
The buffered cap: an over-cap declared `content-length` is refused up front
(`ENHANCE_YOUR_CALM`), an over-cap *undeclared* body is refused as it crosses
the cap mid-stream, and an under-cap body still returns 200 on the same
connection afterward (proving the resets stayed stream-scoped). Full regression
**66/66** (h2backpressure added; the streaming/large-transfer paths —
h2streaming's 200 KB body, h2semantics/`large`, h2clienttest's 4× concurrent
`/large`, h2flowbatch's batched WINDOW_UPDATEs — all still pass, confirming
consumption-driven replenish doesn't stall or miscount a well-behaved consumer)
and h2spec still **146/146 over both transports** (its flow-control §6.9 tests
read the body promptly, so the window is replenished as fast as ever).

**WebSocket RFC 6455 conformance — UTF-8 + close validation + Autobahn track**
(done 2026-07-18) — the WebSocket counterpart of the h2spec track: the framing
layer (`Core/WebSocket.cs`) is now checked against the canonical
[Autobahn TestSuite](https://github.com/crossbario/autobahn-testsuite), and the
two conformance gaps that would have failed it (flagged in the earlier
fresh-eyes review as "F7") are closed. Both fixes are in `Core`, so they harden
the WebSocket **client** (role-parameterized, same framing) as well as the
server:

- **UTF-8 validation (RFC 6455 §8.1).** Text message payloads must be valid
  UTF-8; the old code never checked. Now validated with a strict UTF-8 codec
  (`throwOnInvalidBytes`) — **incrementally across fragments**: a per-message
  `Decoder` is fed each fragment as it arrives (`Decoder.Convert`, which unlike
  `GetCharCount` reliably retains the trailing bytes of a code point split
  across a frame boundary), and the final fragment is flushed so a truncated
  trailing sequence is caught too. Any invalid sequence fails the connection
  with Close `1007`. Incremental validation means an invalid byte fails as soon
  as it arrives, not only at message end (the strict reading of Autobahn §6.4).
- **Close-frame validation (RFC 6455 §5.5/§7.4.1).** The old `HandleCloseAsync`
  echoed any close payload back verbatim. Now: a 1-byte payload is a protocol
  error (Close `1002`); a status code outside the wire-legal set (1000–1003,
  1007–1011, 3000–4999 — so 1004/1005/1006/1015, the <1000 and 1012–2999 bands,
  and >4999 are all rejected) is `1002`; an invalid-UTF-8 reason is `1007`; only
  a well-formed (or empty) close is echoed back per §5.5.1.

**The Autobahn wrinkle, and how it's run.** Autobahn's client speaks WebSocket
over the classic **HTTP/1.1 Upgrade** handshake — it can't drive our production
path (RFC 8441 extended CONNECT over HTTP/2). But the framing under test is
transport-agnostic by design (it sits on the byte-in/byte-out `IHTTP2Tunnel`
seam), so a new test-only echo server (`tests/autobahn-server`) runs the **exact
same `WebSocketConnection`** over a plain-TCP tunnel behind a minimal HTTP/1.1
handshake — the same reuse the `IHTTP2Tunnel` note anticipated for a future H3
sibling. The full ~500-case suite is run from the official Docker image via
`tests/autobahn.{ps1,sh}` (build the echo server → start it with drained output
→ `docker run` the fuzzingclient → parse the JSON report → stop the server),
documented cross-platform in `tests/TestingAgainst_Autobahn.md` (mirroring the
h2spec doc). Docker is the only prerequisite (the native `wstest` is legacy
Python 2).

**Committed gate coverage.** Because Autobahn needs Docker, the critical cases
are also encoded in a new self-contained `h2wsconformance` harness (26/26, in
`tests/run-tests.ps1`) — this is to Autobahn what `h2rfcpolish` is to h2spec. It
spins up the same echo server in-process and plays a **raw WebSocket client**,
including deliberately malformed frames a well-behaved client would never send:
text/binary echo, ping→pong, fragmented-text reassembly (§1/2/5); a set reserved
bit and a reserved opcode each → Close `1002`, orphan continuation → `1002`
(§3/4); valid multi-byte/astral UTF-8 echoed, a code point **split across two
fragments** accepted, and invalid UTF-8 (single frame, in a later fragment, or a
truncated tail) → `1007` (§6); valid close (`1000` ±reason, app-range
`3000`/`4999`) echoed, 1-byte payload and reserved/invalid codes
(`999`/`1004`/`1005`/`1006`/`1016`/`2000`/`65535`) → `1002`, invalid-UTF-8 reason
→ `1007` (§7). A subtle bug caught during its bring-up: the first UTF-8 fix used
`Decoder.GetCharCount`, which does **not** reliably retain incomplete-sequence
state between calls, so a code point split across two frames was wrongly
rejected — switching to `Decoder.Convert` fixed it (the split-fragment case now
passes).

Verified: `h2wsconformance` 26/26; the existing WebSocket scenarios unaffected
(`h2connect` ws-echo/fragmented/ping/close, `h2wsclient` 10/10 — the valid-UTF-8
and valid-close paths still behave identically); full regression **67/67**
(h2wsconformance added) and h2spec still **146/146 over both transports** (it
exercises no WebSocket path, and the `WebSocket.cs` change is isolated).

**The full Autobahn Docker suite was then run for real** (via `tests/autobahn.sh`
under WSL/Debian against `crossbario/autobahn-testsuite`): **301 / 301 RFC 6455
cases pass** — every case in sections 1–10 (framing, pings/pongs, reserved
bits/opcodes, fragmentation, UTF-8 handling, close handling, limits/performance,
auto-fragmentation). A first `"cases": ["*"]` run scored 301/517; all 216
non-passing cases were in sections **12 & 13 (permessage-deflate, RFC 7692)** —
an **optional** compression extension this stack deliberately does not implement
(our echo server negotiates no `Sec-WebSocket-Extensions`, so a client offering
`permessage-deflate` gets an uncompressed connection and its compressed-frame
cases can't apply). Zero non-passing cases outside 12/13, so those two sections
are excluded in `fuzzingclient.json` (documented there), leaving a clean 301/301
on the full RFC 6455 core surface — which matches the `h2wsconformance` gate
harness exactly. (permessage-deflate is the obvious future extension if this ever
wants section 12/13 coverage too.)

**The HTTP QUERY method (RFC 10008)** (done 2026-07-18) — RFC 10008 (published
2026-06-15) standardized QUERY, a **safe, idempotent, cacheable** method that
carries its query in the **request body** instead of the URL (the first genuinely
new HTTP method since PATCH). It's version-independent HTTP semantics, so it
lives entirely in `Core/HTTPSemantics.cs` next to the RFC 9110 core mechanics —
`HTTP2Connection.cs`/frames/HPACK are untouched, exactly as the layering intends
(QUERY is just another method the framing carries):

- **The seam.** A new optional `HTTPQueryHandler` — `(path, headers,
  queryContent, contentType, ct) → HTTPResource?` — added to both `Wrap`
  overloads (`QueryHandler:` named parameter, default null so every existing
  caller is unchanged). Unlike `HTTPResourceHandler` it also receives the request
  body (the query) and its `Content-Type`; it returns the *result* of running the
  query as an ordinary `HTTPResource`.
- **QUERY is "GET with a body."** Once the handler produces the result, it runs
  through the **exact same** representation pipeline as a GET — the shared tail
  was factored out into `RunRepresentationPipeline` (content negotiation →
  conditional requests → Range → Vary/Content-* decoration → optional on-the-fly
  compression), so GET and QUERY are byte-identical downstream of "where did the
  variants come from." QUERY results thus get ETags, `Accept` negotiation, and
  `304` revalidation for free. `EvaluateConditionalRequest` now treats QUERY as a
  safe/cacheable method alongside GET/HEAD (a matched `If-None-Match` → `304`, not
  `412`; `If-Modified-Since` honored) — RFC 10008's "conditional semantics mirror
  GET on the equivalent resource."
- **RFC 10008 specifics.** A QUERY request that carries content but **no
  `Content-Type` is rejected `400`** (§4 MUST: "Servers MUST fail the request if
  the Content-Type request field is missing"). A successful result may carry a
  **`Content-Location`** naming a GET-able URI for that exact result set (§3, new
  optional `HTTPResource.ContentLocation`, emitted on 200/206). `OPTIONS` and
  `405` responses advertise `QUERY` in `Allow` — but only when a query handler is
  actually registered (the `Allow` set is computed per-wrap). With no handler,
  QUERY falls through to the ordinary `405`.
- **Demo.** A `/search` endpoint over a small fruit corpus: `GET /search` returns
  the whole list, `QUERY /search` with a term in the body returns the filtered
  subset (the search parameters moving out of the query string), with a
  `Content-Location` for the result set.

Verified with a new `h2query` harness (12/12) against **both** roles — .NET
`HttpClient` (via `new HttpMethod("QUERY")` + a request body) and our own
`HTTP2Client`: `GET /search` → full corpus; `QUERY /search` body `"ap"` → exactly
`["apple","apricot","grape"]` (and `"berry"` → `["blueberry"]`), with a
`Content-Location` and an `ETag`; `QUERY` + matching `If-None-Match` → `304`
(safe-method conditional); `OPTIONS` → `204` with `Allow: GET, HEAD, OPTIONS,
QUERY`; `POST` → `405` with the same `Allow`; a QUERY body with no `Content-Type`
→ `400` (§4); QUERY on an unknown path → `404`. Full regression **68/68**
(h2query added; h2semantics unchanged at 51/51 — the `RunRepresentationPipeline`
extraction and per-wrap `Allow` left GET/HEAD/OPTIONS byte-identical) and h2spec
still **146/146 over both transports**.

**WebSocket permessage-deflate (RFC 7692)** (done 2026-07-18) — the optional
per-message compression extension, which lights up Autobahn sections 12 & 13 (the
216 cases the earlier WebSocket track had excluded): the suite now scores the
**full 517/517**, up from 301/301-with-12/13-excluded. Entirely in
`Core/WebSocket.cs` (negotiation is a handshake-layer concern, passed in as a
flag), so it's shared by the WebSocket server and the role-parameterized client:

- **Wire format (§7).** A data message's *first* frame carries the RSV1 bit when
  its payload is DEFLATE-compressed (control and continuation frames never do —
  RSV1 elsewhere is a `1002`). `RawFrame` now carries `Rsv1`; `ReadRawFrameAsync`
  rejects RSV2/RSV3 always and RSV1 unless permessage-deflate was negotiated, and
  `ReceiveAsync` enforces "RSV1 only on a data message's first frame." Compressed
  messages are inflated once the whole message is reassembled (a decode failure →
  `1002`, §7.2.2), and — importantly — a compressed *text* message's UTF-8 is
  validated on the **decompressed** bytes (the incremental per-fragment UTF-8
  check only applies to uncompressed text, since you can't validate mid-compressed
  stream). Sending compresses Text/Binary payloads and sets RSV1; we never
  fragment our own output, so RSV1 sits on the one frame.
- **The codec + no-context-takeover.** Raw DEFLATE via
  `System.IO.Compression.DeflateStream` (no zlib wrapper), with the RFC 7692 §7.2
  `00 00 FF FF` empty-block tail stripped on send / re-appended on receive. The
  connection always runs **no-context-takeover** (LZ77 window reset per message,
  each message compressed independently) — this is the key that makes a
  fixed-window BCL codec work: with a fresh context per message, `DeflateStream`
  closing each message with a final (BFINAL) block interoperates with a peer's
  sync-flushed input (append `00 00 FF FF`, inflate, the inflater stops at the
  final block or the empty tail either way). Verified against Autobahn's actual
  zlib-based `Z_SYNC_FLUSH` compressor, which is the real interop proof the BCL
  round-trip alone can't give.
- **Negotiation.** Kept at the handshake layer (where extensions belong): the
  `WebSocketConnection` constructor takes a `PerMessageDeflate` flag (default
  false — so every existing WebSocket path is byte-identical). The Autobahn echo
  server (`tests/autobahn-server`) parses `Sec-WebSocket-Extensions`; if the
  client offers `permessage-deflate` it responds
  `permessage-deflate; server_no_context_takeover; client_no_context_takeover`
  and flips the flag on. (The production HTTP/2 RFC 8441 CONNECT path was wired
  through later — see the "permessage-deflate over the production HTTP/2 path"
  entry below.)

Verified: **Autobahn 517/517** (the full suite incl. 12/13, run via
`tests/autobahn.sh` under WSL/Debian against `crossbario/autobahn-testsuite`) —
`fuzzingclient.json` no longer excludes any section. The committed
`h2wsconformance` harness gained five permessage-deflate round-trip checks
(26 → **31/31**, still Docker-free): negotiation when offered, compressed
text/binary/fragmented-text round-trips, and an uncompressed message on a
deflate-negotiated connection (RFC 7692 §5.1 — a message MAY be sent
uncompressed even when the extension is active). Full regression **68/68**
(h2wsconformance now 31/31; the default-off path leaves `h2connect` ws-* and
`h2wsclient` 10/10 byte-identical) and h2spec still **146/146 over both
transports** (no WebSocket path there, and the `WebSocket.cs` change is isolated).

**gRPC over the stack — the streaming seam's headline** (done 2026-07-18) — gRPC
is the de-facto RPC protocol built on HTTP/2, and it's precisely what the
streaming-bodies + response-trailers work (see that entry above) was for: its RPC
status (`grpc-status`) travels in HTTP/2 **trailers** after the response body,
which the buffered handler seam structurally cannot emit. This demonstrates a
real gRPC service running over the from-scratch stack — **with zero changes to
any production code** (`Core`/`Server`/`Client` untouched): the existing
`HTTP2StreamingHandler` + `IHTTP2ResponseStream.CompleteAsync(trailers)` are
exactly sufficient, which is the proof that the seam's design was right.

- **A `Greeter` service** (`helloworld.Greeter`) on our streaming seam: unary
  `SayHello` (one request message → one reply) and server-streaming
  `SayHelloStream` (one request → three replies), plus an unknown method →
  `grpc-status 12` (UNIMPLEMENTED). The handler reads the length-prefixed request
  message off `IHTTP2RequestStream`, writes length-prefixed replies via
  `WriteAsync`, and ends with `CompleteAsync([("grpc-status","0")])` — the
  trailer that carries the real RPC outcome.
- **Hand-rolled everything, BCL-only on our side.** The gRPC wire framing (the
  `[1-byte compressed-flag][4-byte big-endian length][message]`
  Length-Prefixed-Message) and a minimal protobuf codec (a message with a single
  string field #1 — tag `0x0A`, varint length, UTF-8 bytes, skipping unknown
  fields) are both hand-written in the harness. No `protoc`, no codegen, no
  `Google.Protobuf`.
- **Dual interop, both sides of the wire.** Verified against **our own
  `HTTP2Client`** (hand-rolled framing: the buffered client sends one framed
  request and reads the whole framed response + `grpc-status` trailer, which
  covers unary and server-streaming since it buffers the full response) *and*
  against the **real .NET gRPC client, `Grpc.Net.Client`** — a strict production
  gRPC stack — using `Marshallers.Create` with our hand-rolled protobuf as the
  custom (codegen-free) marshaller, so `Grpc.Net.Client` frames/deframes and
  reads trailers itself. That a production gRPC client's unary call, server-
  streaming call, and error-status handling all work against our server is the
  real proof our HTTP/2 framing + streaming + trailers are gRPC-correct.
  `Grpc.Net.Client` is a **test-only reference peer** (like `HttpClient`,
  Kestrel, curl) — it does not count against the core stack's BCL-only rule.

Verified with a new `grpc` harness (8/8): our client — unary → `Hello, Ada!`
with `grpc-status 0`; server-streaming → three messages + `grpc-status 0`. The
real `Grpc.Net.Client` — unary → `Hello, World!`; server-streaming → three
messages; an unknown method → `RpcException` with `StatusCode.Unimplemented`
(our trailer `grpc-status 12`). No production code changed, so full regression is
**69/69** (grpc added) and h2spec stays **146/146 over both transports** (the
demo host is untouched). Initially scoped to unary + server-streaming; client-
streaming and bidi were added later once the client grew a streaming request path
— see the "Client-side streaming requests + gRPC client-streaming/bidi" entry
below.

**permessage-deflate over the production HTTP/2 path (RFC 7692 + RFC 8441)**
(done 2026-07-18): the WebSocket permessage-deflate *framing* had shipped
earlier (Autobahn 517/517), but only the test-only Autobahn echo server (over
an HTTP/1.1 Upgrade) actually *negotiated* it — the production HTTP/2 (RFC 8441
extended CONNECT) path left the `sec-websocket-extensions` header unused. This
wires the negotiation through both ends of that path, with the framing layer
itself untouched (it already had the `PerMessageDeflate` flag; this just decides
when to set it):

- **A shared, transport-agnostic negotiation helper in `Core`.** New
  `WebSocketDeflate` (in `WebSocket.cs`) holds the RFC 7692 offer/response
  strings (always no-context-takeover both ways — the mode a fixed-window
  `DeflateStream` can honor) and two one-liners: `ShouldAccept(clientOffer, out
  responseValue)` (server side) and `WasAccepted(serverResponse)` (client side).
  Both operate on the raw header *value*, so the same helper serves the HTTP/2
  CONNECT path, the HTTP/1.1 Upgrade path, or any future transport. The
  previously-inline negotiation in `tests/autobahn-server` was refactored onto
  it (byte-identical response string, so Autobahn behavior is unchanged).
- **Client.** `HTTP2ClientConnection.OpenWebSocketAsync` gained an opt-in
  `PerMessageDeflate` flag: when set it adds `sec-websocket-extensions:
  <offer>` to the extended-CONNECT request and — crucially — only actually runs
  the extension if the server *echoes acceptance back*, so a server that ignores
  the offer transparently yields an uncompressed connection. To read that
  response, `HTTP2ClientTunnel` now surfaces the accepting 2xx CONNECT's
  `ResponseHeaders` (the accept headers were already captured on the exchange;
  this just exposes them — also useful for any negotiated sub-protocol).
- **Server / demo.** The demo's `HandleConnect` runs `WebSocketDeflate.ShouldAccept`
  on the request's `sec-websocket-extensions`, and — the one piece of plumbing
  the existing `HTTP2ConnectResult` already supported — returns the acceptance
  in `ExtraHeaders` while threading the negotiated flag into the WebSocket echo
  handler. No change to `HTTP2Connection.cs`: negotiation is a handler-layer
  decision, exactly the layering the CONNECT seam intends.

Verified: `h2wsclient` gained five checks (10 → **15/15**) driving our client's
`OpenWebSocketAsync(PerMessageDeflate: true)` against our own server over the
real HTTP/2 CONNECT path — the server is *proven* to echo the acceptance on the
wire (`sec-websocket-extensions: permessage-deflate; server_no_context_takeover;
client_no_context_takeover`), then a highly-compressible 2 KB text message, a
4 KB repetitive binary message, and the close handshake all round-trip through
RSV1-compressed frames in both directions (a plain round-trip alone wouldn't
prove compression, since a failed negotiation falls back transparently — hence
the explicit on-the-wire acceptance assertion). Both the manual
`OpenTunnelAsync` + `WebSocketConnection` path and the convenience
`OpenWebSocketAsync` wrapper are covered. Full regression **69/69** (h2wsclient
now 15/15; the default-off path leaves `h2connect` ws-* and `h2wsconformance`
31/31 byte-identical) and h2spec still **146/146 over both transports** (no
WebSocket path there; the `Core` change is purely additive and the demo's
non-WebSocket handlers are untouched). The Autobahn 517/517 result stands
unchanged (the echo server's negotiation is a byte-identical refactor).

**Client-side streaming requests + gRPC client-streaming/bidi** (done
2026-07-18) — the last streaming asymmetry between the two roles. The server has
had a full streaming seam for a while (`HTTP2StreamingHandler` +
`IHTTP2RequestStream`/`IHTTP2ResponseStream`), but the **client** could only send
a request body *buffered* (whole `byte[]` up front) — which rules out
client-streaming and bidirectional gRPC, whose many request messages are sent
over time and interleave with the response. This adds the client's incremental
streaming *request* path, entirely in `HTTP2ClientConnection.cs` (the server is
untouched — it already handles inbound streaming DATA, proven by `h2streaming`
and now by a real gRPC client):

- **The handle.** New `HTTP2ClientStream` (the client mirror of the server's
  request/response stream seam, and a sibling of the existing
  `HTTP2ClientTunnel`): `WriteAsync` sends request-body chunks as flow-controlled
  DATA over time, `CompleteRequestAsync` half-closes with a zero-length
  END_STREAM; `GetResponseAsync` yields the response head (`HTTP2ResponseHead` —
  status + headers) as soon as the response HEADERS arrive, `ReadAsync` pulls
  response-body chunks incrementally (null at END_STREAM), and `GetTrailersAsync`
  yields the response trailers. Both directions flow concurrently, so a single
  handle serves client-streaming (write N, then read) *and* full bidi (interleave
  writes and reads). Returned by the new
  `HTTP2ClientConnection.StartStreamingRequestAsync`.
- **How it reuses the existing machinery.** The request write path *is* the
  CONNECT-tunnel send path — "raw flow-controlled DATA on an open stream, never
  END_STREAM" — so `WriteAsync`/`CompleteRequestAsync` route through the same
  `SendStreamDataAsync` (a rename-free alias of `SendTunnelDataAsync`) /
  `EndTunnelAsync`. On the receive side, the response is delivered through three
  vehicles created up front and shared between the connection-side `ClientExchange`
  and the caller-side handle — a head `TaskCompletionSource`, an unbounded
  body-chunk `Channel`, and a trailers `TaskCompletionSource` — so neither side
  has to look the other up after the exchange is removed on completion. The three
  response-handling branches (`CompleteHeaderBlock` head + trailers,
  `HandleDataAsync`) gained a streaming arm parallel to the existing tunnel and
  buffered arms; a new `FinalizeStreamingResponse` mirrors `CompleteResponse` for
  the streaming path.
- **No auto-retry (deliberate).** Like a tunnel, a streaming exchange is never
  auto-retried on REFUSED_STREAM — its outbound chunks aren't buffered for replay
  — so a reset surfaces on the response side instead. A small `FailExchange`
  helper now routes every failure path (RST_STREAM, GOAWAY, whole-connection
  teardown) to the right vehicle (buffered `Completion`, tunnel `TunnelStatus`,
  or the streaming trio), replacing the scattered `Completion.TrySetException`
  calls. `IssueOnNewStreamAsync` grew a `keepOpen` branch (HEADERS without
  END_STREAM, no local close, no body task) for the streaming case; the buffered
  and retry paths are byte-identical to before.

Verified: the `grpc` harness grew from 8 → **16/16**, now covering **all four
gRPC call types** against **both** roles. Our own client via the new
`StartStreamingRequestAsync`: **client-streaming** (`SayHelloClientStream` — write
three request messages, then read the single joined reply `"Hello, Ada and Grace
and Lin!"` + `grpc-status 0`) and **bidi** (`SayHelloBidi` — true ping-pong:
write a message, read its reply, ×3, then complete + clean END_STREAM). And the
real **`Grpc.Net.Client`** via `AsyncClientStreamingCall` /
`AsyncDuplexStreamingCall` against our server — the production-peer proof that our
server's streaming seam is gRPC-correct for the inbound-streaming modes too, not
just unary/server-streaming. A test-only `GrpcMessageReader` reassembles gRPC
frames from DATA chunks on both sides (frame boundaries don't align with DATA
boundaries). No production code outside `HTTP2ClientConnection.cs` changed, so
full regression is **69/69** (grpc now 16/16; the client-path harnesses —
h2clienttest 14/14, h2streaming 8/8, h2cachetest 23/23, h2clientpriority 15/15,
h2clientrobust 8/8, h2wsclient 15/15 — all still green, confirming the request-
path restructure left the buffered/tunnel paths intact) and h2spec still
**146/146 over both transports** (the server is untouched).

**Digest authentication (RFC 7616)** (done 2026-07-18) — a third scheme on the
existing RFC 9110 §11 framework, and the first *challenge-response* one: unlike
Basic, Digest never sends the password over the wire. Entirely in
`Core/HTTPAuthentication.cs` next to Basic/Bearer:

- **The scheme.** `DigestAuthenticationScheme` issues a one-time `nonce` in its
  `WWW-Authenticate: Digest …, qop="auth", algorithm=SHA-256, nonce="…"`
  challenge; the client answers with
  `response = H(HA1:nonce:nc:cnonce:qop:HA2)` where `HA1 = H(user:realm:pass)`
  and `HA2 = H(method:request-target)` (§3.4). The server recomputes the same
  hash from the password it looks up for that user and constant-time-compares
  (`CryptographicOperations.FixedTimeEquals`) — proving password knowledge
  without ever receiving it. Store-agnostic like the others: the app supplies a
  `username → password` lookup (a real deployment would store
  `H(user:realm:pass)`; the plaintext lookup keeps the demo simple). Default hash
  **SHA-256** (RFC 7616); **MD5** (RFC 2617) accepted for interop if a client
  echoes `algorithm=MD5`. Supports `qop=auth` with client `nc`/`cnonce` (replay
  protection) and the legacy no-`qop` RFC 2069 form; `-sess` variants handled;
  `auth-int` not advertised. The **nonce is stateless** —
  `base64(ticks ":" HMAC-SHA256(secret, ticks))` — so the server validates its
  own nonce's integrity + age (default 5 min) with no per-nonce state. Also
  verifies the digest-`uri` equals the actual request-target (no scope
  substitution) and the `realm` matches.
- **One small framework change.** `IHTTPAuthenticationScheme.AuthenticateAsync`
  gained `Method` + `RequestTarget` parameters (Digest folds them into `HA2`);
  Basic/Bearer ignore them, and `HTTPAuthenticator` pulls them from the request's
  `:method`/`:path`. The only breaking signature change, contained to the three
  in-Core implementers.
- **Demo.** A `/digest` route (its own endpoint, not mixed into `/secret`'s
  Basic/Bearer, so a client is forced to exercise Digest specifically),
  credentials `alice:secret`.

Verified (`h2authtest` 18 → **28/28**) against **both** roles. Our own client
hand-rolls the Digest response (full control over the wire): a correct SHA-256
response → 200 with the identity surfaced; and the failure surface — wrong
password, unknown user, a forged nonce we never issued, and a valid response
computed for the wrong request-target (uri mismatch) — each → 401; plus the
challenge is asserted to advertise `realm`/`nonce`/`qop=auth`/`algorithm=SHA-256`.
And the production peer: **.NET `HttpClient`** with a `CredentialCache` entry
(authType `"Digest"`) does the entire 401→re-auth Digest dance itself over
HTTP/2 and gets 200 — confirming our SHA-256 Digest challenge/validation
interoperates with a real client's implementation, not just our own. Full
regression **69/69** (h2authtest now 28/28; the `AuthenticateAsync` signature
change left Basic/Bearer behavior identical) and h2spec still **146/146 over both
transports** (no auth path there; the server framing is untouched).

**Token authentication (non-standard)** (done 2026-07-18) — a fourth scheme on
the §11 framework. "Token" auth isn't an IETF standard (the
draft-hammer-http-token-auth I-D expired) but is a widely used convention —
Rails' `ActionController::HttpAuthentication::Token` and GitHub-style
`Authorization: token <token>` APIs. In `Core/HTTPAuthentication.cs` next to the
others:

- **`TokenAuthenticationScheme`** accepts both on-the-wire forms: the bare
  `Token <token>` (GitHub-style — the whole credential is the token) and the
  parameterized `Token token="…", nonce="…", …` (Rails-style — an RFC 7235
  auth-param list with a mandatory `token` plus optional extras). Functionally
  close to Bearer (a single opaque credential, no challenge-response) but with
  the `Token` scheme name and the optional structured params, which are handed to
  the validator alongside the token (so an app can read a Rails-style `nonce`).
  Store-agnostic like the rest.
- **Shared parser.** The RFC 7235 auth-param parser that Digest already carried
  was extracted into an internal `HTTPAuthParams.Parse` helper and is now shared
  by both Digest and Token (both carry their credentials as a `key=value` list) —
  a small dedup, no behavior change to Digest.
- **Demo.** Added to the `/secret` authenticator alongside Basic + Bearer (its
  401 now advertises all three), token `secret-token-abc` → identity `api-user`.

Verified (`h2authtest` 28 → **33/33**): via .NET `HttpClient` (setting the header
explicitly, as Token needs no automatic dance) — the bare form and the Rails
parameterized form (`token="secret-token-abc", nonce="xyz"`) both → 200 with the
identity surfaced, a wrong token → 401, and the 401 challenge now advertises
`Basic + Bearer + Token`; and via our own client (`Token secret-token-abc`) → 200.
Full regression **69/69** (h2authtest now 33/33) and h2spec still **146/146 over
both transports** (no auth path there; server framing untouched).

**Multi-range requests — `multipart/byteranges` (RFC 9110 §14)** (done
2026-07-18) — closes the one documented gap in Range support. A `Range` header
naming two or more ranges now yields a proper `multipart/byteranges` 206 instead
of falling back to a full 200. Entirely in `Core/HTTPSemantics.cs` (the framing
layer is version-independent and untouched, as always):

- **`ApplyRange` now parses the whole byte-range *set*** (comma-separated),
  resolving each member via the refactored `ParseByteRangeSpec` (the former
  single-range parser, now spec-at-a-time). The outcome mirrors §14.1.2/§14.4:
  a single satisfiable range → the existing single-part `206` + `Content-Range`;
  **two or more** satisfiable ranges → a `206` whose body is
  `multipart/byteranges` (each part carries its own `Content-Type` +
  `Content-Range`, separated by a random boundary that can't collide with binary
  content; no response-level `Content-Range`). Unsatisfiable members inside a set
  that still has satisfiable ones are dropped; if **every** member is out of
  bounds → `416`; any malformed member or unknown unit → ignore the Range
  (full `200`), the §14.2 fallback.
- **DoS guard.** A set naming more than `MaxRanges` (100) is refused (falls back
  to a full 200) — many tiny, often overlapping ranges are a
  response-amplification/CPU vector, exactly the "unsatisfiable or excessive"
  case §14.1.2 lets a server reject. Overlaps aren't coalesced; the cap is the
  guard.

Verified (`h2semantics` 51 → **59/59**, driven by .NET `HttpClient`): two
disjoint ranges (`bytes=0-9,20-29`) → `206` with `content-type:
multipart/byteranges; boundary=…`, both parts' `Content-Range` lines present and
each part's payload byte-for-byte equal to the resource slice (checked as a byte
subsequence, robust to the resource's UTF-8 content); a partly-satisfiable set
(`0-9` + an out-of-bounds range) → a single-part `206` (`bytes 0-9/len`, *not*
multipart — the unsatisfiable member dropped); an all-out-of-bounds set → `416`.
Full regression **69/69** (h2semantics now 59/59; single-range/If-Range behavior
unchanged — that path is byte-identical) and h2spec still **146/146 over both
transports** (no Range path there; server framing untouched). The demo needed no
change — `/files/resource.txt` picks up multi-range automatically through the
shared `HTTPSemantics` wrapper.

**Single-origin connection pool** (done 2026-07-18) — the consumer the
retry-safe client signals were built for. Client robustness (REFUSED_STREAM
retry, GOAWAY/exhaustion → `HTTP2RequestNotProcessedException`) had always been
scoped to a *single* connection, surfacing the not-processed signal for "a
connection pool" to act on — this is that pool. New `HTTP2ClientPool.cs`
(Client); the connection gained two small lifecycle signals but no behavior
change:

- **What it is.** A pool of HTTP/2 connections to **one** origin (host:port),
  giving callers a "just works" façade while individual connections come and go.
  For HTTP/2 a pool isn't about parallelism (one connection multiplexes) — its
  jobs are **failover** (a not-processed request re-issued on another
  connection), **self-healing** (a target of `MaxConnections`, default 4, kept
  warm; a dead one dropped and reconnected in the background so the caller never
  sees the churn), and **load spreading** (each request to the least-loaded
  usable connection — most free MAX_CONCURRENT_STREAMS slots). Deliberately
  explicit, not `SocketsHttpHandler`-style automagic: `ConnectionCount`,
  `Reconnects`, `Failovers` are all observable, and selection is a plain
  least-loaded pick.
- **Failover is not-processed-only.** The `SendRequestAsync` loop catches only
  `HTTP2RequestNotProcessedException` (GOAWAY above last-processed-stream,
  REFUSED_STREAM past the per-connection budget, stream-ID exhaustion) and
  re-issues verbatim on another connection, bounded by `MaxFailoverRetries`
  (default = `MaxConnections`). Anything that *might* have taken effect on the
  server is surfaced, never silently repeated — the same safety contract the
  single-connection retry already honored.
- **Two new connection signals (additive).** `HTTP2ClientConnection` exposes
  `Closed` (completes on full teardown) and `Unusable` (completes as soon as no
  new streams can be opened — a GOAWAY *or* a close). The pool watches
  `Unusable`: a GOAWAY'd connection is pruned from routing *immediately* (and a
  replacement opened) while its in-flight streams finish on the still-live
  connection object — removing it from the pool list doesn't disturb requests
  already awaiting on it. Plus `IsUsable` / `AvailableStreamSlots` /
  `ActiveStreamCount` for selection. A serialized `ReplenishAsync` (guarded by a
  `SemaphoreSlim(1,1)`, so a death + a request-nudge can't over-open) refills to
  target; a slow maintenance loop is the safety net for an origin that was down
  when a death happened. First connection is opened synchronously in
  `ConnectAsync` (an unreachable origin fails fast), the rest fill in the
  background.
- **Scope.** Buffered `SendRequestAsync` only — streaming requests and CONNECT
  tunnels bind a caller to one specific connection for their lifetime, so they
  don't fit the "any connection will do" model (open a dedicated
  `HTTP2ClientConnection` for those). Single-origin by design (the stated ask);
  a multi-origin pool would be a dictionary of these.

Verified (`h2pool`, **12/12**): against our real server — the pool warms to 4
connections, 40 concurrent requests all 200, still 4 after the burst; disposal
makes further requests throw `ObjectDisposedException`. Against a
multi-connection raw mock — **load spreading** (MAX_CONCURRENT_STREAMS=2, 8
concurrent slow requests fan out across all 4 connections); **self-healing** (a
mock that serves one request then GOAWAYs itself — 6 sequential requests all 200
while the pool records 6 reconnects and recovers to its 2-connection target);
and **failover** (the first connection GOAWAYs `lastStreamId=0` = not processed,
a fresh one serves 200 — with `MaxConnections=1` the pool reconnects and retries,
`Failovers=1`, `Reconnects=1`). No production code outside the client changed, so
full regression is **70/70** (h2pool added) and h2spec still **146/146 over both
transports** (the server is untouched; the connection changes are purely
additive lifecycle signals).

**File-per-type split** (done 2026-07-20) — a pure structural refactor, **no
behavior change**: every top-level public enum / interface / class / struct /
record now lives in its own file named after the type, across `Core`, `Server`,
and `Client`. A one-line delegate stays in the file of the type it seams (placed
above it, mirroring the extension-class convention) — `HTTP2StreamingHandler`
with `IHTTP2RequestStream`, `HTTPAuthenticatedRequestHandler` with
`HTTPAuthenticatedIdentity`, `HTTP2ConnectHandler` with `HTTP2ConnectResult`, the
three `HTTP*Handler` resource delegates with `HTTPSemantics`; nested types stay
put. The big multi-type files were split accordingly — e.g. `HTTP2Frame.cs` shed
its six enums + three exceptions into sibling files; `HPACK.cs` became
`HPACKDecoder`/`HPACKEncoder`/`HuffmanDecoder`/`HuffmanEncoder.cs`;
`WebSocket.cs` → `WebSocketConnection.cs` + the value types; `HTTPCaching.cs`,
`HTTPSemantics.cs`, `HTTPAuthentication.cs`, `HTTP2Stream.cs`,
`HTTP2Streaming.cs`, `HTTP2Connection.cs`, `HTTP2StreamAdapters.cs`, and
`HTTP2ClientConnection.cs` likewise. `GlobalUsings.cs` (`global using
System.Buffers.Binary;`) already covered the cross-cutting using, so most split
files need no `using` block at all. The architecture tables above were updated
to group files by concern; the historical entries below still name the original
files (they describe the state when written). Verified: full solution builds
0/0, regression **70/70**, and h2spec **146/146 over both transports** — a file
move touches no wire behavior.

**TimeProvider support — injectable clock across the stack** (done 2026-07-23)
— every time source in the stack now flows through the BCL
`System.TimeProvider` abstraction (net8+, so still dependency-free), with
`TimeProvider.System` as the default everywhere: without injection the
behavior is byte-identical. The seams: `HTTP2ClientOptions.TimeProvider`
(client) and `HTTP2Timeouts.TimeProvider` (server), plus optional constructor
parameters on `HTTP2CachingClient` and `DigestAuthenticationScheme`. What
moved onto the injected clock: the client keepalive pacing
(`Task.Delay(interval, tp, ct)`) and liveness tracking (`tp.GetTimestamp()` +
`GetElapsedTime()` with `Interlocked`, replacing `Environment.TickCount`
arithmetic), the PING-ACK wait (`WaitAsync(timeout, tp, ct)`), the RFC 9111
age math in the caching client (`tp.GetUtcNow()` — `HTTPCache.Evaluate`/
`CurrentAge` already took `Now` as a parameter by design, so only the callers
changed), the pool poll/backoff/self-heal delays, the server SETTINGS-ACK
wait, the frame-read (Slowloris/idle/in-progress) and TLS-handshake timeouts
(`tp.CreateTimer(...)` cancelling the linked CTS — `CancelAfter` has no
TimeProvider overload), the shutdown notification grace, and the Digest nonce
issue/age check. (A DateTime-vs-DateTimeOffset audit beforehand confirmed the
stack itself was already `DateTimeOffset`-clean end to end; the wider Hermod
library was migrated separately.) Verified: full solution builds 0 errors with
an unchanged warning set, and the NUnit suite passes **103/103** — the 102
existing tests over the new code paths plus `DigestNonceExpiry_FakeClock`, a
deterministic nonce-expiry test driven by a minimal hand-rolled
`TimeProvider` subclass (only `GetUtcNow()` overridden, no test-clock NuGet
needed): a five-minute nonce lifetime proven in ~40 ms of wall time.

**RFC 9113 §9.2 TLS profile — the one real compliance gap** (done 2026-07-24) —
found by a fresh critical read of the RFC against the code rather than against
our own README. §9.2.2 forbids carrying HTTP/2 over TLS 1.2 with a cipher suite
from Appendix A, and lets an endpoint answer one with `INADEQUATE_SECURITY`; the
server set `Tls12 | Tls13` and then checked *nothing*. The proof it had never
been built: `HTTP2ErrorCode.INADEQUATE_SECURITY` existed in the enum with no
caller anywhere in the stack. It had gone unnoticed because h2spec structurally
cannot catch it — h2spec tests the frame layer, and this lives in the handshake.

The check itself is the interesting part. Appendix A is a ~300-entry table, but
it is not arbitrary: it is exactly the set of TLS 1.2 suites lacking an
*ephemeral* key exchange or an *AEAD* cipher — the two properties §9.2.2 states
outright. `HTTP2CipherSuites` therefore tests those two properties on the IANA
suite name (which is what .NET's `TlsCipherSuite` members are named after)
instead of transcribing the table: same verdict for every listed suite, spot
checks confirmed across all four classes (static RSA / static (EC)DH / anonymous
/ ephemeral-but-CBC), and it cannot go stale. Deliberate asymmetry: a suite the
runtime has *no name for* counts as permitted, because Appendix A is a closed
list and anything registered after RFC 9113 is by definition not on it —
refusing the unknown would be stricter than the RFC. Detection happens after the
handshake rather than prevention before it, because `CipherSuitesPolicy` throws
`PlatformNotSupportedException` on Windows. The server answers with its SETTINGS
preface *then* `GOAWAY(INADEQUATE_SECURITY)` — the preface MUST come first
(§3.4) even on a connection being torn down, so the peer can tell "bad cipher
suite" from "broken HTTP/2 implementation". The client refuses before sending
its preface at all. Both sides take an overridable predicate rather than a
boolean, since §9.2.2 makes the rejection a MAY and both laxer and stricter
policies are legitimate. Also §9.2.1: `AllowRenegotiation = false` explicitly
(TLS compression is never offered by .NET).

Verified with a probe first — `SslStream.NegotiatedCipherSuite` does populate on
Windows/.NET 10 (TLS 1.3 → `TLS_AES_256_GCM_SHA384`, forced TLS 1.2 →
`TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384`), so the check has something to read.
Eight new tests: the decision logic per RFC class on suite *names* (independent
of which suites a given .NET version has enum members for), the enum overload
agreeing with it, plus two wire tests — a TLS-1.2-only client is served normally
(the enforcement path runs and does not false-positive on a modern suite), and,
with an all-rejecting predicate, receives SETTINGS followed by
`GOAWAY(INADEQUATE_SECURITY)` with `lastStreamId = 0`. A live *negative* test is
not portable: forcing a specific suite needs the same `CipherSuitesPolicy` that
Windows does not support.

That last test then failed intermittently — and the flake turned out to be a
real bug in the rejection path. By the time we reject, the client has already
sent its preface and SETTINGS; closing a socket with unread data in the receive
buffer makes TCP send an RST, which discards the GOAWAY still sitting in the
send buffer. The peer would see a broken connection instead of the reason —
exactly the hazard `HTTP2Connection.DrainForCloseAsync` already existed to
prevent for the ordinary GOAWAY path (RFC 9113 §6.8), and the new path had
simply not inherited it. Fixed by the same bounded drain (250 ms / 256 KiB) and
confirmed by five consecutive green runs.

**421 Misdirected Request + the ORIGIN frame (RFC 8336)** (done 2026-07-24) —
the two halves of "which origins is this connection authoritative for?". RFC
9113 §9.1.1 lets a client reuse an existing connection for any origin our
certificate covers (connection coalescing), so `:authority` is not necessarily
the name the peer dialed — and the server had never looked at it, answering
happily for origins it knows nothing about. It now declines those with **421**
(RFC 9110 §15.5.20), a stream-level answer so the connection stays usable for
the origins we do serve.

The default origin set is derived from the certificate (`HTTPAuthority`): SAN
dNSNames with RFC 6125 §6.4.3 wildcard matching (left-most label only, one label
exactly), iPAddress SANs matched only by IP-literal authorities, and the common
name consulted *only* for certificates carrying no SAN at all. Cleartext h2c has
no certificate and therefore no basis for the judgement — it checks nothing
unless the application supplies a predicate. Plain CONNECT is exempt and
extended CONNECT is not, which looks inconsistent until you notice the two spell
`:authority` identically and mean opposite things: on a plain CONNECT it is the
*tunnel target* (a host out there we are asked to reach), on an extended CONNECT
it is the origin being addressed, exactly as in an ordinary request.

The ORIGIN frame is the other direction: the server *stating* the set instead of
leaving the client to infer it. `HTTP2Frame.CreateOrigin`/`ParseOrigins` encode
the length-prefixed origin list; the server emits it right after the preface
when an `OriginSet` is configured — and only then, since an ORIGIN frame listing
nothing asserts that this connection is authoritative for *nothing*, the
opposite of saying nothing. An announced set also outranks the certificate for
the 421 check: having told the client what we serve, answering for something
else would contradict our own announcement. The client parses it into
`HTTP2ClientConnection.OriginSet` and ignores it on a non-zero stream (§2.1) or
over h2c (§2.4 — an unauthenticated peer's claim about its own identity is worth
nothing). Purely informational for now: this client pools per origin and never
coalesces, so the set is surfaced rather than acted on.

Nine new tests (authority parsing incl. IPv6 literals and userinfo, RFC 6125
wildcards, origin-to-authority matching with default ports, foreign authority →
421 while the connection survives, the opened-up predicate, h2c having nothing
to check, ORIGIN announced → received → honored over the certificate, ORIGIN
ignored over cleartext, and a codec round-trip including a truncated payload
ending the enumeration rather than throwing). One test needed a wait rather than
an assert: ORIGIN follows the server's SETTINGS on the wire and the handshake
only waits for the SETTINGS, so it lands a beat later — unsolicited, exactly as
RFC 8336 intends.

Verified: **120/120** NUnit (103 + 8 + 9) and **48/48** live harness runs, the
latter confirming the 421 check does not disturb the demo-driven scenarios (all
of them use `localhost:8443`, which the demo certificate covers, and the plain
CONNECT cases target `echo.test` through the exempt path). Also fixed in
passing: `tests/h2spec.ps1`, `h2spec.sh`, `autobahn.ps1` and `autobahn.sh` still
pointed at `src/HTTP2.slnx` and `src/Demo/…`, paths that vanished when the stack
moved into the Hermod submodule — both conformance drivers had been silently
broken since. h2spec and Autobahn themselves were not re-run here (external
binaries, not vendored).

**Client-side HTTP semantics, part 1: content coding + answering a 401**
(done 2026-07-25) — the first two slices of closing the biggest asymmetry in the
project. The framing/HPACK/stream layers were direction-neutral from the start;
the *semantics* were not. The measurable version of that: `grep -rniE
"accept-encoding|location|set-cookie|www-authenticate" HTTP2/Client/` returned
nothing at all, and `HTTPSemantics` exposes exactly two public members, both
`Wrap(…) → HTTP2RequestHandler` — a server-only shape, with nothing in its 1224
lines a client can call. (RFC 9111 caching *was* already client-side, via
`HTTP2CachingClient`; it is 9110 that was missing.)

Content coding: the decode direction did not exist anywhere in the stack — the
server could compress a response, nothing could undo one. `HTTPContentCoding`
now holds both directions, and `HTTPSemantics.Compress` delegates to it, so the
codings we can produce and the codings we can consume cannot drift apart. With
`AutomaticDecompression` the client advertises `br, gzip, deflate` and hands the
caller the identity representation, reporting what it undid in
`HTTP2Response.DecodedContentEncoding`. Details that matter: a caller's own
`accept-encoding` is never widened behind their back (so `identity` still
switches compression off for one request); chained codings are undone right to
left (§8.4); an unknown coding leaves the message *exactly* as received, because
handing back undecodable bytes labelled identity is worse than doing nothing;
and `content-length` is rewritten to the decoded length rather than deleted,
since the body is fully buffered here and a stale transferred length would
simply be false. "deflate" reads both flavours the wire disagrees about — RFC
9110 names the zlib-wrapped form (RFC 1950), plenty of servers send raw (RFC
1951), and .NET's `DeflateStream` reads only raw — by sniffing the two-byte zlib
header, the same way browsers cope. The bomb bound (`MaxDecodedBodySize`, 16 MiB
like the server's `MaxRequestBodySize`) is enforced *during* decompression: 8 MiB
of zeroes gzip to under 64 KiB, so checking the output size afterwards would mean
the bomb had already gone off.

Answering a 401: the `Auth/` schemes existed only as *validators* — every test
until now had to hand-roll a Digest response to talk to them.
`HTTPClientAuthenticator` is their mirror image, in Core beside them precisely
because Digest is one algorithm whose two ends must agree exactly. With
`Credentials` set the client parses `WWW-Authenticate`, picks the strongest
scheme it can answer (Digest > Bearer > Token > Basic — Basic last, since it
hands the password over) and re-issues the request once. Null from `Answer` means
"do not retry": an unimplemented scheme, a credential we do not hold, a Digest
algorithm we cannot compute, or an `auth-int`-only qop would all just earn a
second 401. Nothing is ever sent preemptively, and because the retry re-sends the
very same request the authority cannot change underneath it — credentials cannot
leak to an origin that did not ask for them. The authenticator is per-connection
state because RFC 7616 requires `nc` to increase while a nonce is reused; a
challenge parser that splits several challenges out of one field line is included,
cutting only at a comma followed by `token SP`, which is the one unambiguous
shape in a grammar where commas separate both challenges and auth-params.

Verified: **139/139** NUnit (121 + 8 content-coding + 10 auth). The end-to-end
Digest test is the closest thing to a self-check the stack has — our client
computes the RFC 7616 response and our server's validator accepts it, two
implementations of one algorithm agreeing, with the password never on the wire.
One test failure along the way was the test's own fault and worth recording as a
warning about assertion design: "the password never appears in the credential"
was asserted against a request for `/secret`, so the *path* matched the string
and the assertion failed on a perfectly correct credential.

Still open on the client (tracked separately): a cookie jar.

**Parser fuzzing — and the bug it found in its first run** (done 2026-07-25) —
`ParserFuzzTests` fuzzes the two parsers a peer reaches before any
authentication or application code: the frame header (RFC 9113 §4.1) and the
HPACK decoder (RFC 7541). The invariant is deliberately *not* "it parses
correctly" — most of this input is garbage and should be rejected — but that
garbage is rejected **in the protocol's own vocabulary**: a typed
`HTTP2ConnectionException`/`HTTP2StreamException`, never an
`IndexOutOfRangeException`, `ArgumentException` or `OverflowException`. That
distinction is not cosmetic: on the wire it is the difference between the
correct GOAWAY code and an INTERNAL_ERROR with a logged surprise.

Two generators, because they find different things. Purely random blocks are
mostly rejected on the first octet; *mutating a valid block* (bit flips,
truncation, garbage runs, appended noise) reaches the deep paths — string
literals, Huffman runs, dynamic-table updates, indexed lookups. Seeds are
deterministic and a failure prints the seed plus the input as hex, so any
finding replays exactly. The gate runs 20 000 iterations per case;
`HERMOD_FUZZ_ITERATIONS` soaks further (500 000 per case ≈ 20 s, ~1.5 M cases).

It found a real defect immediately, and from both directions at once — the
targeted §5.1 case *and* random bytes at seed 8316, independently.
`DecodeInteger` accumulated in `Int32` and checked `m > 28` only *after* adding
the shifted octet, and only when the continuation bit was set. So a five-octet
integer whose last octet *terminates* the encoding wrapped silently:
`0x7F 0x80 0x80 0x80 0x80 0x7F` decodes to −268 435 329. `DecodeString` then
passes that negative length to `Data.Slice`, because `Offset + length >
Data.Length` is trivially false for a negative length — turning an
RFC-mandated decoding error into an `ArgumentOutOfRangeException`. Any peer
could reach it with six bytes. A second, quieter bug sat next to it: running out
of octets with the continuation bit still set fell out of the loop and
*returned the partial value*, inventing a number the peer never sent.

Fixed by accumulating in `Int64`, bounds-checking the value (not the shift
count) against `Int32.MaxValue`, and requiring the encoding to terminate. RFC
7541 §5.1 asks for exactly this: a value exceeding what the implementation can
represent MUST be a decoding error.

The Huffman decoder, by contrast, came through clean — explicit EOS, over-long
padding and non-ones padding were all already rejected. Those are now pinned as
named tests alongside the fuzz cases, together with the zero index (§6.1) and
the oversized dynamic-table update (§6.3). Writing the last of those also caught
a mistake in the *test*: the first attempt encoded exactly 4096 against a 4096
limit and expected a rejection, when the RFC allows equality — so the suite now
pins both sides of that boundary, since an off-by-one there would reject a
perfectly conformant peer.

Verified: **166/166** NUnit (158 + 8) and **48/48** live harness runs, plus the
500 000-iteration soak clean.

**The first measurement — h2bench, and two hypotheses it disproved** (done
2026-07-25) — every other claim in this repository had a number behind it: 166
tests, 48 harness runs, h2spec 146/146, Autobahn 517/517. Performance had none,
which made "readable rather than fast" an assumption rather than a finding.
`tests/h2bench` turns it into a finding: `frames` and `hpack` in memory (low
noise), `requests` at 1/8/64 concurrency with latency percentiles, and large
`throughput`/`upload` transfers — each reporting operations/s, bytes allocated
per operation, and GC collections. Client and server share the process, which is
stated loudly in the output and the docs: these figures track the stack against
itself, they are not a comparison with anyone else's server.

The allocation answers, which were the original question: **~9.1 KiB per trivial
request** (both roles), a 64 MiB transfer allocating **~6.2× its payload**,
**1 104 bytes per 1 KiB frame** (`Serialize` copies header and payload into a
fresh buffer every time), and an HPACK block costing 2.2 KiB to produce and
consume while compressing to 99 bytes on the wire once the dynamic table is warm.
So the per-frame allocation the review predicted is real and now quantified.

The unexpected finding was a **latency floor**: request throughput sits at
~1 000/s on one connection at *every* concurrency, while p50 latency scales
linearly with it (0.85 ms at 1, 8.6 ms at 8, ~65–95 ms at 64). Flat throughput
with linearly growing latency is the signature of a single serialized stage
costing about a millisecond — requests queue behind it instead of overlapping.

Two hypotheses were tested and **both were wrong**, which is worth recording as
plainly as a success:

  * **Nagle's algorithm.** Plausible — `NoDelay` was set nowhere, and HTTP/2 is
    unusually exposed to Nagle because it emits many small control frames.
    Setting it on both roles moved 847 → 995 req/s, inside this harness's noise.
    The change was kept anyway: it is correct on its own merits.
  * **TLS.** Ruled out by bisection rather than argument — a `--cleartext` switch
    runs the same scenarios over h2c, and the numbers are identical (~780–960
    req/s). The cost is not in `SslStream`.

That leaves our own plumbing, and the visible work does not explain it: HPACK
encode+decode measures ~7 µs and frame serialize+parse ~0.5 µs, two orders of
magnitude short of a millisecond. The suspects are the thread-pool hops per
request and the handoffs between read loop, handler and writer loop — but after
two wrong guesses the next step is a profiler, not a third guess, so it is filed
as its own task rather than bolted onto this one.

One methodology lesson landed too: the transfer scenarios first ran a single
sample each and reported 74–96 MiB/s. Three samples with a warmup pass reported
~180/~206 MiB/s — the original figures were measuring warmup. A single sample of
a one-second operation is a number, not a measurement, and the harness now takes
three.

**Chasing the latency floor down — and the answer being two different things**
(done 2026-07-25) — the entry above reported an unexplained "~1 ms serialized
stage per request". That framing was wrong in one half and right in the other,
and it took a control and a stage split to separate them.

*The half that was wrong: per-request latency was never anomalous.* The
benchmark had no baseline, so "0.6 ms per round trip" had no scale. Adding one —
the same `HttpClient`, on the same machine, over the same loopback and TLS,
against **Kestrel** instead of our server — settled it:

| | p50 |
|---|---|
| HttpClient → our server | 0.73–1.14 ms |
| HttpClient → Kestrel (control) | 1.15–1.69 ms |

A loopback HTTP/2 round trip simply costs about a millisecond in this
environment, and our server is consistently *faster* than Kestrel at it. There
was never a millisecond to find in the round trip. The lesson is embarrassing and
worth keeping: for two rounds of investigation the harness measured an absolute
number with nothing to compare it against, which is how "slower than I expected"
gets mistaken for "slow".

*The half that was right: the throughput flatness was real, and it is ours.*
Splitting each request at the point `StartRequestAsync` returns — which is
exactly when our HEADERS are on the wire — separates our send path from server
turnaround, with no instrumentation inside the library:

| stage | 1 concurrent | 64 concurrent |
|---|---|---|
| request onto the wire | 0.222 ms | **13.650 ms** |
| waiting for the response | 0.341 ms | 0.355 ms |

Server turnaround is *flat* under load: it multiplexes exactly as it should.
Every millisecond of the added latency is in our client, and the arithmetic is
unambiguous — 64 × 0.22 ms ≈ 14 ms, matching the measured p50 to within a few
percent.

The cause is `HTTP2ClientConnection.StartRequestAsync`, which holds
`requestStartLock` across stream-slot waiting, stream allocation, HPACK encoding
*and the HEADERS write itself*. The lock exists for a real reason — RFC 9113
§5.1.1 requires new stream IDs to be opened in increasing order, so allocation
and transmission must stay ordered — but performing the TLS write inside it makes
every request start wait for every other request's socket write. One connection
is therefore capped at roughly 1/(cost of one serialized start), which is exactly
the flat ~1 000 req/s the first run saw, at any concurrency.

So the original diagnosis was right that "one serialized stage" was to blame and
wrong about where: not the connection as such, not the server, and — as the two
earlier dead ends established — neither Nagle nor TLS.

**The obvious fix for it does not work** (measured 2026-07-25, and reverted).
The natural conclusion from the above is "the socket write is the expensive
thing inside the lock, so move it out": queue the frame instead, let one writer
task drain the queue and flush once per batch, and have request starts hold the
lock only long enough to allocate, encode and enqueue. That was implemented in
full — a `Channel<PendingWrite>`, a single writer loop, batched flushes, the
write lock removed as redundant — and it is **10× slower**:

| | before | with the writer queue |
|---|---|---|
| onto the wire, 1 concurrent | 0.212 ms | **2.115 ms** |
| onto the wire, 64 concurrent | 11.6 ms | **190 ms** |
| throughput | ~1 000 req/s | ~613 req/s |

The 166-test suite stayed green throughout, so this was a pure performance
regression that only the benchmark could catch — which is a decent argument for
having built it. Reverted in full.

What that negative result teaches is more useful than the change would have
been: the cost is *not* the socket write as such, or moving it to another thread
would have helped. Handing the write to a different thread adds two scheduling
hops per frame, and on this machine those hops cost far more than the write —
consistent with the Kestrel control's own ~1.2 ms round trip. So the serialized
~0.22 ms is best understood as "what one `SslStream.WriteAsync` + `FlushAsync`
plus its continuations costs here", and any real fix has to reduce the *number*
of writes without adding handoffs — a leader/followers arrangement, where the
thread that finds the writer idle performs the write inline (picking up anything
others queued meanwhile) rather than delegating it. That is a different design
from the one tried here, and it is now the standing hypothesis rather than a
guess: three hypotheses have been wrong, and the only thing that has reliably
distinguished them is the measurement.

*Re-measured 2026-08-13, against a Hermod 106 commits newer, on a 16-core box
under .NET 10.0.11 — the bisection still holds, and only the constant has moved.
The send path goes 0.166 ms → **13.845 ms** p50 from 1 to 64 concurrent while the
response wait stays flat (0.056 → 0.082 ms): the same shape as the table above,
to within a few percent. What changed is the throughput it implies — ~6 100 /
~9 700 / ~5 900 req/s at 1 / 8 / 64 concurrent, against the ~1 000 req/s the
first run saw, so one serialized start is now some 4–5× cheaper without the
serialization itself having gone anywhere. The peer figures moved with it (our
server 0.25 ms vs the Kestrel control 0.29 ms, both far below the ~1.2 ms this
machine saw before), which is why the ratio between our stack and the control is
the durable part of these numbers and the absolute values are not.*

*One caveat worth recording, because it cost an hour: a `-- probe` run on its own
does **not** reproduce this. Without the `requests` scenario ahead of it the
64-concurrent split reported 0.215 ms on the wire and a 188 ms p99 on the
response wait — the collapse displaced rather than absent, and visibly
inconsistent with the same run's own end-to-end latency. Read as a baseline it
says the bottleneck is gone, which is wrong. The full default run is the
measurement; a single scenario in isolation is a smoke test.*

**Client-side HTTP semantics, part 3: redirect following** (done 2026-07-25) —
`MaxRedirects` above zero follows `Location` (RFC 9110 §15.4), with
`HTTPRedirect` in Core doing the resolution and the rewriting. Two things carried
the actual thought here.

First, the **rewriting rules are asymmetric on purpose**, and that asymmetry *is*
the feature: 301/302 turn a POST into a GET (§15.4.2/§15.4.3 permit it "for
historical reasons", and every agent does it) while preserving other methods; 303
turns everything except HEAD into a GET; 307/308 MUST preserve method *and* body,
which is precisely why those two codes were added. Dropping a body also means
dropping the `content-length` that described it — a follow-up GET still declaring
the original length would be malformed, and it is the kind of thing that works in
testing and fails against a strict server. 300 and 304 are excluded from
following at all: the first needs a choice made, the second is an answer. A
`Location` naming a non-http(s) scheme is refused outright — a client must not be
talked into speaking another protocol.

Second, **where following stops was a decision, not an omission.** A connection
speaks to the origin it dialed, and this stack's pooling is single-origin *by
design* (the README lists it as an explicit non-goal). Dialing a second origin
from inside `HTTP2ClientConnection` would quietly turn it into a multi-origin
client and contradict that. So a cross-origin `Location` is returned unfollowed,
3xx and header intact, for a layer that does own connection creation. The
pleasant consequence: since every followed hop is same-origin, the credential
question answers itself — an `Authorization` header cannot travel to an origin
that never challenged for it, without any special-casing. Cross-origin following
stays open as the *multi-origin* question, which is where it belongs.

`SendRequestAsync` was restructured into a redirect loop around the existing
401-retry logic, so the two compose: a redirect into an authenticated area still
authenticates, per hop. Verified: **158/158** NUnit (148 + 10) and **48/48** live
harness runs, the latter confirming the restructured `SendRequestAsync` did not
disturb anything that drives it. The wire-level tests assert on what each hop
*looked* like — method, body length, `content-length`, `authorization` — rather
than only on the final status, since the rewriting is the part that can silently
be wrong.

**Client-side HTTP semantics, part 2: conditional requests + resumable download**
(done 2026-07-25) — the slice that forced the refactor the umbrella was really
about. `HTTPValidators` and `HTTPContentRange` are now direction-neutral Core
primitives, lifted out of `HTTPSemantics` (which keeps using them through
delegation, so precondition *evaluation* and precondition *construction* cannot
drift apart): HTTP-date parse **and** format, entity-tag list parsing,
strong/weak comparison per §8.8.3.2, and `Content-Range` parse **and** format.
The parse direction of `Content-Range` had never existed — the server only ever
formatted it, because only a client resuming a transfer needs to *read* where its
bytes belong.

`DownloadAsync` writes a representation into a caller-supplied `Stream` and
continues an interrupted transfer with `Range: bytes=<n>-` plus `If-Range`. The
design decisions worth recording:

  * It is built on the **streaming** response path, not the buffered one, and
    that is not a preference: `SendRequestAsync` discards the partial body when
    the stream dies, and a download whose received prefix has been thrown away
    cannot be resumed. This is the first thing in the stack that genuinely
    needed `StartStreamingRequestAsync` on the client side.
  * `If-Range` means the **server** adjudicates: 206 to splice, 200 to say "that
    was a different representation, here is the whole thing" — in which case the
    stale prefix is truncated away and the byte count reset, so nothing is
    double-counted. A destination that cannot seek cannot restart, and says so
    with an `InvalidOperationException` rather than gluing a stale prefix onto
    fresh bytes.
  * A **weak** entity-tag is deliberately not a resume guard (§13.1.5): it
    promises equivalence, not identity, and concatenating byte ranges needs
    identity. A `Last-Modified` date is accepted as the fallback, compared at
    one-second granularity because HTTP-date has no finer precision.
  * With no validator at all, the interruption **propagates**. Quietly returning
    1024 of 4096 bytes would be the worst possible outcome — worse than a failed
    download, because it looks like success.
  * A 416 during a resume is not automatically a failure: if its `Content-Range`
    says the representation is exactly as long as what we already hold, the
    download is simply finished.
  * `accept-encoding: identity` is sent explicitly. Saying *nothing* would not be
    safe — RFC 9110 §12.5.3 lets a server compress when the client states no
    preference, and byte ranges over a compressed representation would mean
    splicing compressed fragments and decoding the seam.

Verified: **148/148** NUnit (139 + 9) and **48/48** live harness runs — the
latter matters here specifically because the h2semantics harness's 59 checks
cover the server's Range and `multipart/byteranges` paths, which now format
`Content-Range` through the shared type. The interruption in the tests is
produced by a streaming handler that writes 1024 of 4096 bytes and then faults,
so the client exercises its real reset-mid-body path rather than a simulated one;
the spliced result is asserted byte-identical to the original.

**ALTSVC (RFC 7838) — the last live extension frame** (done 2026-07-25) — with
ORIGIN already in, this completes the set of frame types that are not deprecated:
DATA, HEADERS, PRIORITY, RST_STREAM, SETTINGS, PUSH_PROMISE, PING, GOAWAY,
WINDOW_UPDATE, CONTINUATION, ALTSVC, ORIGIN, PRIORITY_UPDATE.

The distinction that shapes the whole feature is that an alternative service is
**not a redirect**. It names another protocol, host or port for the *same*
origin, so the authority in requests never changes and the server stays
authoritative for it — which is precisely why an alternative can be used without
re-checking the origin, and why it does not interact with the 421 work at all.
`HTTPAlternativeService` therefore carries no notion of "the new origin", only a
route to the existing one.

`Alt-Svc` has more grammar than it looks: `h3="alt.example:8443"; ma=3600;
persist=1, h2=":443"`. The alt-authority is a *quoted* string containing a colon,
and parameter values may be quoted too, so splitting on commas or semicolons
naively corrupts both — the parser splits only outside quotes. Protocol IDs are
percent-encoded (the field wants a token; ALPN names are arbitrary octets), an
empty host means "same host", an IPv6 literal keeps its brackets while the port
is still the last colon, and `ma` defaults to 24 hours. `clear` is handled as a
separate signal rather than an entry, because "no alternatives were listed" and
"discard the ones you have" mean opposite things. Malformed entries are skipped
instead of failing the whole value: this is advisory routing information, and
dropping one bad alternative beats discarding the good ones beside it.

RFC 7838 §4's two shapes are enforced on receipt: on stream 0 the origin must be
present, on a request stream it must be absent (the stream already implies it,
and the client resolves it from that stream's own `:scheme`/`:authority`). Either
mismatch means **ignore the frame** — there is no error code defined for a bad
ALTSVC, so a sender that gets it wrong is simply unheard, which is the argument
for getting the *sending* side right. Servers ignore inbound ALTSVC entirely
(§4), listed as an explicit case next to the ORIGIN one rather than falling into
the unknown-frame default, where it would read as an oversight.

The client records alternatives in `AlternativeServices` and deliberately does
not act on them: acting means dialling HTTP/3, which this stack does not
implement. Same honest framing as ORIGIN — surfaced because it is the input such
a decision needs, not because a decision is being made.

Verified: **172/172** NUnit (166 + 6) and **48/48** live harness runs.

**An observability seam, and the end of Console.WriteLine** (done 2026-07-25) —
the stack's entire diagnostic output was 28 console writes (12 `WriteLine`, 16
`Console.Error.WriteLine` — an earlier count of "12" had grepped only the
former). No seam, no filtering, no metrics: an application embedding this got
console spam it could not redirect, and nothing structured about what the
connection was doing.

It now emits through `HTTP2EventSource` (events + counters) and
`HTTP2Diagnostics.ActivitySource` (spans). Both are BCL, which is the whole
reason this was worth doing *this* way: taking a logging abstraction would have
been the first thing to break the project's no-NuGet rule, while `EventSource`
and `ActivitySource` give ETW, `dotnet-counters` and OpenTelemetry-shaped tracing
for free. The library references nothing and knows nothing about destinations.

What is emitted: connection lifecycle including the **negotiated ALPN, TLS
version and cipher suite** — parameters otherwise invisible after the handshake,
and exactly what answers "is anyone still reaching us over TLS 1.2, and with
what?" — plus connection/stream errors, peer resets, GOAWAY with its code,
handler failures, and per-request method/path/status. Five counters
(connections, requests, resets, errors, abuse trips), created on first
subscription rather than at construction, since an unobserved `EventCounter`
still costs a timer.

Spans nest one request inside its connection, tagged per the OpenTelemetry
semantic conventions so no translation layer is needed. The nesting is the
point: it makes "this slow request shared a connection with forty others"
visible, which no amount of per-line logging does.

The gap this really closed: the **abuse defences** — Rapid Reset, CONTINUATION
floods, unproductive-frame floods, timeout kills — detected their conditions and
then told nobody but stdout, leaving them unobservable in precisely the
situations they exist for. They now have an event and a counter.

Two things were tested rather than asserted in a comment. That events actually
fire (a seam nobody exercises is indistinguishable from one that does not work,
and emitting nothing is a perfectly quiet failure mode), and that being
unobserved costs nothing — `StartActivity` returns null with no listener, and
the `EventSource` reports itself disabled so payloads are never built. That
second claim is the justification for putting any of this in a hot path.

The `Demo` gained a ~30-line `ConsoleEventListener`, which is both the consumer
side of the seam and roughly what the library used to hardcode — the layering
made explicit. Its formatter catches `FormatException`: a placeholder mismatch
in an event definition must not take down the application that is merely
watching. Verified end to end by running the demo and driving it: `[HTTP/2]
127.0.0.1:55909: h2 over Tls13 (TLS_AES_256_GCM_SHA384)`, which is strictly more
than the old line said.

Verified: **176/176** NUnit (172 + 4) and **48/48** live harness runs — the
latter matters because the harnesses drive the demo, whose output path changed
completely.

**ALPN: stop advertising what we cannot serve** (done 2026-07-25) — the listener
offered `http/1.1` alongside `h2` and then handed any client that chose it to a
stub which wrote a fixed response and closed. That is the worst of the available
options: a promise made in the handshake and broken immediately after, and
strictly worse than not offering it at all, because a client that *could* have
spoken h2 may pick http/1.1 on the strength of the offer and get nothing. The
stub also declared `Content-Length: 39` for a 38-byte ASCII body, so a
well-behaved client sat waiting for a byte that only ever arrived as EOF.

Resolved as a seam rather than a deletion: `HTTP11Fallback` takes an
`HTTP11FallbackHandler`, and supplying one is exactly what makes the listener
*advertise* `http/1.1`. Without a handler this is an h2-only endpoint and an
http/1.1-only client fails ALPN negotiation outright — honest, and the right
default for a stack whose entire point is HTTP/2. With one, the handler receives
the authenticated `SslStream` positioned at the first application byte, which is
what an existing HTTP/1.1 pipeline (Hermod has one) can take unmodified.

One case improved along the way: a peer offering **no** ALPN at all used to fall
into an "unknown protocol" branch that logged and dropped it. Over TLS, no ALPN
means the peer is not speaking h2 (RFC 9113 §3.2 requires it), so it now goes to
the fallback for the same reason an explicit `http/1.1` does — and is still
closed cleanly when there is no fallback to go to.

Verified: **180/180** NUnit (176 + 4) and **48/48** live harness runs. The new
tests assert the promise itself, not just the plumbing: an http/1.1-only client
is refused at the handshake when no handler exists, is served when one does, a
no-ALPN client reaches the fallback, and — pinning the bug that was fixed — the
declared `Content-Length` matches the bytes actually sent.

**Digest fields (RFC 9530)** (done 2026-07-25) — the first pick from the
"smaller RFC extensions" backlog, chosen because it is self-contained, needs no
framing changes at all, and closes a gap TLS genuinely does not cover: TLS
protects the *hop*, not the *object*, and says nothing about what a gateway, a
cache, or a disk did to a representation along the way.

`HTTPDigest` in `Core` implements both fields for both roles. The distinction
between them is the reason there are two, and it is the design decision the rest
follows from: `Content-Digest` covers the octets *this message* carries — on a
206 that is the slice, not the resource — while `Repr-Digest` covers the selected
representation (RFC 9110 §8.1), unaffected by `Content-Range`. Only the second
can verify a download assembled out of several range responses, because no single
range response carries a digest of the whole.

Both are computed **after** content coding, since representation data is defined
to be in its `Content-Encoding`. That fixes an ordering the client could
otherwise get wrong quietly: verification has to run on the bytes as they
arrived, *before* `AutomaticDecompression` rewrites them. One test exists purely
to pin that order, because the failure mode — every compressed response failing
verification — would look like a server bug rather than ours.

Only `sha-256` and `sha-512` are computed. The registry's other entries (`md5`,
`sha`, `unixsum`, `unixcksum`, `adler`, `crc32c`) are deprecated or were never
collision-resistant, and a digest field is an integrity claim: honouring a broken
algorithm would make it a false one. The `Want-…` fields select among the two by
preference, and a peer that weights both 0 gets no digest rather than one it
declined.

Server side (`HTTPSemantics.Wrap(…, ContentDigests: true)`): a `Content-Digest`
on everything that carries content, plus the `Repr-Digest` a 206 needs. Bodiless
responses (HEAD, 304, 412, 416) get neither, deliberately — with content coding
in play we would have to guess which encoding the corresponding 200 would have
carried, and a digest of the representation we did not send is a claim we cannot
stand behind. In the request direction, a `Content-Digest` on a QUERY is checked
before the query runs and answered 400 if it disagrees; QUERY is the only method
this wrapper handles that carries content, so it is the only place the assertion
can be checked at all.

Client side (`VerifyDigests`): sends `Want-Content-Digest`, verifies, and reports
on `HTTP2Response.DigestVerification`. `DownloadAsync` asks for
`Want-Repr-Digest` instead and hashes incrementally as it writes, so a resumed
download is verified end to end without re-reading the file — and a restart
discards the hash along with the bytes it belonged to. The hash is only ever
started while nothing has been written yet: one begun mid-file could never match,
and reporting that as a mismatch would be as wrong as reporting it as a match.

**The bug the tests caught, in my own new code.** A digest mismatch throws, and
the throw happens on the very statement that returns the download result — which
sat inside `DownloadAsync`'s resume `try`. The retry filter caught it, went round
again, and turned a detected corruption back into a success. The corrupt-splice
test failed with "no exception thrown" and that is the only reason it was found;
the happy-path test was green throughout. A digest mismatch is now explicitly
excluded from the resume filter, which is also the correct behaviour on its own
terms: the whole representation arrived and was wrong, so retrying would only
fetch the same wrong bytes.

`HTTPDigestVerification` keeps four outcomes apart —
`NotPresent` / `Unsupported` / `Match` / `Mismatch` — because three of them mean
nothing was checked. Collapsing "there was no digest" into a boolean `true` would
quietly turn an unverified body into a verified one, which is the single failure
this feature exists to prevent. A mismatch throws rather than being returned as a
flag: a caller who switched verification on did so precisely to not be handed
those bytes.

Verified: **193/193** NUnit (180 + 13) and **48/48** live harness runs, with
h2semantics now at **66/66** checks (59 + 7). The harness checks are worth more
than usual here because it computes the field value from first principles —
hand-spelled, base64 straight from `System.Security.Cryptography` — so a bug
shared between our encoder and our verifier cannot make the suite agree with
itself. The unit fixture pins RFC 9530 §2's own published example vector for the
same reason. The `Demo` enables digests on `/files/resource.txt` (the range demo,
where the two fields differ and can be seen side by side) and on `/search` (QUERY,
where the request direction shows).

**Client request trailers** (done 2026-07-25) — the second pick from the same
backlog, and the narrowest: the client could already *receive* trailers on both
the buffered path (`HTTP2Response.Trailers`) and the streaming one
(`HTTP2ClientStream.GetTrailersAsync`), but could not send any.
`CompleteRequestAsync` ended the request with an empty END_STREAM DATA frame and
offered no way to append a trailing HEADERS block, which left the last asymmetry
in the trailer story: the server had both directions, the client had one.

`CompleteRequestAsync(Trailers)` now mirrors
`IHTTP2ResponseStream.CompleteAsync(Trailers)` exactly. Two things were less
obvious than the feature looked:

**The lock.** The obvious implementation encodes the trailer block under the
write lock, the way the server does. On the client that would be wrong. Request
HEADERS are encoded under `requestStartLock` and only *written* under the write
lock, so a trailer block taking only the write lock could be encoded between
another request's encode and its write — the HPACK dynamic table is stateful, so
that desynchronizes the peer's decoder. It would have appeared only under
concurrency, and as a peer-side COMPRESSION_ERROR that looks like the peer's
fault. Trailers therefore encode under `requestStartLock`, the same lock that
orders request HEADERS.

**The validation belonged in Core.** `ValidateOutboundTrailers` was a static on
the server's `HTTP2Connection` — unreachable from `Client`, which references only
`Core`. Copying it would have been the beginning of a drift between what the two
roles consider a legal trailer block. It moved to `Core/HTTP2Trailers.cs`; the
server's method survives as a one-line delegation so its call sites are
undisturbed. This is the convention working as intended: shared code goes to
`Core` rather than being duplicated, and the project references make the wrong
answer impossible rather than merely discouraged.

Unlike `EndTunnelAsync`, the trailer path is not best-effort: a caller who asked
to send trailers and got no exception is entitled to assume they went out. An
invalid list (pseudo-header field, uppercase name) throws at the call that made
it rather than earning a remote stream reset, and the connection stays usable —
which one of the tests asserts by continuing to use it.

One deliberate source break: `CompleteRequestAsync(CancellationToken)` becomes
`CompleteRequestAsync(Trailers, CancellationToken)`. An overload pair would have
been ambiguous for the no-argument call, and putting the token first to preserve
compatibility would both break the BCL convention and stop mirroring the server's
seam. It is a compile error, not a silent behaviour change.

Found and *not* fixed here: the client never enforces the peer's advertised
`MAX_HEADER_LIST_SIZE` on anything it sends, though the server does. Applying it
to the new trailer path alone would have been arbitrary, and applying it to
request HEADERS too changes behaviour for oversized requests (a local throw
instead of a remote reset), which is more than this task asked for. Recorded as
its own item.

Verified: **199/199** NUnit (193 + 6) and **48/48** live harness runs. The
interop test is the one that matters: Kestrel's `Request.GetTrailer` reading the
block our client produced, an independent decoding of the same frames — our
sender agreeing with our own receiver would prove nothing on its own. Also
covered: a trailer-only request with no DATA at all (legal per §8.1, and the
shape of a client-streaming call that ends up with nothing to send), and that the
no-trailers path still sends the same empty END_STREAM DATA frame every existing
caller relies on.

**Early data and 425 (RFC 8470)** (done 2026-07-25) — the third pick from the
backlog, and the one where most of the work was deciding what *not* to build.

The hazard TLS 1.3 early data introduces is replay, not eavesdropping: 0-RTT
octets carry no proof of freshness, so an attacker who captured them can send
them again and the server cannot tell the copy from the original. The first
question is therefore whether we have that exposure at all — and we do not.
`SslStream` exposes no 0-RTT API: nothing to offer early data with, nothing to
accept it with, and no way to ask whether bytes arrived that way. That was
checked rather than assumed (reflecting over `SslStream`,
`SslServerAuthenticationOptions` and `SslClientAuthenticationOptions` turns up
`AllowTlsResume` for session resumption and nothing whatsoever for early data),
because "the BCL probably doesn't support that" is exactly the kind of belief
that ages badly and then gets written into a README as fact.

So on a connection we terminate there is no replay window, and implementing a
defence against a condition that cannot arise would have been theatre. What *can*
reach us is the other case the RFC defines: an intermediary. A CDN or reverse
proxy that accepted early data and forwarded the request must mark it
`Early-Data: 1` (§5.1); the origin behind it then holds the risk without having
seen the handshake, and the field exists precisely so it can decide. Ignoring the
field is not neutral — it is silently accepting a replay the peer went out of its
way to warn about, which is what this stack did until now.

**Server.** A flagged request goes through `AcceptEarlyData`, defaulting to
`HTTP2EarlyData.IsSafeToProcess`; anything else is declined with 425 and
`Cache-Control: no-store`, so a refusal cannot outlive the reason for it. The
policy is *safety*, not idempotence — replaying a `PUT` after a later request
changed the resource undoes that change, so the idempotence guarantee (about
repetition) does not cover reordering. `_ => true` accepts the risk deliberately
and restores the old behaviour. Checked on the buffered path *and* the streaming
one, which is the trap 421 fell into once: a streaming handler is dispatched at
HEADERS-complete and never passes through `DispatchRequestAsync`, so a refusal
written in one place silently does not exist in the other. There is now a test
per path rather than a comment saying to remember.

This one is on by default, unlike the recent opt-in features. It only affects
requests that explicitly carry `Early-Data: 1` — nothing today sends that unless
an intermediary put it there — and acting on it is the entire purpose of the
field.

**Client.** A 425 says the request was not processed and should be repeated once
the handshake has completed, which on a connection we already own it long since
has. `SendRequestAsync` repeats it exactly once, dropping any `Early-Data` field
along the way: leaving it on would restate the very thing the origin refused and
earn a second identical refusal. A second 425 is an answer, not a hint.

**The two halves hid each other.** Both server tests failed on the first run with
"expected 425, but was 200" — because the client had already done the right
thing: refused, repeated without the flag, got a 200. Correct end to end,
useless for observing the refusal, so the server tests drop one layer to
`StartRequestAsync` (which bypasses the retry) and read the first answer. The
composed behaviour then gets a test of its own, which is the more valuable one:
our server declines the flagged POST, our client repeats it clean, and the caller
sees a 200 without learning any of it happened.

Verified: **207/207** NUnit (199 + 8) and **48/48** live harness runs.

**Outbound `MAX_HEADER_LIST_SIZE` on the client** (done 2026-07-25) — the gap the
trailer work turned up, closed on its own rather than smuggled in alongside it.

The server had refused to send a header list past the peer's advertised limit
since the §6.5.2 audit. The client had not: it parsed the setting, stored it,
enforced it on *inbound* response blocks, and then sent whatever it was handed.
An oversized request therefore bought a round trip and came back as a stream
reset with nothing at the call site to explain it. Both project READMEs already
said "inbound + outbound", which was true of the server and had never been
qualified by role — the sort of half-truth that survives precisely because
nobody asks which half.

Three decisions worth recording:

*The accounting moved to `Core`.* `name.Length + value.Length + 32` is one line,
and precisely because it is one line it was about to be written a third time (the
server had it inline; the client needed it for request headers and again for
trailers). Two copies of a formula are two chances to disagree about the 32, so it
is now `HTTP2HeaderList.UncompressedSize` and the server's method delegates to it.

*The check runs before the stream is allocated.* Validating inside
`IssueOnNewStreamAsync`'s lock would have been simpler to write but would burn a
stream ID on a request that never leaves — a permanent gap in an odd-numbered
sequence that is finite by definition. There is a test asserting the next request
gets the ID the refused one did not take.

*Two exception types, on purpose.* Request headers throw `InvalidOperationException`
— nothing is on the wire and there is no stream to blame — while trailers throw
`HTTP2StreamException(INTERNAL_ERROR)`, matching both the server's behaviour and
the invalid-trailer check sitting two lines above it in the same method. The
distinction is whether a stream exists to fail, and it is the same distinction the
caller cares about: one means "this request cannot be sent", the other "this
request is now broken".

Note the check is against *our* default limit until the peer's SETTINGS arrive,
which the first request on a connection may well outrun. That is unavoidable and
harmless: the setting is advisory in the RFC's own words, and the peer's inbound
enforcement remains the real one.

Verified: **212/212** NUnit (207 + 5) and **48/48** live harness runs — the
harnesses matter here because `outbound-headerlimit` exercises the server half
that the refactor moved.

**A bash harness runner, CI, and the Linux difference both of them found**
(done 2026-08-13). Three things in one afternoon, and the order matters, because
each made the next one possible.

*The runner.* `tests/run-tests.ps1` could never have worked on Linux: it frees
and polls the demo's ports with `Get-NetTCPConnection`, which lives in the
Windows-only `NetTCPIP` module, so `pwsh` on Linux does not help — the readiness
loop simply never sees the listener. The conformance drivers had bash
counterparts for exactly that reason; the harness runner did not, which left the
48 raw-frame scenarios — the thing this repository is *for* — unrunnable off
Windows. `tests/run-tests.sh` closes that, reusing what `h2spec.sh` already knew:
run the built DLL rather than `dotnet run` (whose forked child a plain kill
orphans, ports still bound), probe readiness with a bare TCP connect rather than
an HTTP request (these listeners speak HTTP/2 only), and clean up from an `EXIT`
trap.

*The CI.* Windows + a `debian:13` container, the sibling repositories' shape,
with three deviations each forced by something real: the Debian prerequisites are
installed *before* the checkout (a bare image has no git, and `submodules:
recursive` cannot fall back to a tarball); the test filter is fully qualified,
because `FullyQualifiedName~HTTP2` matches 2085 tests — the whole of Hermod —
and would have gated something other than it claimed; and the build is Debug,
because `run-tests.ps1` drives harnesses through `dotnet run --no-build`, which
resolves the default configuration.

*The finding.* The very first run paid for the whole exercise. Windows: 48/48.
Debian container: 45/48, and one of the three — `h2attack trailers no-endstream`
— failed with a stack trace byte-identical to the one WSL had produced hours
earlier. That matters because the WSL result had a ready explanation: the
repository sat on `/mnt/d` behind 9p, with Windows-hosted loopback. The container
shares none of that — different kernel, filesystem, hardware, datacentre — so the
environmental reading is **ruled out**. It is a genuine Linux/Windows difference.

What fails is not the protocol check. Trailers without END_STREAM *are* answered
with `RST_STREAM PROTOCOL_ERROR`; the harness prints its tick. What times out is
the next step, `OpenAndWait(3, "/")`, which exists to prove the connection
survived the reset — no response in 5 s, and since that one call is not wrapped,
the process aborts (exit 134). Two things narrow it: the neighbouring cases that
make the *same* follow-up after a reset (`trailers pseudo`, `rst-cancel`, the
`idle` implicit-close pair) pass in the same run, so it is this path rather than
resets in general; and 5 s on loopback is generous, which points at the stack
rather than at an impatient harness. That is an inference, not a diagnosis, and
it is the reason the Linux harness step in `ci.yml` runs `continue-on-error` —
a permanently red badge is how people learn to click past one. (It was the wrong
inference, and the `continue-on-error` is gone; see the next entry.)

The other two, `h2priority urgency-header` and `priority-update`, are a different
animal: each passes in isolation and *which* one fails varies per run. Both
assert observed frame ordering, which needs the writer to have enough queued for
the ordering to be visible. A check whose verdict moves between runs is worth
little either way, so both want revisiting alongside the first. (They were not
in fact a different animal, and "passes in isolation" was an artifact of
measuring on Windows — see the next entry.)

*The nightly.* h2spec and Autobahn are not in the push gate, and the reason is
acquisition rather than behaviour — a release binary from another repository and
a Docker Hub image, either of which can fail for reasons unrelated to a change.
`nightly.yml` runs them at 03:11 UTC, h2spec on both legs and Autobahn in its own
job on plain `ubuntu-latest` (the suite only ships usably as a Docker image, and
the `debian:13` container has no daemon). Unlike the sibling repository's
nightly, both jobs gate on their result: these drive our own server on loopback,
so 146/146 and 517/517 are exact numbers, and reporting one without failing on it
is a report nobody reads.

### Closing the Linux/Windows gap — three scenarios, three different lessons (2026-08-13)

The entry above ends with three open questions and one inference. All three are
settled now, and the inference was wrong. Worth writing down in full, because
the shape of the mistake repeated itself twice and the second instance was much
larger than the first.

*One: `h2attack trailers no-endstream` — a real server bug.* The suspicion in
the entry above ("this path rather than resets in general") pointed the right
way but at the wrong layer. Trailers without END_STREAM were rejected in
`HandleHeaders`, which throws *before* the field block reaches the HPACK
decoder. The peer, though, had already folded that block into its encoder's
dynamic table — and that table is connection-wide state, not per-stream. From
then on the two tables differed by one entry, so the stream that misbehaved was
not the one that paid: the *next* request indexed an entry we did not have and
died with `COMPRESSION_ERROR: HPACK dynamic table index 63 out of range`. The
follow-up request the harness makes to prove the connection survived was the
victim, which is why the timeout looked like a liveness problem. The check moved
into `CompleteHeaders`, after the decode. The neighbouring `trailers pseudo`
case had passed throughout for a reason that is obvious in hindsight: a
pseudo-header *has* to be decoded to be recognised, so that path always decoded
first. Pinned by `RejectedTrailers_DoNotDesyncHPACK`; the suite went 212 → 213.

*Two: the two `h2priority` scenarios — harness defects, not flakiness.* The
entry above filed them as "a check whose verdict moves between runs is worth
little", which is true and also not the finding. Measured rather than assumed,
`urgency-header` failed **19 runs in 20** on Linux — not a coin flip, a
near-certainty — and always identically: `stream 1 (u=7) = 65535 bytes, stream 3
(u=0) = 0 bytes`. The u=7 stream had drained the entire connection window before
the u=0 stream's handler had enqueued anything, so the harness announced that "a
u=7 frame was interleaved after the u=0 stream started" about a stream that had
never started.

The root cause is a category error the scenario shares with its sibling: a
scheduler can only choose among streams that are *candidates*, and a response
that has not been queued yet is not one. Both scenarios opened two streams and
inspected the resulting burst after `Task.Delay(700)`, which asserts nothing
about contention — it hopes for it. `priority-update` failed only 1 in 20, but
for a sharper reason of its own: it topped the *connection* window up before the
promoted stream's own window, in two separate frames, leaving exactly one moment
in which the just-promoted stream was the only one that could not send. The
server served the other stream, correctly, and the harness called it a
prioritization failure.

The fix removes the assumption instead of re-tuning it. Both scenarios now
advertise `SETTINGS_INITIAL_WINDOW_SIZE = 1` in the connection preface, so the
server may send exactly one byte per stream and then blocks; receiving that byte
on both streams is *positive evidence* that both handlers ran, both bodies are
queued, and both are window-blocked. Release is a single SETTINGS frame, not a
WINDOW_UPDATE per stream — RFC 9113 §6.9.2 makes a changed INITIAL_WINDOW_SIZE
adjust every open stream's window by the same delta, which the server applies
under one lock before waking the writer once, so both become sendable in the
same instant and the writer's next pick is a real choice. Per-stream
WINDOW_UPDATEs cannot express that, and the head start they leak is precisely
what broke `priority-update`. The assertions then wait for END_STREAM rather
than for a duration, and each also checks that the deferred stream still
finishes — deferring is the feature, starving is a different bug that the old
version would have passed silently.

Verified 120/120 (30 runs per scenario per platform), plus 8 concurrent
instances per scenario for three rounds, plus the full suite 3× on Windows and
4× on Linux. And verified in the other direction, which matters more: commenting
the urgency comparison out of `ComparePriority` makes both scenarios fail 6/6,
deterministically, with the perfect round-robin signature (114688 bytes = 7 ×
16384, exactly alternating). A test that cannot fail would have been the worse
outcome of the two.

*Three: why Windows had looked greener all along.* It hadn't been passing these
scenarios by luck of timing, as the note in `CLAUDE.md` claimed. It had not been
running them. `run-tests.ps1` declared its harness-argument parameter as
`$Args` — an automatic PowerShell variable — so it was **never bound**, and
every demo-driven harness was invoked with no arguments at all, i.e. its default
mode. Twelve `h2attack` labels, one scenario executed twelve times; five
`h2priority` labels, five runs of `settings`. The runner's pass/fail logic was
never wrong (it scans the whole output for ✗); *what had run* was. The tell was
visible in its own output for weeks — every line under a section printed the
same verdict text — and was read as a formatting quirk.

That is the same failure as the `FullyQualifiedName~HTTP2` filter matching 2085
tests, and it is the more expensive one: an over-broad filter runs too much and
still gates, while this ran too little and reported the number anyway. Renamed
to `$HarnessArgs`. With arguments actually passed, Windows is **48/48 for the
first time in the literal sense**, and so is Linux — including the trailers
scenario, which now passes because the server bug is fixed rather than because
it was skipped.

The Linux harness step in `ci.yml` is a real gate as of this entry;
`continue-on-error` is gone. The bash runner passes its arguments positionally
and never had the problem, which is the argument for keeping two runners rather
than one: the disagreement between them is what surfaced all three of these, and
each time the platform difference turned out to be a defect wearing a platform
difference's clothes.

### One runner per driver, in bash (2026-08-13)

Immediate follow-on from the `$Args` finding above, and the decision it forced.
Every driver here had a PowerShell/bash pair — `run-tests`, `h2spec`,
`autobahn` — on a reason that was true when written: the PowerShell versions
free and poll ports with `Get-NetTCPConnection`, which is Windows-only, so they
could never run on Linux. The bash ones were added as the Linux path.

What that reasoning missed is that the converse was never tested. Bash on
Windows was assumed not to work rather than tried, and it works: `run-tests.sh`
runs 48/48 under the Git Bash that ships with Git for Windows, and — the part
worth checking, since it is where a `kill` has to cross the MSYS/native
boundary — it starts the demo, stops it, and leaves the ports released.

So the pairs are gone and the bash ones are the runners. The argument is not
that bash is nicer. It is that two implementations of the same runner produce
two numbers that *look* like corroboration, and this repository has now paid
for that twice: the trailers bug survived because Windows "agreed", and the
`$Args` bug survived because nothing compared what the two were actually doing.
The scenario list was also duplicated verbatim in two syntaxes — still in step,
but one edit away from silently covering less on one platform.

Three platform differences were real and had to be carried across rather than
dropped:

- **Freeing a stale listener.** Neither `fuser` nor `ss` exists under Git Bash,
  and the existing `if fuser … elif ss …` would have fallen straight through
  and freed nothing — silently, which is the bad kind. `netstat` is present but
  **localized**: a German Windows prints `ABHÖREN` where an English one prints
  `LISTENING`, so keying on its state column would have worked on exactly one
  machine. The Windows branch therefore queries `Get-NetTCPConnection` through
  `powershell.exe` and kills via `taskkill //PID` (doubled slashes, or MSYS
  rewrites the argument into a path). That is a system query, the counterpart
  of `ss` — not a second runner. It lives in the new `tests/lib.sh`, shared by
  all three.
- **Docker networking, for Autobahn.** `--network host` puts the container in
  the host's network namespace, which is a Linux feature; on Docker Desktop it
  is absent or an opt-in beta, so the container would loop back to itself. The
  PowerShell runner used the default bridge plus `host.docker.internal`, and
  that knowledge moved into `autobahn.sh` as a branch. The `-v` mounts need
  `MSYS_NO_PATHCONV=1` and `cygpath -w` besides, because Git Bash treats the
  colon in `src:/config` as a path-list separator.
- **h2spec's location in CI.** The Windows step used to be pwsh specifically to
  keep `$RUNNER_TEMP`'s backslashes intact on the way to a parameter. The
  install step now appends the directory to `GITHUB_PATH` instead, so
  `h2spec.sh` finds the binary with `command -v` like any other tool and no
  path has to survive the trip. One step for both legs.

Verified before the swap, not after: `run-tests.sh` 48/48 on Windows (including
with a stale demo deliberately left bound, which is the case the new branch
exists for) and 48/48 on Linux, plus the same stale-listener check there to
confirm the refactor did not break the POSIX path. `ci.yml` and the nightly's
drift job each collapse from two steps to one, and the nightly's harness leg is
no longer Windows-only — it was restricted because Linux had three unsettled
differences, and keeping the restriction now would hide the exact case it was
meant to protect.

One honest gap: **the Windows Autobahn branch is unverified.** This machine has
no Docker Desktop, and the nightly runs Autobahn only on `ubuntu-latest`,
because the suite ships usably only as a Docker image. It is written from the
PowerShell version it replaces and marked as untested in both the script header
and `TestingAgainst_Autobahn.md` — which is strictly better than the file it
replaced, whose Windows path was equally unverified and did not say so.

### The Autobahn nightly hangs, about one night in eight (2026-08-15 → 2026-09-18, open)

*Update 2026-10-29:* the next occurrence came on 2026-10-10. It was a kernel OOM
kill after all, inside case 12.4.6; see *The Autobahn nightly was a memory kill
after all* below. The first bullet under *Hypotheses that died* draws the wrong
conclusion from a measurement that is right.

Still unexplained at the time of writing, which is why it is written down. What
follows is mostly a record of hypotheses that died, several of them mine, and
of the instrumentation each death paid for.

*The symptom.* Four of thirty-four nightlies went red on Autobahn — 2026-08-15,
08-21, 09-16, 09-18 — every one of them on an unchanged commit, with the other
thirty green. Nothing else in the workflow failed except one `against-hermod-master`
leg on 09-03, which is a job that deliberately builds against upstream *master*
and is therefore expected to wobble; its log has since been purged and it is not
investigable.

*The first hang left nothing at all,* and that turned out to be a workflow
defect rather than an Autobahn one. The step ran out its `timeout-minutes: 45`
and was cut off — and a step that overruns `timeout-minutes` is treated as a
**cancellation**, not a failure. So `if: ${{ !cancelled() }}` on the artifact
upload was false in exactly the situation where that artifact was the only
evidence there would ever be; the post-steps never ran either, and GitHub never
flushed the job log. Both upload steps are `always()` now.

The better fix was not to reach the step timeout. `tests/autobahn.sh` caps the
fuzzingclient itself at 20 minutes — the run takes about eight in CI — so a hang
becomes an ordinary non-zero exit *inside* the script, with the summary written
and the artifact uploaded. The container also gained a `--name` and explicit
teardown, because killing the `docker run` client detaches from the container
rather than stopping it.

That worked: 09-16 and 09-18 failed inside the step, and for the first time
there was a log.

*Then the log produced a wrong diagnosis — this one was mine.* Both logs ended
on `Running test case ID 12.3.3`, so the conclusion drew itself: one specific
case, reproducibly. It was written up that way. It is false. `wstest` buffers
stdout, and a **passing** full-suite run measured locally shows that exact line
sitting as the last flushed one for about four minutes while the suite runs on
through 13.3. An end at 12.3.3 means only that the process died with its buffer
filled that far. The real hang is somewhere after it — 12.4, 12.5, 13.1–13.3 —
which is precisely the region the reproduction loops had been *excluding*,
because they were built on the wrong conclusion.

`PYTHONUNBUFFERED=1` on the container fixes the reporting at the source. The
next red night names the case instead of a flush boundary.

*Hypotheses that died, with the measurements that killed them.*

- **Memory / a kernel OOM kill.** `docker run` returning 137 means the
  container's process took a SIGKILL, and the cap had demonstrably not fired
  (eight and a half minutes against a twenty-minute ceiling), so OOM was the
  obvious suspect. It is not: a full 517-case run peaks at **3.7 GiB** in the
  container against the runner's 16 GB, and our echo server contributes 68 MB
  at the end, ~200 MB at peak. Squeezing the container to a 2 GiB cgroup
  ceiling makes the run *slower* (274 s against 233 s) and it still completes,
  because Docker grants matching swap by default. Exit 137 remains unexplained;
  `docker inspect` is now run before the container is removed (hence no `--rm`
  any more) so `State.OOMKilled` will answer it outright rather than by
  inference. *It did, on 2026-10-10, and the answer was yes. The 3.7 GiB peak
  still holds, but it only rules out a run that outgrows the runner, not one
  case that runs away; see the 2026-10-29 entry.*
- **CPU pressure.** Also no. Pinning both ends to 4 CPUs, matching the runner,
  left the runtime unchanged; halving again to 2 CPUs left it unchanged a second
  time (433–524 s). The suite is latency-bound, not compute-bound, so the
  intended perturbation was not a perturbation at all.
- **"The CI box is about twice as slow."** Mine, and wrong. It compared 203–263 s
  locally against ~480 s in CI without noticing the local runs were driving 355
  cases to CI's 517. The same 517 take 497 s here. The environments match, which
  is what makes the failure to reproduce interesting rather than explicable.

*Reproduction failed.* 18 faithful full-suite runs — fresh echo server per run,
one `wstest` process driving all 517 cases in order, so both kinds of
accumulated state the real run has are present — all green. Plus 60 iterations
of case 12.3.3 alone against a single long-lived server, and 26 runs of the
355-case subset. At one night in eight, 18 clean full runs is a ~10 % outcome:
not impossible, but far enough out that the remaining difference is more likely
something about GitHub's environment that a 16-core box with 64 GB cannot
recreate — shared virtualisation, network-backed storage, noisy neighbours.

*What is in place for the next occurrence.* The cap keeps the failure inside the
step; `always()` keeps the artifact; `PYTHONUNBUFFERED` names the case;
`docker inspect` settles OOM; `ss -tnpi` shows whether bytes are stuck in both
send queues, which would make it a flow-control deadlock rather than a stall;
and the echo server's log is copied next to the report instead of being deleted
on cleanup. That last one matters more than its size suggests — the server
prints exactly one line normally, so anything else in it is a crash stack, and a
dead echo server would leave the fuzzingclient waiting forever on a case that
never answers, which is what this looks like from outside.

One thing deliberately *not* done: retrying the Autobahn job on failure. It
would make the nightly green and cost the roughly eight data points a month this
investigation now depends on.

### The pin advances, and Autobahn goes DOWN to 481/517 (2026-09-23)

The submodule pins moved to Hermod `8405935e` and Styx `67cc7495` — 163 and 67
commits. The pair matters: Hermod master needs the newer Styx or `CBORValue` is
missing and nothing builds, which a Hermod-only bump would have discovered as a
compile error rather than as a decision.

`against-hermod-master` had been green four nights running, which is the job that
exists to answer "is the pin safe to advance". It answered honestly for what it
measures — the in-process tests and the 48 harnesses, on both platforms — but it
does **not** run Autobahn or h2spec against master. The one number anybody had
reason to expect would move was the one number that watchman does not watch.

**Autobahn fell from 517/517 to 481/517, and that is the point of the bump.**

Hermod `eb7bf410` taught `WebSocketDeflate.ShouldAccept` to parse the
`Sec-WebSocket-Extensions` offer. Before it, the method returned true for any
value whose text merely contained `permessage-deflate`; the parameters were never
read. Offered

    permessage-deflate; client_no_context_takeover; server_max_window_bits=9

— the client capping the window this *server* may compress with — it answered
"accepted" and then compressed with the full 15-bit window. A peer that had sized
its inflate window to 9 bits could not have decoded those messages. RFC 7692
§7.1.2.1 requires a server that cannot satisfy an offer to decline it, and
`DeflateStream` exposes no control over `windowBits`, so 9 is not ours to
promise.

Autobahn scored that OK for years because Python's zlib inflates with a large
window regardless and never notices the difference. The 36 cases of sections 13.3
and 13.5 (18 each, counted from `index.json` rather than assumed) now report
`UNIMPLEMENTED` — Autobahn's word for "the server declined the extension" — and
the run carries zero FAILED / WRONG CODE / UNCLEAN.

So the floor in `tests/autobahn.sh` went from 517 to **481**. Lowering a floor is
the move that should always be suspicious, which is why the previous revision of
that comment block had already written the prediction down:

> The fix is on Hermod master. When the pin advances past it this run will drop
> to 481 and FAIL against this floor -- on purpose. That failure is the prompt to
> lower it to 481 deliberately, with the reason recorded, rather than having the
> number quietly slip.

It dropped to exactly 481. A floor that predicts its own next value and then
meets it is doing the job a floor is for.

**The corroboration is the part worth keeping.** The HTTP/1.1 sibling — a
separate implementation, 24 files against 6, whose
`WebSocketPerMessageDeflate.TryNegotiateAsServer` always parsed the offer and was
never wrong about this — reports 481/517 with a verdict breakdown identical to
the digit: 476 OK, 3 INFORMATIONAL, 2 NON-STRICT, 36 UNIMPLEMENTED. Two
independently written stacks converging on the same number is a stronger result
than either of them scoring 517, and it is the first time these two have been
measured against the same foreign suite at all.

That makes six for the running tally of numbers in this project that looked like
corroboration and were not: "Windows 48/48" (default modes only), "case 12.3.3"
(a stdout buffer boundary), "641 tests" (a list-count off by two), "257 checks"
(58 vs 59 by platform), and now "Autobahn 517/517" — bought by accepting an offer
we could not honor. A seventh turned up while fixing this one, in the space of a
single afternoon: the new negotiation test reported green against the *unfixed*
HTTP/3 copy, because `dotnet build` on the test project alone had not rebuilt
`Hermod.dll`. A full `dotnet build Hermod.slnx` turned it red with 16 failed
assertions, which is what a test proving something is supposed to look like.

**What the fix brought with it.** `eb7bf410` shipped with no test: its only
witness was this Autobahn score — nightly, in Docker, HTTP/2 only. The HTTP/3
copy of `WebSocketDeflate.cs` (byte-identical but for its namespace line, and
covered by no foreign suite whatsoever) carried the same bug and could not be
fixed responsibly on that basis. Hermod `8405935e` closes both halves:
`WebSocketDeflateNegotiationTests` asserts 21 offers against **both** copies plus
a direct copy-versus-copy comparison, and a derived fixture under
`Hermod.Tests.HTTP3` makes it run in the HTTP/3 repository's gate too, since both
repositories select their tests by fully-qualified name.

Verified here: 215/215 in-process tests (213 + the two new ones), 48/48 harness
runs, Autobahn 481/517 with 0 hard failures under WSL/Debian, floor met exactly.

The original hand-off TODO is fully cleared (everything above under Current
State is done + verified). What follows is a forward-looking roadmap —
**analyzed 2026-07-18, nothing here is started yet.**

## 2026-10-01 — Advance the pins: 402 tests, and the auth framework leaves HTTP/2

Hermod `8405935e` → `5ab74d7f` (151 commits), Styx `67cc7495` → `ba317094` (5).
The sibling `HTTP3ConformanceTests` moved to the same pair the same day, from
`87a561d5` — a `fix/ack-cadence` branch tip that master had since absorbed, so
both repositories now pin the same two commits again.

**Why it was safe to move.** `against-hermod-master` had been green six nights
running, and today's run tested *exactly* the pair being pinned — `5ab74d7f`
plus `ba317094`, printed in the job's own summary — on both legs. That is the
job's whole purpose, and it is worth pinning what was measured rather than
whatever master happens to be at the moment of the bump; the two are not the
same commit for long.

**What that job does not measure, so it was measured here.** The same caveat as
the previous bump: the nightly runs neither Autobahn nor h2spec against master.
Both were run locally before the push.

| | |
|---|---|
| build | 0 errors |
| in-process tests | **402/402** (was 215) |
| harness runs | **48/48** |
| Autobahn | **481/517**, 36 declined (UNIMPLEMENTED), **0 hard failures** — floor met exactly |
| h2spec | **146/146**, over `h2` *and* `h2c` |
| `tests/h2bench` | **not re-measured.** It compiles, which is the failure mode that created the referee job in the first place, but the figures under *Performance* in `CLAUDE.md` are still the 2026-08-13 ones and a moved writer loop is exactly the kind of change that could shift them |

**215 → 402 is not a counting artifact.** 22 of the 151 commits are a single
campaign on one question: what happens on a stream that has been reset. A write,
a header write, a trailer write, a body read, a tunnel's DATA, the DATA writer
loop's own failure, the frames a peer sent before it read our RST_STREAM, the
connection window a reset stream left unread, an upload reset at the DATA frame
that takes it past its `content-length`, and the end of a connection resetting
every stream still open on it. `HTTP2Connection.cs` gained 1091 lines and
`HTTP2ClientConnection.cs` 494. The tests arrived with the behaviour, which is
why the count nearly doubled while the harness count did not move.

**The structural half: `Auth/` is gone from `HTTP2/`.** The authentication
framework and its four schemes moved to Hermod's version-independent
`HTTP/Authentication/` (+ `Schemes/`), and `HTTPContentCoding` to
`HTTP/General/`. `HTTP2/` is now `Core`/`Server`/`Client`/`WebSocket` — four
concerns, not five. This is the `Core` split's premise being cashed in by
someone else: code that was direction-neutral turned out to be
*version*-neutral too, and HTTP/1 and HTTP/3 can now share it. The architecture
tables in `CLAUDE.md` and the counts in `README.md` were updated with the pin
rather than after it; this repository had already paid the compile half of the
move in `4e1c242`, a week before the pin caught up.

**An accidental stress test.** The 48 harness runs, including the two
timing-sensitive RFC 9218 priority scenarios, happened to execute while four
orphaned `python3 -c while True: pass` processes and three abandoned
`HermodTests` runs from an unrelated experiment were saturating the machine.
48/48 under that load is a stronger result than 48/48 on an idle box, and it is
direct evidence that the 2026-08-13 rewrite of those two scenarios worked: they
park both streams window-blocked and release them with a single SETTINGS frame,
so they no longer depend on the scheduler being quick. Autobahn also met its
floor under the same load. Only the h2spec run and the HTTP/3 suite had a quiet
machine.

**The HTTP/3 side was the cheap half.** Not one of the 151 commits touches
`Hermod/HTTP3` or `Hermod/QUIC` — the `fix/ack-cadence` work was already in its
old pin — so that bump is shared code only: **643/643** in-process tests (was
636) and **38/38** harness checks, Release, on Windows.

One loose end found and left alone: `HTTP1ConformanceTests` pins `531c0ed5`,
which is now 55 commits behind master itself. Its own nightly is the thing that
should vote on that.

## 2026-10-02 — Advance the Hermod pin past #70: a buffered response has a size limit now

Hermod `5ab74d7f` → `22f69747` (54 commits), the merge of Hermod PR #70. Styx
stays at `ba317094` — it has not moved.

**Why this bump, and why this commit.** #70 gave `HTTP2ClientOptions` a
`MaxResponseBodySize`, 16 MiB by default: a buffered response
(`SendRequestAsync` / `StartRequestAsync`) whose declared `content-length` or
received body exceeds it fails with `HTTP2ResponseTooLargeException`, and the
client resets the stream with `RST_STREAM CANCEL`. `tests/h2bench`'s throughput
scenario fetches a 64 MiB `/large` exactly that way, with default options, so on
the new pin it stops with

    HTTP2ResponseTooLargeException: Declared content-length 67108864 exceeds the
    16777216-byte limit of a buffered response (MaxResponseBodySize).

— observed, not predicted: the unchanged bench was run against the new pin
first. The bench now passes `MaxResponseBodySize = (bodyMiB + 16) MiB`, the same
headroom its server already gets through `MaxRequestBodySize`, so `--mib` keeps
working in both directions. `tests/h2interop` only fetches `/` and needs
nothing. The pin is the merge commit itself rather than master's tip: what
landed on top of it this morning touches HTTP/1, the HTTP/1 WebSocket server and
Modbus — nothing under `HTTP2/` — and no nightly has seen it yet.

**What the referee had not seen.** Unlike the last two bumps, no
`against-hermod-master` run has tested this pair — #70 and the five HTTP/2 PRs
merged with it (#62–#68) all landed after the last nightly. So everything was
measured here, Windows unless noted:

| | |
|---|---|
| build | 0 errors |
| in-process tests | **510/510** (was 402) |
| harness runs | **48/48** |
| h2spec | **146/146**, over `h2` *and* `h2c` |
| Autobahn | **481/517**, 36 declined (UNIMPLEMENTED), **0 hard failures** — floor met exactly (WSL/Debian) |
| `tests/h2bench` throughput | runs to completion over `h2` and `h2c` |

**402 → 510** comes with eight HTTP/2 PRs, seven of them on the client: a
stalled reader no longer holds up the other streams on its connection (#62);
one client writer loop sends request bodies and tunnel writes by RFC 9218
priority (#63); a peer's first `INITIAL_WINDOW_SIZE` moves open windows from
65 535, not from our 1 MiB (#64); `PRIORITY_UPDATE` from a server is a
connection error, and connection errors go out as GOAWAY (#65); an unread
tunnel or streamed response holds no more than its stream window (#66); the end
of a connection resets every stream on it (#67); a stream a GOAWAY leaves
unprocessed closes at once (#68); and the response limit above (#70).

**The bench's numbers were not re-baselined, deliberately.** Throughput came out
at 30–54 MiB/s over TLS and 55–86 MiB/s over h2c, against the ~260 MiB/s under
*Performance* in `CLAUDE.md`. That gap is the machine, not the pin: other
sessions' test hosts were holding the CPU at 100 %, and three interleaved
old-pin/new-pin rounds (the old pin built separately, since it cannot compile
the new option) put both pins in the same band — old 30.0–54.0 / 70.5–86.4,
new 29.7–49.3 / 55.4–79.5 MiB/s, TLS / h2c. Allocation is unchanged at ~6.0×
the payload (404 MB per 64 MiB transfer). The 2026-08-13 figures stay until a
quiet machine can replace them. #63's new writer loop did not touch the open
per-request serialization: `requestStartLock` is still held across the HEADERS
write.

## 2026-10-02 — Advance the Hermod pin past #71: a header list too large is a 431, and `contbytes` has to reach 64 KiB

Hermod `22f69747` → `65b26095` (12 commits), the merge of #71, with #72 before
it. Styx stays at `ba317094`. The four non-HTTP/2 commits in the range touch
Modbus/TLS, the HTTP/1 server's header timeout and the HTTP/1 WebSocket server —
nothing under `HTTP2/`.

**Not master's tip, and why.** Master is at `f65da5c9`, the merge of #69 on top
of this one, and that commit **deadlocks one of Hermod's own HTTP/2 tests**,
every time: `ClientConnectionEndBetweenFramesTests.AStreamedResponse_Fails_WhenTheConnectionEnds(ClientCloses,
IgnoreTheToken)`. The first full run here sat idle for half an hour; a second
with `--blame-hang` dumped after three idle minutes and named the test. The
bisection, with the fixture run on its own:

| Hermod | fixture |
|---|---|
| #69's head `ae6b0c3c` | **8/8**, ~100 ms |
| `ae6b0c3c` + `cf82dd33` (#72, no #71), merged locally | **hangs** |
| `f65da5c9` (master) | **hangs** |

So it is #69 × #72, and neither PR's CI saw the other. #72 made `CloseAsync`
wait for the read loop (`await runLoop`), so that an owned transport is closed
before `Closed` completes. #69's test passes a transport it owns itself, whose
reads ignore the cancellation token, and writes the frame that would release the
pending read only *after* `await CloseAsync()` returns. Each side waits for the
other. It is also more than a test problem: on a caller-owned transport whose
reads ignore the token — the very transport #69 was written for —
`CloseAsync` now never returns. That is Hermod's to settle. Until then the pin
stays on the commit that has #71, which this bump is about, and not #69.

**Why this bump has a harness change in it.** #71 changed what the server does
with a large header block. It now states `SETTINGS_MAX_HEADER_LIST_SIZE =
32768`, measures that limit on the *decoded* list (RFC 9113 §6.5.2), answers a
request past it with **431** on its own stream, and ends the connection with
`GOAWAY ENHANCE_YOUR_CALM` only when a block's *compressed* bytes pass twice the
limit — 65 536 — or at the 64-frame CONTINUATION cap. Before, it ended the
connection once the compressed bytes passed 8 192.

`h2attack contbytes` sent HEADERS + 40 CONTINUATIONs of 1 KiB, 41 KiB in all,
written against the old 8 KiB bound. Under #71 that is inside both bounds, and
run against #71's head it reported exactly what was predicted:

    [attack] ✗ FAIL: no GOAWAY within 5 s (flood not mitigated)

— observed, not assumed: the old scenario was run against the PR before the
change. It now sends HEADERS + 20 CONTINUATIONs of 4 KiB. The block passes
65 536 bytes at the 16th CONTINUATION, 21 frames in all, so it is the byte
bound that trips, not the frame cap — `contcount`'s empty-CONTINUATION flood
still covers that, unchanged. The new `contbytes` passes on both the old pin and
the new one.

**And one scenario more: `headerlist-431`.** It sends a request carrying a
single 40 KiB field — a decoded list past 32 768, a compressed block well under
65 536, sent as HEADERS + CONTINUATIONs of at most 16 KiB. It expects `:status
431`, then a follow-up request on stream 3 on the same connection expecting 200.
The follow-up checks two things at once: that the 431 is stream-scoped, and that
the refused block was still *decoded* — otherwise the HPACK tables would fall
out of step and the next request would die with `COMPRESSION_ERROR`, the failure
`trailers no-endstream` once hid. It fails on the old pin (GOAWAY at 8 KiB,
reported as "no response … within 5 s") and passes on the new one. The suite is
**49** runs now, and the counts in `CLAUDE.md`, `README.md`, `tests/README.md`,
`run-tests.sh` and both workflows moved with it.

**Measured here, Windows** — no `against-hermod-master` run has seen this pair
yet either:

| | |
|---|---|
| build | 0 errors |
| in-process tests | **567/567** (was 510 — the tests #71 and #72 brought with them), no hang |
| harness runs | **49/49** |
| h2spec | **146/146**, over `h2` *and* `h2c` |
| Autobahn | **not measured** — this box has no Docker. #71 does not touch the WebSocket path; the nightly will re-measure it |
| `tests/h2bench` | builds; **not run** — the machine was as loaded as for the last bump, so a figure would say nothing |

## 2026-10-02 — Advance the Hermod pin past #79: the #69 × #72 hang is settled on both sides

Hermod `65b26095` → `bd34db7c` (six merges on master's first-parent line), the
merge of #79. Styx stays at `ba317094`. This is the bump the last entry held
back: `f65da5c9` deadlocked one of Hermod's own HTTP/2 tests, and the pin waited
for Hermod to settle it.

| Merge | What |
|---|---|
| #69 `f65da5c9` | every end of the client's read loop fails what still waits on the connection, even one that comes between two frames |
| #77 `d3ee5482` | the test side of the hang: the close-between-frames test sends its frame once `CloseAsync` has cancelled the read's token, and awaits `CloseAsync` after that |
| #75 `14220d15` | the client pool closes a connection drained by a GOAWAY once its requests are done, and on disposal |
| #76 `8606f3e8` | a response whose `content-length` does not match its DATA is malformed, and refused with `RST_STREAM PROTOCOL_ERROR` |
| #74 `617aa32a` | Hermod's tests remove the CAs their TLS contexts put in the CA store (tests only) |
| #79 `bd34db7c` | the product side of the hang: on a transport the caller owns, `CloseAsync` waits for the read loop for one second at most |

**What #79 decided.** Since #72, `CloseAsync` waits for the read loop, so that
an owned transport is closed after its last read. That wait stays unbounded for
an owned transport, the only kind `HTTP2Client.ConnectAsync` makes. On a
transport the caller passed in, a read that ignores the token ends only with the
server's next bytes or when the caller closes the transport. Waiting for that
made `CloseAsync` never return when the server sent nothing, and made a caller
that disposes its stream after `CloseAsync` wait for itself. Now it waits
`ReadLoopEndTimeout` (1 s, on the options' `TimeProvider`) and returns. The
connection still fails every waiter when that read does return (#69), and
`Closed` completes only then.

**Nothing here moved for the harnesses.** Every product change in the range is
in `HTTP2/Client/` (`HTTP2ClientConnection`, `HTTP2ClientPool`) plus Hermod's
HTTP/2 README. The server the harnesses and h2spec drive is untouched. The
in-process count grows by the tests the six merges brought.

**Measured here, Windows:**

| | |
|---|---|
| build | 0 errors |
| in-process tests | **619/619** (was 567), no hang |
| harness runs | **49/49** |
| h2spec | **146/146**, over `h2` *and* `h2c` |
| Autobahn | **not measured** — no Docker on this box, and nothing in the range touches the WebSocket path |
| `tests/h2bench` | builds; **not run** — the machine is shared with other sessions' test runs |

## 2026-10-03 — The throughput ceiling is gone, and it was never the lock

Hermod `bd34db7c` → `22768a4a`, Styx unchanged at `ba317094`. Verified at the new
pin: build 0 errors, **622/622** in-process tests (was 619), **49/49** harness
runs, **h2spec 146/146** over `h2` *and* `h2c`, **Autobahn 481/517** with 36
declined and 0 hard failures — floor met exactly. Autobahn is the one the
previous two bumps deferred for want of Docker, and it was worth closing even
though its exposure was narrow: since it was last measured at `22f69747` the
WebSocket files and *both* tunnel files were untouched, and only `HTTP2Stream`
(+25) and `HTTP2Connection` (+140) sat underneath it.

The substance of this entry is the benchmark.

### What the ceiling was

`CLAUDE.md` had recorded, since 2026-08-13, a per-connection throughput ceiling
of ~6 100 / ~9 700 / ~5 900 req/s at 1 / 8 / 64 concurrent — the *sag* at 64
being its signature — and attributed it to `requestStartLock` being held across
the HEADERS write. It is real and still reproducible: checked out at the pin of
that era, `efe3b4b` / Hermod `69497656` / Styx `e961709d`, the same bench on this
machine gives **6 202 / 7 710 / 5 166 req/s** and a send path of **20.6 ms** p50
at 64 concurrent. At the current pin the same run gives **7 518 / 16 343 /
16 039** and **0.037 ms**.

### The measurement error that nearly hid it, and then nearly faked it

The first attempt compared `h2bench -- probe` at the new pin against the *full
default run* figure in `CLAUDE.md`. Probe-only at the **old** pin reports
**0.204 ms** at 64 concurrent, not 20.6 ms — the bottleneck appears only when
`requests`, `throughput` and `upload` have already run on that connection. So
the first "the bottleneck is gone" was comparing two different protocols and
said nothing at all.

It was caught only because the old pin was measured too, and failed to reproduce
its own documented number. That is the whole value of re-measuring the baseline
rather than trusting it: a disagreement with the past is either a finding or a
broken instrument, and there is no way to tell which without checking both ends
the same way.

### Bisected to one commit

Predicate: h2bench's `requests` scenario, which runs first and therefore starts
from the same fresh-connection state either way, with the sag at 64 concurrent
as the signal. Broken side 1 573 – 4 373 req/s, fixed side 12 933 – 16 039 — no
overlap, so a threshold of 10 000 is safe. 151 commits, seven steps:

**`38c7a2a7` (2026-09-29) — "HTTP/2 client: an upload answered before its end
keeps its stream slot and gets its window, and the next request waits for the
slot."**

Two obstacles were worth the detour. The auth framework moved out of `HTTP2/` in
this range, so the current `Demo` cannot compile against the older half; but
`h2bench` references nothing that moved, and the superproject tree at `2a1a4d5`
has no use of `MaxResponseBodySize` either, so that one tree builds across the
whole range. Styx `ba317094` builds against both ends, so it could stay fixed.

### The old diagnosis named the right lock and the wrong cost

`requestStartLock` exists at every revision in the range — 8, then 9, then 10
occurrences — and still guards the encode and the write. Nothing about it
changed. What changed is three lines away:

```
await requestStartLock.WaitAsync(linked.Token);     // 1212
try {
    await WaitForStreamSlotAsync(linked.Token);     // 1219   <- inside the lock
```

The slot gate counted **exchanges**, which the client drops at the response's
END_STREAM, while `HTTP2StreamManager.CreateLocalStream` counts **streams**, open
or half-closed. The gate was also not woken wherever a stream could close. A
request that took the lock and then waited on that gate held the lock while
waiting, so one slow slot-wait serialized every other request start — and
because "onto the wire" spans the gate wait *and* the lock, the original
bisection read the cost as the lock's.

`38c7a2a7` makes the gate, `ActiveStreamCount` and `AvailableStreamSlots` count
what `CreateLocalStream` counts, routes a stream's WINDOW_UPDATE through the
stream manager, and wakes the gate in `CloseLocalIfOpen`, in `ResetAfterResponse`
and once a rejected CONNECT's stream has ended. The wait became short; the lock
stopped mattering. The parked fix in `CLAUDE.md` — shrink the lock, which cannot
be done because the HPACK dynamic table is stateful — was therefore aimed at the
wrong target the whole time. That note was right that the lock cannot shrink. It
simply did not need to.

### What is open instead: the tail

The median and the throughput improved enormously and the far tail got worse. At
64 concurrent, waiting-for-the-response p99 went from **0.200 ms** at `69497656`
to **117.7 ms**, and `requests` max from 73.8 ms to 1 246 ms. The reading that
fits is that the send path no longer serializes, so 64 requests now arrive at the
server together and the queueing surfaces there instead — a hypothesis, measured
on a box another session held at 15–36 %, neither bisected nor confirmed quiet.

*Update 2026-10-30:* not queueing at the server. It was two defects in the
DATA writer loop, starvation by dictionary order and a lost wakeup, fixed by
Hermod#189. See the entry of that date.

### The re-baseline, and why it is a range

Five full default runs, median and range, in `CLAUDE.md`. The spread is wide
(4 380 – 7 743 req/s at 1 concurrent) and it is the load, not the stack: GET
throughput *peaked* at 263.4 MiB/s, which is the ~260 MiB/s the 2026-08-13 note
recorded, so nothing regressed. A sixth run died with
`IOException: Connection closed by peer` in its first scenario, seconds after the
harness suite, h2spec and Autobahn had each been up and down on those ports —
the stale-listener hazard `tests/lib.sh` has `free_ports` for. It is excluded and
said so rather than quietly dropped.
*(2026-10-30: more likely the lost wakeup fixed by Hermod#189. See the
correction at the end of that date's entry.)*

## 2026-10-29 — Alt-Svc and the digest fields leave `HTTP2/`, and get stricter on the way

Hermod `311cda6f` → `32e34504` (10 commits), Styx `1262aa28` → `f494c8cd` (2).
Verified at the new pin: build 0 errors, **660/660** in-process tests, **49/49**
harness runs, **h2spec 146/146** over `h2` *and* `h2c`. Autobahn not re-run:
`Hermod/HTTP2/WebSocket` and both tunnel files are untouched in the range.

Two of the ten commits reach this stack. Hermod#161 and #164 moved
`HTTPAlternativeService` (RFC 7838) and `HTTPDigest` / `HTTPDigestVerification` /
`HTTPDigestMismatchException` (RFC 9530) from `HTTP2/Core/` into the
version-independent `Hermod/HTTP/`, so the HTTP/1.x stack can send and read the
same fields. They are a namespace move for the code here (`…Hermod.HTTP2` →
`…Hermod.HTTP`), but **not a pure move**, and the behaviour changes apply to
HTTP/2 too:

- **Digest fields are parsed strictly as RFC 9651 structured fields.** A field
  with one unparseable member is now ignored *whole*: `md5=:junk!:, sha-256=:…:`
  used to verify against its valid second half, and now verifies against
  nothing. An upper-case key is not a key; a `Want-…` weight outside 0–10, or a
  bare key, voids the preference instead of being clamped or read as 1.
  `DigestFieldTests` changed with it: the old "the good member survives"
  assertion became "the field is empty".
- **`Alt-Svc`:** `clear` beside alternatives now clears all of them (RFC 7838
  §3), `clear` matches case-insensitively, and an ALPN id outside the token
  alphabet is percent-encoded when written.

Because the Alt-Svc parser changed and only one harness feeds it real-world
input, `tests/h2interop` ran too: **7/8**, with Alt-Svc read as before from
Google (`h3,h3-29`), Cloudflare (`h3`), LiteSpeed (`h3,h3-29`) and Caddy (`h3`).
The eighth, `www.haproxy.org`, refused the TCP connection, and refused curl the
same way, so that one is about the target and says nothing about the stack.

`CLAUDE.md`'s Core table listed both files as living in `HTTP2/Core/`. They now
sit in a small table of their own, *moved out of `HTTP2/`*, together with the
authentication framework that left on 2026-10-01.

## 2026-10-29 — The Autobahn nightly was a memory kill after all, inside one case

*The Autobahn nightly hangs, about one night in eight* (above) ended on the
instrumentation that was waiting "for the next occurrence". The next occurrence
came on **2026-10-10** (the nightly at `62b0213`). It was not written
down until now. The instrumentation reported four things:

- **`container state: exit=137 oom-killed=true`.** The kernel's OOM killer. That
  is the first hypothesis the earlier section filed under *died*. The
  measurement behind that verdict still stands: a whole 517-case run peaks at
  3.7 GiB, far below the runner's 16 GB. But it only ruled out "the suite needs
  more memory than the runner has". It did not rule out "memory runs away inside
  one case", and that is what the timestamps below show.
- **The echo server was still alive**, and `echo-server.log` holds only its
  startup banner. Nothing on our side crashed.
- **`ss` printed only its header line**, i.e. no sockets on :9010 at all. That
  is what to expect *after* the container has died, because its connections
  died with it. The probe was built for a hang, and a kill leaves it nothing to
  see. The script's `(no sockets on this port)` fallback did not fire either,
  because the header alone counts as output.
- **`PYTHONUNBUFFERED` named the case: 12.4.6.** That is after 12.3.3 and inside
  the 12.4–13.3 region the earlier section predicted. None of the reproduction
  loops covered it.

**The timestamps show more than those four lines.** GitHub stamps every line of
the job log, and with unbuffered output each `Running test case ID` line is
stamped when the case starts. Up to 12.4.5 the night ran at the pace of an
ordinary fast green one: 12.5 s from 1.1.1 to 12.1.1 (12.4 s on 2026-10-12),
and 0.4–0.5 s for each of 12.4.1–12.4.5. Then **12.4.6 had run for 8.5 s when
the kill came.** Three green nights on the same commit with the same image digest
(`519915fb…`) finish 12.4.6 in 0.7, 0.4 and 0.7 s. So the run did not slowly
outgrow the machine. Memory use was normal through 12.4.5, and within seconds
of 12.4.6 starting the runner was out of memory. The container runs without
`--memory`, so its cgroup has no limit of its own. Its process could only be
OOM-killed because the runner as a whole ran out.

**Which process took the memory is still open.** `OOMKilled` names the victim,
not the consumer. The kernel picks its victim by a score: resident memory,
adjusted by each process's `oom_score_adj`. A container process being chosen is
therefore only weak evidence that it was the largest. Nobody has checked how a
hosted runner sets that adjustment for a step's processes, and our echo server
is one of them. The candidates:

- **`wstest` itself.**
- **Our echo server.** Section 12 is permessage-deflate, and an unbounded
  inflate would look exactly like this. Its obvious form is excluded:
  `WebSocketConnection` stops an inflated message at `MaxMessageSize`. That
  held at that night's pin (`d2d608d2`) as it does now. The default is 64 MiB,
  `tests/autobahn-server` keeps the default, and Autobahn opens one connection
  per case. A leak outside the message path is not excluded.

**The rate has dropped, and it is not clear why.** Since the instrumentation
went in, the nightly ran **43 times (2026-09-19 → 10-28)**, and this is the only
Autobahn failure among them. Before that it was 4 of 34. At one in eight, a
result of one failure or none in 43 runs has a probability of about 2 %, so the
rate very probably did change. But the pin moved twice in between. Since
2026-09-23 the server declines 36 permessage-deflate offers it cannot satisfy,
and on 2026-10-04 the WebSocket framing was reworked. Nothing ties the drop to
either change. Nor can it be shown that the four earlier failures had this same
cause. 2026-09-18 ended in the same exit 137, which is consistent with it; the
earlier failures left no state to inspect.

**Either of two things would settle it:**

- **The kernel's own report, captured since 2026-10-29.** On an OOM kill the
  kernel logs every task's resident memory and `oom_score_adj`.
  `tests/autobahn.sh` now reads that on every failure path, through
  `kernel_log`, `kernel_oom_last` and `kernel_oom_summary` in `tests/lib.sh`.
  It prints the trigger, the constraint, the victim and the five largest tasks,
  and writes the whole report to `kernel-oom.log` beside the Autobahn report,
  so the artifact carries it. If the constraint reads `CONSTRAINT_NONE`, the
  runner as a whole ran out, and the task table then lists every process on
  the machine, the echo server included. The failure path does not stop at
  `OOMKilled=true`: had the kernel picked the echo server, the container's
  state would read false, and the report would be the only record of the kill.
  A report already in the log before the run is recognised by its timestamped
  first line and not attributed to this run.

  Every run, green or not, now starts by saying whether the kernel log is
  readable. Where `dmesg` is restricted to root, `sudo -n` reads it, with `-n`
  because a sudo that has no tty to ask on hangs. So the first green night
  after this change shows whether the capture works, rather than the next
  killed night finding out.

  Verified in WSL (kernel 6.18) by running the unmodified script with a
  `docker` shim on `PATH`, in two runs:

  - A real kill. The shim swapped the fuzzingclient for a process holding
    `mlock`ed memory, which cannot be swapped out, under a 128 MiB limit.
    Result: exit 137, `oom-killed=true`, the summary agreeing with the kernel's
    own figures, and `kernel-oom.log` written.
  - A run that swapped instead of dying and hit the cap. It reported "no OOM
    report since the run started", although an earlier test's report was
    still in the log. That is the case the before/after comparison exists for.

  Not verified: the `sudo -n` path on `ubuntu-latest`, until the next nightly.
- **The right reproduction target, at last.** The earlier loops ran 12.3.3,
  which was a flush boundary and not the failing case. The obvious next attempt
  is 12.4.6 and its neighbours, looped against one long-lived echo server with
  the memory of both processes sampled. *Update, the same day:* run 200 times
  with `tools/autobahn-repro.sh`, all clean, and the nightly's order once. See
  "12.4.6 looped 200 times" below.

The earlier section's bullet keeps its text and gains a pointer to this entry,
because the measurement it reports is right and only its conclusion was wrong.
The run's artifact (`autobahn-report`) is kept until 2027-01-08.

## 2026-10-29 — `HTTPAuthority` leaves `HTTP2/` too, because HTTP/1.1 answers 421 now

Hermod `14c9701c` → `5b5b2395` (five commits, two of them merges). Styx is unchanged at
`f494c8cd`. Verified at the new pin: build 0 errors, **660/660** in-process tests,
**49/49** harness runs, **h2spec 146/146** over `h2` *and* `h2c`. Autobahn and
`h2interop` were not re-run, because the range touches neither WebSocket nor
the client.

The one commit that reaches this stack is Hermod#167. It moves
`HTTPAuthority` (which origins a connection is authoritative for: the RFC 6125
name matching and the certificate- / Origin-Set-derived predicates behind
**421 Misdirected Request**) from `HTTP2/Core/` into the version-independent
`Hermod/HTTP/`. The question was never HTTP/2's alone. RFC 9110 §7.4 has an
origin server reject a request for an `https` resource unless the connection's
certificate is valid for that origin, whatever the version. Coalescing just
made it urgent here first. The HTTP/1.1 server now asks the same predicate of
`Host`, through `AHTTPServer.IsAuthorityServed`.

For HTTP/2 this is a pure move: the namespace changes, a doc comment is added,
and `HTTP2Server.cs` gains one `using`. `HermodTests/HTTP2` is untouched, which
is why the count stays at 660. The new `MisdirectedRequestTests` live under
`HermodTests/HTTP/`. Nothing in this repository outside `libs/` names the type
in code. Only `CLAUDE.md`'s Core table listed it, and the row now sits in the
*moved out of `HTTP2/`* table with the other three.

The rest of the range is SSH (Hermod#168) and a fix to the PKI tests'
certificates.

## 2026-10-29 — The harnesses aimed at nothing: what still passed, and why

The question was the one the HTTP/1.1 sibling asked of its curl matrix on
2026-10-02: point the suite at something that is not our stack, and see what
stays green. A green check that cannot go red measures nothing, and running it
again only reproduces the same vacuum.

**Method.** The scenario list was not copied. The audit driver is
`tests/run-tests.sh` itself with only the demo start removed, so every label
ran exactly the arguments it runs in CI. The targets were the real demo as a
positive control, a dead port, and a scratch fake server (not in the repo)
that plays six wrong servers:

| Target | Before | After |
|---|---|---|
| the real demo (positive control) | 49/49 | 49/49 |
| nothing listening | 0 | 0 |
| accepts TCP, closes at once | 0 | 0 |
| completes TLS (ALPN `h2`), then never writes | 0 | 0 |
| answers every request with RST_STREAM PROTOCOL_ERROR | 0 | 0 |
| naive: SETTINGS/PING ACKs, `:status 200` to everything, rejects nothing | 6 | 6 |
| GOAWAY ENHANCE_YOUR_CALM to every client, at once | **5** | 0 |
| GOAWAY PROTOCOL_ERROR to every client, at once | **1** | 0 |

All of it ran in WSL inside a private network namespace (`unshare --net`).
That was not the first plan. The first full pass was **invalid**: partway
through, the HTTP/1.1 sibling's demo came up on 8443 inside WSL (another
session's run), 38 of 49 harness runs reached it and failed with "tlsv1 alert
no application protocol", and the fake could no longer bind for the later
targets. Every target came out at 0/49, and every one of those 0s was for the
wrong reason. The rerun therefore had its own loopback, and the fake logged
every connection it accepted, so each row above has a check against having
measured someone else (50–53 connections per target, no foreign ALPN error).

**What was found, and fixed:**

- **Six attack modes passed against a server that rejects everyone.** The
  four floods (`contcount`, `contbytes`, `ping`, `settings`), `rapidreset` and
  `idle even-stream` are judged by the GOAWAY that ends them, and a GOAWAY
  alone cannot tell "mitigated the attack" from "throws every client out". Each
  now first sends an ordinary request on stream 1, which must get `:status 200`,
  and attacks from stream 3 on. Against the two GOAWAY fakes all six now fail
  at that baseline. The one completed stream does not save the rapid-reset
  attacker, because the ratio is checked from the 20th stream on, at 19 resets
  in 20.
- **A misspelled mode was a green run.** `h2connect` and `h2priority` answered
  an unknown mode with an unmarked "unknown mode" line and exit 0, which the
  runner scored as a pass. `h2attack` fell into its generic GOAWAY wait and
  failed only by accident. All three now print `✗ FAIL: unknown mode` and exit
  2. The runner closes the same hole from its side: a `nocross` run must also
  have printed at least one `✓`, which all 48 of them do today. Three
  misspelled modes through the fixed runner: 0/3.
- **`tests/h2spec.sh --spec <typo>` reported "all conformance tests passed".**
  h2spec prints "No matched tests found." and exits 0, and the script trusted
  the exit status. It now also requires h2spec's own summary line: tests ran,
  every one passed (a skip is not a pass), and a full run reports at least
  `min_tests=146`. Verified: a full run passes 146/146 over `h2` and `h2c`,
  `--spec http2/6.5` passes 10/10, and `--spec nosuchsection` exits 1.

**`free_ports` killed somebody else's demo, where it worked at all.** This
came out of the invalid pass rather than the audit proper. The HTTP/1.1 and
HTTP/2 demos share 8443 and 8080, and `free_ports` killed whatever listened
there, so running one repo's suite ended the other session's run. Starting
beside a foreign listener instead would have measured its server. It now stops
only a process whose command line names `HTTP2.Demo` or `autobahn-server`. Any
other listener is named and left alone, and `run-tests.sh`, `h2spec.sh` and
`autobahn.sh` refuse to start (cleanup ignores it). Rewriting it turned up
that the old version was a no-op in two places:

- **The CI container.** `debian:13` installs neither `fuser` nor `ss`, so the
  Linux branch found nothing there. It now reads `/proc/net/tcp{,6}` and
  `/proc/<pid>/fd` directly. Another user's listener comes back as pid `?`,
  which counts as foreign.
- **This Windows box.** On Windows 11 10.0.26300, `Get-NetTCPConnection`
  reports a .NET `TcpListener` with State 0 rather than Listen, so
  `-State Listen` matched nothing. A listener is now the socket with no remote
  end (`RemotePort` 0). Whether `windows-latest` reports State correctly was
  not checked, and with the new filter it does not matter.

Verified on both platforms with the fake as the foreign listener and a copy of
it renamed `HTTP2.Demo.dll` as ours: the foreign one is reported and survives,
ours is stopped. On Linux this was checked as root and as a user who cannot see
root's fds. Against the foreign listener, both `run-tests.sh` and `h2spec.sh`
stopped before starting the demo. `run-tests.sh` on Windows: 49/49.

**What held.** The dead, closing, mute and reject-all targets got nothing.
`h2semantics` is self-verifying and strict. The six checks that pass against
the naive server are all cases where doing nothing special *is* the correct
answer: valid `TE: trailers`, valid trailers, a WINDOW_UPDATE on an implicitly
closed stream (RFC 9113 §6.9 says ignore it), a PRIORITY_UPDATE for an unopened
stream, an out-of-range urgency, and a liveness check after RST_STREAM on a
tunnel. They guard the other direction, and against the reject-all and GOAWAY
fakes none of them passes. `h2connect cancel` is the weakest of them: it
proves the connection survives, not that the tunnel was torn down.
`autobahn.sh` holds by its floor and its hard-fail buckets.

**Not changed here:** `h2interop` passes when one of eight foreign servers
answers. That rule is deliberate, and the data its own comment asks for before
tightening it is now in hand. That is the next entry.

## 2026-10-29 — `h2interop` goes red at the third unreachable peer, not the eighth

`tests/h2interop` drives our client against eight foreign servers over the
public internet, and until now exited non-zero only when *every* one failed.
That rule was deliberate. Other people's servers refuse datacentre IPs, go
down and reroute, and a nightly that goes red for that trains people to click
past it. But it also meant only "the runner has no network" could turn the
job red: a client regression that broke seven of eight peers was a green
night. That is the same shape the dead-target audit (previous entry) found
elsewhere.

The program's own comment named what tightening needed: a baseline of how
many targets answer a hosted runner on a normal night. The nightly job logs
have it. Over **78 nightlies, 2026-08-13 to 2026-10-29, 77 reached all eight
and one reached seven** (2026-09-27, `www.cloudflare.com`).

The rule is now **up to two may fail, and at least one must answer**:
`minReachable = max(1, targets − 2)`. That is 6 of 8 for the full matrix, and
the same two-failure allowance for a subset. It would have turned none of the
78 nights red, and a regression that breaks three peers no longer passes. The
program prints its verdict ("Verdict: 8 reached, at least 6 required ->
PASS") under the matrix.

Verified with the real binary. A full run from here: 8/8, PASS. In WSL, a
private mount namespace sent chosen targets to a dead loopback port through
its own `/etc/hosts`: two blocked gave 6 reached, PASS; three blocked gave 5,
FAIL. With no network at all (`unshare --net`): 0, FAIL. The comments in
`nightly.yml` and `INTEROP.md` now say the same.

## 2026-10-29 — `autobahn.sh` on Windows, driven without Docker Desktop: it would have ended with no verdict

The Windows branch of `tests/autobahn.sh` (Git Bash + Docker Desktop) had been
"written but unverified" since the PowerShell twins went. This machine has no
Docker Desktop. So the branch was driven under Git Bash with a stand-in for
`docker`, placed first on `PATH`. The stand-in records the arguments docker
would have received and checks from the host whatever can be checked there.
Then it either writes a report shaped like a real 481/517 night, or exits 137
to drive the failure path.

**What held, all the way to the container:**

- `free_ports` on :9010, through `Get-NetTCPConnection`.
- The echo server under Windows: it answers a WebSocket upgrade on
  `127.0.0.1:9010` with 101.
- The mounts docker is handed: `D:\Coding\…\tests\autobahn\reports:/config` and
  `…:/reports`. MSYS does not mangle them, so `MSYS_NO_PATHCONV=1` and
  `cygpath -w` do their job.
- `ws://host.docker.internal:9010` in the generated config.
- The 137 path. It reports "killed (SIGKILL, exit 137)", the echo server as
  still alive, and the container state, then "No Autobahn report" and exit 1.
  On Windows it says "Kernel log not readable here", as intended.

**What did not hold was the very last step.** The script counted the report
with `python3`. On this machine `python3` is the App Installer's Store stub:
it prints "Python was not found …" (here in German) on stderr, exits 49, and
writes nothing to stdout. So `read … < <(python3 …)` saw end-of-file, and
`set -e` ended the script with exit 1. After an eight-minute suite, the only
output would have been the stub's message: no count, no verdict. This is the
normal state of a Windows machine, not a quirk of this one. A python.org
install, which this machine has (`python`, 3.14), provides `python` and `py`,
and never `python3`.

**The fix.** The script now finds Python before the run. It runs each of
`python3`, `python` and `py -3` with a 3.6+ check (the counting uses f-strings)
and exits 127 at once if none works. The count's output also passes through
`tr -d '\r'`: a Windows Python ends its lines with CRLF, and the last field
`read` takes would otherwise carry the CR.

Re-driven after the fix:

- The green stand-in gives "481/517 passing, 36 declined, 0 hard failures" and
  exit 0, with no stray CR.
- The 137 stand-in takes the failure path as before.
- A `PATH` holding only the stub exits 127 with "No working Python 3.6+ found",
  before docker is ever called.

**Still unverified is Docker Desktop itself:** whether its container reaches an
echo server that binds the host's `127.0.0.1` through `host.docker.internal`. A
stand-in cannot answer that; only an installed Docker Desktop can.

Two smaller fixes went into the same files:

- **`ss` with nothing to show.** It prints its header even when no socket
  matches, so the `(no sockets on this port)` fallback never fired; on
  2026-10-10 the header was the whole output. A header alone now counts as
  empty. Checked in WSL: an unused port gives the fallback, and a port with an
  established connection gives the socket and its `-i` line.
- **Stale descriptions.** The walkthrough still said the script exits 0 "iff
  every case passed", and that report parsing "prefers jq, then python3, then
  a grep heuristic". The nightly's comment said jq was used. None of that has
  been true since the floor of 2026-09-23 and the switch to counting in Python
  only. All three now say what the script does.

## 2026-10-29 — 12.4.6 looped 200 times: no runaway, and wstest's 3 GiB is section 12.1

The OOM entry above ended with an untried next step. The idea was to loop
12.4.6 and its neighbours against one long-lived echo server, with the memory
of both processes sampled, since the kill named only its victim. That step now
has a tool, **`tools/autobahn-repro.sh`** (Linux and WSL; it reads `/proc`):

- One fuzzingclient container per iteration, `--network host` as in the
  nightly, always against the same echo server. A leak on our side therefore
  accumulates the way it would over a full run.
- A sampler records the resident memory of both processes and `MemAvailable`
  every 50 ms.
- A watchdog freezes either process at `--limit-mib` (`SIGSTOP`) and saves its
  `/proc` status and `smaps_rollup` before killing it. That names the consumer
  without taking the machine down, which an OOM kill would. It matters in a
  WSL VM other sessions share, and Docker's `--memory` is no substitute there:
  the WSL kernel has no swap accounting, so a limited container swaps rather
  than dies.

All runs below were at Hermod `fc17a49f`, in WSL (Debian, 64 GiB, 16 cores),
image digest `519915fb…` (the nightly's).

**The nightly's order, once.** This was meant to stop at 12.4.6, but it ran on
to 12.4.18. wstest takes `*` only as a trailing wildcard, so `12.4.1?`
excluded nothing. The tool's usage text now says so. 370 cases, all passing.
wstest's resident memory, by section:

| | wstest | echo server |
|---|---|---|
| sections 1–7 | 106 → 117 MiB | ~48–66 MiB |
| section 9 (limits) | 121 → 271 MiB | peaks at **236 MiB**, in 9.2.5 |
| 12.1 (JSON payload) | 271 → **3 017 MiB** | ~66–80 MiB |
| 12.2–12.3 | 3 017 → 3 182 MiB | ~66 MiB |
| at the start of 12.4.6 | 3 188 MiB | 74 MiB |
| peak during 12.4.6 | 3 192 MiB | 74 MiB |

Almost all of wstest's memory is taken in section 12.1, and it then barely
moves. That fits the 3.7 GiB once recorded for a whole run (12.5 and 13 add
the rest). So at 12.4.6 the runner, with 16 GB, still had around 12 GB
spare. **Gradual accumulation does not explain the kill.** To be killed there,
something had to take about 12 GB within the 8.5 s that 12.4.6 had run.

**12.4.5 then 12.4.6, 200 times**, the pair in the order of the night it died,
against one echo server for all 200:

| | min | median | max |
|---|---|---|---|
| 12.4.6 duration | 1 023 ms | 1 343 ms | 4 791 ms |
| wstest peak | 330 MiB | 337 MiB | 358 MiB |
| echo server peak | 60 MiB | 64 MiB | 65 MiB |

**200 of 200 clean:** every case passed, every exit was 0, and the watchdog
never fired. The echo server went from 60 MiB in the first iteration to 65
MiB in the last, over 400 cases. That is settling, not a leak worth the name.

**What that rules out, and what it does not.** The nightly lost 1 run in 43
after the instrumentation went in. If one execution of 12.4.6 here carried the
same risk, 200 clean runs would have had a chance of (42/43)^200 ≈ **0.9 %**,
and still under 10 % at half that rate. So locally 12.4.6 does not run away at
anything like the nightly's rate. Three things limit how far that carries:

- **Speed.** Locally the case takes 1–5 s, against 0.4–0.7 s on a hosted
  runner. A trigger that depends on timing may simply not occur here.
- **State.** In the loop each iteration gets a fresh wstest process. Only the
  single nightly-order run gave 12.4.6 the 3 GiB process it meets in CI.
- **The runner.** What else held memory on the hosted runner that night is
  unknown.

**The question stays open.** It is now narrower: not "the suite outgrows the
machine", and not "12.4.6 itself runs away". The kernel report that
`tests/autobahn.sh` captures since this morning remains what will settle it,
on the next night that dies. The tool is there for when that report names a
consumer and a case worth repeating.

Two lessons from building the tool, now recorded in its header:

- **Under WSL, reading a file on `/mnt/d` while another process appends to it
  fails intermittently** with "No data available". The first 200-iteration
  attempt died at iteration 7 for that reason. The tool now takes `--out` for
  a Linux path and retries the read.
- **A bare `*` on the `wsl.exe` command line is globbed** against the Windows
  working directory before the script sees it. Arguments with wildcards
  belong inside the script file.

## 2026-10-30 — The response tail was the writer loop: old streams starved by dictionary order, and a wakeup could be lost

Hermod `4f116936` → `531fda5b`, Styx unchanged at `f494c8cd`. The range is
Hermod#189, the subject of this entry, and two DNS merges (#186, #190) that
touch nothing under `HTTP2/`.

| | |
|---|---|
| build | 0 errors |
| in-process tests | **665/665** (was 660, plus the five tests #189 brings) |
| harness runs | **49/49**, the `h2priority` urgency and PRIORITY_UPDATE scenarios among them |
| h2spec | **146/146**, over `h2` *and* `h2c` |
| Autobahn | **not measured**: #189 touches neither the WebSocket nor the tunnel path, and the nightly re-measures it |
| `tests/h2bench` | **re-baselined** on a quiet machine, below |

### What was open

The 2026-10-03 entry closed with the tail. At 64 concurrent requests on one
connection, waiting for the response had a p99 of **117.7 ms**, and the slowest
request took **1 246 ms**. The reading offered there was queueing at the
server: the send path no longer serialized, so 64 requests arrived together.
That reading was wrong about the mechanism. The connection was not overloaded.
One stream at a time was passed over while the connection stayed busy.

### What it was not

- **Nagle.** Both ends set `NoDelay` (`HTTP2Server.cs`, `HTTP2Client.cs`).
- **Thread pool or GC.** A dedicated thread sampled the pool's thread count and
  queued work items, the total GC pause, and the gaps in its own wake-ups. It
  found no stall anywhere near the size of the tail.
- **The machine.** .NET's `HttpClient` sent 64 concurrent requests to our server
  and to Kestrel in the same round. The p99 was **105–167 ms** against ours and
  **5–11 ms** against Kestrel. The load was the same for both servers, and only
  ours had the tail.

### What it was

A stage trace (temporary hooks, not committed) caught one response that was
queued for the DATA writer at 0.7 ms and taken at **210.8 ms**. Meanwhile the
connection's I/O never paused for longer than 2.3 ms. The writer was busy the
whole time; it just kept choosing other streams.

**1. Starvation, in `HTTP2SendOrder.Compare`.** Streams of one urgency are
ordered by `LastServedSequence`. A stream that has never been served still has
the initial -1. A small response is a single chunk, so on a busy connection every
pending stream ties. The tie went to whichever candidate `PickNext` saw first,
which is the order of the stream manager's `Dictionary`.

A `Dictionary` refills the slots of removed entries first. Once closed streams
had been pruned, each new stream was enumerated ahead of the older ones still
waiting, and that held on every pick. The oldest response waited for as long as
new ones kept arriving.

Never-served streams now go by stream ID, lowest first. That is the order the
client asked in, and RFC 9218, Section 10 says non-incremental responses of one
urgency SHOULD be served in it. Among streams that have been served,
least-recently-served-first is unchanged.

**2. A lost wakeup, in both `DataWriterLoopAsync`.** The loop scanned the
streams, then took the wakeup task under the flow-control lock. Suppose a stream
opened, queued its DATA and signalled between the scan and that lock. Its
signal completed the old wakeup, and `SignalWriterWakeup` armed a fresh one. The
loop took the fresh one, but the new stream was not among the candidates it had
scanned. The loop then slept with that DATA queued until something unrelated
woke it.

With one request at a time nothing does, and the connection sat until the
120 s idle timeout closed it. The bench then ended with `IOException:
Connection closed by peer`, in **7 of 44** runs at the old pin. The loop now
takes the wakeup before the scan.

This race was found first. Fixing it alone left the tail exactly where it was,
but it accounted for a different symptom, the hangs. The same loop moves the
server's response bodies and the client's request bodies, so both roles got
both fixes.

The new tests in Hermod are red without the fixes (3 of 5) and green with them:

- `SendOrderTests` (4 tests):
  - Never-served streams go in stream ID order.
  - After a prune, the stream manager offers a new stream ahead of an older
    one. The test asserts that precondition, then that the older stream is
    still served first.
  - Served streams wait behind never-served ones.
  - Urgency still comes first.
- `ServerWriterWakeupTests` (1 test). It holds the writer loop at the flow
  lock right after a DATA write, and queues another stream's DATA under that
  lock. Unfixed, that DATA never goes out.

The client's loop is covered by reasoning, not by a test of its own.

### Measured before the merge

h2bench, 64 concurrent requests on one connection. Five rounds, alternating
the unchanged pin with the fix, with other sessions' load paused:

| | | unchanged | fixed |
|---|---|---|---|
| ours → ours | p99 | 11–182 ms | **6.5–7.8 ms** (once 40) |
| | max | 747–1 491 ms | **7–31 ms** (once 67) |
| | p50 | 0.34–0.40 ms | 4.8–5.2 ms |
| | req/s | 12.3–13.5 k | 12.8–13.2 k (once 8.5) |
| `HttpClient` → ours | p99 | 105–167 ms | **7–23 ms** |
| `HttpClient` → Kestrel | p99 | 5–11 ms | 5–11 ms |

The "once" values all come from the one round in which Kestrel slowed down too
(p99 33 ms). Hangs at the idle timeout: 7 of 44 runs without the wakeup fix,
**0 of 21** with it.

**The median rose, and that is correct.** Little's law: 64 requests in flight
at ~13 k req/s means ~5 ms per request on average. A median of 0.4 ms at that
throughput was possible only because a few requests waited hundreds of
milliseconds while the rest went straight through. The old median was paid for
by the starved tail.

### The re-baseline

Ten full default runs at `531fda5b`. The figures are in `CLAUDE.md`. None of
the ten hung. For runs 6–10, the CPU of every other process was sampled once
a second during the run. For runs 1–5 that sampler failed, and only a
snapshot taken before each run exists.

The tail outliers at 64 concurrent (p99 26 ms, max 47 and 56 ms) all come from
the two runs in which another session's compiler took 12–15 cores. In the
other eight runs, p99 was 5.9–6.3 ms and max 6.3–20.3 ms. Otherwise, other
processes usually held 1–3 cores. Most of that was desktop applications, one
of them a steady single core, plus the sampler's own WMI queries. The
snapshots before runs 1 and 4 caught brief spikes of 5–7 cores.

**Throughput at 8 and 64 concurrent came out below 2026-10-03** (14 389 /
13 716 against 16 595 / 16 323 req/s). To find out whether that is the stack,
the 2026-10-03 build was rebuilt in a scratch tree (superproject `05e8b78`,
Hermod `22768a4a`, Styx `ba317094`; `tests/h2bench` is unchanged since).
It ran interleaved with the new pin, five rounds each, with the load sampled
the same way:

| | 2026-10-03 build | `531fda5b` |
|---|---|---|
| requests/s, 1 / 8 / 64 concurrent | 6 529 / 14 664 / 14 019 | 6 131 / 14 716 / 13 753 |
| 64 concurrent, p50 | 0.33 ms | 4.6 ms |
| 64 concurrent, p99 | 17 – 97 ms | 6.1 – 6.4 ms |
| 64 concurrent, max | 587 – 1 427 ms | 6.9 – 10.6 ms |
| waiting for the response, 64 concurrent, p99 | 48 – 151 ms | 5.8 – 6.4 ms |
| GET / POST 64 MiB | 214 / 221 MiB/s | 214 / 217 MiB/s |

The old build no longer reaches its own documented throughput on this machine
either. The drop comes from the environment, not the stack. The candidates are
.NET 10.0.12 → 10.0.14 and the desktop load that was not there on 2026-10-03.
This entry does not separate the two.

At 64 concurrent the new pin ran 2–3 % slower than the old build in the two
quietest rounds (13 753 / 13 676 against 14 068 / 14 117). #189 is unlikely to
be the cause. The PR's own A/B compared the pin directly before #189 with the
fix, and showed no throughput difference (12.3–13.5 k against 12.8–13.2 k). If
the 2–3 % is real, it came in somewhere between `22768a4a` and `4ac13e3b`. Not
pursued; two rounds are not enough to call it a regression.

### A correction to 2026-10-03

That entry excluded a sixth run that "died with `IOException: Connection closed
by peer` in its first scenario" and blamed the stale-listener hazard. The
lost wakeup above produces exactly that failure. It strikes in the first
networked scenario, `requests` at 1 concurrent, where nothing else on the
connection can wake the writer. The connection then waits out the idle timeout
and the bench ends with that same exception. The run's log is gone, so this
cannot be proven. A stale listener never was proven either, and it is no longer
the likelier reading.

## 2026-10-30 — The control under load: our server carries a quarter of what Kestrel does

The `HttpClient` → Kestrel control in `probe` measures one request at a time.
The PR measurements for Hermod#189 had also run it at 64 concurrent, as a
temporary patch. Its medians (5.1 ms against us, 1.2 ms against Kestrel)
suggested by Little's law that Kestrel carries about four times our load on one
connection. That was an inference, not a measurement. `tests/h2bench` now
measures it.

### What changed in `h2bench`

- **A `control` scenario.** It runs 64 concurrent requests over one connection
  each, as a 2 × 2 matrix: `HttpClient` against our server and against Kestrel,
  and our client against Kestrel. `requests` already covers our client against
  our server. Every response must be a 200 over HTTP/2, so a silent fallback to
  HTTP/1.1, or a 404, fails the run instead of producing a number.
- **CPU per request and cores busy** for every request scenario, from the
  process's `TotalProcessorTime`. Per request it is the cost. Set against the
  wall clock, it shows whether a run was bound by CPU at all.
- **Kestrel listens on 127.0.0.1 only**, in `probe` too. `ListenLocalhost` added
  `::1`, so the two servers could have been reached over different loopbacks.
- `requests` and `control` share one load loop (`ReportLoad`). The `requests`
  output is unchanged apart from the new CPU line.

### The measurement

Pin `531fda5b`, 18 runs: six on their own, twelve as the baseline arm of the
experiments below. Median, range in brackets:

| 64 concurrent, one connection | requests/s | p50 | cores busy |
|---|---|---|---|
| our client → our server | 13 783 (12 072 – 18 474) | 4.5 ms | 3.6 |
| `HttpClient` → our server | 13 044 (5 579 – 14 260) | 4.8 ms | 6.0 |
| `HttpClient` → Kestrel | 49 441 (17 716 – 54 498) | 1.2 ms | 9.5 |
| our client → Kestrel | 24 223 (13 700 – 29 703) | 2.6 ms | 6.1 |

The low ends of the ranges come from runs in which other processes took 10–15
cores. With the client held fixed, Kestrel carries 3.8 times what our server
does. With Kestrel held fixed, `HttpClient` sends twice what our client does.
Both halves of the stack have a gap, and the server's is the larger. A single
run over h2c gave the same picture, so TLS is not where the difference lies.
Our own pair keeps only 3.6 of 16 cores busy, so it is bound by serialization,
not by CPU.

### Where the server's half goes

This part was a throwaway experiment in a scratch tree, and none of it is
committed. The server's two serial loops per connection were instrumented,
measured on the `HttpClient` connection:

- **The read loop** was busy for 21 % of the run (419 ms of work against
  1 584 ms of waiting). It is not the limit.
- **The DATA writer loop** makes one pick per response and then writes that
  response's DATA. It is almost always the last writer waiting for the write
  lock, so it flushes after nearly every response. That was 44 007 writes and
  26 602 flushes, at about 43 µs each. Every response costs the writer loop a
  pick and a flush, one after the other.

Two patches, each interleaved four rounds against the pin:

1. **Frames go into a buffer, and the last waiting writer flushes.** This is the
   leader/followers arrangement the 2026-07-25 entry named as the standing
   hypothesis: fewer writes, and no extra handoff.
2. **The writer loop also stays registered as a writer for as long as it has
   DATA to send.** It flushes when it runs out of sendable streams, whether they
   are empty or blocked by flow control.

| 64 concurrent, one connection | pin | patch 1 | patches 1 + 2 |
|---|---|---|---|
| `HttpClient` → our server | 13.0 – 13.7 k | 16.9 – 20.6 k | **44.2 – 51.5 k** |
| `HttpClient` → Kestrel, same rounds | 43.1 – 51.5 k | 45.0 – 50.8 k | 42.2 – 51.8 k |
| our client → our server | 12.1 – 18.5 k | 18.1 – 25.4 k | 26.0 – 30.9 k |

With both patches our server is level with Kestrel under `HttpClient`. Its p50
falls from 4.8 to 1.0 ms. 22 000 responses take 4 000 – 6 000 flushes, against
about 24 000 with patch 1 alone and one per frame, some 44 000, at the pin. The
Kestrel arm, which none of this touches, did not
move, which is what makes it a control. A read buffer in front of the frame
reads, tried as well, added nothing measurable: `SslStream` already buffers.

Our pair now stops at 26 – 31 k, and that is the client. Against Kestrel it
reaches the same 24 – 29 k, and it writes and flushes once per frame just as the
server did.

### What is not done

The patches were a sketch. A writer that skips its flush because another is
waiting relies on that other writer to flush. If the waiting writer is cancelled
instead, as every writer is when the connection ends, a GOAWAY could stay in the
buffer. The real change goes to Hermod, with tests, and then this repository
measures it against the pin. The client is the next limit after that.

## 2026-10-31 — Write coalescing (Hermod#195): our server carries what Kestrel does, and the client is the limit

Hermod `531fda5b` → `cbdd1bb1`, Styx unchanged at `f494c8cd`. The range:

- **Hermod#195:** the HTTP/2 server buffers its frames, and only the last writer
  waiting flushes. This is the real change behind the sketch in the previous
  entry.
- **Hermod#194:** HTTP/3 receive-side retention; it also removes
  `QuicClientConnection.ApplicationFrames`.
- **HTTP/1.1:** #185 (103 Early Hints) and #187 (`Content-Disposition`, a new
  `HTTP/HTTPContentDisposition.cs`).
- **DNS:** #191 and #192. **SSH host keys:** #193.

Nothing outside #195 touches `HTTP2/`.

### What #195 does

`HTTP2FrameWriter`, a new internal class in `Core`, owns the connection's write
lock and a 16 KiB buffer.

- **The last writer flushes.** A writer counts itself as pending before it waits
  for the lock and stops counting as it leaves. The writer that brings the count
  to zero flushes. Nothing is handed to another thread, because the thread that
  holds the lock still does the write. A handoff is what made the queued writer
  of 2026-07-25 ten times slower.
- **The DATA writer loop batches.** It holds a batch open, counted as one more
  pending writer, while some stream has DATA it may send. The batch ends, and so
  flushes, when nothing is sendable, whether the queues are empty or flow
  control blocks them. The peer cannot grant window for DATA it has not
  received.
- **A GOAWAY is flushed at once**, even with writers waiting.
- **A bounded last flush at the connection's end.** It is bounded at 250 ms, the
  same bound as the drain after a GOAWAY. It answers the open point of the
  previous entry: a writer that is cancelled after another writer has left its
  flush to it.
- **A failed flush drops what it carried.** The first version sat on
  `BufferedStream`, which keeps the bytes of a failed write. The GOAWAY's flush
  then sent them a second time, and
  `ClientWriterLoopFailureTests.OtherFailure_EndsTheConnectionAtOnce` saw a DATA
  frame after the failure. The buffer is now emptied before the transport
  write.

`HTTP2Connection` takes `WriteBufferSize`. It defaults to 16 KiB, and 0 writes
each frame through. `PipedH2ServerConnection` uses 0, because its hooks name the
thread that wrote a frame, and with buffering that would be the thread that
flushed.

#195 adds 13 tests: `FrameWriterTests` (10) and `ServerWriteBatchingTests` (3).
- **A control in the batching test.** Eight HEADERS queued behind the lock go
  out in one transport write with the buffer, and in eight without it.
- **Proof the batch's end matters.** Without it, both buffered cases fail.
- **Two unexplained timeouts.** `ServerWriteBatchingTests` timed out twice in
  about 90 runs under heavy machine load, once in the write-through case. Neither
  recurred in 83 runs since. Its assertion now lists the frames per stream and
  per transport write.

### Verified at the new pin

- build: 0 errors
- `Tests.HTTP2`: 678/678, twice (was 665)
- `run-tests.sh`: 49/49 harness runs
- h2spec: 146/146 over h2 and over h2c

### h2bench, ten pairs

Each full default run of `cbdd1bb1` was paired with a run of `531fda5b`, built in
a scratch clone. The order alternated from pair to pair, because with a fixed
order the second arm runs slower (2026-10-30). Other processes held 1.5 – 4.9
cores on average per run.

| median (range) | `531fda5b` | `cbdd1bb1` | `cbdd1bb1` higher in |
|---|---|---|---|
| requests/s, 1 concurrent | 6 573 (4 298 – 7 188) | 6 500 (6 166 – 6 791) | 3/10 |
| requests/s, 8 concurrent | 14 642 (12 950 – 15 567) | 26 514 (25 219 – 27 051) | 10/10 |
| requests/s, 64 concurrent | 13 700 (13 291 – 14 073) | 26 510 (24 924 – 27 333) | 10/10 |
| p50 / p99 at 64 | 4.64 / 6.20 ms | 2.34 / 3.43 ms | 0/10, 0/10 |
| max at 64 | 7.8 ms (6.7 – 15.0) | 16.7 ms (4.0 – 33.0) | 6/10 |
| CPU per request at 64 | 270 µs | 186 µs | 0/10 |
| `HttpClient` → our server, 64 | 13 306 | 53 916 | 10/10 |
| `HttpClient` → Kestrel, 64 | 56 013 | 54 800 | 4/10 |
| our client → Kestrel, 64 | 25 151 | 25 152 | 5/10 |
| probe at 64, onto the wire, p50 | 0.043 ms | 2.196 ms | 10/10 |
| probe at 64, waiting for the response, p50 | 4.585 ms | 0.134 ms | 0/10 |
| GET 64 MiB | 224.6 MiB/s | 220.3 MiB/s | 2/10 |
| POST 64 MiB | 226.0 MiB/s | 229.7 MiB/s | 8/10 |
| bytes per request at 1 / 8 / 64 | 9 096 / 9 858 / 10 266 | 9 219 / 10 219 / 10 214 | |
| frames/s, HPACK blocks/s | 13.9 M, 214 k | 13.8 M, 210 k | 5/10, 4/10 |

Three pairs of `requests control` over h2c, old pin first in each, gave:
- `HttpClient` → our server: 14.5 – 15.0 k → 44.1 – 46.1 k
- our pair: 14.6 – 14.9 k → 30.4 – 31.0 k
- Kestrel: 51.5 – 58.5 k

**The server's half of the gap is closed.** With `HttpClient` as the client,
our server went from a quarter of Kestrel's throughput to level with it, and its
CPU per request from 404 to 168 µs. The Kestrel arm did not move, which is what
makes it a control.

**The queue moved to the client.** Our pair doubled. Our client against Kestrel
did not move at all, and it still sends half of what `HttpClient` does. The
probe shows the shift. At 64 concurrent, the wait for the response fell from
4.6 ms to 0.13 ms. The time until `StartRequestAsync` returns, i.e. until our
HEADERS are on the wire, rose from 0.04 ms to 2.2 ms. Little's law holds: 64 in
flight at 26.5 k req/s is 2.4 ms each. Our pair keeps 5.0 cores busy, so it is
still bound by serialization.

**Two results go the wrong way, and neither is explained:**

- **The max at 64 concurrent rose** in six of ten pairs, median 7.8 → 16.7 ms.
  It does so in quiet runs too: in pair 3, other processes held 1.8 cores and
  the max was 26.9 ms. The p99 halved in every pair, so this is one request in
  20 000 per run.
- **GET 64 MiB is about 3 % slower.** It was lower in eight of ten pairs, in
  both orders, and the median of the paired differences is −3.0 %. The PR's
  eight rounds leaned the same way: 236 against 243 MiB/s, lower in five of
eight. A full DATA frame is
  16 393 bytes, larger than the buffer, so it reaches the transport directly, as
  before. POST is about 3 % faster.

### What is not done

- **The client.** The same coalescing, applied to the client, measured no gain
  in the PR's experiment: a handoff from `requestStartLock` to the write lock,
  plus a batch in its writer loop. That run gave 21.5 – 23.9 k against
  23.6 – 24.3 k at the pin. Its read loop is busy about 19 % of the time. The
  probe now says where the time goes: before `StartRequestAsync` returns. That
  is where to look next.
- **The max at 64 and the GET 3 %.** Both are recorded above, and neither has
  been investigated.

## 2026-11-01 — Request starts share one flush (Hermod#197): our client sends twice what `HttpClient` does

Hermod `2776e3b6` → `abe0384f`, Styx `f494c8cd` → `4594209a`. The range:

- **Hermod#197:** the HTTP/2 client writes through `HTTP2FrameWriter`, and the
  request starts waiting in line for `requestStartLock` share one flush. A
  second commit fixes the race in the test harness behind the #195 flake.
- **Hermod#198:** the `SshClient` façade gets a connect timeout and keepalive
  probes.
- **Styx:** `CBORJSON` refuses a tag 1 outside the years 0001 to 9999.

Nothing outside #197 touches `HTTP2/` or `HermodTests/HTTP2/`.

### Where the client's time went

The previous entry left the client's send path open. At 64 concurrent, a
request waited 2.2 ms before `StartRequestAsync` returned. A temporary
instrumented build, not committed, split one request start (h2bench
`requests`, our client against our server, TLS):

| per start | 1 concurrent | 64 concurrent |
|---|---|---|
| waiting for `requestStartLock` | 0.2 µs | 1 860 – 2 230 µs |
| holding it | 30.3 µs | 28.4 – 34.4 µs |
| of which `SslStream.WriteAsync` | 25.6 µs | 26.0 – 31.5 µs |
| of which slot, allocation, HPACK, framing | 4.0 µs | 2.1 µs |
| hand-over to the next start | – | 3.4 – 3.7 µs |

One over the hold plus the hand-over is 31 k req/s, which is what h2bench
measured. The whole ceiling was one TLS record and one send per HEADERS frame,
one after the other.

**Why the attempt in #195 measured nothing.** It handed `requestStartLock` over
to the write lock. The next start needs the hand-over and its encode before it
reaches the write lock. Writing into the buffer takes about 1 µs. So the start
ahead had always flushed alone before the next one arrived. Nothing was ever
coalesced.

### What #197 does

- **The last start in line flushes.** A start counts itself into the line
  before it waits for `requestStartLock`, and the first one in opens a batch on
  the frame writer. Each start writes its HEADERS into the buffer. The last one
  to leave the line flushes for all of them, before it returns. A lone start
  therefore still returns with its HEADERS on the wire.
- **A start that must wait for a stream slot ends the batch first.** A slot is
  freed by a response, and the server answers no request that is still in our
  buffer. Without this, client and server wait for each other.
- **A start given up while it waits leaves the line as it goes.** Otherwise the
  starts ahead of it leave their flush to a start that never comes.
- **The DATA writer loop batches** as the server's does. CONNECT and request
  trailers take the same line, because they encode under the same lock.

`requestStartLock` is still held across the HPACK encode, whose dynamic table
is stateful, and across the write into the buffer. It is no longer held across
the flush.

#197 adds 3 tests, `ClientWriteBatchingTests`. Each holds the client in the
write of its answer to a PING, which holds the write lock without taking a
stream slot, while requests line up behind it. Each fails when its own rule is
taken out, and only then:

| rule taken out | fails |
|---|---|
| the line's batch | `StartsInLine_GoOutInOneWrite` |
| ending the batch before a slot wait | `AStartWaitingForASlot_FlushesTheLineFirst` (10 s, deadlocked) |
| a given-up start leaving the line | `AStartGivenUpInLine_LeavesTheFlushToTheLast` (10 s) |

**The #195 flake was the harness.** `PipedH2ServerConnection.TryResponseAsync`
read on until its stream ended, and looked at new frames only. Waiting for
stream 1 reads past the frames of the other streams. When the server ended
stream 3 first, the later call for stream 3 had already read past that end, and
it waited out its 10 s timeout. It now looks at the frames read so far first.
`ServerWriteBatchingTests` run alone failed in 9 of 30 runs before, and in 0 of
30 after. This very likely explains the two 10 s timeouts the previous entry
could not explain, and the 676/678 at `2776e3b6`.

### Verified at the new pin

- build: 0 errors
- `Tests.HTTP2`: 681/681, twice (was 678)
- `run-tests.sh`: 49/49 harness runs
- h2spec: 146/146 over h2 and over h2c
- `h2interop`: 8/8 foreign servers, with full certificate validation
- Autobahn: not re-run. Its echo server runs `WebSocketConnection` over a plain
  TCP tunnel, and this range leaves both alone.

### h2bench, ten pairs

Each full default run of `abe0384f` was paired with a run of `2776e3b6`, built
in a scratch clone. The order alternated from pair to pair. .NET 10.0.14, 16
logical cores. Other processes held 3.1 – 5.7 cores on average per run, and
more in nine of the ten `abe0384f` runs than in their pair. That may be the
loopback's kernel work, which the sampler counts as other processes and which
grows with the request rate; it is not established.

| median (range) | `2776e3b6` | `abe0384f` | `abe0384f` higher in |
|---|---|---|---|
| requests/s, 1 concurrent | 6 436 (5 981 – 7 049) | 6 288 (4 957 – 7 263) | 6/10 |
| requests/s, 8 concurrent | 26 582 (18 148 – 29 777) | 30 986 (23 647 – 34 527) | 9/10 |
| requests/s, 64 concurrent | 25 933 (23 242 – 29 219) | 72 398 (54 316 – 77 648) | 10/10 |
| p50 / p99 at 64 | 2.36 / 3.84 ms | 0.77 / 2.16 ms | 0/10, 2/10 |
| max at 64 | 18.4 ms (3.8 – 29.6) | 16.0 ms (2.3 – 29.8) | 4/10 |
| CPU per request at 8 / 64 | 185 / 179 µs | 118 / 65 µs | 0/10, 0/10 |
| `HttpClient` → our server, 64 | 49 203 | 47 660 | 3/10 |
| `HttpClient` → Kestrel, 64 | 54 379 | 48 821 | 1/10 |
| our client → Kestrel, 64 | 25 461 | 113 764 | 10/10 |
| probe at 64, onto the wire, p50 | 2.228 ms | 0.104 ms | 0/10 |
| probe at 64, waiting for the response, p50 | 0.137 ms | 0.655 ms | 10/10 |
| GET 64 MiB | 225.5 MiB/s | 223.5 MiB/s | 1/10 |
| POST 64 MiB | 227.0 MiB/s | 223.8 MiB/s | 4/10 |
| bytes per request at 1 / 8 / 64 | 9 203 / 10 213 / 10 204 | 9 221 / 9 788 / 9 944 | |
| frames/s, HPACK blocks/s | 10.8 M, 193 k | 11.0 M, 204 k | 3/10, 6/10 |

The paired medians at 1 / 8 / 64 concurrent are +0.9 %, +16.6 % and +184 %.
The PR measured the same change against `cbdd1bb1`, whose `HTTP2/` is
byte-identical to `2776e3b6`'s, and found the same: 29 462 → 71 712 req/s for
our pair and 28 800 → 114 655 for our client against Kestrel. Its 20 pairs of
`requests` alone gave +2.1 % at 1 concurrent, with the p50 unchanged.

Five pairs of `requests control` over h2c, the order alternating, gave the
same picture. Our pair went from 29.0 – 30.7 k to 79.4 – 101.9 k req/s, and our
client against Kestrel from 25.6 – 27.3 k to 104.0 – 119.1 k, higher in all five
pairs. The two `HttpClient` arms stayed where they were: medians 41.4 k → 41.2 k
against our server, 45.1 k → 44.8 k against Kestrel. Without TLS the old
ceiling sat at the same 29 k, so most of a start's cost was the send itself,
not the TLS record.

**The client's half of the gap is closed.** Against Kestrel, our client went
from half of what `HttpClient` sends to more than twice. Its CPU per request
there fell from 202 to 51 µs. Our own pair nearly tripled.

**The queue is in front of the server again.** At 64 concurrent, the time
until `StartRequestAsync` returns fell from 2.2 ms to 0.10 ms, and the wait for
the response rose from 0.14 ms to 0.66 ms. Little's law holds: 64 in flight at
72.4 k req/s is 0.88 ms each. Per-request latency through `HttpClient` still
favours our server over Kestrel, in all ten runs (0.332 ms vs 0.382 ms p50
median).

**Two results go the wrong way:**

- **The Kestrel control came out lower in nine of ten pairs**, −8 % as the
  median of the paired differences, though it runs none of our code. Run on
  its own, in ten more pairs of `control` alone, it was level: +0.7 %, higher in
  six. So the difference is carried over from the scenarios that run before it
  in the same process. Which effect carries it is not established. The PR's
  series had the same arm at −1.4 %.
- **GET 64 MiB is about 2 – 3 % slower here.** The median of the paired
  differences is −2.9 %, higher in one pair of ten, and −2.3 % in ten pairs of
  `throughput` alone (higher in three). The PR's series had it at 0.0 %, higher
  in five. On a download, the client's only change is that its WINDOW_UPDATEs
  now go through the frame writer. Whether that is the cost is not
  established. POST came out −1.8 %, higher in four.

### What is not done

- **Our server is the limit of our own pair again.** Our client gets 113.8 k
  req/s out of Kestrel and 72.4 k out of our server. With `HttpClient`, the two
  servers look close (47.7 k vs 48.8 k), but `HttpClient` is the limit there.
  Our pair keeps 4.1 of 16 cores busy, so it is bound by serialization, not by
  CPU.
- **The GET 2 – 3 %.** It is recorded above and has not been investigated. The
  max at 64 that rose with #195 did not rise further (18.4 → 16.0 ms, higher in
  four pairs).

## 2026-11-01 — A test #197 left without its premise (Hermod#200)

Hermod `abe0384f` → `d03ad546`, Styx `4594209a` → `822389c7`. The range:

- **Hermod#200** changes one test, nothing else.
- **Styx:** four COSE commits (ECDH-ES with HKDF, ChaCha20/Poly1305, a
  thumbprint that names its hash algorithm). Nothing outside `Illias/COSE/`.

**The pin `abe0384f` was red on CI.** The Debian leg failed
`ClientTrailersAfterResetTests.TrailersWaitingForTheLock_ResetMeanwhile_NotSent`:
the client sent request trailers on a stream the server had reset. The Windows
leg passed. So had both of the previous entry's runs of `Tests.HTTP2`.

**It was the test, not the client.** The test checks that trailers waiting for
`requestStartLock` look at the stream again once they have the lock, and send
nothing if the server reset it meanwhile. To keep them waiting, it held another
request's start in the write of its HEADERS, and relied on that start holding
the lock there. Since #197 it does not: the last start in line flushes after it
has let go of the lock. So the trailers took the lock at once. Whether the read
loop had handled the RST_STREAM before their check was up to the threads. When
it had not, the trailers went out crossing the reset, which RFC 9113 §5.1
allows.

| the old test, run alone | failed |
|---|---|
| at `abe0384f`, Windows | 9 of 30 |
| at `abe0384f`, Debian 13 (WSL) | 7 of 30 |
| at `2776e3b6`, Windows | 0 of 30 |

**The fix** gives the test a third request's start, which takes the lock and
waits under it for the write lock that the held flush has. The test waits until
that start holds the lock, and until the trailers are in line behind it, before
it sends the reset. The rewritten test failed in 0 of 30 runs on Windows and 0
of 30 on Debian. With the check under the lock taken out, it failed in 10 of 10.
`Tests.HTTP2` passed 681/681 once on Windows and in 20 of 20 full runs on Debian,
with every other test that holds a HEADERS write among them.

**A sibling test does not guard its rule.**
`TrailersAfterReset_WhileAnotherRequestStarts_FailAtOnce` still passed in 5 of 5
runs with the `ThrowIfReset` before the wait taken out. Trailers on a stream
already reset fail at once anyway: the empty marker they queue first is canceled
with the stream. That path is the same at `2776e3b6`, so this predates #197. It
was left alone.

### Verified at the new pin

- build: 0 errors
- `Tests.HTTP2`: 681/681 on Windows; 681/681 three times on Debian 13 (WSL)
- `run-tests.sh`, h2spec, `h2interop`, Autobahn: not re-run. Nothing under
  `HTTP2/` changed, and the Styx range is COSE only, which the HTTP/2 stack
  does not use.

## 2026-11-01 — h2bench warmed up too briefly, and measured too briefly

The #197 entry left a puzzle. The Kestrel control runs none of our code, yet in
full runs it came out 8 % lower at `abe0384f` than at `2776e3b6`, and level when
`control` ran alone. The reading then was that a scenario takes state over from
the ones before it in the same process. So h2bench was to run each scenario in
a process of its own.

**That alone made it worse.** Six pairs of full runs, one process against one per
scenario, the order alternating:

| 64 concurrent, median | one process | one per scenario |
|---|---|---|
| `HttpClient` → our server | 47 k | 25.5 k |
| `HttpClient` → Kestrel | 48 k | 41 k |
| our client → Kestrel | 117 k | 49 k |

The ten runs of `control` alone for the #197 entry had measured the same low
figures (24.8 k, 36.9 k, 47.4 k in the first). That entry compared them pin
against pin, and never with the full runs.

**It was the JIT, and it needs seconds.** The runtime compiles a method quickly
first, with counters, and recompiles it optimized, with dynamic PGO, in the
background and later. A warmup was 2 000 requests, a fraction of a second.
`control` alone, by warmup and size of the measurement:

| `control` alone | `HttpClient` → ours | `HttpClient` → Kestrel | ours → Kestrel |
|---|---|---|---|
| 2 000 warmup, 20 000 measured | 28 k | 42 – 43 k | 50 – 54 k |
| `DOTNET_TieredCompilation=0` | 37 – 43 k | 43 k | 74 – 78 k |
| 600 000 measured | 45.5 k | 56.0 k | 119.8 k |
| 600 000 measured, after `requests` | 44.4 k | 51.2 k | 122.0 k |
| warmup 5 s | 31 k | 47 – 52 k | 115 – 117 k |
| warmup 10 s | 53 – 57 k | 57 – 61 k | 89 – 123 k |

Without tiering, nothing waits for the JIT, and nothing gets PGO either: below
the warmed figures. With 600 000 requests the arm's own run warms it up, and
alone and after `requests` agree. A larger thread pool
(`ThreadPool_ForceMinWorkerThreads` 64) and a larger gen0 budget changed
nothing. `HttpClient` → our server is the slowest arm to warm up: still 31 k
after 5 s, 53 k after 10.

So in one process each scenario was measured with whatever JIT work the
scenarios before it had done, and a scenario that got faster left the next one
less. That is the likely reason for the Kestrel arm's 8 %. It is not
established.

**The windows were too short as well.** 20 000 requests at 50 – 120 k req/s are
0.2 – 0.4 s. After a warmup of 15 s, two runs of `control` still differed by 14
– 43 % per arm.

**What h2bench does now:**

- Every measurement first runs its own work for `--warmup` seconds, 10 by
  default, and then measures for `--seconds`, 3 by default, in rounds of
  `--requests`. The room for the latencies is sized from the warmup's rate and
  allocated before the allocation count begins.
- Each scenario runs in a process of its own. `--in-process` keeps the old way.
- The probe's four splits warm up the same way.

Three runs of `control` alone now gave 52.1 / 54.3 / 53.7 k, 59.0 / 60.1 /
56.8 k and 116.8 / 117.5 / 102.0 k. Three full runs at `86c7acd6`, 193 s each:

| | three full runs |
|---|---|
| requests/s, 1 / 8 / 64 concurrent | 7 598 – 8 437 / 32 872 – 34 020 / 65 252 – 74 268 |
| `HttpClient` → our server / → Kestrel | 47 004 – 49 498 / 50 009 – 53 973 |
| our client → Kestrel | 113 655 – 119 505 |
| GET / POST 64 MiB | 222.8 – 234.4 / 221.4 – 227.4 MiB/s |
| HPACK blocks/s, frames/s | 294 k – 309 k, 13.6 M – 16.1 M |

Per request arm that is a spread of 4 – 14 %, largest over smallest. Ten full
runs the old way spread by 43 – 47 % at 1, 8 and 64 concurrent. Three runs are
fewer, and a range only grows with more.

**Old figures are not comparable with new ones.** At 1 concurrent the old way
gave a median of 6 288 req/s and HPACK about 204 k blocks/s, at the same
`HTTP2/`. The pairs in earlier entries compare two pins measured the same way,
and stand as such.

## 2026-11-02 — A small response goes out with its HEADERS (Hermod#202): our server carries four fifths of what Kestrel gives our client

Hermod `86c7acd6` → `1264be56`, Styx `9e0633a7` → `8410073a`. The range:

- **Hermod#202:** the server sends a small buffered response's body with its
  HEADERS, in one hold of the write lock.
- **Hermod#203:** the SSH transport offers and accepts RSA host certificates
  with SHA-2. `SSH/` and its tests only.
- **Styx:** `OID-Registry.md` and one line in its README. No project file
  references either.

### Where the server's time went

The #197 entry left our server as the limit of our own pair: our client got
113.8 k req/s out of Kestrel and 72.4 k out of our server. A temporary
instrumented build, not committed, split the time per request (h2bench
`requests`, our client against our server, 64 concurrent, about 74 k req/s, so
13.4 µs of wall time per request):

| per request | µs | share of the wall time |
|---|---|---|
| read loop, waiting for data | ≈ 9 | ≈ 70 % |
| read loop, CPU: reading, parsing and handling a HEADERS frame | ≈ 4.2 | ≈ 32 % |
| write lock held, over 2.03 holds | 4.0 | 31 % |
| write lock free while writers were waiting (the hand-over) | 1.9 | 15 % |
| `Task.Run` until the handler starts | 5 – 24 | – |

Neither the read loop nor the write lock was saturated. The server worked in
bursts: the client sends 64 requests at once, the 64 handlers start together,
and they line up at the write lock. Each response took the lock twice, its
HEADERS from the handler's task and its DATA from the writer loop, after a
wakeup of the loop. Each hand-over to the next waiting writer (1.9 µs) took
about as long as the write it made way for (2.0 µs).

Two candidates went into a switchable prototype, three interleaved rounds each:

| req/s, median of 3 | 1 concurrent | 8 | 64 |
|---|---|---|---|
| base | 7 612 | 31 944 | 70 844 |
| A: no timer and linked CTS per read | 7 988 | 33 476 | 76 088 |
| B: HEADERS and DATA in one hold | 8 992 | 40 188 | 99 666 |
| A and B | 9 343 | 39 464 | 100 443 |

A did not stand out from the noise and was dropped. B is #202.

### What #202 does

`HTTP2Connection.TrySendWithHeadersAsync` sends a response's HEADERS and its
whole body in one hold of the write lock, and ends the stream, when:

- the body fits into one DATA frame (the peer's `MAX_FRAME_SIZE`);
- it fits into the stream's and the connection's send windows, which are taken
  before the lock;
- no stream has DATA queued for the writer loop
  (`HTTP2StreamManager.AnyOutboundPending`). With nothing queued, the loop has
  nothing to choose between by RFC 9218 priority, and the body would be its
  next frame anyway.

Otherwise the response goes the old way. A stream reset meanwhile is checked
once the lock is held, as in `SendHeaderListAsync`; then nothing is sent and the
windows go back. Once the END_STREAM is out, an upload still coming in is
stopped, as the writer loop stops it.

#202 adds two tests to `ServerWriteBatchingTests`, and changes one. Each rule
fails a test when taken out:

| rule taken out | fails |
|---|---|
| the direct path | `ASmallResponse_GoesOutWithItsHeaders` |
| the guard against queued DATA | `ASmallResponse_WhileAnotherStreamHasDataQueued_GoesThroughTheWriterLoop` |
| stopping an upload still coming in | 5 existing tests: 421, 425 and 431 with an upload still coming |

The last row is how that rule was found: the five failed in the first full run,
before it was there. `ServerWriterLoopFailureTests.OtherFailure_EndsTheConnectionAtOnce`
injects a transport failure into the write of a body, to see the writer loop end
the connection. A body of one frame now goes out from the handler's task, so
the test answers with 20 KiB and still tests the writer loop.

A transport failure in the handler's own write is handled as a failure of its
HEADERS write always was: by the handler's catch, not by an immediate GOAWAY.
The writer loop ends the connection because without it no body would go out
any more, and that reason does not hold for a handler.

### Verified at the new pin

- build: 0 errors
- `Tests.HTTP2`: 683/683 on Windows, at `9886abfa` and again at `1264be56`
  (was 681: the two new tests). The PR's branch, whose tree the #202 merge
  commit has unchanged, passed 683/683 three times on Debian 13 (WSL).
- `run-tests.sh`: 49/49 harness runs, at `9886abfa`
- h2spec: 146/146 over h2 and over h2c, at `9886abfa`
- `h2interop`, Autobahn: not re-run. The client and `WebSocketConnection` are
  unchanged.

#203 changes nothing outside `SSH/` and its tests, so the harness and h2spec
runs at the #202 merge stand for `1264be56`.

### h2bench, ten pairs

The series was measured the new way (10 s of warmup and 3 s of measurement
per arm, one process per scenario). Each full default run of `1264be56` was
paired with a run of `86c7acd6`, and the order alternated from pair to pair.
.NET 10.0.14, 16 logical cores. Other processes held 3.9 – 7.5 cores on average
per run, one of them a background process that held one core throughout.

| median (range) | `86c7acd6` | `1264be56` | `1264be56` higher in |
|---|---|---|---|
| requests/s, 1 concurrent | 7 289 (5 590 – 7 766) | 8 614 (6 983 – 9 071) | 9/10 |
| requests/s, 8 concurrent | 31 289 (9 370 – 34 599) | 37 127 (31 691 – 39 543) | 9/10 |
| requests/s, 64 concurrent | 69 774 (32 717 – 74 185) | 94 217 (72 108 – 101 288) | 10/10 |
| p50 / p99 at 64 | 0.79 / 2.27 ms | 0.58 / 1.79 ms | 0/10, 0/10 |
| max at 64 | 40.4 ms (20.6 – 57.5) | 29.9 ms (20.3 – 45.1) | 2/10 |
| CPU per request at 1 / 8 / 64 | 263 / 115 / 62 µs | 192 / 103 / 53 µs | 0, 0, 0 of 10 |
| bytes per request at 1 / 8 / 64 | 9 056 / 9 788 / 9 932 | 7 744 / 8 849 / 9 073 | 0, 0, 0 of 10 |
| `HttpClient` → our server, 64 | 48 382 | 53 604 | 8/10 |
| `HttpClient` → Kestrel, 64 | 55 067 | 55 682 | 5/10 |
| our client → Kestrel, 64 | 119 903 | 119 567 | 4/10 |
| probe at 64, onto the wire, p50 | 0.101 ms | 0.070 ms | 0/10 |
| probe at 64, waiting for the response, p50 | 0.657 ms | 0.500 ms | 1/10 |
| probe, `HttpClient` → our server / → Kestrel, p50 | 0.287 / 0.281 ms | 0.259 / 0.281 ms | |
| GET 64 MiB | 221.5 MiB/s | 221.8 MiB/s | 3/10 |
| POST 64 MiB | 223.5 MiB/s | 224.9 MiB/s | 6/10 |
| frames/s, HPACK blocks/s | 15.6 M, 287 k | 15.5 M, 282 k | 6/10, 3/10 |

The paired medians at 1 / 8 / 64 concurrent are +19.2 %, +18.8 % and +38.8 %;
`HttpClient` against our server +11.9 %. The PR's ten pairs, of `requests
control` alone against the same `86c7acd6`, gave +15.3 %, +15.4 % and +31.7 %,
and +6.8 %. Both series put the Kestrel control level (+0.8 % here, −1.0 %
there), and our client against Kestrel, which runs none of the changed code,
within its noise (−2.0 %, +2.5 %).

**Our server carries four fifths of what Kestrel does for our client.** The
median of the per-run ratios, our pair over our client against Kestrel, went
from 0.58 to 0.82. Through `HttpClient`, one request at a time, our server
answered faster than Kestrel in all ten runs of `1264be56` and in four of
`86c7acd6`.

**The max at 64 concurrent does not hold either way.** The PR's series had it
rising, 31.2 → 36.4 ms, higher in eight pairs of ten. This one has it falling,
40.4 → 29.9 ms, higher in two. Neither establishes a change.

**GET 64 MiB came out −3.4 %**, higher in three pairs. A 64 MiB body never
takes the new path: it fails the first check, the size of one frame. POST came
out +0.6 %.

**A first series was discarded.** It ran while other sessions on the machine
were building: the compiler server alone held two cores in its worst runs, and
other processes held 3.2 – 10.1 cores on average per run. Its ranges were too
wide for a baseline, 29 k – 79 k req/s at 64 concurrent for `86c7acd6`. It was
compared with `9886abfa`, whose `HTTP2/` is that of `1264be56`. Its paired
medians point the same way: +15.1 %, +33.1 % and +51.3 % at 1 / 8 / 64
concurrent, higher in 8, 9 and 10 of 10; the Kestrel control +1.5 %; the max
at 64 +2.5 %, higher in five.

### What is not done

- **Our client still gets more out of Kestrel than out of our server**: 119.6 k
  against 94.2 k req/s. Where the rest goes is not established. The
  instrumented build leaves two candidates, the read loop's CPU (about 4.2 µs
  per request) and the time from `Task.Run` to a handler's start (5 – 24 µs).
  Neither has been tried.
- **Candidate A**, no timer and linked CTS per read, was within the noise and
  is not in #202.

## 2026-11-03 — The server sends outside the write lock (Hermod#217, #222): our server gives our client nearly what Kestrel does

Hermod `1264be56` → `b8d24be3`, Styx `8410073a` → `5f09dd47`. The range:

- **Hermod#217:** the server sends its buffered frames outside the write lock,
  as soon as the transport is free.
- **Hermod#222:** #217 could lose a send. The h2bench series for this pin bump
  found it; see below.
- **Hermod#204 – #207, #212, #214 – #216, #218, #220:** SSH and SFTP:
  forwarding and ProxyJump on the client façade, half-closes through the
  forwarding relays, SFTP symbolic links and `lsetstat`, host certificates asked
  for first, private keys in every cipher `ssh-keygen` writes, SFTP served
  session by session. `SSH/` and its tests only.
- **Hermod#208:** HTTP/3 lets go of tunnels, WebTransport sessions and their
  streams. `HTTP3/`, `QUIC/` and their tests only.
- **Hermod#209, #210, and `0f595ac4` on master:** DNS: SVCB and HTTPS refuse a
  record that is not self-consistent, a stream answer cut off by an orderly
  close is asked again, and a stream reader closes its own connection. `DNS/`
  and its tests only.
- **Hermod#213:** the HTTP/3 hardening tests hold on a loaded machine, with a
  `FakeTimeProvider` under `HermodTests/Helpers/`. No HTTP/2 test uses it.
- **Hermod#221:** `HTTP1/README.md` only.
- **Styx:** COSE, and `StatusSchedule`. ECDSA signatures on P-256, P-384 and
  P-521 are verified by the platform instead of Bouncy Castle, a certificate in
  a `COSE_X509` is read only if it is DER, a SHA-1 thumbprint is refused for
  the reason that is true, and a Partial IV beside an IV is refused.
  `StatusSchedule` tells of a status change once when it is read while a status
  is inserted. The HTTP/2 stack uses none of these.

Nothing outside #217 and #222 touches `HTTP2/`, `HTTP/` or
`HermodTests/HTTP2/`. At `b8d24be3`, those trees are those of #222's branch,
`db0ab809`.

### First: the GET −3.4 % of the previous entry is noise

The previous entry left GET 64 MiB at −3.4 %, higher in three pairs of ten,
although a 64 MiB body never takes #202's path. An A/A test asks how often ten
pairs of one build against itself show that much.

Twenty rounds of `throughput` alone, each run in a process of its own. Three
arms, the order rotating by one each round: `1264be56` from two copies of one
build (A and B), and `86c7acd6` (P). Other processes held 7 – 46 cores on
average per run, so h2bench ran at the High priority class, set right after
start, well inside the warmup. Two series at normal priority were given up:
their ranges were too wide to say anything.

| | paired median | first arm higher |
|---|---|---|
| A against B, the same build | −0.5 % | 8/20 |
| A against P | −0.3 % | 10/20 |
| B against P | +0.7 % | 11/20 |

The median of ten A/B pairs, drawn at random from the twenty rounds, fell
between −5.4 % and +2.1 % in 90 % of 20 000 draws, and at or below −3.4 % in
15 % of them. The same build shows −3.4 % against itself about one time in
seven, and `1264be56` is level with `86c7acd6` when measured directly. So #202
did not slow GET down, as far as can be told. Whether #195 and #197 did, the
2 – 3 % their entries left open, was not tested.

### Where the server's time went

A temporary instrumented build, not committed, stamped each request at every
stage on one clock. In h2bench, client and server share a process, so the
stages line up across both sides. Five runs of `requests`, our client against
our server, 64 concurrent, at `1264be56`:

| per response, mean | µs |
|---|---|
| server: waiting for the write lock | 44 – 49 |
| server: holding it | 5 |
| server: from leaving the lock until the flush that carries it is done | 123 – 137 |
| server: from reading the request's HEADERS until its response is flushed | 179 – 218 |
| client view, HEADERS buffered until the response's HEADERS are read: our server | 618 – 665 |
| the same against Kestrel (our client, `control`) | 548 – 564 |

One flush took 48 – 53 µs: a TLS record and a socket send on loopback. It
carried 16 – 19 responses.

So nine tenths of a response's time in the server went to the write path. The
flush was made under the write lock, and every writer behind it waited for it.
Only the last writer waiting flushed, so the first response of a burst went out
only with the last one.

A switchable prototype tried two policies, in five interleaved rounds:

| 64 concurrent | base | 1: a writer sends as soon as no send runs | 2: only the last writer waiting sends |
|---|---|---|---|
| req/s | 85 397 | 105 326 (+20.4 %, 5/5) | 95 487 (+8.5 %, 4/5) |
| time in the server | 200 µs | 92 µs | 107 µs |

Both send outside the lock. Policy 1 is #217.

### What #217 does

`HTTP2FrameWriter` gets `SendOutsideTheLock`, and the server sets it:

- A writer still writes into the buffer under the write lock.
- A writer leaving the lock starts a send if none is running and no batch is
  open. Meanwhile the next writer takes the lock.
- What is written during a send stays in the buffer. The sender takes it once
  its send is done, and goes on until nothing more has gathered.
- The writer that starts a send makes it. No write is handed to another thread;
  a handoff is what made the queued writer of 2026-07-25 ten times slower.
- A batch holds the sends back, as it held the flushes. The sender also stops at
  an open batch.
- A write too large for the buffer, a forced flush (a GOAWAY) and `CloseAsync`
  wait for the send that runs, under the lock, so the transport has one writer
  at a time.
- The signal that the transport is free again is made only by the first writer
  that waits for it. A send nobody waits for allocates nothing. The first
  version made one per send, and came out 2.8 % slower at 1 concurrent, with
  88 bytes more per request.

The client keeps the flush under the lock, which is the default. Its request
starts in line already share one batch (#197). Its tests build their races on a
write that holds the lock while the transport holds the write: with sending
outside the lock, 11 of them lost their premise. Sending outside the lock has
not been measured for the client.

`FrameWriterTests` runs what holds in both modes in both: 8 tests, 16 cases.
The two tests of the last-writer rule stay, for the client's mode. Six tests
are new, with a transport that can hold a write. In `ServerWriteBatchingTests`,
`HeadersQueuedBehindOneAnother_GoOutInOneWrite` (eight HEADERS queued at the
lock go out in one write) gave way to
`ResponsesWrittenDuringASend_GoOutTogetherAfterIt`: it holds the server's first
send on the transport, sees all eight responses in the buffer while the send
waits, and sees them go out together after the release.

Each rule fails a test when taken out:

| rule taken out | fails |
|---|---|
| the send is made outside the lock | 5, the server test among them |
| the sender takes what gathered meanwhile | 3 – 4 |
| a large write waits for the send that runs | `AWriteLargerThanTheBuffer_WaitsForTheSendThatRuns` |
| a forced flush waits for the send that runs | `AForcedFlush_WaitsForTheSendThatRuns` |
| the sender stops at an open batch | `AnOpenBatch_StopsTheSendThatRuns` |
| no send starts while a batch is open | `AnOpenBatch_HoldsTheFlushUntilItEnds(True)`, `AnAbandonedBatch_LetsTheWritersAfterItFlush(True)` |

At `e0a9413e`, the #217 merge, every gate passed: `Tests.HTTP2` 696/696,
`run-tests.sh` 49/49, h2spec 146/146 over h2 and over h2c.

### The bench found a lost send (Hermod#222)

The first h2bench series for this pin bump paired `e0a9413e` with `1264be56`,
ten full default runs each, at normal priority. Four of the ten runs of
`e0a9413e` failed, and none of `1264be56`: three in `requests`, one in `probe`.
Each failed run took 283 – 345 s, where the others took 189 – 202 s, and each
ended the same way:

```
HTTP2RequestNotProcessedException: Server sent GOAWAY (lastStreamId=105635, NO_ERROR)
```

GOAWAY NO_ERROR is the server's idle timeout, 120 s. The client was waiting for
a response that never came, so it sent nothing, and the server took the
connection for idle.

**The gap.** After its send, the sender took two steps, each under the gate the
writers write under:

1. look for what had gathered, and take it unless a batch held it back;
2. `ReleaseTransport`: `sending = false`.

A writer that left between the two found `sending` still true, and started no
send. Then the sender gave the transport back, and what that writer had written
stayed in the buffer until the next writer came. With one request in flight, no
next writer came: the response waited for the idle timeout. With 64 in flight,
the next response usually carried it along, but the last of a burst could
still wait. A batch that ended in the same gap was lost the same way: it found
the send still running, and the sender had stopped because of that batch.

**Why #217's own series did not show it.** The PR's series ran at the High
priority class, because of the load from other processes. There the sender was
not preempted between its two steps. This series ran at normal priority, with
other processes holding 3 – 19 cores on average per run.

**#222** takes the two steps as one: the sender looks for more and gives the
transport back in the same gate section (`EndSend()`), and sets the waiters'
signal once the gate is left. A writer that leaves after that section finds no
send running and starts its own; one that wrote before it is taken.
`ReleaseTransport` uses the same `EndSend()`; its other callers hold the write
lock, so no writer can land in their gap. The failure path in `SendAsync` does
the same, for consistency.

**The test.** `FrameWriterTests.AWriterLeavingAsASendEnds_IsNeverLeftBehind`
lands in the gap on purpose, by reflection on the writer's private state. One
writer starts a send on a thread of its own. The second takes the write lock,
then takes the gate as soon as the sender has looked; that moment is visible,
because the sender puts the buffer it sent back as the spare. Holding the gate,
the second writer writes and leaves in one go: the test's transport completes
every write at once, so all of it is done before the gate is left. After the
first writer is done, both frames must be on the transport, for 2 000 rounds.

Against `e0a9413e`'s frame writer, the test fails in the first rounds: 10 of 10
runs on Windows and 5 of 5 on Debian 13 (WSL), always in round 1 or 6. With
#222 it passes all 2 000 rounds in about 0.4 s, 20 of 20 runs.

**The first series is discarded.** Its four failed runs lack the scenarios
they failed in, and other processes held up to 19 cores on average per run.
The series below measures #217 and #222 together, which is what this pin bump
brings; `e0a9413e` alone cannot be measured cleanly.

### Verified at the new pin

- build: 0 errors
- `Tests.HTTP2`: 697/697 on Windows, at `b8d24be3` (was 696: the new test).
  #222's branch passed 697/697 on Windows and three times on Debian 13 (WSL).
- `run-tests.sh`: 49/49 harness runs, at `b8d24be3`
- h2spec: 146/146 over h2 and over h2c, at `b8d24be3`
- headless Chrome and Edge (`tools/browser-interop.ps1`): 4/4 each,
  4× `/slow` in 2.0 s
- h2load on Debian 13 (WSL, `tools/h2load.sh`): 20 000 of 20 000 in each
  of the three scenarios, 90.6 % header savings (90.4 % at 100 × 100)
- `h2interop`: not re-run; the client's mode is unchanged. Autobahn: not
  re-run; it drives `WebSocketConnection` over a plain TCP tunnel, which does
  not go through the frame writer.

### h2bench, ten pairs

Each full default run of `db0ab809`, whose `HTTP2/` is that of `b8d24be3`, was
paired with a run of `1264be56`, and the order alternated from pair to pair. At
normal priority. .NET 10.0.14, 16 logical cores. Other processes held 2.8 –
3.1 cores on average per run. All 20 runs passed.

| median (range) | `1264be56` | `b8d24be3` | `b8d24be3` higher in |
|---|---|---|---|
| requests/s, 1 concurrent | 11 258 (10 958 – 11 608) | 11 441 (10 536 – 11 936) | 7/10 |
| requests/s, 8 concurrent | 47 408 (46 376 – 47 942) | 54 251 (53 682 – 54 842) | 10/10 |
| requests/s, 64 concurrent | 105 867 (102 373 – 107 972) | 127 401 (123 302 – 132 419) | 10/10 |
| p50 / p99 at 64 | 0.540 / 1.57 ms | 0.413 / 1.54 ms | 0/10, 2/10 |
| max at 64 | 30.0 ms (17.3 – 36.1) | 31.0 ms (20.6 – 45.9) | 7/10 |
| CPU per request at 1 / 8 / 64 | 150 / 86 / 52 µs | 148 / 76 / 50 µs | 3, 0, 3 of 10 |
| bytes per request at 1 / 8 / 64 | 7 744 / 8 856 / 9 075 | 7 744 / 8 319 / 8 696 | level, 0, 0 of 10 |
| `HttpClient` → our server, 64 | 62 377 | 63 116 | 8/10 |
| `HttpClient` → Kestrel, 64 | 62 511 | 62 211 | 3/10 |
| our client → Kestrel, 64 | 133 559 | 132 451 | 2/10 |
| probe at 64, onto the wire, p50 | 0.064 ms | 0.052 ms | 1/10 |
| probe at 64, waiting for the response, p50 | 0.473 ms | 0.353 ms | 0/10 |
| probe, `HttpClient` → our server / → Kestrel, p50 | 0.212 / 0.230 ms | 0.212 / 0.229 ms | |
| GET 64 MiB | 291.6 MiB/s | 296.9 MiB/s | 6/10 |
| POST 64 MiB | 295.8 MiB/s | 296.5 MiB/s | 6/10 |
| frames/s, HPACK blocks/s | 19.0 M, 327 k | 19.0 M, 323 k | 4/10, 3/10 |

The paired medians at 1 / 8 / 64 concurrent are +0.9 %, +13.9 % and +21.7 %.
At 1 concurrent there is nothing to gather: a response is sent outside the lock
as before it was flushed under it. The prototype's +20.4 % at 64 concurrent
holds.

**Our server gives our client nearly what Kestrel does.** The median of the
per-run ratios, our pair over our client against Kestrel, went from 0.80 to
0.965 (0.943 – 0.998). The Kestrel control stayed level (−0.9 %), and so did
our client against Kestrel, which runs none of the changed code (−0.8 %).
Through `HttpClient` our server gained +0.8 %: there `HttpClient` is the limit,
and the two servers were level already.

**The max at 64 concurrent is no change.** 30.0 → 31.0 ms, higher in seven
pairs, with ranges that overlap almost entirely.

**This series ran on a quieter machine than the previous one.** `1264be56`
reached 105 867 req/s at 64 concurrent here and 94 217 in its own series, with
other processes at 2.8 – 3.1 cores against 3.9 – 7.5. Figures from the two
series are not comparable with each other; the pairs within each are.

### What is not done

- **Our client still gets a little more out of Kestrel than out of our
  server**: 132.5 k against 127.4 k req/s. The instrumented build of #202 left
  two candidates, the read loop's CPU and the time from `Task.Run` to a
  handler's start. Neither has been tried.
- **Sending outside the lock for the client** has not been measured. Its tests
  would need new premises first.
- **None of the gates caught #217's lost send.** The bench did, because a
  failed scenario fails its run. The gap is a few instructions wide, and the
  gates did not land in it.

## 2026-11-19 — .NET 11 with Hermod and Styx, and the client resolves with its own DNS client

Hermod `244cbfeb` → `4b8be28a`, Styx `5f09dd47` → `a6b9f9fb`, the pair
HTTP3ConformanceTests pins since `b6ab0d3`.

**The nightly was red for nine nights, and not for HTTP/2.** From 2026-11-11
to 2026-11-19, and once more started by hand, `against-hermod-master` failed at Build on both legs. Debian said
`NETSDK1045`, "The current .NET SDK does not support targeting .NET 11.0".
Windows said `NU1201`: a `net10.0` project cannot reference a `net11.0` one.
Hermod `62704cc1` and Styx `2874a327` had moved every project to `net11.0`,
and their workflows to the SDK 11.0.x. This repository was not part of that
move. The pinned jobs (h2spec, Autobahn, interop) stayed green. Interop's one
red night, 2026-11-18, was something else: four of the eight targets failed
with `SocketException: Resource temporarily unavailable`, a name lookup on the
runner, and the next night reached all eight.

**What moved:**

- `net10.0` → `net11.0` in `Directory.Build.props`, `Demo` and the eight
  projects under `tests/` that name their own;
- `ci.yml` and the four `setup-dotnet` steps of `nightly.yml` install the SDK
  11.0.x;
- `run-tests.sh`, `h2spec.sh`, `autobahn.sh`, `tools/h2load.sh`,
  `tools/autobahn-repro.sh` and `tools/browser-interop.ps1` find the builds
  under `net11.0`.

The pins had to move with it. The pinned `net10.0` Hermod would have needed a
.NET 10 runtime next to the SDK 11 on CI.

**h2interop reached none of its eight targets.** Hermod `8ba53f6e` lets every
client resolve a host name only with the DNS client it is given, never with
the resolver of the operating system. Given none, `HTTP2Client.ConnectAsync`
refuses a host name with `NameResolutionException`, and the matrix read 0/8.
`tests/h2interop` now passes `HTTP2ClientOptions.DNSClient`: one Hermod
`DNSClient` that asks the name servers the machine's network configuration
names. With it, 8/8. The other client call sites here dial `localhost`, which
needs no DNS client.

**The range, for HTTP/2.** 79 first-parent commits, mostly SSH, DNS, TOTP and
QUIC. What reaches `HTTP2/` or `HTTP/`:

- `d4c1eac8`: raw public keys (RFC 7250) over TCP. A second TLS stack beside
  `SslStream`, chosen per connection, in `HTTP2Server` and `HTTP2Client`. The
  key pins it builds on (`8ac43004`, `30dd670c`) live outside `HTTP2/`;
- `a7a82e6a`: Hermod's general WebSocket client and server open a
  WebSocket over HTTP/2 too, by extended CONNECT (RFC 8441), and a refused
  tunnel throws `HTTP2TunnelRefusedException`, which says the status;
- `8ba53f6e`: the DNS client, above;
- `cb0046bb`, `f7b00ef2`, `ce248d8d`: a TOTP challenge in `WWW-Authenticate`,
  case-insensitive ids, `HTTPRoot`. Not on the HTTP/2 path.

`19db5cad` turns Nagle's algorithm off in `ATCPClient` and `ATCPServer`. The
HTTP/2 stack set `NoDelay` on both ends already.

**702 tests, not 697.** The filter `FullyQualifiedName~Tests.HTTP2` picks up
five new tests outside `HermodTests/HTTP2/`: three in
`Tests.TLS.KeyPins.KeyPinHandshakeTests` and two in
`Tests.TLS.KeyPins.RawPublicKeyOverTCPTests`, each named `HTTP2_…`. They run an
HTTP/2 server and client over key pins and raw public keys, so they belong in
the count, by their names rather than their namespace. `WebSocketOverHTTP2Tests`
(namespace `Tests.HTTP.WebSockets`) does not match the filter and is not
counted.

### Verified at the new pin

- build: 0 errors, Debug and Release, SDK 11.0.100
- `Tests.HTTP2`: 702/702 on Windows
- `run-tests.sh`: 49/49
- h2spec: 146/146 over h2 and over h2c
- headless Chrome and Edge (`tools/browser-interop.ps1`): 4/4 each, 4×
  `/slow` in 2.0 s
- h2load on Debian 13 (WSL, SDK 11.0.100, `tools/h2load.sh`): 20 000 of
  20 000 in each of the three scenarios, 90.6 % header savings (90.4 % at
  100 × 100)
- `h2interop`: 8/8 with the DNS client
- Autobahn: not re-run here; the nightly runs it on the new pin.

h2bench is measured in the next entry.

## 2026-11-19 — h2bench on .NET 11: the runtime costs our code a third to a half more CPU per request

The previous entry moved the stack to .NET 11 and the pin from `244cbfeb` to
`4b8be28a` in one step. This one measures it, and pulls the two apart.

**The full series.** Ten pairs of full default runs, `244cbfeb` on .NET
10.0.15 against `4b8be28a` on .NET 11.0.0, the order alternating. All 20 runs
passed. The machine was busy, with other sessions running their gates: 6.1 –
10.5 cores in use on average per run, h2bench's own included, sampled every
2 s from `Win32_PerfFormattedData_PerfOS_Processor`. (`typeperf` would have
needed the localized counter names.) Pair by pair:

| | `244cbfeb`, .NET 10 | `4b8be28a`, .NET 11 | paired | higher |
|---|---|---|---|---|
| requests/s, 1 concurrent | 8 151 | 9 362 | +17.1 % | 9/10 |
| requests/s, 8 concurrent | 40 790 | 43 780 | −1.7 % | 4/10 |
| requests/s, 64 concurrent | 114 984 | 98 220 | −9.6 % | 1/10 |
| p50 at 64 concurrent | 0.443 ms | 0.508 ms | +11.8 % | 10/10 |
| CPU per request, 1 / 8 / 64 | 198 / 95 / 54 µs | 281 / 130 / 69 µs | +41 / +42 / +26 % | 9, 10, 9 of 10 |
| our client → Kestrel | 101 631 | 103 997 | −0.0 %; CPU +49 % | 5/10 |
| `HttpClient` → our server | 57 357 | 49 287 | −6.5 % | 2/10 |
| `HttpClient` → Kestrel | 56 243 | 57 205 | −1.6 % | 4/10 |
| GET / POST 64 MiB | 217 / 225 MiB/s | 230 / 232 MiB/s | +4.2 / +2.6 % | 8, 7 of 10 |
| HPACK blocks/s, frames/s | 284 k, 13.4 M | 291 k, 14.1 M | +0.7 / +14 % | 5, 6 of 10 |

The ranges were wide (64 concurrent at .NET 11: 45 848 – 105 989), and so were
the old arm's. What stood out was the CPU per request: up by a quarter to a
half wherever our code runs, while `HttpClient` → Kestrel, which runs none of
it, rose 2.8 %. A pin of 79 commits and a new runtime could each have done
that.

**Three builds pull them apart.** `244cbfeb` was built a second time with
`net10.0` replaced by `net11.0` throughout, from `git archive` of the same
commits. Ten rounds of `requests` and `control` over `old` (`244cbfeb`, .NET
10), `old11` (`244cbfeb`, .NET 11) and `new` (`4b8be28a`, .NET 11), the order
rotating from round to round, 6.8 – 9.2 cores in use per run. Medians:

| | `old` | `old11` | `new` |
|---|---|---|---|
| requests/s, 1 concurrent | 9 823 | 11 550 | 11 509 |
| requests/s, 8 concurrent | 49 682 | 49 477 | 49 530 |
| requests/s, 64 concurrent | 133 706 | 116 690 | 116 715 |
| p50 at 64 concurrent | 0.400 ms | 0.464 ms | 0.464 ms |
| CPU per request, 1 / 8 / 64 | 169 / 81 / 50 µs | 265 / 124 / 69 µs | 261 / 123 / 68 µs |
| cores busy at 1 concurrent | 1.7 | 3.1 | 3.0 |
| our client → Kestrel | 133 219 | 116 126 | 116 549 |
| `HttpClient` → our server | 62 304 | 57 861 | 58 598 |
| `HttpClient` → Kestrel | 63 273 | 60 999 | 60 806 |

`old` → `old11` is the runtime alone: every row except 8 concurrent moved in
10 of 10 rounds (or 0 of 10), +19.1 % at 1 concurrent, −11.7 % at 64, CPU
+54 / +53 / +37 %, our client against Kestrel −12.5 % at CPU +58 %. `old11` →
`new` is the pin alone: nothing moved by more than 2.5 %, and no row was
higher in more than 6 of 10 rounds. **The pin is neutral. .NET 11 is the
whole effect.**

**The runtime, not the compiler.** `old` and `old11` were compiled by the same
SDK 11.0.100 against different reference packs, and both Hermod DLLs carry the
same 1 229 compiler-generated async state machines, so runtime async is not in
play. To be sure, the `net10.0` build was run unchanged, with only its
`runtimeconfig.json` pointed at 11.0.0. Six pairs of `requests` against the
same build on 10.0.15: +17.2 % at 1 concurrent (6/6), −0.0 % at 8, −11.9 % at
64 (0/6), CPU +55 / +52 / +35 %. Same IL, same numbers.

**Most of the extra CPU is the thread pool spinning.** Single runs of
`requests` on `new`, five seconds of warmup, three measured:

| | 1 concurrent | 8 concurrent | 64 concurrent |
|---|---|---|---|
| default, two runs | 11 257 / 11 757 req/s, 269 / 266 µs | 49 984 / 45 034, 124 / 129 µs | 115 497 / 111 792, 72 / 74 µs |
| `DOTNET_ThreadPool_UnfairSemaphoreSpinLimit=0`, two runs | 9 434 / 9 431, 157 / 161 µs | 45 204 / 42 053, 68 / 70 µs | 117 120 / 109 822, 34 / 43 µs |
| `DOTNET_TieredPGO=0` | 10 449, 287 µs | 43 651, 143 µs | 96 439, 84 µs |

Without the spinning, the CPU per request halves, below even .NET 10's, and
the gain at 1 concurrent goes with it: that gain was bought with the spinning,
3.1 cores busy for one request in flight. At 64 concurrent the switch changes
nothing. The −12 % there is not spinning, and what it is was not looked for
further.

**It hits our code harder than the BCL's.** `HttpClient` → Kestrel loses
4 % on .NET 11 at 3 % more CPU. Our client against Kestrel loses 12.5 % at 58 %
more, and our pair 11.7 % at 37 %. Both roles hand work between threads with
`SemaphoreSlim`, `Task.Run` and `TaskCompletionSource`, so that is where a
guess would start. None was tested.

**Our server gives our client what Kestrel does.** The ratio of our pair to
our client → Kestrel, per round, was 1.00 in all three builds (`old` 0.98 –
1.06, `old11` 1.00 – 1.05, `new` 0.93 – 1.07). The 0.965 of 2026-11-03 came
from a different series.

**Two series of one build, the same afternoon, a fifth apart.** `new` gave
98 220 req/s at 64 concurrent in the full series and 116 715 in the
three-build one. The full series ran while other sessions ran their gates.
Neither is wrong, and neither compares with the other. CLAUDE.md's baseline
table is the full series, because only it has every scenario; its 64-concurrent
figure is the low one.

### Not done

- **Why .NET 11 costs 12 % at 64 concurrent.** Spinning is ruled out for that
  part; a profile of `old` against `old11` would be the next step.
- **Whether to turn the spinning down.** `UnfairSemaphoreSpinLimit=0` is a
  process-wide knob for the host, not something a library sets, and it trades
  latency at low concurrency for CPU. Nothing was changed.
- **Debian.** Everything here is Windows. The h2load run on Debian 13 (WSL)
  in the previous entry was on .NET 11 and completed all requests, but it
  measures no CPU.

## 2026-11-20 — Profiled: the extra CPU is the new spurious-dispatch spinning, the 64-concurrent loss is still open

The previous entry left two things open: where .NET 11's extra CPU goes, and
why it costs 12 % at 64 concurrent. Everything here runs one binary, the
`net10.0` build of `244cbfeb`'s h2bench, once on 10.0.15 (`old`) and once with
its `runtimeconfig.json` pointed at 11.0.0 (`on11`). Same IL on both sides.
Windows, 16 logical cores, the machine shared with other sessions.

**`dotnet-trace` 10.0.750501 cannot attach to a .NET 11 process.** Against
11.0.0 it never got past session start, and it hung until it was killed. The
traces were therefore switched on at process start, by environment variable:
`DOTNET_EnableEventPipe=1`, with the SampleProfiler and the runtime provider at
keywords `0x14C14FCCBD`, level 4. A small analyzer on TraceEvent cut each trace
to the measured window of the 64-concurrent phase, by wall clock against the
benchmark's own output lines. It then weighted every sample with the time since
the same thread's previous one, which is the way the speedscope export weights
them. The SampleProfiler suspends the runtime for every sample, so the
throughput of a traced run is not a benchmark figure. Three pairs ran
interleaved; one `on11` run was disturbed (43 918 req/s, a tenth of the samples)
and is left out.

| 64 concurrent, µs of thread time per request | `old` | `on11` |
|---|---|---|
| work: `ThreadPoolWorkQueue.Dispatch`, inclusive | 44.7 / 42.5 | 42.8 / 44.4 |
| thread pool workers spinning, managed, in `LowLevelLifoSemaphore` | 28.5 / 26.0 | 42.0 / 41.5 |
| lock slow paths, inclusive | 18.4 / 17.2 | 6.7 / 7.7 |
| lock contention events per 1 000 requests | 11.5 / 10.2 | 28.2 / 29.3 |
| req/s while traced | 112 345 / 115 392 | 105 759 / 104 227 |

- **Our code does not cost more.** The work dispatched by the thread pool,
  which is everything the client and the server do for a request, takes the
  same thread time on both runtimes.
- **The thread pool's idle path does.** .NET 11 rebuilt how a worker waits.
  `LowLevelLifoSemaphore.WaitForSignal` became `WaitAsWaiter` / `Block`, and the
  workers spin about 15 µs longer per request.
- **`Monitor` runs on `System.Threading.Lock` in .NET 11.** The stacks show it
  directly: `Monitor.Enter` → `Lock.Enter` → `Lock.TryEnterSlow`, where .NET 10
  went to the native `Monitor.Enter_Slowpath`. The new path spins less and
  blocks sooner. That gives nearly three times the contention events, at less
  than half the thread time. The contention sits in the monitors inside the two
  `SemaphoreSlim`s behind `HTTP2FrameWriter.EnterAsync` (`writeLock`) and
  `HTTP2ClientConnection.EnterStartAsync` (`requestStartLock`), and in
  `HTTP2StreamManager.AnyOutboundPending`. Those are the serialized sections of
  the path, so a hand-over that blocks there looked like the cause.

**The `Monitor` hypothesis is refuted.** `DOTNET_Lock_SpinCount=400` takes
effect: read back by reflection, `Lock.s_maxSpinCount` goes from 22 to 400. Two
traced runs each, `on11` against `on11` with the knob:

| 64 concurrent | req/s while traced | contention per request |
|---|---|---|
| `on11` | 104 366 / 99 271 | 0.023 / 0.022 |
| `on11`, `Lock_SpinCount=400` | 101 749 / 99 345 | 0.001 / 0.001 |

The contention falls by a factor of twenty, far below even .NET 10's 0.012, and
the throughput does not move. Five untraced rotating rounds agree: with the knob
the median rose 3.2 %, higher in 3 of 5 rounds, and the per-round ratios ran
from 0.94 to 1.12. In the same rounds `old` was ahead by 11.2 % in all five. The
new wake cooldown (`DOTNET_ThreadPool_UnfairSemaphoreWakeCooldown=0`) changed
nothing either (−1.6 %, 2 of 5).

**The extra CPU is `SpuriousDispatchNoSpinThreshold`.** .NET 11 has two thread
pool knobs that .NET 10 does not: the wake cooldown above, and
`ThreadPool.SpuriousDispatchNoSpinThreshold`, default 10. Ten rotating rounds of
untraced `requests`, with the knob at 0 and at 30 000 next to the two
baselines. Values above 32 767 are silently ignored: 1 000 000 read back as 10,
and the first start of this series was stopped for it.

| CPU µs per request, median of 10 | 1 concurrent | 8 concurrent | 64 concurrent |
|---|---|---|---|
| `old` | 181 | 86 | 51 |
| `on11` | 269 | 124 | 68 |
| `on11`, threshold 0 | **157** | **79** | **40** |
| `on11`, threshold 30 000 | 275 | 128 | 71 |

| req/s, paired per round | 1 concurrent | 8 concurrent | 64 concurrent |
|---|---|---|---|
| `on11` / `old` | 1.128 (8/10 higher) | 0.997 (5/10) | 0.940 (2/10) |
| `on11`, threshold 0 / `old` | 0.997 (5/10) | 0.973 (1/10) | 0.990 (5/10) |
| `on11`, threshold 0 / `on11` | 0.878 (2/10) | 0.989 (3/10) | 1.025 (7/10) |
| `on11`, threshold 30 000 / `on11` | 0.994 (4/10) | 1.024 (8/10) | 1.002 (5/10) |

With the threshold at 0, the CPU per request falls below .NET 10's at every
level, and .NET 11's gain at 1 concurrent goes with it, to 0.997 of `old`. Both
were the same thing: a worker that keeps spinning takes the next request sooner,
and costs a core for it. This is the mechanism the previous entry found with
`UnfairSemaphoreSpinLimit=0`, now located in the knob that is new in .NET 11.

**The loss at 64 concurrent is not explained.** In this series it was 6 %, not
12 %, and the machine was restless. Rounds 2, 6 and 9 each had one arm hit by a
load spike, with a ratio of 0.51 – 2.56 against its partner. With the threshold
at 0, 64 concurrent rose 2.5 % against `on11`. Paired with `old` over the seven
undisturbed rounds, it gave 0.96, against `on11`'s 0.95. That is no difference
this series can resolve. What remains is of the order that `HttpClient` →
Kestrel loses on .NET 11 (4 %).

### Ruled out

- **Our code:** the dispatched work takes the same thread time.
- **`Monitor` on `Lock`:** contention ÷20, throughput unchanged.
- **The new wake cooldown:** no effect.
- **GC and allocation:** the same per request on both runtimes. A startup-hook
  sampler showed it earlier, and the traces agree, at 10.7 – 11.0 gen0 GCs per
  10 000 requests on both.

### Not done

- **The rest of the 64-concurrent loss.** Settling a 2 – 6 % effect needs a
  quieter machine or many more rounds than ten. With per-round noise at ±7 %,
  this series could not.
- **Setting the threshold.** It is a process-wide knob for the host, not
  something a library sets. `DOTNET_ThreadPool_SpuriousDispatchNoSpinThreshold=0`
  trades about 12 % of the throughput at 1 concurrent for 40 % less CPU per
  request. Nothing was changed in Hermod or in the demo.
- **Debian.** Everything here is Windows.

## 2026-11-20 — The demo host sets the threshold to 0: +25 % at 64 streams on one connection, under Linux

The previous entry left the threshold to the host. The demo is a host, so
`Demo/HTTP2.Demo.csproj` now sets it, as a `RuntimeHostConfigurationOption`
for `System.Threading.ThreadPool.SpuriousDispatchNoSpinThreshold` = 0. It
lands in `HTTP2.Demo.runtimeconfig.json`. Read back by reflection, the
runtimeconfig value takes effect, and
`DOTNET_ThreadPool_SpuriousDispatchNoSpinThreshold` still overrides it, so one
build gives both arms. Hermod is unchanged.

**Measured with h2load, not h2bench.** h2bench runs its client and server in
one process and never starts the demo. So the demo ran inside WSL (Debian 13,
.NET 11.0.0, 16 cores) under h2load, on ports 9643/9280, away from the shared
8443/8080. One build, with the threshold at 0 from the runtimeconfig and at the
default 10 by environment. Twelve rounds, the order alternating, and each run
warmed up with 100 000 requests first. The demo's CPU time comes from
`/proc/<pid>/stat`. All 4.9 million requests succeeded. The demo writes a
console line per request, which went to `/dev/null`. It is in every figure, in
both arms alike.

| h2load, TLS | req/s, 10 → 0 | 0 / 10, per round | CPU µs per request, 10 → 0 |
|---|---|---|---|
| 1 connection, 1 stream | 4 146 → 3 819 | 0.916 (0/12 higher) | 348 → 280, 12/12 lower |
| 1 connection, 8 streams | 28 773 → 28 829 | 0.997 (6/12) | 75 → 58, 12/12 lower |
| 1 connection, 64 streams | 87 645 → **108 456** | **1.251 (12/12, 1.15 – 1.28)** | 53 → **33**, 12/12 lower |
| 10 connections × 32 streams | 210 721 → 209 478 | 0.987 (5/12) | 34 → 34 |

- **At 64 streams on one connection the threshold at 0 wins outright:** a
  quarter more requests at 38 % less CPU, in every round. This is the load at
  which h2bench shows .NET 11's −12 %. Under Windows, in h2bench, the same
  switch gained 2.5 %. Whether the difference is the platform, the separate
  client process, or both, was not separated.
- **One stream at a time loses 8 %,** at 19 % less CPU: the latency the
  spinning bought.
- **Eight streams:** throughput level, CPU −23 %.
- **Ten connections:** nothing either way. There the workers are busy anyway,
  and nobody is woken for nothing.

The 49 harness runs pass with the switch set (Windows, Git Bash).

### Not done

- **The demo on .NET 10 under Linux.** Without it, this does not say whether
  the threshold accounts for all of .NET 11's loss at 64 concurrent there, or
  only some of it.
- **h2bench.** It does not start the demo, and its own runtimeconfig is
  untouched. Its figures stay comparable with the series before.

## 2026-11-20 — The demo on .NET 10 under Linux: .NET 11 costs 22 % at 64 streams, the threshold at 0 gives back all but 4 %

The previous entry left open whether the threshold accounts for all of .NET
11's loss under Linux. This answers it, with the same setup: h2load inside WSL
(Debian 13, 16 cores), ports 9643/9280, a warmup of 100 000 requests per run,
the demo's CPU from `/proc/<pid>/stat`. Four arms, the order rotating from
round to round, twelve rounds, all 48 runs complete:

- **net10**: the demo of `7340def` (pin `244cbfeb`, `net10.0`) on 10.0.15;
- **o11**: the same binary, its runtimeconfig pointed at 11.0.0, the threshold
  at its default;
- **o11z**: the same binary on 11.0.0, the threshold at 0 by environment;
- **new**: the demo of `3af379d` (pin `4b8be28a`, `net11.0`), the threshold at
  0 from its runtimeconfig.

The runtime each run actually loaded was read from its mapped files. The demo's
source is the same in both commits, so net10, o11 and o11z run the same IL.

| h2load, TLS, req/s (CPU µs per request) | net10 | o11 | o11z | new |
|---|---|---|---|---|
| 1 connection, 1 stream | 4 067 (359) | 4 139 (361) | 3 829 (279) | 3 903 (273) |
| 1 connection, 8 streams | 30 396 (68) | 27 601 (78) | 28 568 (56) | 29 365 (57) |
| 1 connection, 64 streams | 107 253 (49) | 83 444 (55) | 103 080 (35) | 106 056 (35) |
| 10 connections × 32 streams | 194 325 (37) | 200 834 (34) | 200 287 (34) | 204 010 (33) |

Medians of the per-round ratios, with the rounds the first arm was faster in:

| | o11 / net10 | o11z / net10 | o11z / o11 | new / o11z |
|---|---|---|---|---|
| 1 stream | 1.011 (7/12), CPU 1.00 | **0.921 (1/12)**, CPU 0.78 | 0.925 (3/12) | 1.026 (8/12) |
| 8 streams | **0.907 (0/12)**, CPU 1.16 | 0.943 (2/12), CPU 0.83 | 1.046 (8/12) | 1.013 (7/12) |
| 64 streams | **0.781 (1/12)**, CPU 1.11 | 0.959 (4/12), CPU 0.72 | **1.267 (12/12)** | 1.037 (7/12) |
| 10 connections | 1.028 (7/12), CPU 0.93 | 1.031 (8/12), CPU 0.92 | 1.031 (9/12) | 0.953 (4/12) |

- **Under Linux, .NET 11 costs the demo 22 % at 64 streams on one
  connection, and 9 % at 8.** That is more than h2bench's −12 % under Windows,
  at far less extra CPU: +11 – 16 %, where h2bench showed +37 – 58 %. The gain
  at one stream that h2bench showed (+19 %) does not appear here: +1 %, at the
  same CPU.
- **The threshold at 0 gives back most of it, not all.** At 64 streams the
  loss shrinks to 4 %, at 8 streams to 6 %, both at CPU well below .NET 10's
  (−28 % and −17 %). At one stream it costs 8 % against .NET 10, at 22 % less
  CPU. So the spinning explains the CPU, and most of the throughput lost where
  one connection carries many streams. A residue of 4 – 8 % remains, and
  nothing here locates it.
- **Ten connections:** level in every arm. The workers are busy anyway.
- **The pin is neutral:** `new` and `o11z` are level within 5 %, with no
  consistent direction. o11z / o11 repeats the previous entry's +25 % at 64
  streams as +27 %, 12/12.

### Not done

- **The residue.** Neither a trace under Linux nor a second knob was tried.
  The traces of 2026-11-20 were taken under Windows, in h2bench.
- **Nothing changed in the demo or in Hermod.** The knob stays at 0; at one
  stream it costs 8 %, and the demo serves its many-stream case better with it.

## 2026-11-21 — The Autobahn kill of 2026-11-20 names its consumer: wstest, at 16.6 GiB, against 63 MiB for our echo server

*The Autobahn nightly was a memory kill after all* (2026-10-29) left one
question open: which process took the memory. `OOMKilled` names the victim, not
the consumer. The kernel report that `tests/autobahn.sh` captures was to settle
it "on the next night that dies". That night was **2026-11-20**: the nightly
at `3af379d` (pin `4b8be28a`, .NET 11.0.0). Its other five jobs were green:
h2spec on both platforms, interop, and `against-hermod-master` on both.
GitHub removes failed runs automatically, so the run itself is gone, as the
run of 2026-10-10 is, and so are the nine red nights before it (see the
2026-11-19 entry). Its kernel report, the timestamped Autobahn step and the
echo server's log are kept in
[`docs/evidence/2026-11-20-autobahn-oom/`](evidence/2026-11-20-autobahn-oom/README.md).

**The kill has the same signature as on 2026-10-10.** The fuzzing client died
early in section 12.4, this time in **12.4.4**, which had run for **7.85 s**.
The two green nights before it finished that case in 0.50 and 0.51 s. Up to
12.4.3 the night ran at the usual pace.

**The kernel's table answers the question:**

| process | resident | swapped out | `oom_score_adj` |
|---|---|---|---|
| `wstest` (pid 3130, in the container) | **13.65 GiB** | **2.94 GiB** | 0 |
| `dotnet`, our echo server (pid 2978) | **63 MiB** | 6 MiB | 500 |
| `VBCSCompiler`, left over from the build | 425 MiB | 120 MiB | 500 |

The runner's 3 GiB of swap was used up (220 kB free). **wstest took the
memory.** The adjustment column closes the gap the 2026-10-29 entry pointed
out. The hosted runner starts a step's processes, our echo server among them, at
`oom_score_adj` 500, and the container's at 0. Had our server been the
consumer, it would have been the kernel's first choice of victim, not the last.

**Can our server cause the runaway without consuming the memory?** Not through
what it sends, as far as can be seen. In 12.4.x the fuzzing client sends 1 000
messages, each a slice of a 263 KB HTML file, and checks every echo against a
SHA-1 of what it sent. One wrong echo ends the case at once. So our server can
only send back what it was sent, a megabyte or so per case, not gigabytes.

**Where wstest's memory goes, measured locally.** The image is PyPy 7.3.20
(Python 2.7.18), digest `519915fb…`, as in the nightly. Two runs in the
nightly's order up to 12.4.18 (`--cases '*' --exclude '12.5.*,13.*'`), in WSL
(Debian, 62 GiB, 16 cores), at pin `4b8be28a` on .NET 11.0.0. One run was
unrestricted. In the other, wstest was limited to one CPU (`--cpus=1`), to come
closer to the runner's four cores shared with the build's leftovers. A scratch
copy of `tools/autobahn-repro.sh` passed the Docker option through. Both runs:
373 of 373 cases passed, exit 0, no runaway.

| wstest's resident memory, MiB | unrestricted | one CPU |
|---|---|---|
| after section 9 | 298 | 275 |
| after 12.1 (JSON, text) | 3 104 | 2 743 |
| after 12.2 and 12.3 (binary) | 3 322 | 2 991 |
| 12.4 (HTML, text), start → peak | 3 322 → 3 348 | 2 991 → 3 007 |
| our echo server, peak in section 12 / overall | 71 / 222 (section 9) | 72 / 223 |

12.4.4 took 0.66 and 0.63 s.

- **wstest's own 3 GiB is built in 12.1, and it is its own.** Every case there
  adds to it, 35 – 550 MiB, and **12.1.1** adds 93 – 94 MiB, where our server echoes 1 000
  messages of 16 bytes, 16 KB in all. For text payloads, wstest's `sendOne`
  decodes the *whole* test file into a Unicode string again for every message
  it sends (`payload = payload.decode('utf-8')` in `case12_x_x.py`), so a case
  allocates 1 000 copies of the file. PyPy keeps the pages it grew into, which
  is why the resident size then stays put.
- **12.4 is the other text section, and normally it runs flat.** It uses the
  HTML file and decodes it per message in the same way, but it reuses the heap
  12.1 left behind. Both deaths fell there, early in the section.
- **One CPU did not provoke it.**

**What remains open is inside wstest.** Something in PyPy's handling of 12.4's
per-message garbage can stop keeping pace, and then it takes about 1.7 GB/s
until the runner has nothing left. Since the instrumentation went in on
2026-09-19 it is known to have happened twice, against at least 52 green
nights. The exact count of nights cannot be read off GitHub, because failed
runs are removed from its list automatically. Locally it has not
happened: 2 runs in the nightly's order here, 1 on 2026-10-29, and 200 loops of
12.4.5 → 12.4.6. That is not enough runs to settle the rate. At the nightly's
rate, 3 clean runs in the nightly's order were to be expected. The loops were
not a fair trial, because their wstest started fresh, at 330 MiB.

### Not done

- **The nightly is unchanged.** Three ways to keep wstest's runaway from
  failing it, none chosen yet:
  - when the kernel report names wstest and our echo server is small, run the
    suite once more;
  - give the container a `--memory` limit, so that a runaway kills only the
    container, quickly, and leaves the runner with memory and swap;
  - split the run so that section 12.4 starts in a fresh wstest.
  The first keeps the gate meaningful only if the retry is a whole run, judged
  as one.
- **PyPy's GC knobs** (`PYPY_GC_MAJOR_COLLECT` and the like) were not tried.
  Without a way to provoke the runaway, there is nothing to measure them
  against.

### The first of the three, built the same day

`tests/autobahn.sh` now repeats a run lost to wstest's runaway, once, as a
whole run (`oom_retries=1`, `--oom-retries 0` turns it off). The script repeats
only on the kernel's own word, and only if all of these hold:

- exit 137, and `docker inspect` says `oom-killed=true`;
- the OOM report is new since the attempt began, and its `Killed process` is
  `wstest`;
- our echo server is alive, and the kernel's task table gives its pid at most
  1 GiB resident (`oom_retry_server_max_mib`).

A server that had grown is our problem, and is never repeated. The lost
attempt's files go to `attempt-<n>/` beside the report, so the artifact keeps
them. The repeat is announced three times: a `RETRY:` line, a
`::warning::` annotation on the run, and a `NOTE:` above the verdict, which
the step summary shows. The repeat is judged by the same verdict as any run.
If it is lost again, the night fails. If the server is too large, the log says
why it was not repeated. Two helpers in `tests/lib.sh` read the report:
`kernel_oom_victim` and `kernel_oom_task_rss_kib`. Against the real report of
2026-11-20 they give `wstest` and 64 280 KiB for pid 2978.

Verified in WSL with a stand-in for `docker` and `dmesg`. It replays the real
kernel report of 2026-11-20 with the pid of the echo server actually running:

| scenario | outcome |
|---|---|
| OOM, then a clean run | repeated, exit 0, the verdict marked as attempt 2's, `attempt-1/` kept |
| OOM twice | repeated once, then exit 1, "lost attempt 2 too" |
| OOM with the echo server at 1.6 GB | not repeated, exit 1, the reason printed |
| a clean run | unchanged, exit 0 |

A full real run with Docker in WSL (as root, so the kernel log was readable),
at pin `4b8be28a` on .NET 11.0.0, took the normal path: one attempt, **481/517
passing, 36 declined, no hard failures**, exit 0. It is also the first Autobahn
run on .NET 11 since the move.

## 2026-11-21 — .NET 11's residue: none at 64 streams under Linux, and under Windows it is in .NET 11's own thread pool

Two 2026-11-20 entries left a residue open. Under Linux, the demo with the
threshold at 0 stayed 4 – 8 % below .NET 10. Under Windows, h2bench at 64
concurrent kept a loss the threshold did not explain. Same binaries as there:
the `7340def` demo and the `244cbfeb` h2bench, both `net10.0`, on 10.0.15 and
with their runtimeconfig pointed at 11.0.0. Same IL in every arm.

**First, what the BCL now is.** .NET 11 compiles parts of its own libraries
with runtime async. In `System.Net.Security`, where `SslStream` lives, 4 of
10.0.15's 22 C# async state machines are left. In `System.Net.Sockets`, none
of its 4 are, and `CaptureInlinedFrameTransition…` helpers stand in their
place. `libcoreclr.so` 10.0.15 carries a `RuntimeAsync` config string, and
11.0.0 does not. So no switch turns it off, and nothing within .NET 11 can be
measured without it. It was the obvious suspect for a cost our code does not
cause.

### Linux: no residue at 64 streams

A sweep of the threshold, h2load in WSL as before, eight rounds, the order
rotating. Arms: .NET 10 and .NET 11 at the thresholds 0, 1, 2, 4 and 10. All
runs complete. Ratios to .NET 10 per round, median (rounds higher), with CPU per
request as a ratio:

| threshold | 1 stream | 8 streams | 64 streams |
|---|---|---|---|
| 0 | 0.968 (2/8), CPU 0.75 | 0.977 (3/8), CPU 0.80 | 1.059 (6/8), CPU 0.68 |
| 1 | 1.049 (5/8), CPU 0.93 | 0.928 (2/8), CPU 1.01 | 0.993 (4/8), CPU 0.72 |
| 2 | 0.990 (3/8), CPU 1.00 | 0.930 (2/8), CPU 1.05 | 1.061 (6/8), CPU 0.69 |
| 4 | 1.043 (6/8), CPU 0.94 | 0.966 (2/8), CPU 1.05 | 0.997 (4/8), CPU 0.82 |
| 10, the default | 1.031 (7/8), CPU 0.94 | 0.966 (2/8), CPU 1.05 | **0.837 (1/8)**, CPU 1.07 |

Pooled with the twelve rounds of 2026-11-20, threshold 0 against .NET 10 over
twenty rounds:

| | ratio | rounds higher | range | CPU |
|---|---|---|---|---|
| 64 streams | **0.999** | 10/20 | 0.48 – 1.53 | 0.70 |
| 8 streams | 0.972 | 5/20 | 0.62 – 1.71 | 0.82 |
| 1 stream | 0.931 | 3/20 | 0.62 – 1.33 | 0.77 |

- **The 4 % at 64 streams was noise.** That series gave 0.959, this one 1.059,
  and pooled it is level. Thresholds 1 – 4 are level there too. Only the default
  10 loses, 16 % in this series and 22 % in the last.
- **At one stream the threshold trades CPU for latency.** At 0, one stream is
  7 % below .NET 10, at 23 % less CPU. With 1 – 10 the loss is gone, at
  0.93 – 1.00 of .NET 10's CPU. Eight rounds are too few to choose among 1 – 4.
- **Eight streams stay 2 – 7 % below in every arm.** Small, and not
  separated from noise.

### Windows: 8 – 10 % at 64 concurrent, and it is .NET 11's own pool

h2bench `requests`, in-process, warmup 10 s and 5 s measured, the order
rotating, each run waiting until the machine was below 40 % load.

**Twelve rounds:** .NET 10, .NET 11 at threshold 0, .NET 11 at threshold 2.
The machine was quiet, 3 – 71 % before a run with most under 20 %, and .NET
10's figures sat close together, 126 – 134 k req/s at 64 bar three.

| | 1 concurrent | 8 concurrent | 64 concurrent |
|---|---|---|---|
| threshold 0 / .NET 10 | 1.005 (6/12), 167 vs 186 µs | 0.976 (4/12), 81 vs 88 µs | **0.916 (2/12)**, 40 vs 51 µs |
| threshold 2 / .NET 10 | **1.157 (11/12)**, 269 µs | 1.008 (7/12), 91 µs | **0.909 (3/12)**, 46 µs |

So under Windows the loss at 64 concurrent is real, and the threshold is not
what holds it. The series of 2026-11-20 had read 0.990 for threshold 0 at 64,
paired with .NET 10. That series was noisy, with .NET 10 at 52 k and 78 k in two
of its rounds, and this one does not bear it out.

**Ten rounds, the thread pool swapped:** .NET 10 and .NET 11 at threshold 0,
each also with `DOTNET_ThreadPool_UseWindowsThreadPool=1`. That replaces the
portable pool, and its rebuilt `LowLevelLifoSemaphore`, with the Windows
thread pool. A small reflection probe confirmed `UseWindowsThreadPool` as
`True` under the switch on 10.0.15 and on 11.0.0. The machine was busier
(8 – 80 % before a run).

| | 1 concurrent | 8 concurrent | 64 concurrent |
|---|---|---|---|
| .NET 11, threshold 0 / .NET 10 | 1.030 (7/10) | 0.950 (2/10) | **0.896 (3/10)** |
| .NET 11 / .NET 10, both on the Windows pool | 1.032 (8/10) | 0.987 (3/10) | **0.992 (5/10)** |
| .NET 10 on the Windows pool / .NET 10 | 0.915 (0/10) | 0.884 (0/10) | 0.886 (1/10) |

- **On the Windows pool the two runtimes are level**, at every concurrency.
  The loss at 64 concurrent is therefore in .NET 11's own, portable thread pool.
  It goes with the pool and comes back with it.
- **Runtime async is cleared.** The BCL's runtime-async code runs in both
  .NET 11 arms, on the Windows pool too, and there the gap is gone.
- **The Windows pool is no way out.** On it both runtimes run 11 – 12 % below
  .NET 10 on its own pool at 8 and 64 concurrent.

### Not done

- **Which part of the portable pool.** The spurious-dispatch threshold is one
  knob in it. `UnfairSemaphoreSpinLimit`, present in both runtimes, was not
  tried. Nor was a trace of .NET 11 on the portable pool against the Windows
  pool, which would show where the workers' time goes once the threshold no
  longer spins it away.
- **Linux at one stream.** Choosing among thresholds 1 – 4 for the demo would
  need more rounds than eight. The demo stays at 0, which is level at 64 streams
  and costs one stream 7 %.

## 2026-11-22 — The repeat did not save the night of 2026-11-21; 12.4 now starts in a fresh wstest

The nightly of **2026-11-21**, at `d2d9aea` (pin `4b8be28a`, .NET 11.0.0),
was the first scheduled night with the repeat that `a67eae8` added (see *The
first of the three, built the same day* above). Five jobs were green. Autobahn
failed, and the repeat is why it is worth writing down: it worked as built,
and it did not help. GitHub removes failed runs, so the run is gone. Its
kernel reports for both attempts, the timestamped step and the echo server's
log are kept in
[`docs/evidence/2026-11-21-autobahn-oom/`](evidence/2026-11-21-autobahn-oom/README.md).

| | attempt 1 | attempt 2, three minutes later |
|---|---|---|
| died in | **12.4.3**, 1.93 s into it | **12.4.4**, 2.21 s into it |
| the same case in the green run of `a67eae8` that day | 0.44 s | 0.48 s |
| wstest, resident / swapped out | 13.52 / 2.98 GiB | 14.81 / 1.80 GiB |
| our echo server, resident / swapped out | 63 / 6 MiB | 55 / 8 MiB |
| free swap, of 3 GiB | 0 kB | 144 kB |

Both attempts ran on the same runner, against the same echo server. The kernel
named wstest as the victim both times, so the script repeated once and then
stopped, as it should ("wstest's OOM kill lost attempt 2 too").
Up to 12.4 both attempts kept the green run's pace or ran faster. Sections
12.1 / 12.2 / 12.3 took 16.5 / 62.2 / 79.2 s and 16.3 / 62.0 / 80.4 s, against
19.5 / 63.9 / 79.5 s. Nothing in the log announces the runaway. The runner
image cannot be all of it either: `ubuntu-26.04`, `20261116.202.1`, kernel
`7.0.0-1020-azure`, the same image the green run of `a67eae8` had used at
01:17 that day.

**What this changes.** The repeat assumed that a kill is rare and independent
of the attempt before it. On this runner the second attempt died the same way
three minutes later. Counting the nights that died gives three since
2026-09-19, against at least 52 green ones: 2026-10-10 (12.4.6), 2026-11-20
(12.4.4) and 2026-11-21 (12.4.3, then 12.4.4). All four kills fell **early in
12.4**, and each time wstest had run 12.1 first. 12.1 leaves wstest holding
about 3 GiB that PyPy never gives back (measured locally, see *names its
consumer* above). 12.4 is the only other section that decodes its whole test
file again for every message.

### The third of the three: 12.4 in a wstest of its own

`tests/autobahn.sh` now runs the suite in two parts, each in a fresh container
(`split_off='12.4.*'`, `--split-off ''` turns it off):

- **`main`**: `"cases": ["*"]`, `"exclude-cases": ["12.4.*"]`, 499 cases;
- **`12.4`**: `"cases": ["12.4.*"]`, 18 cases, after `main`.

Each part has its own report directory, `reports/main/` and `reports/12.4/`,
its own `fuzzingclient.json` and its own repeat. A lost attempt goes to
`<part>/attempt-<n>/`, and the warning names the part. A part that brings back
no report does not stop the next one, because the night's evidence should cover
both. The verdict then fails and names the missing part. Otherwise the two
`index.json` are merged into `reports/index.json`, and the counting reads that
file unchanged, so the floor of 481 and "no hard failures" mean what they meant
for one run. Each case's `reportfile` gets its part's directory as a prefix.
A case found in both parts ends the run. Counting it twice would let the
floor pass on a duplicate.

**It is a hypothesis.** The runaway has never happened locally, in this order
or any other, so there is nothing local to show the split prevents it. What it
removes is the one thing all four kills had in common: 12.4 running in a wstest
that 12.1 had already grown. The nights will show whether that was the cause.
The cost is one more container start, about a second on the runner (attempt 2's
"Ok, will run" came 1.1 s after its `docker run`).

**Verified.** The docker stand-in from 2026-11-21 now reads the part's
configuration, reports exactly the cases it selects, and refuses a second run
under a container name that has not been removed, as docker does:

| scenario (one entry per `docker run`) | outcome |
|---|---|
| pass, pass | 481/517, exit 0 |
| OOM, pass, pass | `main` repeated, 481/517, exit 0, NOTE names `main` |
| pass, OOM, pass | `12.4` repeated, 481/517, exit 0 |
| pass, OOM, OOM | `12.4` lost twice, `main` kept, exit 1, "No Autobahn report for part(s): 12.4" |
| OOM, OOM, pass | `main` lost twice, `12.4` still runs, exit 1 |
| OOM with the echo server at 1.6 GB, pass | not repeated, reason printed, exit 1 |
| all 517 cases in `main`, pass | exit 1, "case 12.4.1 ran in two parts" |
| `--split-off ''`: pass, then OOM, pass | one part, 481/517, exit 0, and the repeat as before |

The stand-in learned the name conflict from a **real run**, which found the
one defect. The container is deliberately not `--rm` (`docker inspect` has to
read the dead one's state), and a clean `main` left it standing. The
`12.4` part's `docker run` was then refused, rc 125, "Conflict. The container
name … is already in use". The removal that used to run once before the
loop now runs before every attempt. The second real run, with Docker in WSL
at pin `4b8be28a` on .NET 11.0.0, ran 499 and then 18 cases: **481/517
passing, 36 declined, no hard failures**, exit 0. The merged report holds 517
cases, and its `reportfile` entries point into `main/` and `12.4/`.

### Not done

- **A `--memory` limit for the container**, the second of the three, is still
  not built. It would not make a night pass, only make it die faster and leave
  the runner its memory.
- **What wstest does in those two seconds** is still unknown. If it entered
  12.4 holding about 3 GiB, as it does locally, it took some 13 GiB within
  them, faster than the 1.7 GB/s of 2026-11-20.

## 2026-11-22 — The split did not save the night either: without 12.4, wstest ran away in 12.3

The nightly of **2026-11-22**, at `0a406dc` (pin `4b8be28a`, .NET 11.0.0),
was the first with 12.4 in a wstest of its own (see the entry before this
one). Autobahn failed again, and the split is why it is worth writing down. It
worked as built: two parts, each with its own repeat. And it refuted its own
hypothesis. GitHub removes failed runs, so the evidence is kept in
[`docs/evidence/2026-11-22-autobahn-oom/`](evidence/2026-11-22-autobahn-oom/README.md):
both kernel reports, the timestamped step, both configurations and the echo
server's log.

| | part `main`, attempt 1 | part `main`, attempt 2 | part `12.4` |
|---|---|---|---|
| last case started | **12.3.11** | **12.3.12** | all 18 |
| killed after the case started | 1.03 s | 1.80 s | — |
| wstest resident at the kill | 13 360 MiB | 13 525 MiB | — |
| our echo server | 58 MiB | 75 MiB | — |
| result | OOM kill, no report | OOM kill, no report | 18 × OK in 22.4 s |

The script did what it was built to do. It repeated `main` once, stopped after
the second kill ("1 repeat(s) is the limit"), still ran `12.4`, and failed
naming the missing part. Up to the kill both attempts kept the green run's
pace. Measured against the green run of `a67eae8` on 2026-11-21, 12.1 took
16.9 s (green 19.5) and 12.2 66.8 / 67.3 s (green 63.9). 12.3.7 – 12.3.10,
the cases that take 1 – 12 s, ran within 5 % of green case by case.
12.3.11 took 1.03 and 0.89 s, where green needed 0.58 s.

**The runner was not the one of the earlier kills.** The kernel reports name
`Amazon EC2 m8id.xlarge`, kernel `7.0.0-1016-aws`, 15.7 GiB of RAM and **no
swap**. The kills of 2026-11-20 and 2026-11-21 ran on Hyper-V
(`Microsoft Corporation Virtual Machine`), kernel `7.0.0-1020-azure`, with
3 GiB of swap. Runner image `ubuntu-26.04`, `20261116.88.1`.

**What this changes.**

- **12.4 is not the trigger.** Without it the same runaway came in 12.3, a
  section green nights pass through. 12.4 alone in a fresh wstest was clean
  and ran at green pace. The four kills before this night all fell early in
  12.4, and that was the one thing they had in common. It was where the
  runaway arrived, not what caused it.
- **On a night it happens, it happens to every attempt.** The two attempts died
  one case apart, as on 2026-11-21 (12.4.3, 12.4.4). Both nights that had a
  second attempt lost it the same way as the first. Neither the repeat
  nor the split can save such a night, because both start the same wstest on
  the same runner again.
- **It came earlier without swap.** The Azure runners had about 3 GiB of swap
  to fill before the kill. That alone could move the kill forward by a section,
  but this night does not show that it did.
- **Red nights since 2026-09-19: four**, against at least 52 green:
  2026-10-10, 2026-11-20, 2026-11-21, 2026-11-22.

**The split stays for now.** It costs a second and gives a night like this one
a report for 12.4 at least. It does not keep a night green, and the comment in
`tests/autobahn.sh` that calls it a hypothesis is now answered: the
hypothesis was wrong. What to do with the split depends on what drives wstest's
growth. The next step is to measure that locally: wstest's resident memory
over time through 12.3, under PyPy GC settings matched to other hosts. The
image's PyPy sizes its GC from the host. In WSL here it reads
`L2cache = 524288` and `memtotal` of 62.8 GiB, and it sets the nursery to
4 MiB. A 16 GiB runner with a different CPU sizes it differently.

**`against-hermod-master` failed the same night, for an unrelated reason.**
Hermod master's `86b8b083` hands ports over as `IPPort` from their source on.
Seven call sites here still pass an `int`: `Demo/Program.cs` lines 83, 84, 90
and 91, `tests/h2interop/Program.cs` 147, and `tests/h2bench/Program.cs` 301,
324 and 503 (CS1503, on Windows and Debian alike). That job exists to report
exactly this: the pin cannot advance until those callers do. The gate on the
pin was green.

## 2026-11-22 — What wstest keeps depends on its PyPy's nursery, and PyPy sizes that from the CPU; pinned to 4 MB

The same day, measured locally, in answer to the entry before this one. Every
earlier local run had stayed clean, so the question was what differs on the
runners it dies on. The figures are in
[`docs/evidence/2026-11-22-pypy-nursery/`](evidence/2026-11-22-pypy-nursery/README.md).

**PyPy sizes its GC from the host.** The image's PyPy 7.3.20 logs its choices
with `PYPYLOG=gc-hardware,gc-set-nursery-size`. In WSL here (AMD Ryzen 7 3700X,
62.8 GiB) it read `L2cache = 524288` and `memtotal = 67389702144`, and chose
a nursery of 4 MiB. With a `/proc/cpuinfo` whose `cache size` line was
replaced, bind-mounted into the container, the rule showed itself: **half the
reported cache size, at least 4 MiB, no upper bound.** 512 KB to 2 048 KB give
4 MiB, 49 152 KB gives 24 MiB, 107 520 KB 52.5 MiB, 491 520 KB 240 MiB. An AMD
CPU reports its L2 in that line, an Intel CPU its L3.

**What wstest keeps grows with the nursery.** Five runs with
`tools/autobahn-repro.sh` in the nightly's order up to the end of 12.3 (355
cases), with wstest's resident memory sampled every 50 ms and the watchdog at
8 GiB:

| PyPy setting | after 12.1 | after 12.2 | at the end |
|---|---|---|---|
| default (nursery 4 MiB here) | 2 636 MiB | 2 835 MiB | 2 862 MiB, all passed |
| `PYPY_GC_MAX_DELTA=2GB` (as on a 16 GiB runner) | 2 932 MiB | 3 067 MiB | 3 108 MiB, all passed |
| `PYPY_GC_NURSERY=24MB` | 4 670 MiB | 5 055 MiB | 5 375 MiB, all passed |
| `PYPY_GC_NURSERY=64MB` | 5 437 MiB | 7 429 MiB | **8 192 MiB in 12.3.18**, frozen |
| `PYPY_GC_NURSERY=240MB` | 5 571 MiB | — | **8 198 MiB in 12.2.12**, frozen |

With a large nursery the memory does not jump. It climbs case by case and is
never given back, and 12.1 alone takes twice as much. The runner's RAM, which
PyPy reads too, hardly matters: a `MAX_DELTA` as on 16 GiB added 250 MiB.

**This corrects the entries before it.** They had wstest entering 12.4 with
about 3 GiB, as it does locally, and then taking 13 GiB within two seconds, at
1.7 GB/s or faster. That was inferred from local runs and never measured on a
runner. On a runner with a large nursery, wstest was presumably at 8 – 13 GiB
long before 12.4. The kill came where the curve crossed the runner's memory
plus swap. That is early in 12.4 with 3 GiB of swap, and in 12.3 on the swapless
EC2 runner of 2026-11-22. It would also explain why every attempt on such a
runner died, why the split could not help, and why local runs never died.

**What is not shown** is which CPUs the runners have. GitHub's logs do not name
them, and the kernel's OOM reports name only the VM (`Microsoft Corporation
Virtual Machine` three times, `Amazon EC2 m8id.xlarge` once). An m8id is an
Intel Xeon 6, whose L3 is several hundred MB. A runner with an AMD EPYC
reports 512 KB and would run as locally. That fits, but it is not evidence.

### Built: the nursery pinned, and every night records its host

- `tests/autobahn.sh` passes `-e PYPY_GC_NURSERY=4MB` to wstest's container
  (`pypy_nursery`; `--pypy-nursery ''` leaves the choice to PyPy). 4 MiB is
  what every clean local run had.
- It prints, on every run, the host's CPU and `cache size` and the nursery
  PyPy would have chosen there. It computes that by PyPy's rule, because with
  the nursery pinned PyPy no longer reads the cache size.
- Each part's container gets `PYPYLOG=gc-hardware,gc-set-nursery-size`, into
  `<part>/pypy-gc.log` beside the report. A background reader takes wstest's
  `VmHWM` from `/proc` once a second (Linux only). After each attempt, clean or
  not, one line gives the nursery used and wstest's peak. A green night then
  shows how close it came, and a red one what it had.

**Verified.** The nine stand-in scenarios of the split end as before, with the
new lines in each. A real run in WSL, at pin `4b8be28a` on .NET 11.0.0:
**481/517 passing, 36 declined, no hard failures**, exit 0. PyPy logged
`nursery size: 4194304` for both parts, and no `L2cache`, as expected with the
nursery pinned. wstest peaked at 3 757 MiB over the 499 cases of `main`,
13.x included, and at 1 049 MiB over the 18 of `12.4`. The run also found
one defect, in the new summary line. With a peak measured, a `${x:+…}${x:-…}`
pair printed the raw KiB after the MiB ("3757 MiB3848060"). It is now an
`if`, checked with and without a measured peak.

## 2026-11-23 — The last unpinned night: wstest died in 12.3.12 twice, on EC2 `m8id` again

The nightly of 2026-11-23 still ran `0a406dc`, before the 4 MB nursery pin
(`c323c98`, pushed on 2026-11-24). Part `main` was OOM-killed in both
attempts, each time in 12.3.12, wstest at 13 584 and 13 665 MiB, our echo
server at 106 and 65 MiB. Part `12.4`, alone in its own wstest, ran all 18
cases in 22.5 s. The runner was the same kind as the night before:
`Amazon EC2 m8id.xlarge`, kernel `7.0.0-1016-aws`, no swap, 15.7 GiB.

That makes five red nights since 2026-09-18 against at least 52 green, and
two in a row on `m8id`, each with two kills in 12.3.11 or 12.3.12. The `i` in
`m8id` marks an Intel processor, whose `/proc/cpuinfo` reports its L3 as the
`cache size` PyPy sizes its nursery from. How large it is on that runner is
not in the reports; the first pinned night prints it. Evidence:
`docs/evidence/2026-11-23-autobahn-oom/`.

## 2026-11-24 — Advance the pins to 6f81c917 / ff807a46: ports are `IPPort`, the RFC 9110 mechanics moved to `HTTP/`, and a rejected TLS 1.2 connection waits for the preface

Hermod `4b8be28a` → `6f81c917`, Styx `a6b9f9fb` → `ff807a46`. 52
first-parent commits in Hermod, mostly SMTP, SSH and the HTTP/1.x client; one
in Styx (`ConcurrentList` copied on write).

**Seven call sites had to follow Hermod `86b8b083`**, in which a port handed
over is an `IPPort` from its source on. `against-hermod-master` went red at
Build on both legs on the nights of 2026-11-22 and 2026-11-23, with
`CS1503: cannot convert from 'int' to 'IPPort'` at exactly these seven. Following the same rule here, the ports
are `IPPort` where they arise, not converted at the call:

- `Demo/Program.cs`: the defaults are `IPPort.Parse(8443)` and
  `IPPort.Parse(8080)`, and `--port` / `--cleartext-port` are read with
  `IPPort.TryParse`. That covers the four `new HTTP2Server(…)`;
- `tests/h2bench`: `FreePort()` and `StartKestrel()` return an `IPPort`, and
  `WaitUntilListening` takes one. `.ToInt32()` only where .NET itself wants a
  number, Kestrel's `Listen` and the probe's `ConnectAsync`. `IPPort` comes in
  by alias: the whole namespace would bring Hermod's new `IPAddress`, and with
  it an ambiguity with `System.Net.IPAddress`;
- `tests/h2interop`: `IPPort.HTTPS` in place of `443`.

**What reaches `HTTP2/` or `HTTP/`:**

- `0f135385`, `5cc31f8f`, `5d8b5c11`, `5ec44a02` (2026-11-20) and
  `0df6e721` (2026-11-21): the HTTP/1.x client follows redirects, answers a 401, resumes
  a download and caches, and server-side `AddResource` gives HTTP/1.x RFC
  9110's core mechanics. For that, `HTTPRedirect`, `HTTPValidators` /
  `HTTPContentRange`, `HTTPClientAuthenticator` / `HTTPClientCredentials`,
  `HTTPResource`, the semantics and the whole RFC 9111 cache logic moved out
  of `HTTP2/Core` into Hermod's `HTTP/` (the cache into `HTTP/Caching/`).
  `HTTP2/Core/HTTPSemantics.cs` stays as a thin `HTTP2RequestHandler` over the
  version-independent `HTTPResourceSemantics`. The architecture tables in
  `CLAUDE.md` follow;
- `9d9f1147` (Hermod#296): a 200 to a HEAD updates the stored GET or makes it
  stale (RFC 9111 §4.3.5), in `HTTP2CachingClient` too;
- `86b8b083`: the `IPPort` change above;
- `d1bed559` (Hermod#299): below.

**Hermod#299: a rejected TLS 1.2 connection waits for the client's
preface.** Found while checking this range. At `4b8be28a`,
`TLS12Handshake_Rejected_SendsGoAwayInadequateSecurity` failed in 2 of 2 runs
of the whole HTTP/2 suite and in 1 of 5 runs of its fixture, with
`SocketException 10053 ConnectionAborted` on the test's own write of its
preface. At `21fe948d` it passed 11 of 11, with the test and the server
unchanged. The flake was not the test's. After GOAWAY(INADEQUATE_SECURITY),
`RejectInadequateSecurityAsync` drained for 250 ms, counted from its own
GOAWAY, and closed. But the client sends its preface only once its own
handshake has completed, at the earliest one round trip after that GOAWAY. A
preface later than 250 ms met a closed socket, the client's write was
aborted, and the RST could take the GOAWAY with it. With a 300 ms delay in
front of the test's preface it failed 3 of 3. On any link with a round trip
above 250 ms, every such connection would have. The drain now waits for the
client's preface (24 octets and the SETTINGS frame) for up to
`HTTP2Timeouts.Preface`, as long as any connection is given, then allows the
250 ms for the rest. Two new tests fail against the old drain: a preface
1 s late still gets SETTINGS and GOAWAY, and a client that sends nothing is
let go after the preface timeout, not after ~0.4 s.

**708 tests, not 702.** `FullyQualifiedName~Tests.HTTP2` counts 708; the gate's
`~Hermod.Tests.HTTP2` counts 703 (697 at the old pin), the difference being
the five key-pin tests named `HTTP2_…` (see 2026-11-19). The six new ones:
`Head_NotAnsweredFromAStoredGet`, `OnlyIfCached_Stale_504_WithoutOrigin` and
`Revalidation_304ForAnotherETag_NotApplied` (`0df6e721`),
`Head_200UpdatesTheStoredGet` (`9d9f1147`), and the two of Hermod#299.

### Verified at the new pin

- build: 0 errors, Debug and Release
- `Tests.HTTP2`: 708/708 on Windows; `Hermod.Tests.HTTP2`: 703/703
- `run-tests.sh`: 49/49
- h2spec: 146/146 over h2 and over h2c
- `h2interop`: 8/8
- h2bench: `requests` and `control` run (Kestrel included); not measured
  against the old pin
- `TLSCipherSuiteTests` alone: 20 of 20 green with Hermod#299, before its merge
- not re-run here: browsers, h2load, Autobahn (the nightly runs it on the pin)

## 2026-11-24 — The first pinned night: clean, on an AMD runner, so the pin is not tested yet

The nightly of 2026-11-24 ran `6d73e14`, the first commit with the 4 MB
nursery pin (`c323c98`) and the new pins (`3d33d9e`). All six jobs green:
`against-hermod-master` builds and passes again on Windows and Debian 13, and
Autobahn gave **481/517 passing, 36 declined, no hard failures**, in one
attempt.

The lines `c323c98` added say what kind of night it was:

| | |
|---|---|
| host | GitHub's own runner (Azure), image `ubuntu-26.04` `20261111.635` |
| CPU | AMD EPYC 7763, `cache size` 512 KB |
| PyPy's own nursery there | 4 MiB, pinned to 4 MB |
| wstest's peak, part `main` (499 cases) | 3 605 MiB |
| wstest's peak, part `12.4` (18 cases) | 1 072 MiB |

That matches the local run of 2026-11-22 (3 757 and 1 049 MiB), and is far
from the 13 – 17 GiB at the kills. But it **tests nothing yet**: on this CPU
PyPy would have chosen 4 MiB without the pin, as on every runner whose
`cache size` is an AMD L2. The question is answered by the first night on an
Intel runner such as EC2 `m8id`. If it is clean there, near these peaks, the
explanation of 2026-11-22 stands. If wstest still runs away with the nursery
at 4 MiB, it is wrong, and the evidence goes to `docs/evidence/` as before.

That makes at least 53 green nights since 2026-09-18 against five red.

## 2026-11-28 — Advance the pins to 14437ed7 / 6dc4bb30: both roles hold fields to RFC 9113 §8.2, and 147 more tests

Hermod `6f81c917` → `14437ed7`, Styx `ff807a46` → `6dc4bb30`. 79
first-parent commits in Hermod, mostly SMTP, SSH and HTTP/1.x; two in Styx
(no compiler warnings left; `ParseCommandLine` as a tokenizer). Nothing here
had to follow: the build is clean as it was. `against-hermod-master` had been
green every night since 2026-11-24.

**What reaches `HTTP2/`** (all 2026-11-26):

- `5e84163d` (Hermod#327): the client reads a response's pseudo-header fields
  as a response's. A request's pseudo-header, a second `:status`, one after a
  regular field, a `:status` that is not three digits, or a pseudo-header
  field in the trailers makes the response malformed, and its stream is reset;
- `36bcff06` (Hermod#330): the client holds a response's regular fields to
  §8.2, as the server holds a request's: lowercase names, no
  connection-specific fields;
- `6a9ec543` (Hermod#333): both roles hold every field to §8.2.1, through the
  new `HTTP2FieldCharacters` in `Core`. With it the HPACK decoder reads a raw
  literal as Latin-1, as its Huffman decoder already did. Before, ASCII made
  every octet above 0x7F a `?`, so a field name with such an octet, which
  §8.2.1 makes malformed, came through as a legal name;
- `ff6f1820` (Hermod#336): the server reads `te: trailers` in any case, as
  RFC 9110's ABNF, nghttp2 and our own client do.

**Next door, in Hermod's `HTTP/`:** `40bdac9d`, a cache answers a caller's
own `If-None-Match` / `If-Modified-Since` (2026-11-24); zstd (RFC 9659) and
aes128gcm (RFC 8188) as content codings; `Client-Cert` (RFC 9440);
multipart/form-data (RFC 7578); `HTTPCookie` read as RFC 6265bis has a user
agent read it (`96cb9389`, 2026-11-27), which is the parsing half of the
cookie jar still open here; and RFC 9421 message signatures (`e529289c`,
2026-11-28), version-neutral but bound to HTTP/1.x only. The parked RFC 9421
row in `CLAUDE.md` now says what is left of it for HTTP/2.

**855 tests, not 708.** `FullyQualifiedName~Tests.HTTP2` counts 855; the
gate's `~Hermod.Tests.HTTP2` 850 (703 at the old pin), the same five key-pin
tests apart. Nearly all of the 147 new ones are in four new fixtures:
`ClientResponseFieldTests`, `ClientResponsePseudoHeaderTests`,
`ServerRequestFieldTests` and `ServerRequestFieldCharacterTests`.

**`ServerWriteBatchingTests` is flaky, at both pins.** In one run of the
gate's filter, `ABatchBlockedByFlowControl_IsFlushed` and
`ASmallResponse_WhileAnotherStreamHasDataQueued_GoesThroughTheWriterLoop`
failed with `EndOfStreamException: The server closed the connection` inside
`PingAsync`. Both ping in a loop until a DATA frame has arrived, and after
1 000 pings without request progress the server's flood guard (`MaxUnproductiveFrames`)
closes the connection with `ENHANCE_YOUR_CALM`. So the DATA octet had not
come within ~0.5 s. The fixture alone failed 6 of 10 runs at first. Then
interleaved, old pin and new built side by side: **2 of 10 at `6f81c917`, 2
of 10 at `14437ed7`.** It is not this range. Whether the DATA is late, which
the flood guard makes look like a lost frame, or lost until something else
wakes the writer, as with Hermod#189 and #222, is not established.

### Verified at the new pin

- build: 0 errors, Debug and Release
- `Tests.HTTP2`: 855/855 on Windows; `Hermod.Tests.HTTP2`: 850 with the
  flake above, 848 – 849 in two runs
- `run-tests.sh`: 49/49
- h2spec 2.6.0: 146/146 over h2 and over h2c
- `h2interop`: 8/8
- not re-run here: h2bench, browsers, h2load, Autobahn (the nightly runs it
  on the pin)

**Third-party test software** checked the same day. h2spec 2.6.0 is still
the latest release, and so is the Autobahn image (25.10.1). The actions are
on their current majors (`checkout@v7`, `setup-dotnet@v6`,
`upload-artifact@v7`). .NET is 11.0.0 with SDK 11.0.100, also the latest. The
one update was in the WSL Debian: nghttp2 `1.64.0-1.1+deb13u2` (h2load), and
Docker `26.1.5+dfsg1-9+deb13u1+b1`.

## 2026-11-28 — Advance the pin to 7cf4950e: the `ServerWriteBatchingTests` flake was the test's

Hermod `14437ed7` → `7cf4950e`, Styx unchanged. Seven first-parent commits:
the HTTP/1.x server's request-body limits (`059b08a4`, `081eeca4`) and
Hermod#369, below. Nothing under `HTTP2/` changed.

**The flake of the entry before this one was the tests', not the
server's.** A trace of one failing run of `ABatchBlockedByFlowControl_IsFlushed`
put the request at 111 ms and the handler's start at 205 ms, on a thread
the pool had only just added. In between, the test sent 900 pings, about
ten a millisecond, waiting for the octet of DATA by pinging until it was
there. After a thousand without request progress the flood guard ended
the connection with `ENHANCE_YOUR_CALM`, as it should. The DATA was not
lost; its handler had not run. The pings had also weakened what both tests
are for: an answer to a ping is a write of the server's, and may take a
held-back frame along.

Hermod#369 (`dcb77ea0`) adds `PipedH2ServerConnection.TryFrameAsync`, which
waits for a frame by reading alone, and both tests use it. The server is
unchanged. Measured before the merge:

- the fixture: 30 runs of 30 green, where 2 in 10 had been red;
- falsified: with the writer loop's `EndBatchAsync` skipped when nothing is
  sendable, both tests fail, 3 runs of 3, at the 10 s step timeout;
- `Hermod.Tests.HTTP2`: 850/850, 3 runs.

### Verified at the new pin

- build: 0 errors, Debug and Release
- `Tests.HTTP2`: 855/855 on Windows; `Hermod.Tests.HTTP2`: 850/850
- `run-tests.sh`: 49/49
- h2spec: 146/146 over h2 and over h2c
- not re-run here: `h2interop`, h2bench, browsers, h2load, Autobahn

## 2026-12-04 — The nursery pin holds on Intel: three clean nights where PyPy would have picked 130 and 240 MiB

The entry of 2026-11-24 left the question to the first night on an Intel
runner. Three came, on 2026-12-01, 12-03 and 12-04, all on GitHub's own
`ubuntu-26.04` runners. Each line below is from the night's log, collected in
[`docs/evidence/2026-12-04-autobahn-intel/`](evidence/2026-12-04-autobahn-intel/nights.txt):

| night | CPU | `cache size` | PyPy's own nursery | wstest, `main` / `12.4` |
|---|---|---|---|---|
| 2026-12-01 | Intel Xeon Platinum 8573C | 266 240 KB | 130 MiB | 3 608 / 1 057 MiB |
| 2026-12-03 | Intel Xeon 6975P-C | 491 520 KB | 240 MiB | 3 782 / 1 143 MiB |
| 2026-12-04 | Intel Xeon 6975P-C | 491 520 KB | 240 MiB | 3 576 / 1 073 MiB |
| six AMD nights, 2026-11-25 – 11-30 | EPYC 7763 / 9V74 / 9V45 | 512 – 1 024 KB | 4 MiB | 3 605 – 3 729 / 1 079 – 1 135 MiB |

All nine gave **481/517 passing, 36 declined, no hard failures**, in one
attempt. On the Intel runners the pin made the difference the explanation of
2026-11-22 predicts. Unpinned, PyPy would have taken 130 and 240 MiB there,
and with 240 MiB wstest passed 8 GiB locally before 12.3 was over. Pinned to
4 MB, it stayed where it stays on AMD, within 2 % of the range of the AMD
peaks.

What this does not show: which CPUs the runners had that died before the pin.
Their logs printed no CPU then, and the runs are gone. The explanation stands
because the pin removed the runaway where it would have been expected, not
because the dead runners are known to have been Intel. And the EC2 `m8id`
runners of 2026-11-22 and 11-23 have not come up since.

That makes at least 62 green nights since 2026-09-18 against five red.

## 2026-12-05 — Advance the pins to bf13b5ea / e1b3feee: the fixtures run in parallel, and some HTTP/2 tests do not stand it yet

Hermod `7cf4950e` → `bf13b5ea`, 34 first-parent commits; Styx `6dc4bb30` →
`e1b3feee`. **Nothing under `Hermod/HTTP2/` changed.** What reaches this repo:

- **HermodTests runs its fixtures in parallel** (`66057e02`,
  `[assembly: Parallelizable(ParallelScope.Fixtures)]`). Fixtures that use
  process-wide state opt out with `[NonParallelizable]`; among the HTTP/2
  tests, the eight that subscribe to the stack's `EventSource` and
  `DiagnosticListener` telemetry.
- Builds treat warnings as errors (`beb6ab3e`), Styx manages its package
  versions centrally, `System.Diagnostics.PerformanceCounter` is gone,
  NUnit3TestAdapter 6.4.0, coverlet.collector 10.1.1.
- A client that comes over IPv4 to a listener on `[::]` is its IPv4 address,
  not `::ffff:a.b.c.d` (`64119220`), in the shared accept path.
- Hermod#385 (below).

No NuGet package of the solution is outdated after the bump, and none has a
known vulnerability.

**Parallel fixtures made `TimeoutHardeningTests` fail, and Hermod#385 fixed
it.** At `271cb978`, one of its tests failed in 5 of 21 runs of the 855: two
whose own TLS handshake outlasted the server's two seconds, two whose server
handshake timer had not fired after four, one aborted while it sent its
SETTINGS. The timeouts were the wall clock's, 1 – 2 s with 2 s of margin.
`[NonParallelizable]` alone was not enough: with it, a fourth test of the
fixture failed in the first run, under the load of other processes on the
machine. Hermod#385 hands the server a clock that holds the timers of the
four timeout lengths until the test fires them; each length is distinct, so a
held timer says which timeout it is. In 21 runs the fixture failed in none.
Six mutations of the server, each alone, make it fail. It runs in about a
second, where its waits alone took six.

**Other HTTP/2 tests fail under parallel load, and are not fixed yet.** At
`bf13b5ea`, 4 runs of 10 of the 855 had a failure, each time in another test.
All of them are tests that stage a race by timing, or measure the wall clock:

| test | runs | what it saw |
|---|---|---|
| `ServerTunnelDataAfterResetTests.TunnelWriteFailsAsAChunkArrives` | 2 of 10 | the window not charged for the chunk: "the reset came after the read loop's check" did not hold |
| `ServerReadAfterResetTests.HandlerFailsAsAChunkArrives_ChunkDropped_ConnectionServesOn` | 1 of 10, 1 of 21 at `271cb978` | `ReceivedBodyLength` 0, expected 6, the same |
| `ServerUnreadWindowAfterResetTests.HandlerFailsWithBodyUnread_AsAChunkArrives_WindowGivenBack` | 1 of 10 | 12 octets counted, expected 18, the same |
| `ConnectionError_FramesStillComing_CloseIsNotAReset(TLS)` | 1 of 10 | the test's read was cancelled |
| `TLSCipherSuiteTests.TLS12Handshake_Rejected_SilentClient_ClosedAfterPrefaceTimeout` | 2 of 21 at `271cb978` | the client's stopwatch saw the close after 0.5 ms and 0.65 s, expecting 1.2 s or more |
| `HttpClient_Expect100Continue`, `HttpClient_Query` | 1 of 21 at `271cb978`, together | `HttpClient` gave up after 8 s waiting for its connection |

None of these uses a process-wide seam, so `[NonParallelizable]` is not the
obvious answer. The three `…AsAChunkArrives` tests share a pattern: each
relies on the reset arriving between two steps of the read loop, and under
load it arrives elsewhere. The machine was shared with other sessions running
test suites of their own, and a run took 22 – 40 s.

### Verified at the new pin

- build: 0 errors, 0 warnings, Debug and Release
- `Tests.HTTP2`: 855/855 in 6 runs of 10, a failure in the other four, above;
  `Hermod.Tests.HTTP2` (the gate's filter): 850/850
- `run-tests.sh`: 49/49
- h2spec: 146/146 over h2 and over h2c
- not re-run here: `h2interop`, h2bench, browsers, h2load, Autobahn

## 2026-12-05 — Advance the pin to 89300d10: the three `…AsAChunkArrives` flakes were the test helper's

Hermod `bf13b5ea` → `89300d10`, Styx unchanged. Four first-parent commits:
SPF identities in the SMTP server (Hermod#388), test fixes for HTTP/3
(Hermod#389) and for Modbus, multicast DNS and HTTP/3 under parallel fixtures
(Hermod#387), and Hermod#390, below. Nothing under `HTTP2/` changed.

**The three `…AsAChunkArrives` tests of the entry before this one failed
because of their helper's wait, not because of the server.** They stage a
reset between the read loop's check of a stream's state and what it does with
the frame. `PipedH2ServerConnection` holds the lock the read loop takes next,
sends the frame, waits until the read loop's thread is seen blocked, and lets
the reset happen. It took that thread to be the one that last *called* a read.
That was the thread that had asked for the next frame header before the frame
was sent, and it had since gone back to the pool. Since the fixtures run in
parallel, there is a lot it can block in there. Seen blocked, it ended the
wait before the read loop had reached the frame.

The first attempt to show it failed. At lower load the stale thread never
came up: in 101 waits the old condition first held on the right thread, and
eight pairs of the old wait and the new were green on both sides. A trace of
the read path then caught it. Three suite runs were kept going side by side
with the old wait, and every wait noted whether it had ended on the thread
that read the frame. In run A-17,
`ChunkPastTheCheckWhenResetGivesBack_WindowGivenBackAtOnce` failed: 12 octets
counted, expected 18. In its trace:

- Thread T8 had called the header read 73 ms earlier and was seen blocked 4 µs
  after the DATA frame was sent. The server had read 132 of 147 octets.
- The reset was made at once.
- The frame was read 9 ms later, on T35, and the state check found the stream
  `Closed`.

Of 408 waits with the old condition, 3 ended on a stale thread. One of them
failed, and the other two passed by luck. The trace and the counts are in
[`docs/evidence/2026-12-05-stale-reader/`](evidence/2026-12-05-stale-reader/).

Hermod#390 (`c91395f6`) changes the wait. The piped transport counts the
octets sent and read, and notes the thread each read completed on, which is
the thread the read loop goes on on. The wait now needs everything sent to
be read, and that thread to block. The server is unchanged, and so are the
tests' assertions. With the new wait, 640 waits in 80 runs failed none. 560
of them could be timed against the DATA state check, and all ended after it,
the closest 0.24 ms after. The other 80 are a test that stages its reset on a
header block, where there was no trace point. The commit message and the PR
say all 640; it is 560.

**Still open:**

- From the table of the entry before: `ConnectionError_FramesStillComing`,
  the TLS 1.2 silent-client stopwatch, and the `HttpClient` 8 s timeouts.
- Found during the hunt, once each in 49 runs:
  - `TimeoutHardeningTests.ServerStillHealthy_AfterAbuse`: the client's
    TLS handshake threw `ObjectDisposedException` on
    `SafeFreeCredential_SECURITY`.
  - `ServerHandlerFailureTests.OwnCancellation_BeforeTheHeaders_Answered500(True)`:
    the stream was `HalfClosedRemote`, not `Closed`.

### Verified at the new pin

- build: 0 errors, 0 warnings, Debug and Release
- `Tests.HTTP2`: 855/855 in 10 runs of 10, where `bf13b5ea` had a failure in
  4 of 10; `Hermod.Tests.HTTP2` (the gate's filter): 850/850
- not run here: `run-tests.sh` and h2spec, because another session's HTTP/1.1
  demo held :8443 and :8080; the CI gate runs `run-tests.sh` on both platforms.
  Nothing under `HTTP2/` changed in the range.
- not re-run here: `h2interop`, h2bench, browsers, h2load, Autobahn

## 2026-12-05 — Advance the pin to 1f4ca972: one of the two flakes found while hunting was the test's, the other is in the runtime by every sign

Hermod `89300d10` → `1f4ca972`, Styx unchanged. Three first-parent commits:

- Hermod#391, the logger's disc writer;
- Hermod#392, quoted angle brackets in the SMTP address parser;
- Hermod#393, below.

Nothing under `HTTP2/` changed, and neither the demo nor the harnesses use
the logger or the parser.

**`ServerHandlerFailureTests.OwnCancellation_BeforeTheHeaders_Answered500(True)`
failed because of the test.** It failed once in the 49 runs of the hunt
above, seeing the stream `HalfClosedRemote` where it expected `Closed`.
The writer loop writes the DATA frame that carries END_STREAM, and ends the
server's side of the stream only afterwards, in `CloseLocalIfNotReset`. The
frame can be on the wire, and read by the test, before the writer loop gets
there. The test asserted the state right after reading the frame.

To show it, a 30 ms delay went in before that transition, locally. With it,
exactly three tests failed, in 2 runs of 2 of the 855, all in that fixture:

- `OwnCancellation_BeforeTheHeaders_Answered500`, both cases;
- `CompleteResponse_ThenFailure_StreamClosed_NothingMoreSent(False)`.

Hermod#393 (`9d207e39`) has these three wait for the stream to close, at
most for the step timeout, and then assert as before. The server is
unchanged. Measured before the merge:

| | result |
|---|---|
| with the delay, the 855 | 2 runs of 2 green |
| the transition removed (mutation) | the fixture fails, 6 tests of 17, the three with "Expected: Closed, But was: HalfClosedRemote" |
| unchanged server, the fixture | 10 runs of 10 green |
| unchanged server, the 855 | 6 runs of 6 green |

**`TimeoutHardeningTests.ServerStillHealthy_AfterAbuse` failed in the
runtime, by every sign, and could not be reproduced.** Its client handshake
threw an `ObjectDisposedException` for `SafeFreeCredential_SECURITY`, the
Schannel credential that .NET shares between clients in one process. The
stack runs from `AuthenticateAsClientAsync` through .NET 11's new
`TlsSession.HandshakeStepForSslStream`, with no frame of ours in between.

It happened once in the 241 TRX files of the day. A repro ran 122 515 client
handshakes on .NET 11.0.0 in seven patterns and found the credential disposed
in none of them. The patterns: clean, aborted by the server, cancelled,
refused by the client, and mTLS with one, many, and fresh client
certificates.

The source of the `main` branch on source.dot.net may release a cached
credential twice on a cache hit. That is a reading of the .NET 12 source,
not a finding about 11.0. The test is left as it is. If it comes back, the
stack and the repro are in
[`docs/evidence/2026-12-05-schannel-credential/`](evidence/2026-12-05-schannel-credential/),
ready for a report to dotnet/runtime.

**Still open, from the table of 2026-12-05 above:**

- `ConnectionError_FramesStillComing`;
- the TLS 1.2 silent-client stopwatch;
- the `HttpClient` 8 s timeouts.

### Verified at the new pin

- build: 0 errors, 0 warnings, Debug and Release
- `Tests.HTTP2`: 855/855 in 6 runs of 6; `Hermod.Tests.HTTP2` (the gate's
  filter): 850/850
- `run-tests.sh`: 49/49, and h2spec: 146/146 over h2 and h2c. Both ran an
  hour earlier, on `89300d10` with #393's change applied, which is the
  `HTTP2/` and test code of this pin; at the pin itself another session's
  HTTP/1.1 demo held :8443 and :8080. That run also covers what the entry
  before this one left out.
- not re-run here: `h2interop`, h2bench, browsers, h2load, Autobahn

## 2026-12-05 — Advance the pin to f5d8c88b: `ConnectionError_FramesStillComing` gave up during setup, on a slow TLS handshake

Hermod `1f4ca972` → `f5d8c88b`, Styx unchanged. Seven first-parent commits:

- Hermod#394 – #397, tests of SSH, HTTP/1.1, mDNS and WebSocket;
- Hermod#398, flakes under load in tests of mDNS, HTTP/3 and UDP, with a
  change to `UDPReceiver`;
- Hermod#399, ARC signatures checked as DKIM signatures in SMTP;
- Hermod#400, below.

Under `HTTP2/` nothing changed. In `HermodTests/HTTP2/` only
`ClientTransportCloseTests.cs` changed, and only with #400.

**`ClientTransportCloseTests.ConnectionError_FramesStillComing_CloseIsNotAReset(TLS)`
failed before it reached what it tests.** It failed in the peer the
fixture sets up for each test. After the TLS handshake, the peer waited
`EndTimeout`, 5 s, for the client's preface. That wait was meant for the
end of a connection.

Timings put into the setup, locally, showed:

- On a Windows machine whose cores were all busy, the Schannel handshakes
  of this fixture took up to 15.7 s.
- Under the same load, the same tests over h2c and over an owned stream
  set up within half a second.
- At times a Schannel handshake blocked synchronously for 1 to 5 s and
  more.

Three causes were ruled out:

- **Chain building.** A probe made the fixture's handshakes one at a time,
  with offline chain policies on the server and on the client, and was
  just as slow.
- **The key store.** Importing the test certificate's key took 15 ms, and
  its first signature 5 ms.
- **Telemetry.** The test listener enables only the HTTP/2 event source.

What blocks inside Schannel is not known.

Hermod#400 (`d160532b`) gives the setup a `SetupTimeout` of 30 s of its own,
in four places:

- the accept;
- the server's handshake;
- the client's preface;
- the client's connect to return.

`EndTimeout` stays at 5 s for the waits at the end of a connection. The
server is unchanged. Measured before the merge:

| | result |
|---|---|
| the fixture, CPU load 73 – 100 % | 10 runs of 10 green; one TLS setup took 8.1 s, which the old 5 s would have failed |
| the 855 | 3 runs of 4 green; the fourth failed in another test, below |

**The failure in the fourth run was
`TLSCipherSuiteTests.TLS12Handshake_Rejected_SilentClient_ClosedAfterPrefaceTimeout`,
and it is the same slowness seen from the other side.** The test expects
the server to close a rejected TLS 1.2 connection after its preface
timeout of 1.5 s. It measured 0.31 s, against at least 1.2 s.

- The server starts that timer when its own handshake completes.
- The test's stopwatch starts only when `AuthenticateAsClientAsync`
  returns, on the client's side.
- A handshake that hangs in between eats into the 1.5 s before the
  stopwatch sees any of it.

It needs a change of its own: the server's timers held on a
`TimeProvider`, as in Hermod#385, and the timeout fired by the test.

**Still open:**

- the TLS 1.2 silent-client stopwatch;
- the `HttpClient` 8 s timeouts.

### Verified at the new pin

- build: 0 errors, 0 warnings, Debug and Release
- `Tests.HTTP2`: 855/855 in 6 runs of 6; `Hermod.Tests.HTTP2` (the gate's
  filter): 850/850
- `run-tests.sh`: 49/49, and h2spec: 146/146 over h2 and h2c, at the pin
  itself
- not re-run here: `h2interop`, h2bench, browsers, h2load, Autobahn

## 2026-12-05 — Advance the pin to 4676762e: the TLS 1.2 silent-client test measured from the wrong moment

Hermod `f5d8c88b` → `4676762e`, Styx unchanged. Two first-parent commits:

- Hermod#401, tests of WebSocket over HTTP/3;
- Hermod#404, below.

Nothing under `HTTP2/` changed.

**`TLSCipherSuiteTests.TLS12Handshake_Rejected_SilentClient_ClosedAfterPrefaceTimeout`
failed because of the test.** It failed once in the four runs of the 855
that verified Hermod#400, in the entry before this one. The test expects
the server to close a rejected TLS 1.2 connection after its preface
timeout, 1.5 s there. It saw the close 0.31 s after its stopwatch started,
against at least 1.2 s.

- The server starts that timer when its own side of the handshake
  completes.
- The stopwatch started only when `AuthenticateAsClientAsync` returned on
  the client's side.
- Under load, more than a second lay in between: the Schannel slowness of
  the entry before this one, seen from the other side.

The server was right.

Hermod#404 (`371a1cad`) runs the server's preface timer on a
`HeldTimeouts` clock, as Hermod#385 did for `TimeoutHardeningTests`, and
the test checks three things:

- **Not earlier.** A second after the GOAWAY the connection is still open.
  The old fixed grace period of 250 ms would fail this. A slow server
  cannot fail it, only let a close too early go unseen.
- **The configured timeout.** The server waits on a timer of the
  configured length.
- **Not never.** Once the test fires that timer, the server closes, and
  nothing follows the GOAWAY.

The test's budget rose from 10 s to 30 s. `HeldTimeouts` moved out of
`TimeoutHardeningTests` into a file of its own, unchanged, so that both
fixtures use it. The server is unchanged. Measured before the merge, at
73 – 100 % CPU load:

| | result |
|---|---|
| `TLSCipherSuiteTests` + `TimeoutHardeningTests` | 10 runs of 10 green |
| the 855 | 4 runs of 4 green |
| mutation: a fixed 250 ms in place of the preface timeout | fails: "the server closed before its preface timeout was up" |
| mutation: the preface timer on the system clock, not the `TimeProvider` | fails: "a timer of the preface timeout's length" |

The neighbouring `TLS12Handshake_Rejected_LatePreface_StillReceivesGoAway`
has the same weakness, but far smaller. It runs on the default preface
timeout of 10 s and waits 1 s after its handshake. It would fail only if
the two ends of the handshake lay more than 9 s apart, which was never
seen. It is left as it is.

**Still open:** the `HttpClient` 8 s timeouts.

### Verified at the new pin

- build: 0 errors, 0 warnings, Debug and Release
- `Tests.HTTP2`: 855/855 in 6 runs of 6; `Hermod.Tests.HTTP2` (the gate's
  filter): 850/850
- `run-tests.sh`: 49/49, and h2spec: 146/146 over h2 and h2c, at the pin
  itself
- not re-run here: `h2interop`, h2bench, browsers, h2load, Autobahn

## 2026-12-05 — Advance the pin to f0525884: the `HttpClient` 8 s timeouts were the same slow handshakes, against two more short waits

Hermod `4676762e` → `f0525884`, Styx unchanged. Three first-parent commits:

- Hermod#402 and #403, ARC validation and outbound routing in SMTP;
- Hermod#405, below.

Nothing under `HTTP2/` changed.

**The `HttpClient` 8 s timeouts were the Schannel slowness of the two
entries before this one, against two more waits that were too short.**
`HttpClient_Expect100Continue` and `HttpClient_Query` failed together
once in 21 runs at `271cb978`, in the table of the first entry of the day.
The runs made to time the TLS setups that evening added three more of
the same kind:

| test | what it saw |
|---|---|
| `HttpClient_Expect100Continue`, `HttpClient_Query`, `HttpClient_ServerStreamingResponse`, `HttpClient_StreamedRequestBody` | the `HttpClient.Timeout` of 8 s elapsed while it waited for `Task<Http2Connection>`, that is, for the connection |
| `RealGrpc_Unary` | "The SSL connection could not be established" after 14.4 s |

Two waits were too short:

- The tests' `HttpClient` gave up after 8 s, and the connection was part
  of that time.
- The test server ran on the server's default timeouts, 10 s for the
  handshake. A handshake timeout cut to 1 ms locally turned
  `RealGrpc_Unary` into exactly that message.

Hermod#405 (`11fab298`) adds `H2.SetupTimeout`, 30 s. It is how long setting
up a connection may take wherever that is not what a test is about:

- `H2.MakeHttpClient` and the Digest `HttpClient` of `AuthenticationTests`
  use it as their timeout, in place of 8 s.
- `TestH2Server` uses it for the server's handshake and preface timeouts
  when a test passes no timeouts of its own. A test about them passes its
  own and keeps them.
- The TLS 1.2 silent-client test passes its own, and now takes it for the
  handshake, beside its held preface timer.

The server is unchanged. Measured before the merge:

| | result |
|---|---|
| the server's handshake delayed 12 s locally, old test code | 4 of 4 tests fail, three with "HttpClient.Timeout of 8 seconds elapsing", `RealGrpc_Unary` with "The SSL connection could not be established", as in the wild |
| the same delay, new test code | 4 of 4 pass |
| no delay, the six fixtures concerned, CPU load 23 – 94 % | 10 runs of 10 green |
| no delay, the 855 | 6 runs of 6 green |

The runs without the delay show only that nothing broke. None of them
needed more than 2.5 s for such a test, so the slow handshakes did not
come up. The delayed runs show the fix.

**Not explained: `RealGrpc_UnknownMethod_Unimplemented` once saw
`ResourceExhausted`, after 17.9 s,** in the same evening's runs. gRPC maps
that status from `ENHANCE_YOUR_CALM`. Our server sends that code when a
preface, a frame's payload or a header block takes too long. A preface
timeout cut to 1 ms did not reproduce it: the client's preface comes with
the end of its handshake. Hermod#405 does not cover it.

**Of the flakes of 2026-12-05, all are settled but two:**

- the Schannel credential, which is in the runtime by every sign;
- the one `ResourceExhausted` above.

### Verified at the new pin

- build: 0 errors, 0 warnings, Debug and Release
- `Tests.HTTP2`: 855/855 in 6 runs of 6; `Hermod.Tests.HTTP2` (the gate's
  filter): 850/850
- `run-tests.sh`: 49/49, at the pin itself
- h2spec: 146/146 over h2 and h2c in three runs of four. In the first, the
  TLS leg failed at its first test: "tls: DialWithDialer timed out". That
  is h2spec's own timeout of 2 s per test, against the first TLS handshake
  of a demo host just started on a busy machine. It is the same slowness
  as above. No code the demo runs changed with this pin. The three runs
  after it, at 93 % CPU load, were 146/146 over both transports.
- not re-run here: `h2interop`, h2bench, browsers, h2load, Autobahn

## 2026-12-05 — The one `ResourceExhausted`: a preface later than the server's 10 s, which Hermod#405 already allows for

No pin change: Hermod stays at `f0525884`.

**`GrpcInteropTests.RealGrpc_UnknownMethod_Unimplemented` saw
`ResourceExhausted` once, after 17.9 s, where it expects `Unimplemented`.**
The entry before this one left it unexplained. A probe now gives exactly
that status. It holds back the client's preface for a fixed time after the
TLS handshake, through `SocketsHttpHandler.PlaintextStreamFilter`.

- **What happens:** our server answers a preface that has not come within
  `HTTP2Timeouts.Preface` with `GOAWAY ENHANCE_YOUR_CALM`.
  `Grpc.Net.Client` maps that code to `ResourceExhausted`, with the detail
  "The HTTP/2 server closed the connection. HTTP/2 error code
  'ENHANCE_YOUR_CALM' (0xb)".
- **Held 2 s against a preface timeout of 1 s:** `ResourceExhausted`, for
  an unknown method and for a known one alike.
- **Held 12 s against the server's default of 10 s:** `ResourceExhausted`
  after 15.1 s.
- **Held 12 s against `TestH2Server`'s 30 s since Hermod#405:**
  `Unimplemented` after 14.2 s, as the test expects.

The timing fits: a handshake of about 8 s, then the server's 10 s, is the
17.9 s seen. The gRPC tests before it in that run each took 2.2 – 3.6 s for
a connection of their own.

What is shown is a mechanism that gives exactly this status, and that it
no longer bites. Nothing recorded the wire in that run, so that the
client's preface was late there is an inference. Our server sends
`ENHANCE_YOUR_CALM` on two other paths, neither likely for one unary call
on a fresh connection:

- a frame payload or a header block that takes too long;
- floods.

An earlier try, a preface timeout of 1 ms with an unchanged client, had
passed. A client sends its preface with the end of its own handshake, so the
preface is usually there before the server's timer is set. Only a client
whose continuation after the handshake runs late leaves the server waiting.

The probe and its results are in
[`docs/evidence/2026-12-05-grpc-resource-exhausted/`](evidence/2026-12-05-grpc-resource-exhausted/).
Nothing in Hermod changes.

**Of the flakes of 2026-12-05, one is left:** the Schannel credential,
which is in the runtime by every sign.

## 2026-12-06 — h2spec waits 10 s per test, the TLS dial included

No pin change.

**One run of `tests/h2spec.sh` in four lost its whole TLS leg at the first
test on 2026-12-05,** while the pin `f0525884` was verified: "tls:
DialWithDialer timed out". That is h2spec's own per-test timeout, `-o`,
2 s by default, and it bounds the TLS dial too.

- The first TLS handshake of a demo host just started, on a machine whose
  cores were all busy, took longer than 2 s. The test suites saw Schannel
  handshakes of up to 15 s on that machine the same day.
- The cleartext leg of the same run was 146/146.
- The three runs after it, at 93 % CPU load, were 146/146 over both
  transports.

`tests/h2spec.sh` now passes `-o 10`. A new `--timeout <sec>` changes it,
and `--timeout 2` is h2spec's own default. Measured:

- **The probe.** A TCP proxy in front of the demo's :8443 holds the first
  connection back 4 s. h2spec against it fails with `-o 2`, with that same
  message, and passes with `-o 10`.
- **No h2spec test passes by waiting the timeout out.** Four full runs,
  alternating `--timeout 2` and `10`, took 2.06 / 2.33 / 2.84 / 2.54 s on
  the TLS leg and 0.37 – 0.51 s on the cleartext leg, all 146/146. A test
  that waited the timeout out would add 8 s.
- A longer timeout therefore costs nothing while the server answers. It
  only bounds how long a test that fails waits for an answer.

The nightly runs the same script, so it gets the same timeout. The proxy and
the figures are in
[`docs/evidence/2026-12-06-h2spec-dial-timeout/`](evidence/2026-12-06-h2spec-dial-timeout/).

## 2026-12-29 — Advance the pin to 69df81a0: MadeYouReset, a timer that ended the process, and two new submodules

Hermod `f0525884` → `69df81a0`, 248 commits; Styx `e1b3feee` → `912fe0bb`,
23 commits. New beside them: MetrologicalCBOR.NET `02d0f14` and TOTP.NET
`e22aef5`.

**Two new submodules, because nothing builds without them.** Styx refers to
MetrologicalCBOR.NET since 2026-12-16 and Hermod to TOTP.NET since 2026-12-28,
both as a project in a sibling folder. Here that is `libs/`. The nightly's
`against-hermod-master` advances the submodules this repository has and cannot
add one, so it was red on both platforms in each of the 13 nights from
2026-12-17 to 2026-12-29. It was the only job that failed in them: h2spec,
Autobahn and `h2interop` were green. The job now lists every submodule it
advanced, not only Hermod and Styx.

What changed under `Hermod/HTTP2/`:

| Hermod | |
|---|---|
| `27d18521` (#553) | MadeYouReset, below |
| `f3d14f6f` | the timer, below |
| `bbaa72a4` | a GOAWAY sent beside the frame loop reaches the peer |
| `0ab15a5b` | a request that ends with its HEADERS is ended before its streaming handler starts |
| `2d1224a6`, `a5f627f2`, `26818160` | ACME's tls-alpn-01, the DNS server and TOTP, where they touch HTTP/2 |

**MadeYouReset (CVE-2025-8671) worked against our server.** A client can make
the server reset a stream, for example with a `WINDOW_UPDATE` of 0 on it. The
stream then no longer counts against `MAX_CONCURRENT_STREAMS`, but its handler
runs on. The guard against Rapid Reset counted only the `RST_STREAM`s the
client sent itself. A probe with 5000 such requests on one connection, at a
limit of 100 streams, had 5000 handlers running at once. Since Hermod#553:

- a reset the client provoked counts like one it sent;
- at most twice `MAX_CONCURRENT_STREAMS` handlers run at once, and a request
  beyond that is refused;
- the same probe starts 20 handlers, then the connection ends with
  `ENHANCE_YOUR_CALM`.

Two defects in how requests were refused came up with it, and are fixed there
too. The header block of a refused request was not decoded, which left the two
HPACK tables different. And the refused stream stayed idle, so that a body
following it was a connection error. The probe and its figures are in
[`docs/evidence/2026-12-29-made-you-reset/`](evidence/2026-12-29-made-you-reset/).

**A server timer could end the whole process.** The push gate of `776c980`
failed on Debian on 2026-12-06: the test host died after 706 tests, on an
`ObjectDisposedException` on the thread pool. A read's timeout cancelled a
`CancellationTokenSource` that had been disposed as the read ended. The
callback was the server's own, so a server in production had the same window,
only a small one. Hermod `f3d14f6f` fixed it on 2026-12-22. I had not looked at
that gate after the push. The stack is in
[`docs/evidence/2026-12-06-timer-crash/`](evidence/2026-12-06-timer-crash/).

**Not explained: `headerlist-431` failed once** on 2026-12-29, at Hermod
`499ab033`, before #553. The connection was aborted at the client's first
write after the TLS handshake. 15 repeats passed.

**Hermod's own CI hung on macOS for the merge of #553, and not in HTTP/2, by
every sign.** All parallel tests had finished, the new ones among them, and
nothing more was reported until the time limit of 45 minutes. In the green run
of the next merge, the next test to report is an SSH latency test,
`SshChannelShapeLatencyTests`, which takes 52 s there. The log does not name
the test that hung. This repository has no macOS leg.

**The h2bench figures are out of date.** Hermod and Styx build with
`runtime-async=on` since 2026-12-14. The baseline of 2026-11-19 predates that,
and a new one is still to be measured.

### Verified at the new pin

- build: 0 errors, 0 warnings, Debug and Release; a fresh clone with
  its submodules builds too
- `Tests.HTTP2`: 872/872 in 6 runs of 6; `Hermod.Tests.HTTP2` (the gate's
  filter): 866/866
- `run-tests.sh`: 49/49; h2spec: 146/146 over h2 and h2c
- Hermod's own CI at `69df81a0`: green on Windows, Debian 13 and macOS
- not re-run here: `h2interop`, h2bench, browsers, h2load, Autobahn

## 2026-12-29 — MadeYouReset as a harness scenario

`h2attack madeyoureset` drives CVE-2025-8671 against the running demo host. So
far only Hermod's unit tests covered it, over an in-memory pipe; this goes
through TLS and a socket, on both platforms, on every push. Six runs more:
**55**.

Five of them are the attack, one for each frame that makes our server reset the
stream of a completed request. Each opens a `/slow` request, which holds its
stream open for 2 s, sends the frame, and does so 30 times:

| case | frame | reset with |
|---|---|---|
| `zero-windowupdate` | `WINDOW_UPDATE` of 0 | `PROTOCOL_ERROR` |
| `window-overflow` | `WINDOW_UPDATE` past 2^31-1 | `FLOW_CONTROL_ERROR` |
| `data-after-end` | `DATA` after `END_STREAM` | `STREAM_CLOSED` |
| `priority-length` | `PRIORITY` of 4 bytes | `FRAME_SIZE_ERROR` |
| `priority-self` | `PRIORITY` depending on itself | `PROTOCOL_ERROR` |

Such a run passes if every reset carries that code and the connection ends with
`ENHANCE_YOUR_CALM`. The client sends no `RST_STREAM` of its own, so the resets
counted are the server's. It takes 19 of them: with the baseline request, that
makes the 20 streams from which on the server looks at the ratio.

The sixth, `few-errors`, is the control. Of 40 requests every fourth is such an
error: 30 must be served, 10 reset, and the connection must go on.

**Tried against servers that are wrong**, as a scenario that cannot fail proves
nothing:

| demo host built with | the five attacks | `few-errors` |
|---|---|---|
| Hermod `69df81a0`, the pin | pass | pass |
| Hermod `499ab033`, before #553 | all five fail, 30 of 30 reset and no GOAWAY | pass |
| the pin, its reset ratio set to 0 | pass | fails, `ENHANCE_YOUR_CALM` after 5 errors |

**Not covered here: the bound on running handlers**, twice
`MAX_CONCURRENT_STREAMS`. It takes a handler that ignores its token, and the
demo host has none. Hermod's `HandlersThatOutliveTheirStreams_AreBounded` covers
it.

Verified: `run-tests.sh` 55/55 on Windows; the six cases in 3 rounds of 3 on
Debian 13 under WSL. The whole suite runs there in the push gate. Test code
only, the pin is unchanged.

## 2026-12-29 — Advance the pin to 001a3237: nothing new for HTTP/2, and a test that counts too early

Hermod `69df81a0` → `001a3237`, 17 commits; MetrologicalCBOR.NET `02d0f14` →
`9ba4418`, one. Styx and TOTP.NET have nothing new. The pin moves now so that
the h2bench baseline still to be measured is one of the current state.

Under `Hermod/HTTP2/` only the README changed (#555). The rest is QUIC, HTTP/3
and WebTransport, and two commits in the shared `HTTP/`. `927ceb79` there saves
allocations per HTTP/1.x message, and looks a status code up in a table instead
of by reflection. The HTTP/2 stack uses neither `HTTPStatusCode` nor
`QueryString`.

**One run of six failed, on a test of #553, and it is the test's.**
`HandlersThatOutliveTheirStreams_AreBounded` expected 200 handlers and counted
199, with the machine at full load from other test runs. The server counts a
handler before its task runs; the test's own count follows once it does. The
next request was refused, rightly, before the 200th handler had got a thread.
Repeated 1000 times in a copy that notes what it sees, the test read 199 twice,
and 200 a second later both times. With a server that starts its 200th handler
300 ms late it fails always, and passes once it waits for the count. With a
server that has no bound, the test that waits still fails, at 300. The fix is
one for Hermod, and not in this pin.

### Verified at the new pin

- build: 0 errors, 0 warnings, Debug and Release
- `Tests.HTTP2`: 872/872 in 5 runs of 6, the sixth 871 as above;
  `Hermod.Tests.HTTP2` (the gate's filter): 866/866
- `run-tests.sh`: 55/55; h2spec: 146/146 over h2 and h2c
- Hermod's own CI at `001a3237`: green
- not re-run here: `h2interop`, h2bench, browsers, h2load, Autobahn

## 2026-12-29 — Advance the pin to e150cf93: the test that counted too early waits now; AGENTS.md

Hermod `001a3237` → `e150cf93`, 7 commits, merges included. The one for this
repository is #564: `HandlersThatOutliveTheirStreams_AreBounded` waits until its
200 handlers have started before it counts them (see the entry before this one).
The others touch the HTTP/1.x server, `HTTPExtAPI`, and TLS for QUIC. Nothing
changed under `Hermod/HTTP2/`.

`AGENTS.md` is new: where things are, how to build and test, and the rules, in
the form HTTP1ConformanceTests has it. The reasons and the figures stay in
`CLAUDE.md`.

### Verified at the new pin

- build: 0 errors, 0 warnings, Debug and Release
- `Tests.HTTP2`: 872/872 in 6 runs of 6, two at a time, on a machine other
  sessions kept busy; `Hermod.Tests.HTTP2` (the gate's filter): 866/866
- `run-tests.sh`: 55/55; h2spec: 146/146 over h2 and h2c
- Hermod's own CI at `e150cf93`: green
- not re-run here: `h2interop`, h2bench, browsers, h2load, Autobahn

## 2026-12-30 — h2bench after runtime-async: no throughput change established, a little less allocation

Hermod, Styx, MetrologicalCBOR.NET and TOTP.NET are compiled with
`runtime-async=on` since 2026-12-14, and the h2bench baseline was older than
that. Three builds, all Release, all on .NET 11.0.1:

- `base`: this repository at `8e7386a`, Hermod `4b8be28a`, the baseline's pin
- `off`: at `72f3285`, Hermod `e150cf93`, with `runtime-async=on` taken out of
  every project file
- `on`: at `72f3285` as it is

`off` and `on` have the same source. In `on`, 1 529 methods of Hermod.dll are
runtime-async and 59 state machines are left; in `off` there are 1 588 state
machines and no runtime-async method.

**The machine was never quiet, and that took three attempts.** The first two
counted a round only if at most 3 cores were busy in between. In 14 hours the
first got no round, only 31 single runs. The second got 3 blocks of 23 before the
machine restarted. The third fixed its rules before it had a result: twelve
blocks per scenario, in a block the three builds back to back, the order through
all six permutations twice, a start only with at most 6 cores busy, and every
finished block counts. All 72 blocks finished without a failure. Other work took
2.7 – 13.7 cores per block, 5.9 – 8.3 in the median.

Ratios within a block: the median, the 3rd lowest and the 3rd highest of twelve
(a 96 % interval for the median), and in how many blocks it was higher.

| | `off` → `on`: runtime async | `base` → `off`: the other changes |
|---|---|---|
| requests/s, 1 concurrent | 1.011 (0.918 – 1.111), 6/12 | 1.020 (0.936 – 1.089), 7/12 |
| requests/s, 8 concurrent | 1.006 (0.971 – 1.111), 6/12 | 0.995 (0.948 – 1.247), 5/12 |
| requests/s, 64 concurrent | 1.004 (0.691 – 1.309), 6/12 | 0.977 (0.790 – 1.152), 6/12 |
| CPU per request, 1 concurrent | 0.994 (0.964 – 1.033), 5/12 | 1.004 (0.970 – 1.027), 8/12 |
| CPU per request, 8 concurrent | 0.962 (0.934 – 0.998), 2/12 | 1.014 (0.974 – 1.038), 8/12 |
| CPU per request, 64 concurrent | 0.982 (0.914 – 1.109), 6/12 | 0.908 (0.827 – 1.009), 3/12 |
| bytes per request, 8 concurrent | 0.976 (0.974 – 0.977), 1/12 | 1.001 (1.000 – 1.010), 9/12 |
| bytes per request, 64 concurrent | 0.962 (0.955 – 0.974), 1/12 | 0.984 (0.972 – 1.045), 3/12 |
| GET 64 MiB | 0.966 (0.829 – 1.055), 5/12 | 0.920 (0.558 – 1.015), 3/12 |
| POST 64 MiB | 0.958 (0.759 – 1.027), 3/12 | 1.021 (0.928 – 1.207), 7/12 |
| HPACK blocks/s | 0.937 (0.850 – 1.060), 4/12 | 1.110 (1.002 – 1.197), 10/12 |
| `HttpClient` → Kestrel, requests/s | 0.956 (0.683 – 1.427), 6/12 | 1.131 (1.072 – 1.843), 10/12 |

- **Runtime async changes no throughput here that this series can see.** At 1
  concurrent that excludes a change of more than about 11 %, at 8 a loss of
  more than 3 %. At 64 it excludes little: a loss or gain of 30 % would fit.
- **It allocates less**: 2.4 % per request at 8 concurrent and 3.8 % at 64, each
  in 11 of 12 blocks. At 1 concurrent it is 8 bytes more.
- **It does not give back what .NET 11 costs our code** (see 2026-11-19 and
  2026-11-20). CPU per request at 1 concurrent is level, and the 4 % at 8 is
  borderline, one of more than forty figures compared.
- **The last row shows the noise.** Neither end of `HttpClient` → Kestrel is
  code of ours, and it still came out 13 % higher in 10 of 12 blocks. So the
  11 % of HPACK, also in 10 of 12, is no finding either.

The baseline in `CLAUDE.md` stays the one of 2026-11-19. This series moved
nothing in it, and its absolute figures at 64 concurrent (`on`: 91 724 req/s,
13 180 – 119 400) are worse to compare with. The script, the evaluation and its
output are in
[`docs/evidence/2026-12-30-h2bench-runtime-async/`](evidence/2026-12-30-h2bench-runtime-async/).

## 2026-12-30 — Advance the pin to 68592233: nothing new for HTTP/2, two tests that hold under load

Hermod `e150cf93` → `68592233`, 50 commits, merges included; Styx `912fe0bb` →
`677bee7a` (an `AGENTS.md` and an `.editorconfig`); MetrologicalCBOR.NET
`9ba4418c` → `90f892f0` (private units only with IDs 32768 – 65535). TOTP.NET
stays at `e22aef5e`. Hermod's master was one commit further, DNS Push only,
with its CI still running.

Nothing changed under `Hermod/HTTP2/`, nor in a type it uses. The commits are
about the HTTP/1.x client and server, HTTP/3 and QUIC, SSH, DNS and SMTP, and
the diff is large because many files went to block-scoped namespaces. Two HTTP/2
tests changed:

- `HandlersThatOutliveTheirStreams_AreBounded` (Hermod#580) had a second race
  beside the one #564 fixed. The handler of an answered request counts until its
  task has ended, a little after its response, and could hold the last place
  under load. The answered requests all come first now, and one that is refused
  early is repeated.
- `Keepalive_DetectsSilentConnection` fires the client's timer itself, where it
  measured with a stopwatch.

### Verified at the new pin

- build: 0 errors, 0 warnings, Debug and Release
- `Tests.HTTP2`: 872/872 in 6 runs of 6, two at a time; `Hermod.Tests.HTTP2`
  (the gate's filter): 866/866
- `run-tests.sh`: 55/55; h2spec: 146/146 over h2 and h2c, twice
- the CI of Hermod at `68592233`, of Styx at `677bee7a` and of
  MetrologicalCBOR.NET at `90f892f0`: green
- not re-run here: `h2interop`, h2bench, browsers, h2load, Autobahn

## 2026-12-31 — Advance the pin to 8ab02e44: the client keeps cookies

Hermod `68592233` → `8ab02e44`, 13 commits, merges included. Styx,
MetrologicalCBOR.NET and TOTP.NET stay. Under `Hermod/HTTP2/` there is only
Hermod#584, written for this repository; the rest is SSH, SMTP and DNS.

**`HTTPCookieJar`** closes the last open item of the client. It follows the
storage and retrieval models of draft-ietf-httpbis-rfc6265bis-22 (§5.7, §5.8), is
in Hermod's `HTTP/` because nothing in it depends on the version, and is off
unless `HTTP2ClientOptions.CookieJar` is set. Decided on the way:

- **In memory only.** Cookies are credentials, and where to keep them is the
  application's decision.
- **`SameSite` restricts nothing.** Our requests come from no site.
- **One `cookie` field, not crumbs** (RFC 9113 §8.2.3). They exist for better
  compression, and our encoder never indexes a cookie.
- **A caller's own `cookie` field goes out as it is**, and what it is answered
  with is stored all the same.
- **Set-Cookie in a 1xx is ignored**, as 6265bis §5.3 permits.

Three defects turned up, each with a test that failed first:

- **The cache did not know the jar.** The cookies are added below
  `HTTP2CachingClient`, so with `Vary: Cookie` Bob got Alice's page. It now looks
  up with the cookies the request would carry, and stores under those it did
  carry, which the response says: a login may change the jar in between.
- **The end of a redirect was cached as its beginning**, jar or not. With
  `MaxRedirects`, a page that led to a login stayed the login page after the
  login. Such a response is not stored any more.
- **The HPACK encoder wrote US-ASCII where the decoder reads Latin-1.** `Jörg` in
  a cookie went back as `J?rg`. This one was in both roles.

### Verified at the new pin

- build: 0 errors, 0 warnings, Debug and Release
- `Tests.HTTP2`: 886/886 in 6 runs of 6, two at a time; `Hermod.Tests.HTTP2`
  (the gate's filter): 880/880. The jar's own tests are in `Tests.HTTP`, which the
  gate here does not run: 61/61
- against Kestrel, which sets the cookies and reads them back, and against
  .NET's `CookieContainer` where the two follow the same rule
- `h2interop`: 8 of 8 foreign servers. It uses no jar, but its field values go
  through the changed encoder
- `run-tests.sh`: 55/55; h2spec: 146/146 over h2 and h2c, twice
- the CI of Hermod#584: green on Windows, Debian and macOS. That of the merge
  commit was still running when this was written
- not re-run here: h2bench, browsers, h2load, Autobahn. The encoder's change is
  one call per field value, and what it costs is not measured

## 2026-12-31 — Advance the pin to c7919e36: a TRACE carries no cookies

Hermod `8ab02e44` → `c7919e36`, 8 commits, merges included. Styx,
MetrologicalCBOR.NET and TOTP.NET stay. Hermod#586 is written for this
repository; the rest is SMTP, TCP servers, and tests that wait longer.

- **A TRACE carries no cookies from the jar.** Its response echoes the request,
  and RFC 9110 §9.3.8 rules out stored cookies in it. Hermod#584 had missed that.
  The test for it fails without the fix.
- **The HTTP/1.x client has the jar too**, as `AHTTPClient.CookieJar`, and one jar
  can serve both versions. Its cache needed no change: it sits below the
  redirects and the cookies are added above it, so it had neither of the two
  defects #584 fixed in `HTTP2CachingClient`. The two clients read a field's
  octets differently, UTF-8 there and Latin-1 here, so the HTTP/1.x client
  converts, and a cookie beyond US-ASCII goes back as the octets it came as.
- **Not for HTTP/2 yet:** Hermod's TCP servers now let more than 200 clients wait
  for `accept` on Windows (`f0421672`). `HTTP2Server` has a listener of its own,
  and there it is still 200.

### Verified at the new pin

- build: 0 errors, 0 warnings, Debug and Release
- `Tests.HTTP2`: 887/887 in 6 runs of 6, two at a time; `Hermod.Tests.HTTP2`
  (the gate's filter): 881/881. The two cookie jar fixtures in `Tests.HTTP`,
  which the gate here does not run: 78/78
- h2spec: 146/146 over h2 and h2c, twice
- `run-tests.sh`: 53/55, then 55/55; see below
- the CI of Hermod#586: green on Windows, Debian and macOS; CI and nightly of
  the merge commit `c7919e36`: green
- not re-run here: `h2interop`, h2bench, browsers, h2load, Autobahn

**The two harness failures** were `h2attack idle idle-data` and `h2connect
multiplex`. Both ended before their scenario began, with a connection abort
(10053) as the harness wrote its SETTINGS right after the client preface. The
machine was at 100 % CPU with the test runs of other sessions, and the second
run took 752 s. Nothing under `Hermod/HTTP2/Server` or `Core` differs between
the pins.

The likely cause is the server's 10 s limit. A client whose side of the TLS
handshake takes 12 s gets the same error at the same write, and the demo logs
`Timed out after 10s reading the connection preface`; one that takes 5 s is
served. That the two failed runs were that slow is not shown: the runner deletes
the demo's log, and 100 further runs of the two scenarios, still at 100 % CPU,
all passed, the slowest in 5.3 s.

## 2026-12-31 — The harness runner keeps the demo's log when a run fails

`tests/run-tests.sh` deleted the demo's log however the suite ended, so the two
failures at `c7919e36`, above, could not be settled. Now:

- a failed run is printed with how long it took and the last 20 lines, at most,
  that the demo logged meanwhile, and it says so when the demo is no longer
  running;
- unless everything passed, the whole log is kept as
  `artifacts/run-tests-demo-<date>.log`, with a heading per harness run. That
  includes a demo that never came up. The gate uploads it with the test results,
  the nightly's job against Hermod master as `harness-log-<leg>`.

The headings cannot go into the demo's own log. Tried under Git Bash, a native
program whose output was redirected with `>>` wrote at its own offset, over what
the shell had appended, and four of five headings were lost. So the runner
copies the log together, piece by piece.

**Verified** with a throw-away copy of the runner whose scenarios fail on
purpose, under Git Bash on Windows and on Debian 13 in WSL: a misspelled mode, a
client that stalls 12 s in the TLS handshake, and a demo stopped in between. The
stalled client is the likely cause of that day's failures, and it now reads:

```
It took 14 s. The demo logged meanwhile (last 20 lines at most):
  [HTTP/2] 127.0.0.1:49554: h2 over Tls13 (TLS_AES_256_GCM_SHA384)
  [HTTP/2] Connection error ENHANCE_YOUR_CALM: Timed out after 10s reading the connection preface
```

On Linux the same client meets the handshake's own limit instead: `TLS handshake
timed out`. The real suite: 55/55 on Windows, and no log left behind. The two
uploads have not run yet.

## 2026-12-31 — h2spec.sh keeps the demo's log too, and asks for /echo on Windows

`tests/h2spec.sh` also deleted the demo's log however the run ended. One run is
146 tests per transport, so the last lines of the log say little about the test
that failed. h2spec prints each result as it comes, and the driver now files
what the demo logged meanwhile under that test:

- after a transport with failures it prints what the demo logged during the
  tests that failed;
- unless everything passed, the whole log is kept as
  `artifacts/h2spec-demo-<date>.log`, with h2spec's own output in between. The
  nightly uploads it.

h2spec starts the next test at once, so a line can end up with the neighbour of
its test. For a failed test h2spec names the address it connected from, which
the demo logs as well, and the heading carries it:

```
× 2: Sends a HEAD request  (from 127.0.0.1:51037)
          [HTTP/2] ALPN negotiated h2c with 127.0.0.1:51037
          [Request] stream=1 HEAD /slow (host: 127.0.0.1:8080)
```

What the two runners share is in `tests/lib.sh` (`demo_log_open`,
`demo_log_since`, `demo_log_close`). It reads the log through a file descriptor
that stays open, without starting a program per test.

**Under Git Bash the driver had never asked for `/echo`.** The first log kept showed
`GET C:/Program Files/Git/slow`: Git Bash rewrites an argument that looks like a
Unix path, so `-P /echo` reached h2spec as `C:/Program Files/Git/echo`. All 146
tests passed that way as well, since the demo answers an unknown path with a
404, and h2spec takes that for an answer too. The driver now switches the
rewriting off for that one command, and `/echo` gives 146/146 over h2 and h2c on
Windows, twice.

**Verified** with `--path /slow --timeout 1` on Windows, which fails the four
tests that wait for an answer, and on Debian 13 in WSL with a stand-in printing
h2spec's format, since h2spec is not installed there. The nightly runs the real
one on Linux. `run-tests.sh` on the shared code: 55/55 on Windows, and runs that
fail on purpose are reported as before on both platforms.

## 2027-01-02 — Advance the pin to eec82aa9: NUnit 5.1.0, and the year 2027

Hermod `c7919e36` → `eec82aa9`, 65 commits, merges included; Styx `677bee7a` →
`bfea80b5`, MetrologicalCBOR.NET `90f892f` → `e808e12`, TOTP.NET `e22aef5` →
`a75e6da`. Most of it is SMTP, DNS and SSH.

- **NUnit 5.1.0 and NUnit.Analyzers 4.17.0** in all four. This repository names
  neither itself. The four have to move together: HermodTests references
  StyxTests, and Styx's 5.1.0 with Hermod's 5.0.0 is a package downgrade
  (`NU1605`), which ends the restore.
- **The copyright year is 2027**, in the four and in the eleven files here.
- **`HTTP2Server` lets more than 200 clients wait on Windows** (Hermod
  `717174ae`), which the entry for `c7919e36` had left open. Windows cuts the
  queue of a listening socket to 200; of 300 clients that came before the first
  `accept`, 100 were refused. `ManyClientsWaitingTests` is new.
- `ClientDataAfterResetTests` no longer fails when the writer loop is slow
  (`5a707f2c`). Apart from the year, nothing else
  under `Hermod/HTTP2` changed.

### Verified at the new pin

- build: 0 errors, 0 warnings, Debug and Release
- `Tests.HTTP2`: 888/888 in 6 runs of 6, two at a time
- `Hermod.Tests.HTTP2` (the gate's filter): 881/882 once, then 882/882 in 40
  runs of 40, up to three at a time. Which test failed is not known: that run was
  started with `-v q`, which prints no names
- h2spec: 146/146 over h2 and h2c, twice
- `run-tests.sh`: 54/55, then 55/55; see below
- CI of `eec82aa9` in Hermod: green
- not re-run here: `h2interop`, h2bench, browsers, h2load, Autobahn

**The harness failure was a client too slow for the server's 10 s limit**, and
this time the kept log shows it. `h2attack madeyoureset priority-length` ended
with a connection abort (10053) before its scenario began, and the demo had
logged `Timed out after 10s reading the connection preface`. The day before, with
Hermod at `8d6ca431`, `h2attack malformed missingmethod` had failed the same way.
The machine was at 100 % CPU both times. The HTTP/1.1 conformance repository saw
the same there: the first TLS handshake of a .NET client process at times takes
4 to 23 s on Windows. So that is most likely what the two failures at `c7919e36`
were as well.

## Roadmap — candidate next tracks (planning only)

Ordered by value-per-effort. Tracks A–C stay in the "from scratch on
`SslStream`" spirit of the project; D is the app layer we've deliberately kept
thin; E was the structural split into shared-lib + server + client (now done,
with an HTTP/2 client as the new build). HTTP/3 is intentionally out of scope here —
it's essentially a separate transport (QUIC + QPACK + H3 framing) that shares
only the HTTP *semantics* with this stack, not the framing/HPACK/flow-control
core, so it lives in its own project rather than extending this one.

**That project now exists: `HTTP3ConformanceTests`, in the same parent directory.**
The decision above was made 2026-07-18 as a plan; it has since been acted on. A
task on this repo's list still described HTTP/3 as "the real what-comes-next for
the project" — written in contradiction of this very paragraph, and stale twice
over once the sibling repo was built. Closed 2026-07-25. Nothing about HTTP/3
belongs on this repo's backlog; the `Core` split is what makes the two projects
able to share the semantics layer, and that is the whole of the relationship
between them.

### Track A — Stream-management hardening (RFC 9113 §5) — done 2026-07-18
Rapid Reset mitigation (CVE-2023-44487), stream-ID exhaustion handling, and
outbound `MAX_HEADER_LIST_SIZE` enforcement — see the "Stream-management
hardening" entry under Current State above for the full writeup.

Server push and RFC 7540 priority stay deliberately unimplemented (push is
deprecated; 7540 priority is superseded — see Track C).

### Track B — CONNECT + WebSocket over HTTP/2 — done 2026-07-18
RFC 9113 §8.5 plain CONNECT, RFC 8441 extended CONNECT (`:protocol` +
`SETTINGS_ENABLE_CONNECT_PROTOCOL`), and RFC 6455 WebSocket framing on top —
see the "CONNECT + extended CONNECT + WebSocket" entry under Current State
above for the full writeup. RFC 9220 (WebSocket over HTTP/3) would reuse
`WebSocket.cs`'s framing layer unchanged if this project ever grew an H3
sibling — it only depends on the transport-agnostic `HTTP2Tunnel` shape
(byte-in, byte-out), not on anything HTTP/2-specific.

### Track C — Modern prioritization (RFC 9218) — done 2026-07-18
RFC 9113 deprecated RFC 7540's stream-dependency/weight priority (which we
already just ignored, and still do). The modern replacement, **RFC 9218
(Extensible Prioritization Scheme for HTTP)** — the `priority` header field,
`PRIORITY_UPDATE`, and `SETTINGS_NO_RFC7540_PRIORITIES` — plus the
priority-aware multiplexed writer rework needed to actually act on it, is
implemented; see the "RFC 9218 prioritization + priority-aware multiplexed
writer" entry under Current State above for the full writeup. The mirror
client-side *emission* of these signals (the `priority` header,
`PRIORITY_UPDATE`) was added later as polish — see "Client-side RFC 9218
priority signaling" under Current State.

### Track D — HTTP semantics layer (RFC 9110 + RFC 9111) — done 2026-07-18
The `HTTP2RequestHandler` seam is intentionally thin. Making this a *real* HTTP
server (methods, status semantics, conditional requests, ranges, content
negotiation, auth, caching) is **RFC 9110 (HTTP Semantics)** + **RFC 9111 (HTTP
Caching)** — version-independent, shared with H1/H3. This is "the application
layer above the framing" and arguably out of scope for a framing-focused
learning project, but it's where a production server's bulk lives — which is
why, unlike Tracks A–C, this one was scoped incrementally rather than taken in
full at once. All of it is now done: GET/HEAD/OPTIONS method semantics,
conditional requests (If-Match/If-None-Match/If-Modified-Since/If-Unmodified-Since),
single-range Range requests (Range/If-Range/Content-Range/Accept-Ranges),
proactive content negotiation (Accept/Accept-Encoding/Accept-Language, `Vary`,
the 406-vs-default policy), the **RFC 9110 §11 authentication framework** (Basic
+ Bearer + Digest/RFC 7616 + Token + transport-layer mTLS), and **RFC 9111 caching** (a client-side cache
with shared-cache semantics — Cache-Control, age/freshness, conditional
revalidation, Vary keying, invalidation, stale-while-revalidate) — see the
"RFC 9110 'core mechanics' + content negotiation", "Authentication", and
"RFC 9111 HTTP caching" entries under Current State above. Nothing left open in
Track D.

### Track E — HTTP/2 client + shared-library split — done 2026-07-18
The stated target — three parts instead of one: a **shared HTTP library**
(`Core`), an **HTTP/2 server**, and an **HTTP/2 client** — is fully realized.

- **Phases 1–3** (generalize the stream layer via `HTTP2Role`; build
  `HTTP2ClientConnection` + `HTTP2Client`; interop-verify the client against
  both our server and .NET Kestrel, 14/14) — see the "HTTP/2 client +
  stream-manager generalization" entry under Current State.
- **Phase 4** (the physical split into `Core`/`Server`/`Client`/`Demo`, with
  `HTTP2Settings`/`HTTP2RequestHandler` extracted to Core and `WebSocket.cs`
  behind `IHTTP2Tunnel`) — see the "Physical project split" entry under Current
  State.

This satisfies the Conventions interop rule on both sides of the wire (server
vs. `HttpClient`/curl; client vs. Kestrel). The namespace has been renamed to
`org.GraphDefined.Vanaheimr.Hermod.HTTP2` (Vanaheimr/Hermod convention). The
WebSocket *client* + client-side CONNECT (reusing `WebSocket.cs` over a
client-side `IHTTP2Tunnel`) that were noted here as natural extensions are now
done — see "WebSocket / CONNECT-capable client" under Current State.

### HTTP/3 — out of scope (its own project)
Not tracked here. It's a separate transport (QUIC, RFC 9000/9001/9002 over UDP)
with QPACK (RFC 9204, not HPACK — HPACK's ordered dynamic table would
reintroduce head-of-line blocking over QUIC's out-of-order streams) and its own
H3 framing (RFC 9114). It shares only the HTTP *semantics* (RFC 9110) with this
stack; the framing/HPACK/flow-control core here isn't reused. The one seam that
*could* be shared is a version-agnostic `HTTP2RequestHandler` (see Track D). It
belongs in a dedicated project, built on `System.Net.Quic` (MsQuic) the way
this one builds on `SslStream`.

*Since acted on, and the prediction in that last sentence was wrong on the
transport: `HTTP3ConformanceTests` went one layer lower and builds on raw UDP
sockets, hand-rolling QUIC and TLS 1.3 rather than delegating to MsQuic — which
is the more consistent reading of "from scratch" anyway. Both stacks have since
been vendored into Hermod (`Hermod/QUIC`, `Hermod/HTTP3`), so the split between
the two repositories is now the same one this repo has: stack in Hermod, host
and harnesses in the conformance repo.*

### Suggested order
A, B, C, D, and E are all done, plus client-side RFC 9218 priority signaling,
the full h2spec-conformance track (146/146), the full HPACK encoder,
Slowloris/timeout hardening, client robustness, streaming bodies + response
trailers, a WebSocket/CONNECT-capable client, WINDOW_UPDATE batching +
larger flow-control windows, on-the-fly content coding (gzip/brotli/
deflate), 1xx interim responses (`Expect: 100-continue`, 103 Early Hints), and
h2c (cleartext prior-knowledge — see the h2c entry under Current State). Every
Tier-1 and Tier-2 item from the original weighted analysis is now done. The
only remaining candidate is a neutral home for the demo — as interest dictates.

