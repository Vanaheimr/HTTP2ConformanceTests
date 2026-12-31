# HTTP/2 Conformance Tests & Demo — C# / .NET 11

This repository is the **runnable demo host** plus the **conformance / interop
test drivers** for the from-scratch HTTP/2 stack (built directly on `SslStream`
— no `Kestrel`, no `HttpListener`, no `System.Net.Http` HTTP/2 stack). The stack
itself lives in the Vanaheimr **Hermod** library, pulled in here as a git
submodule under `libs/Hermod/Hermod/HTTP2/` (split by concern into `Core` — the
direction-neutral framing, HPACK, stream layer, settings, HTTP semantics —,
`Server`, `Client` and `WebSocket`). This repo adds the `Demo/` host,
the `tests/` live-host raw-frame harnesses, the `h2bench` benchmark, and the
h2spec/Autobahn drivers; the
887 NUnit unit + integration tests live with the stack in Hermod
(`HermodTests/HTTP2/`).

This is a learning/reference implementation in the spirit of the Vanaheimr
Hermod protocol stacks (SMTP, IMAP, HTTP/2, DHCP, NTS-KE, TCP, ... hand-rolled
in C#).

[`AGENTS.md`](AGENTS.md) is the short version of this file, for whoever works
here: where things are, the commands, the rules. A rule that changes here
changes there too.

This file (CLAUDE.md) holds the **working notes for this repo** plus a
**concern-level map of the stack under test** (the Architecture tables below),
a current-state summary, and the conventions. The stack's own reader-facing
reference (API, RFC-compliance matrix, feature detail) lives next to the code in
`libs/Hermod/Hermod/HTTP2/README.md`; the full chronological **build log** — every
feature, the design decisions, edge cases found, and how each was verified — is
in [`docs/BUILD_LOG.md`](docs/BUILD_LOG.md).

## Build & Run

The HTTP/2 stack lives in the **Hermod** submodule (`libs/Hermod/Hermod/HTTP2/`,
split into `Core`/`Server`/`Client`/`WebSocket`); this repo wraps it with
the runnable `Demo`, the remaining live-host harnesses under `tests/`, and the
root-level solution `HTTP2.slnx` (which also pulls `Hermod`/`Styx` +
`HermodTests`/`StyxTests` as dependencies). Since 2026-12-29 two more
submodules sit beside them, because the build expects them there:
`MetrologicalCBOR.NET`, which Styx is built on, and `TOTP.NET`, which Hermod is
built on. Clone **with submodules**
(`git clone --recurse-submodules …`, or `git submodule update --init --recursive`
after the fact) — otherwise `libs/` is empty and nothing builds.

```bash
# from the repository root (not src/ — that was removed when the stack moved
# into the Hermod submodule):
dotnet build HTTP2.slnx
dotnet run --project Demo/HTTP2.Demo.csproj
# then, from another shell:
curl --http2 -k https://localhost:8443/
curl --http2 -k https://localhost:8443/echo -d "Hello HTTP/2!"
curl --http2 -k https://localhost:8443/large   # 128 KiB — exercises flow control
curl --http2 -k https://localhost:8443/slow    # 2 s handler — exercises multiplexing
curl --http2 -k -X QUERY --data 'ap' https://localhost:8443/search  # RFC 10008 QUERY
# cleartext h2c (prior knowledge — no TLS), on :8080:
curl --http2-prior-knowledge http://localhost:8080/
```

Note: the stock Windows curl (Schannel build) has no HTTP/2 support and silently
falls back to HTTP/1.1 — use a curl with nghttp2, or .NET's `HttpClient`.

Target framework is `net11.0` (since 2026-11-19, with Hermod and Styx). Uses a
self-signed cert generated at startup.

**Tests:** most coverage is the **887 NUnit tests** in
`libs/Hermod/HermodTests/HTTP2/` — run `dotnet test HTTP2.slnx --filter
"FullyQualifiedName~Tests.HTTP2"`. The remaining **55** live-host harness runs
(demo-driven raw-frame scenarios) run via `tests/run-tests.sh`; conformance via
`tests/h2spec.sh` (146/146 over h2 + h2c) and `tests/autobahn.sh` (481/517 —
the 36 are RFC-required declines, see the floor in that script).
**One runner each, in bash** — including on Windows, under the Git Bash that
ships with Git for Windows. Each used to have a PowerShell twin, and that pair
is the subject of the `$Args` entry under *Harnesses that differed on Linux*
below: they drifted, and two runners produced two numbers that read as
agreement. What is genuinely platform-specific — freeing a stale listener, and
Docker's networking model — lives in `tests/lib.sh` and in one branch of
`autobahn.sh`. Performance is
measured by `tests/h2bench` (`dotnet run -c Release --project tests/h2bench`) —
not a pass/fail gate, but the baseline any optimisation has to beat. See
[`tests/README.md`](tests/README.md).

## Architecture

The stack lives in the **Hermod** submodule under `libs/Hermod/Hermod/HTTP2/`,
split by concern into `Core` (shared, direction-neutral), `Server`, `Client`,
`WebSocket`; the runnable **`Demo`** (in this repo, `→ Hermod`,
`Styx`) is the host. Dependency direction is `Core ← Server`, `Core ← Client` —
Core never references the role-specific code. The concern tables below name the
primary file(s) per concern; **their paths are relative to
`libs/Hermod/Hermod/HTTP2/`** (e.g. the `Core/` table → `…/HTTP2/Core/`).

**File layout (updated 2026-07-20):** each public enum / interface / class /
struct / record now lives in its **own file named after the type**; a
one-line delegate stays in the file of the type it seams (placed above it), and
extension/helper static classes likewise. The tables below therefore group the
files by **concern** and name the primary/representative file(s) per concern —
not every single type file (e.g. the frame enums, HPACK's two tables, the
WebSocket value types, and the auth schemes are each their own file).

**`Core/`** — the shared, direction-neutral library:

| Concern (primary file[s]) | Responsibility |
|---|---|
| `HTTP2Frame.cs` (+ `HTTP2FrameType.cs`, `HTTP2FrameFlags.cs`, `HTTP2ErrorCode.cs`, `HTTP2SettingsParameter.cs`, `HTTP2StreamState.cs`, `HTTP2Role.cs`, `HTTP2*Exception.cs`) | 9-byte frame header parse/serialize + frame factories; the frame type/flag/error-code/role enums and the exception types are sibling files |
| `HPACKDecoder.cs` / `HPACKEncoder.cs` (+ `HuffmanDecoder.cs` / `HuffmanEncoder.cs`) | RFC 7541: static + dynamic table, integer/string coding, Huffman decode **and encode**, full-featured encoder (static + per-connection dynamic table + Huffman) |
| `HTTP2Stream.cs` (+ `HTTP2StreamManager.cs`, `HTTP2OutboundQueue.cs`, `HTTP2OutboundItem.cs`, `HTTP2Priority.cs`) | Per-stream state machine (RFC 9113 §5.1), per-stream flow-control windows, RFC 9218 priority + outbound DATA queue, role-parameterized `HTTP2StreamManager` |
| `HTTP2FrameWriter.cs` | The connection's write lock plus a 16 KiB write buffer, in two modes. The client's (the default): the last writer waiting flushes, under the lock. The server's (`SendOutsideTheLock`, since Hermod#217): a writer leaving the lock starts a send if none runs, outside the lock, and the sender takes what is written meanwhile once its send is done. It looks for more and stops in one step, under the gate the writers write under (Hermod#222); in two, a writer leaving in between was left behind. In both, the DATA writer loop batches until nothing is sendable, and a GOAWAY is flushed at once. The server writes through it since Hermod#195, the client since Hermod#197, where the request starts waiting in line for `requestStartLock` share one batch and the last of them flushes. Since Hermod#202 the server sends a small buffered response's HEADERS and its one DATA frame in one hold, when no stream has DATA queued |
| `HTTP2Settings.cs` | The connection-settings bag (advertised vs. peer), used by both roles |
| `HTTP2HeaderList.cs` | RFC 9113 §6.5.2 header-list accounting (name + value + 32 per field, uncompressed) — the one formula both roles measure `MAX_HEADER_LIST_SIZE` against |
| `HTTP2Trailers.cs` | RFC 9113 §8.1 trailer-field validation (no pseudo-headers, lowercase names) — identical whichever direction they travel, so the server's response trailers and the client's request trailers cannot drift apart |
| `HTTP2EarlyData.cs` | RFC 8470: the `Early-Data` field and the safe-method policy behind 425. We terminate no 0-RTT (`SslStream` has no early-data API), so this is about what an *intermediary* forwards to us |
| `HTTP2CipherSuites.cs` | RFC 9113 §9.2.2 / Appendix A: which TLS 1.2 cipher suites may carry HTTP/2 (ephemeral key exchange + AEAD), used by both roles after the handshake |
| `HTTP2EventSource.cs` (+ `HTTP2Diagnostics.cs`) | The observability seam: structured events + counters via `EventSource`, connection/request spans via `ActivitySource` — both BCL, so no logging dependency. The stack writes nothing to the console itself |
| `HTTP2RequestHandler.cs` | The app-logic request-handler delegate (produced by `HTTPSemantics`, consumed by the server) |
| `IHTTP2RequestStream.cs` (+ `HTTP2StreamingHandler` delegate) / `IHTTP2ResponseStream.cs` | The streaming seam (incremental body + trailers + 1xx interim responses, for gRPC-style bidi and 103 Early Hints) |
| `IHTTP2Tunnel.cs` | Transport-agnostic byte-tunnel interface, so `WebSocketConnection.cs` doesn't depend on the server's concrete tunnel |
| `WebSocketConnection.cs` (+ `WebSocketDeflate.cs`, `WebSocketOpcode.cs`, `WebSocketMessage.cs`, `WebSocketRole.cs`, `WebSocketProtocolException.cs`) | RFC 6455 WebSocket framing (masking, opcodes, fragmentation, close handshake) + RFC 7692 permessage-deflate over an `IHTTP2Tunnel`, direction-aware via `WebSocketRole` |
| `HTTPSemantics.cs` | RFC 9110 semantics as an `HTTP2RequestHandler`: reads `:method` and `:path` and hands the rest to the version-independent `HTTPResourceSemantics` (moved to Hermod's `HTTP/`, below) — never touches frames/streams/HPACK |
| `HTTPAuthentication.cs` | The HTTP/2 side of the RFC 9110 §11 authentication framework (401/WWW-Authenticate/Authorization). The framework itself and the Basic (RFC 7617) / Bearer (RFC 6750) / Digest (RFC 7616) / Token schemes moved **out** of `HTTP2/` on 2026-10-01 into Hermod's version-independent `HTTP/Authentication/` — see the pin-bump note in [`docs/BUILD_LOG.md`](docs/BUILD_LOG.md) |

**The cookie jar was never in `HTTP2/`**: `HTTPCookieJar` (+ `HTTPStoredCookie`)
is in Hermod's `HTTP/General/` since 2026-12-31 (Hermod#584), and stores and
returns cookies by RFC 6265bis §5.7 and §5.8. `HTTP2ClientOptions.CookieJar`
switches it on, and since Hermod#586 `AHTTPClient.CookieJar` does for HTTP/1.x.

**Moved out of `HTTP2/` into Hermod's version-independent `HTTP/`**, so that
the HTTP/1.x stack shares them — the HTTP/2 stack still uses each of them,
under `org.GraphDefined.Vanaheimr.Hermod.HTTP`:

| Concern (file[s] under `libs/Hermod/Hermod/HTTP/`) | Responsibility | Moved |
|---|---|---|
| `Authentication/` (Basic/Bearer/Digest/Token schemes) | The RFC 9110 §11 framework the HTTP/2 side in `HTTPAuthentication.cs` builds on | 2026-10-01 |
| `HTTPAlternativeService.cs` | RFC 7838: the `Alt-Svc` field-value grammar (protocol id, alt-authority, `ma`/`persist`, `clear`) in both directions — carried by the ALTSVC frame or the header field | 2026-10-28 |
| `HTTPDigest.cs` (+ `HTTPDigestVerification.cs`, `HTTPDigestMismatchException.cs`) | RFC 9530 digest fields: `Content-Digest` (the octets of this message) vs. `Repr-Digest` (the whole representation), the `Want-…` preference grammar, and verification — sha-256/sha-512 only, computed over the *encoded* bytes, so both roles digest what actually crosses the wire. Parsed strictly as RFC 9651 structured fields since the move | 2026-10-28 |
| `HTTPAuthority.cs` | Which origins a connection is authoritative for: `:authority` parsing, RFC 6125 name matching, and the certificate- / Origin-Set-derived predicates behind 421. Moved because RFC 9110 §7.4 asks the question whatever the version: the HTTP/1.1 server now answers a `Host` its certificate does not cover with 421 too, through the same predicate. For HTTP/2 only the namespace changed | 2026-10-29 |
| `HTTPResourceSemantics.cs` (+ `HTTPResource.cs`, `HTTPResourceHandler.cs`) | RFC 9110's core mechanics: GET/HEAD/OPTIONS, conditional requests, Range requests, proactive content negotiation (Accept*/Vary), opt-in on-the-fly content coding (gzip/br/deflate), QUERY. Knows no HTTP version; the HTTP/1.x server reaches it through `AddResource`, HTTP/2 through the thin `HTTPSemantics` in `Core` | 2026-11-20 |
| `HTTPRedirect.cs` (+ `HTTPRedirectTarget.cs`) | RFC 9110 §15.4: `Location` resolution (RFC 3986 §5) plus the per-status method/body rewriting rules, and whether the target is the same origin — moved when the HTTP/1.x client began to follow redirects | 2026-11-20 |
| `HTTPValidators.cs` (+ `HTTPContentRange.cs`) | RFC 9110 §8.8/§13/§14 primitives: HTTP-date parse *and* format, entity-tag lists, strong/weak comparison, and `Content-Range` parse *and* format — the servers evaluate preconditions with them, the clients build them; moved when the HTTP/1.x client began to resume downloads | 2026-11-20 |
| `Authentication/HTTPClientAuthenticator.cs` (+ `HTTPClientCredentials.cs`) | The client half of RFC 9110 §11: parse a `WWW-Authenticate` challenge and compute the `Authorization` credential (Digest/Bearer/Token/Basic) — the mirror of the validating schemes beside it; moved when the HTTP/1.x client began to answer a 401 | 2026-11-20 |
| `Caching/` (`HTTPCache.cs` + `HTTPCacheControl.cs`, `HTTPStoredResponse.cs`, `HTTPCacheStatus.cs`, `HTTPCacheMode.cs`, `HTTPCacheUsability.cs`, `HTTPCacheDecision.cs`) | RFC 9111 caching *logic*: Cache-Control parsing, age/freshness computation, storability, revalidation, Vary keying — store-agnostic, direction-neutral. `HTTP2CachingClient` stays in `Client/`; the HTTP/1.x client has a cache of its own on the same logic | 2026-11-21 |

**`Server/`** — references `Core`:

| Concern (primary file[s]) | Responsibility |
|---|---|
| `HTTP2Connection.cs` (+ `HTTP2ConnectResult.cs` [+ `HTTP2ConnectHandler` delegate], `HTTP2Tunnel.cs`, `HTTP2Timeouts.cs`) | Connection preface, SETTINGS handshake, the frame dispatch loop, request assembly, CONNECT tunneling (`HTTP2Tunnel` implements `IHTTP2Tunnel`), the priority-aware DATA writer loop (RFC 9218), streaming dispatch + response trailers, Slowloris/idle timeouts |
| `HTTP2RequestStream.cs` / `HTTP2ResponseStream.cs` | Server-side impls of the Core streaming seam over one `HTTP2Stream` |
| `HTTP2Server.cs` (+ `HTTP11FallbackHandler` delegate) | `TcpListener` + `SslStream` with ALPN `h2` negotiation and TLS-handshake timeout; `http/1.1` advertised only when an `HTTP11Fallback` handler is supplied (h2-only otherwise); optional `Cleartext` mode (h2c prior-knowledge, no TLS) |

**`Client/`** — references `Core`:

| Concern (primary file[s]) | Responsibility |
|---|---|
| `HTTP2ClientConnection.cs` (+ `HTTP2Response.cs`, `HTTP2ResponseHead.cs`, `HTTP2RequestHandle.cs`, `HTTP2ClientStream.cs`, `HTTP2ClientTunnel.cs`, `HTTP2ClientOptions.cs`) | Client-role connection: sends the preface, allocates odd request streams, sends requests + assembles `HTTP2Response`s; the response/handle/stream/tunnel/options types are sibling files |
| `HTTP2Client.cs` | Dialer: TCP connect + TLS/ALPN `h2` handshake (or optional `Cleartext` h2c prior-knowledge), the client-side counterpart of `HTTP2Server` |
| `HTTP2CachingClient.cs` | RFC 9111 cache (store + origin wiring) in front of a client connection — serves fresh hits, revalidates stale entries, keys by `Vary` |
| `HTTP2ClientPool.cs` | Single-origin connection pool — keeps N warm connections, routes to the least-loaded, fails over not-processed requests, and self-heals dead connections in the background |

**`Demo/`** — references `Server` + `Client`:

| File | Responsibility |
|---|---|
| `Program.cs` | Demo host (TLS `h2` on :8443 + cleartext `h2c` on :8080) + self-signed cert + example request/connect/resource handlers (the app-logic plug-in point), plus a `ConsoleEventListener` showing the observability seam from the consumer side |

The stack (`Core`/`Server`/`Client`/`WebSocket` in Hermod) and the `Demo`
here all share the `org.GraphDefined.Vanaheimr.Hermod.HTTP2` namespace (the
Vanaheimr/Hermod convention).

The integration seam for real application logic is the `HTTP2RequestHandler`
delegate (in `Core`): it receives decoded headers + body and returns response
headers + body. That is where an existing HTTP/1.1 handler would plug in. The
parallel seam for tunnels (CONNECT, extended CONNECT) is `HTTP2ConnectHandler`
(in `Server`): it decides accept/reject, and — if accepted — runs against an
`HTTP2Tunnel` (a raw bidirectional byte stream over the accepted CONNECT
stream). The client's seam is `HTTP2ClientConnection.SendRequestAsync`.

The `Core`/`Server`/`Client` split (Track E, done 2026-07-18) makes the
direction-neutral vs. role-specific boundary physical rather than conventional:
`Core` holds everything usable by both roles (frames, HPACK, the
role-parameterized stream layer, settings, the request-handler seam, RFC 9110
semantics, WebSocket framing behind `IHTTP2Tunnel`); `Server` and `Client` are
the two mirror connection roles built on top; neither can accidentally depend on
the other, and Core can't depend on either.

## Current State

The stack is **HTTP/2 feature-complete** and verified end-to-end. Everything below
the HTTP application semantics is implemented and interop-tested on *both* sides
of the wire (our server ↔ .NET `HttpClient`/curl; our client ↔ .NET Kestrel):

- **Protocol core (RFC 9113 / 7541):** 9-byte framing, HPACK decode **and**
  encode (Huffman both ways, per-connection dynamic table), the role-parameterized
  stream layer + state machine, flow control (batched WINDOW_UPDATE, 1 MiB
  windows, consumption-driven backpressure), and the priority-aware multiplexed
  writer (RFC 9218). Full abuse hardening: Rapid Reset (CVE-2023-44487),
  MadeYouReset (CVE-2025-8671, since Hermod#553: resets the peer provokes count
  too, and at most twice `MAX_CONCURRENT_STREAMS` handlers run at once),
  CONTINUATION-flood (CVE-2024-27316), PING/SETTINGS floods, stream-ID exhaustion,
  in/outbound `MAX_HEADER_LIST_SIZE` on both roles (shared accounting in
  `HTTP2HeaderList`), and Slowloris/idle/handshake/SETTINGS-ACK
  timeouts. Both roles hold every field to RFC 9113 §8.2 and §8.2.1
  (`HTTP2FieldCharacters`, since 2026-11-26), the client a response's
  pseudo-header fields too. Every time source is injectable via the BCL `System.TimeProvider`
  (`HTTP2ClientOptions.TimeProvider` / `HTTP2Timeouts.TimeProvider`, default
  `TimeProvider.System`) for deterministic clock/timeout tests. The §9.2 TLS
  profile is enforced on both roles: renegotiation off, and a TLS 1.2 cipher
  suite from Appendix A answered with `GOAWAY INADEQUATE_SECURITY`.
- **Authoritative origins:** `:authority` is checked against the server
  certificate's identities (or an announced Origin Set) and a request for an
  origin we don't serve gets **421 Misdirected Request** — the counterpart to
  connection coalescing (§9.1.1). The **ORIGIN frame** (RFC 8336) lets the server
  state that set explicitly; the client parses and exposes it. **ALTSVC**
  (RFC 7838) answers the neighbouring question — where else the *same* origin is
  reachable — completing the set of non-deprecated frame types.
- **Server + client, two transports:** mirror connection roles over TLS `h2`
  (ALPN, + optional mTLS) and cleartext `h2c` (prior knowledge). The client adds
  robustness (REFUSED_STREAM auto-retry, MAX_CONCURRENT_STREAMS gating,
  GOAWAY/exhaustion → retry-safe `HTTP2RequestNotProcessedException`, PING
  keepalive) and a single-origin connection pool (`HTTP2ClientPool` — warm
  connections, least-loaded routing, failover, background self-heal).
- **Tunneling / WebSocket / gRPC:** plain + extended CONNECT (RFC 8441), RFC 6455
  framing + RFC 7692 permessage-deflate (both roles), and real gRPC — all four
  call types — over the streaming seam (`HTTP2StreamingHandler` +
  request/response streams + trailers in **both** directions:
  `IHTTP2ResponseStream.CompleteAsync(Trailers)` on the server,
  `HTTP2ClientStream.CompleteRequestAsync(Trailers)` on the client),
  interop-tested against `Grpc.Net.Client` and — for the client's request
  trailers — against Kestrel's `Request.GetTrailer`.
- **HTTP semantics (version-independent, never touches framing; since 2026-11-20 in Hermod's `HTTP/`, shared with HTTP/1.x):** RFC 9110
  methods / conditional requests / Range (single + multi `multipart/byteranges`) /
  proactive content negotiation / on-the-fly gzip-brotli-deflate; the QUERY method
  (RFC 10008); 1xx interim responses (`Expect: 100-continue`, 103 Early Hints);
  the §11 auth framework (Basic/Bearer/Digest/Token + transport-layer mTLS); and
  RFC 9111 client-side caching (freshness, revalidation, `Vary`, shared/private).
- **Early data (RFC 8470):** we terminate no TLS 1.3 0-RTT — `SslStream` exposes
  no early-data API, verified rather than assumed — so there is no replay window
  of our own. What is implemented is the reachable half: the server judges an
  intermediary's `Early-Data: 1` (safe methods pass, everything else gets **425
  Too Early** with `no-store`; overridable via `AcceptEarlyData`), on both the
  buffered and the streaming dispatch path, and the client repeats a 425 exactly
  once with the field removed.
- **Content integrity (RFC 9530):** opt-in `Content-Digest` / `Repr-Digest` on
  both roles. The server digests every content-bearing response (plus the
  representation digest a 206 needs) and validates an inbound digest on QUERY;
  the client asks, verifies *before* decoding, and — the payoff — verifies a
  resumed `DownloadAsync` against the `Repr-Digest` no single range response
  could have proven. `HTTPDigestVerification` keeps "nothing was checked" and
  "it matched" apart; a mismatch throws.
- **Client-side semantics (in progress):** the client now decodes
  `content-encoding` (opt-in `AutomaticDecompression`, bomb-bounded) and answers
  a **401** from a `WWW-Authenticate` challenge (Digest > Bearer > Token >
  Basic, one retry, never preemptive). `DownloadAsync` resumes an interrupted
  transfer with `Range` + `If-Range` (strong validators only; 200 means restart,
  and the stale prefix is truncated), conditional GETs round-trip to 304, and
  `MaxRedirects` follows `Location` with the §15.4 rewriting rules — but only
  within this connection's own origin, since pooling is single-origin by design.
  Since 2026-11-27 Hermod's `HTTP/` reads `Set-Cookie` and `Cookie` as
  RFC 6265bis has a user agent read them (`HTTPCookie`), and since 2026-12-31
  (Hermod#584) the client stores and sends them, opt-in via `CookieJar`:
  buffered and streamed requests, WebSockets, each redirect hop, the answer to a
  401. A caller's own `cookie` field wins, and a TRACE carries none (RFC 9110
  §9.3.8, Hermod#586). `HTTP2CachingClient` sits above the
  connection that adds the cookies, so it asks the jar for its `Vary` selection,
  and it no longer stores the end of a redirect under the path it began at.
  The HTTP/1.x client uses the same jar (Hermod#586), and the two can share one.

**Verification:** **887/887** NUnit tests and **55/55** harness runs on *both*
platforms — one `tests/run-tests.sh`, run under Git Bash on Windows and bash on
Debian 13 — all gated per push by `.github/workflows/ci.yml`. Since
2026-12-04 HermodTests runs its fixtures in parallel, and since then some
HTTP/2 tests that stage a race or wait on the wall clock fail now and then
under load: 4 runs of 10 of the 855 on 2026-12-05, each time a different
test, all of them tests. The three that stage a reset against the read loop
were the test helper's, which ended its wait on a thread that was no longer
the reader. Hermod#390 fixed it, and the pin `89300d10` gave 10 runs of 10
green. Of two more found while hunting, one was a test's as well
(Hermod#393). The other is a Schannel credential that .NET 11 found disposed
in a client handshake, once in 241 runs and in none of 122 515 handshakes
of a repro. `ConnectionError_FramesStillComing` gave up during setup, on a
Schannel handshake that took up to 15.7 s under load; since Hermod#400 the
setup waits 30 s. The TLS 1.2 silent-client test measured that slowness
from the other side: its stopwatch started after the client's handshake,
the server's preface timer before. Since Hermod#404 the test fires that
timer itself. The `HttpClient` 8 s timeouts and a gRPC handshake closed
after 14.4 s were the same slowness, against the tests' 8 s and the test
server's 10 s; since Hermod#405 setting up a connection may take 30 s
wherever that is not what a test is about. One `ResourceExhausted` of a
gRPC test, after 17.9 s, was a preface later than the server's 10 s, by
every sign, which those 30 s allow for too. The gate of
`776c980` then died on Debian on 2026-12-06, and that one was the server's: a
timeout that fired as its read ended threw on the thread pool, which ends the
process. Hermod fixed it on 2026-12-22 (`f3d14f6f`), and the pin has it since
`69df81a0`. On 2026-12-29, at `001a3237`, 1 run of 6 failed on
`HandlersThatOutliveTheirStreams_AreBounded`, and that is the test's: it read
its count of started handlers before the last one had started. Since
Hermod#564 it waits for them, and the pin `e150cf93` gave 6 runs of 6. A handler
still ending could hold the last place in the same test; Hermod#580 fixed that,
and `68592233` gave 6 of 6 as well. See the entries of those days in
[`docs/BUILD_LOG.md`](docs/BUILD_LOG.md). The
Linux leg is a real gate as of 2026-08-13; the three scenarios that used to
differ there are settled, and *Harnesses that differed on Linux* below records
what each turned out to be, because none of the three was what it first looked
like. **h2spec 146/146** and
**Autobahn 481/517** (full RFC 6455 + permessage-deflate) are no longer "as last
run": `.github/workflows/nightly.yml` re-measures both every night — Autobahn
with a caveat, since now and then it dies rather than reporting a result (4 of
34 nights up to 2026-09-18, five times since against at least 62 green
nights; all were kernel OOM kills in section 12: in 12.4.6 on 2026-10-10, in
12.4.4 on 2026-11-20, on 2026-11-21 in 12.4.3 and, in the repeat three minutes
later on the same runner, in 12.4.4, on 2026-11-22, with 12.4 split off,
in 12.3.11 and then 12.3.12, and on 2026-11-23 in 12.3.12 twice. The last two
nights ran on EC2 `m8id` runners without swap, an Intel type. The kill reports
name the consumer: **wstest itself**, the fuzzing client, at 13 – 17 GiB,
against 55 – 106 MiB for our echo server. The best explanation, measured locally on 2026-11-22: wstest's PyPy
sizes its nursery at half the CPU `cache size` (an Intel CPU's L3), and what
wstest keeps grows with it. Through 12.3 that was 2.9 GiB at 4 MiB and over
8 GiB at 64 MiB. Since then `tests/autobahn.sh` pins it to 4 MB and prints the
host's CPU and wstest's peak each night. Which CPUs the dead runners had is not
known. `tests/autobahn.sh`
repeats a run lost that way once, as a whole run and with a warning, but only
when the kernel's report names wstest and our server is under 1 GiB, and it
runs 12.4 in a fresh wstest of its own, after the rest. Neither saves a night
on which the runaway happens: all three nights with a second attempt lost it
too, and without 12.4 it came in 12.3. The pin arrived after 2026-11-23.
Its first night, 2026-11-24, was clean, but on an AMD EPYC 7763 with a
`cache size` of 512 KB, where PyPy picks 4 MiB anyway. There wstest peaked
at 3 605 MiB in `main` and 1 072 MiB in `12.4`. The pin holds on Intel too.
Three nights up to 2026-12-04 ran on Intel Xeons, whose `cache size` is their
L3, 260 MB and 480 MB. Unpinned, PyPy would have picked 130 and 240 MiB there,
and with 240 MiB wstest had passed 8 GiB locally. Pinned, all three were clean,
with wstest at 3 576 – 3 782 MiB in `main`, as on AMD),
which is written up in [`docs/BUILD_LOG.md`](docs/BUILD_LOG.md) (alongside a
**`against-hermod-master`** job — named as in the DNS/NTS conformance repos,
which grew the same thing independently — that runs the gate's own build and
tests against Hermod/Styx
*master* rather than the pin — the gate stays deterministic on the pin, the
nightly says whether the pin is safe to advance), and the run
of 2026-08-13 put h2spec at 146/146 **four times over** — TLS `h2` and cleartext
`h2c`, on Windows and Debian 13. Reference peers (test-only, don't count against
the BCL-only rule): .NET `HttpClient`, Kestrel, curl (nghttp2), `Grpc.Net.Client`,
**headless Chrome + Edge** via `tools/browser-interop.ps1` (4/4 each — the
`nextHopProtocol` check is the browser's own verdict that it spoke h2, and 4×
`/slow` finishing in 2 s rather than 8 is multiplexing witnessed from outside),
and **h2load** via `tools/h2load.sh` (20 000/20 000 completed per scenario, up to
10 000 concurrent streams offered, and a foreign HPACK decoder measuring our
encoder at 90.6 % header savings)
— plus, since 2026-08-13, **eight foreign servers** the client is pointed at by
`tests/h2interop` (nginx, GFE, Cloudflare, HAProxy, LiteSpeed, Caddy, Apache,
GitHub). See [`INTEROP.md`](INTEROP.md) for the matrix in both directions and
what it surfaced. The pure in-memory Core unit tests (Huffman, HPACK encoder,
`HTTP2StreamManager`) live as NUnit fixtures in Hermod's `HermodTests/HTTP2/`,
not as harnesses here.

**Harnesses that differed on Linux** (found 2026-08-13, when `run-tests.sh`
first made the suite runnable there; **all settled 2026-08-13**). Windows
reported 48/48, Linux 45–46/48 across WSL and the CI container. Three scenarios
were involved and all three are now green on both platforms — but the value of
the episode is that **not one of them was a platform difference.** Two were
defects, in opposite halves of the project, and the third was the reason nobody
had noticed either:

- `h2attack trailers no-endstream` — **a real server bug.** Trailers without
  END_STREAM were rejected in `HandleHeaders`, which throws *before* the field
  block reaches the HPACK decoder — but the peer had already folded that block
  into its encoder's dynamic table. From then on the two tables differed by one
  entry, and the stream that misbehaved was not the one that paid: the *next*
  request indexed an entry we did not have and died with `COMPRESSION_ERROR:
  HPACK dynamic table index 63 out of range`. The check now lives in
  `CompleteHeaders`, after the decode. The neighbouring `trailers pseudo` case
  passed throughout precisely because a pseudo-header *has* to be decoded to be
  recognised, so that path always decoded first. Pinned by
  `RejectedTrailers_DoNotDesyncHPACK` in Hermod's `RfcPolishTests` — the 212
  in-process tests had missed it, and that run took them to 213.
- `h2priority urgency-header` and `priority-update` — **harness defects, not
  flakiness to be tuned away.** Both wanted to observe which stream the writer
  prefers when several are sendable, and neither ever established that state:
  they opened two streams and inspected the burst after a fixed delay. A
  scheduler can only choose among streams that are *candidates*, and a response
  that has not been queued yet is not one. Measured, `urgency-header` failed
  **19 runs in 20** on Linux, always the same way — the u=7 stream drained the
  entire 65535-byte connection window before the u=0 stream's handler had
  enqueued anything, so the harness reported "a u=7 frame was interleaved after
  the u=0 stream started" about a u=0 stream that had never started.
  `priority-update` failed 1 in 20 for a sharper reason of its own: it topped
  the *connection* window up before the promoted stream's own window, leaving
  one moment in which the promoted stream was the only one that could not send
  — and the server, correctly, served the other one. Both now park the two
  streams window-blocked (advertising `INITIAL_WINDOW_SIZE = 1`, so each spends
  exactly one observable byte and stops) and release them with a single SETTINGS
  frame, which RFC 9113 §6.9.2 applies to every open stream at once. The
  contention is a fact rather than a hope, no `Task.Delay` is left in either
  assertion path, and both still fail 6/6 against a deliberately broken
  `ComparePriority` — a test that cannot fail would have been the worse outcome.
- **Why Windows looked greener the whole time:** it wasn't. `run-tests.ps1`
  named its harness-argument parameter `$Args`, which is a PowerShell automatic
  variable, so it was **never bound** and every demo-driven harness ran with no
  arguments — i.e. its default mode. Twelve `h2attack` labels, one scenario
  actually executed twelve times, and 48/48 reported. Pass/fail detection was
  never wrong; *what had run* was. That is why Windows "passed" the trailers
  scenario the server bug was hiding behind, and the earlier note here claiming
  it passed by luck of timing was wrong — it never ran. The bash runner passes
  its arguments positionally and could not trip over this, which is why the
  disagreement between the two platforms was worth taking seriously rather than
  explaining away.
- **Consequence: there is one runner per driver now, in bash.** The
  PowerShell twins of `run-tests`, `h2spec` and `autobahn` were removed rather
  than fixed. The argument is not that bash is nicer — it is that two
  implementations of the same runner produce two numbers that *look* like
  corroboration, and this repository has now paid for that twice over. The bash
  runner was verified under Git Bash on Windows before the swap, 48/48 and
  including the stale-listener path; what is genuinely platform-specific went
  to `tests/lib.sh` (`free_ports`, which needs `Get-NetTCPConnection` via
  `powershell.exe` because `netstat` is *localized* — a German Windows prints
  "ABHÖREN") and to one branch in `autobahn.sh` (Docker Desktop has no
  `--network host`, so it uses the default bridge and `host.docker.internal`,
  as the PowerShell version did). The nightly runs Autobahn only on
  `ubuntu-latest`. On 2026-10-29 that branch was driven under Git Bash with a
  stand-in for `docker`, and everything up to the container held. The run also
  turned up a defect: `python3` on Windows was the Store stub, so it ended
  without a verdict (fixed). **Docker Desktop itself is still unverified.**

**Performance** is measured by `tests/h2bench`. **Hermod's switch to
`runtime-async=on` (2026-12-14) moved no throughput that could be established**,
so the baseline of 2026-11-19 below stands. Measured on 2026-12-30 on .NET
11.0.1, twelve blocks per scenario: `4b8be28a`, `e150cf93`, and `e150cf93` with
the switch taken out, back to back within a block. The figures are the median of
the ratios within a block, with their 96 % interval:

| | the switch alone | `4b8be28a` → `e150cf93` |
|---|---|---|
| requests/s, 1 concurrent | 1.01 (0.92 – 1.11) | 1.03 (0.89 – 1.32) |
| requests/s, 8 concurrent | 1.01 (0.97 – 1.11) | 1.02 (0.98 – 1.22) |
| requests/s, 64 concurrent | 1.00 (0.69 – 1.31) | 1.06 (0.68 – 1.23) |
| CPU per request, 1 / 8 / 64 | 0.99 / 0.96 / 0.98 | 0.99 / 0.99 / 0.93 |
| allocation per request, 1 / 8 / 64 | 1.00 / 0.98 / 0.96 | 1.01 / 0.98 / 0.95 |

What is established is the allocation: 2 % less at 8 concurrent and 4 % less at
64, in 11 of 12 blocks. At 64 concurrent and in the transfers the machine was
too busy (5 – 13 cores of other work) to exclude a change of a third. So runtime
async does not give back the CPU that .NET 11 costs our code, below. The
absolute figures of `e150cf93` were 9 125 / 44 540 / 91 724 req/s at 1 / 8 / 64
concurrent (64: 13 180 – 119 400). See [`docs/BUILD_LOG.md`](docs/BUILD_LOG.md).

The baseline: figures taken
**2026-11-19** at pin `4b8be28a`, **.NET 11.0.0**, 16 logical cores, client and
server in one process (so every number covers both roles plus TLS and loopback).
**Ten full default runs, reported as median (range).** Each run was paired with a
run of the previous pin `244cbfeb` on .NET 10.0.15, and the order alternated from
pair to pair. The machine was busy: 6.1 – 10.5 cores in use on average per run,
h2bench's own included, and the ranges show it:

| | |
|---|---|
| requests/s, 1 concurrent | 9 362 (8 406 – 10 985) |
| requests/s, 8 concurrent | 43 780 (19 169 – 46 311) |
| requests/s, 64 concurrent | 98 220 (45 848 – 105 989) |
| latency at 64 concurrent, p50 / p99 / max | 0.51 / 2.0 / 32.0 ms (p99 1.76 – 9.24, max 27.7 – 62.3) |
| CPU per request at 1 / 8 / 64 concurrent | 281 / 130 / 69 µs |
| GET 64 MiB | 230 MiB/s (192 – 252) |
| POST 64 MiB | 232 MiB/s (196 – 278) |
| HPACK blocks/s | ~291 k (167 k – 326 k) |
| frames/s | ~14.1 M (9.6 M – 18.4 M) |
| allocation per trivial request | 7 736 – 8 906 bytes, rising with concurrency |
| a large transfer | ~6.0× its payload, unchanged |

A quieter series of `requests` and `control` alone, ten rounds the same
afternoon, gave this build 11 509 / 49 530 / 116 715 req/s at 1 / 8 / 64
concurrent (64: 108 550 – 119 640). The two series do not compare with each
other; see below.

**What .NET 11 changed: it costs our code a third to a half more CPU per
request, and 12 % of the throughput at 64 concurrent.** Not the pin. Three
builds, ten rounds of `requests` and `control`, the order rotating: `244cbfeb`
built for `net10.0`, the same pin built for `net11.0`, and `4b8be28a`:

| | `244cbfeb` → same, on .NET 11 | `244cbfeb` → `4b8be28a`, both on .NET 11 |
|---|---|---|
| requests/s, 1 concurrent | **+19.1 %**, 10/10 higher | +0.1 %, 5/10 |
| requests/s, 8 concurrent | −0.3 %, 4/10 | +0.0 %, 5/10 |
| requests/s, 64 concurrent | **−11.7 %**, 0/10 | −1.3 %, 4/10 |
| CPU per request, 1 / 8 / 64 | **+54 / +53 / +37 %**, 10/10 each | −0.2 / −0.9 / −2.5 % |
| our client → Kestrel | **−12.5 %**, 0/10; CPU **+58 %** | −0.1 %; CPU −0.5 % |
| `HttpClient` → our server | −6.5 %, 0/10; CPU +4.3 % | +1.6 %; CPU +0.4 % |
| `HttpClient` → Kestrel | −4.3 %, 0/10; CPU +3.1 % | −0.5 %; CPU −0.1 % |

It is the runtime, not the compiler: the `net10.0` build, unchanged, with only
its `runtimeconfig.json` pointed at 11.0.0, does the same (six pairs: +17.2 % at
1 concurrent, −11.9 % at 64, CPU +55 % and +35 %). Both builds have the same
1 229 async state machines, so runtime async is not in play. Code that is not
ours (`HttpClient` → Kestrel) loses 4 %, at 3 % more CPU; ours loses 12 %, at
37 – 58 % more.

**Profiled on 2026-11-20: the extra CPU is the thread pool's idle path, not our
code.** EventPipe traces of the 64-concurrent window put the work the thread
pool dispatches at the same thread time on both runtimes (42 – 45 µs per
request). The workers spin about 15 µs per request longer in .NET 11's rebuilt
`LowLevelLifoSemaphore`. The knob behind it is new in .NET 11:
`DOTNET_ThreadPool_SpuriousDispatchNoSpinThreshold` (default 10). Set to 0, the
CPU per request falls below .NET 10's (269 → 157, 124 → 79, 68 → 40 µs, against
181 / 86 / 51). The gain at 1 concurrent goes with it, because it was bought
with the spinning (ten rotating rounds). `Monitor` now runs on
`System.Threading.Lock`, with nearly three times the contention events, but that
is ruled out: `DOTNET_Lock_SpinCount=400` cuts the contention twentyfold and
leaves the throughput where it was. `dotnet-trace` 10 cannot attach to a
.NET 11 process, so the traces were started by environment variable.

**Located on 2026-11-21: the loss at 64 concurrent that the threshold leaves
under Windows is in .NET 11's own thread pool.** With the threshold at 0,
h2bench still loses 8 – 10 % there against .NET 10. Two series agree: 0.916
(2 of 12 rounds higher) and 0.896 (3 of 10). Threshold 2 is no better. With
`DOTNET_ThreadPool_UseWindowsThreadPool=1` on both runtimes, the gap is gone:
0.992 at 64 (5 of 10), 0.987 at 8, 1.032 at 1. The switch was checked by
reflection on both. That clears runtime async, which .NET 11's own BCL now uses:
`System.Net.Security` keeps 4 of its 22 C# state machines, `System.Net.Sockets`
none of its 4. 11.0.0 has no switch to turn it off, but it stays in place when
the Windows pool runs, and the gap goes. The Windows pool is no way out, though.
With it both runtimes run 11 % below .NET 10 on its own pool.

**The demo host sets the threshold to 0** (`Demo/HTTP2.Demo.csproj`, a
`RuntimeHostConfigurationOption`; the environment variable still overrides
it). Hermod does not set it: it is a process-wide knob, and a host's to choose.
The demo was measured under h2load in WSL (Debian 13), twelve alternating
rounds. At 64 streams on one connection it gave **+25 %** (87 645 → 108 456
req/s, higher in 12 of 12 rounds) at 38 % less CPU per request. With one stream
it gave −8 % at 19 % less CPU, and with 8 streams or 10 connections the same
throughput. Under Linux, then, it recovers far more than the 2.5 % it gave
h2bench under Windows. Measured against .NET 10 on the same IL, under h2load
in WSL with twelve rotating rounds, it is most of .NET 11's loss there, not all.
At the default threshold, .NET 11 costs the demo **22 %** at 64 streams on one
connection and 9 % at 8. At 0, the CPU is 18 – 30 % below .NET 10's.
Throughput depends on the streams. Pooled over two series, twenty rounds, 64
streams on one connection are level with .NET 10 (0.999, 10 of 20 higher).
The 4 % of the first series was noise. 8 streams are at 0.972 and one stream
at 0.931. That is the trade the threshold makes: spinning buys latency when
little is in flight. In one sweep of eight rounds, thresholds 1 – 4 kept 64
streams level and put one stream at 0.99 – 1.05, where the default 10 lost
16 % at 64. Eight rounds are too few to choose among 1 – 4. Ten connections
are level in every arm.
h2bench's own runtimeconfig is untouched. See
[`docs/BUILD_LOG.md`](docs/BUILD_LOG.md).

**Compare figures only within one series.** Since 2026-11-01 h2bench warms
every measurement up for 10 s, measures for 3 s at least, and runs each
scenario in a process of its own. The old way, 2 000 requests of warmup and
20 000 measured, measured code the JIT had not finished with: at `abe0384f` it
gave 6 288 req/s at 1 concurrent and ~204 k HPACK blocks/s, where the new way
gives 7 289 and ~287 k at `86c7acd6`, whose `HTTP2/` is the same. Figures from
before 2026-11-01 are not comparable with these. Nor are two series of the new
way on a machine that is shared: `1264be56` gave 94 217 req/s at 64 concurrent
in its own series, with other processes at 3.9 – 7.5 cores, and 105 867 in this
one. On 2026-11-19 `4b8be28a` gave 98 220 req/s at 64 concurrent in the full
series, with the machine at 6.1 – 10.5 cores, and 116 715 in the quieter one
that afternoon. The pin-against-pin pairs in [`docs/BUILD_LOG.md`](docs/BUILD_LOG.md)
compare two pins measured side by side, and stand as such. See
[`tests/README.md`](tests/README.md).

The sections below record how the pair got to the 2026-11-03 baseline, at
`b8d24be3` on .NET 10.0.14: 11 441 / 54 251 / 127 401 req/s at 1 / 8 / 64
concurrent, p50 0.41 ms at 64, GET 297 and POST 296 MiB/s, ~323 k HPACK
blocks/s, ~19.0 M frames/s.

**What `b8d24be3` changed.** Hermod#217: the server sends its buffered frames
outside the write lock. A writer leaving the lock starts a send if none runs,
and the sender takes what was written during its send once that is done. Before,
the last writer waiting flushed under the lock, and every writer behind it
waited for the flush: a stage trace put nine tenths of a response's time in the
server on that path. Hermod#222 fixed a lost send in #217, which the series for
this pin bump found: the sender looked for more and gave the transport back in
two steps, and a writer leaving between them found the send still running and
started none. With one request in flight, its response then waited for the
120 s idle timeout; 4 of 10 runs of the #217 merge failed that way, at normal
priority. (The rest of the range is SSH, DNS, HTTP/3 and COSE.) Against
`1264be56`, pair by pair:

- **Requests/s at 64 concurrent rose 22 %**, 105 867 → 127 401, and at 8
  concurrent 14 %, higher in all ten pairs. At 1 concurrent +0.9 %: there is
  nothing to gather. CPU per request at 8 concurrent fell 12 % (86 → 76 µs),
  and allocation by 380 – 540 bytes per request at 8 and 64.
- **Latency at 64 concurrent:** p50 0.54 → 0.41 ms, lower in all ten pairs; p99
  1.57 → 1.54 ms. The max, 30.0 → 31.0 ms and higher in seven pairs, establishes
  no change.
- **`HttpClient` → our server +0.8 %**: there `HttpClient` is the limit. The
  Kestrel control (−0.9 %) and our client against Kestrel, which runs none of
  the changed code (−0.8 %), stayed level.
- **GET 64 MiB +2.3 %, POST +0.5 %.** An A/A test for this pin bump put the
  −3.4 % GET of `1264be56` down to noise: ten pairs of one build against itself
  show that much about one time in seven.

**Our server now gives our client nearly what Kestrel does.** The `control`
scenario drives 64 concurrent requests over one connection, with `HttpClient`
against our server and against Kestrel, and with our client against Kestrel.
Medians from the same ten pairs:

| 64 concurrent, one connection | `1264be56` | `b8d24be3` |
|---|---|---|
| our client → our server (`requests`) | 105 867 | **127 401** |
| `HttpClient` → our server | 62 377 | 63 116 |
| `HttpClient` → Kestrel | 62 511 | 62 211 |
| our client → Kestrel | 133 559 | 132 451 |

Per run, our pair reached 0.965 of what our client gets out of Kestrel (median,
0.943 – 0.998), up from 0.80. With `HttpClient` as the client, the two servers
are level, and there `HttpClient` is the limit. One request at a time, through
`HttpClient`, our server answered faster than Kestrel in all ten runs (0.212 vs
0.229 ms p50).

**How the pair got here**, each step measured pin against pin (see
[`docs/BUILD_LOG.md`](docs/BUILD_LOG.md)), the first two the old way:

- **`cbdd1bb1` (Hermod#195)** buffered the server's frames and let the last
  writer waiting flush. With `HttpClient` as the client, our server went from a
  quarter of Kestrel's throughput to level with it (13 306 → 53 916 req/s, CPU
  per request 404 → 168 µs). The max at 64 concurrent rose then (7.8 → 16.7
  ms), and GET fell by about 3 %; neither has an established cause.
- **`abe0384f` (Hermod#197)** did the same for the client: the request starts
  waiting in line for `requestStartLock` share one flush. Before, each start
  wrote and flushed its own HEADERS under that lock, one TLS record and one send
  per request, which capped one connection at about 31 k req/s; over h2c the
  ceiling sat at the same 29 k, so the cost was the send, not the TLS record.
  Against Kestrel our client went from half of what `HttpClient` sends to more
  than twice (25 461 → 113 764 req/s), and our own pair nearly tripled (25 933 →
  72 398). GET came out 2 – 3 % slower in that series. Whether that is the
  client's WINDOW_UPDATEs, which now go through the frame writer, is not
  established.
- **`1264be56` (Hermod#202)** sent a small buffered response's HEADERS and its
  one DATA frame in one hold of the write lock, when no stream has DATA queued.
  Before, each response took the lock twice, and with 64 requests in flight each
  hand-over to the next writer took about as long as the write it made way for.
  Our pair rose 39 % at 64 concurrent (69 774 → 94 217 req/s), and went from
  0.58 to 0.82 of what our client gets out of Kestrel.
- **`b8d24be3` (Hermod#217, #222)**, above, took the server's flush out from
  under its write lock.

**The per-connection throughput ceiling is gone.** It was real — at pin
`69497656` the same bench on the same machine still reproduces it exactly:
6 202 / 7 710 / **5 166** req/s at 1 / 8 / 64 concurrent, with the send path at
**20.6 ms** p50 at 64. It disappears at Hermod **`38c7a2a7`** (2026-09-29),
bisected over 151 commits with the sag at 64 concurrent as the predicate
(1 573 – 4 373 req/s broken, 12 933 – 16 039 fixed — no overlap). At pin
`22768a4a` the send path was **0.036 ms** p50 at 64 concurrent, a factor of
~570 (0.043 ms at `531fda5b`), and it barely rose with concurrency at all. At
`cbdd1bb1` it was 2.2 ms again, for a different reason: the server had stopped
being the bottleneck, and each request start wrote and flushed its own HEADERS
under `requestStartLock`. At `abe0384f` (Hermod#197) the starts in line share
one flush, and it is 0.10 ms; at `1264be56`, measured the new way, 0.070 ms.
At `b8d24be3` it is 0.052 ms, against 0.064 ms for `1264be56` in the same
series.

**The old diagnosis in this file named the right lock and the wrong cost.** It
said `requestStartLock` was held across the HEADERS write, so every start waited
on every other start's socket write — and concluded the lock could not shrink
because the HPACK encoder's dynamic table is stateful. The lock is still there
and still held across the encode and the write (`HTTP2ClientConnection.cs`, and
the comment above `CompleteRequestAsync` is still correct about HPACK). What
actually cost 20 ms was `WaitForStreamSlotAsync`, awaited **inside** that lock:
the gate counted *exchanges* where `HTTP2StreamManager.CreateLocalStream` counts
*streams*, and it was not woken wherever a stream could close. One slow slot-wait
therefore serialized every concurrent request start. `38c7a2a7` made the gate
count what `CreateLocalStream` counts and wake wherever a stream may close; the
wait became short and the lock stopped mattering. So the parked fix was aimed at
the wrong target — see [`docs/BUILD_LOG.md`](docs/BUILD_LOG.md) for the bisect,
the protocol error that nearly hid all of this, and the earlier queued-writer
dead end. Once the slot wait was gone and the server no longer the limit, the
old diagnosis came true at a smaller scale: the socket write under the lock,
about 26 µs per start, capped a connection at about 31 k req/s at `cbdd1bb1`.
Hermod#197 took the flush out from under the lock without touching the HPACK
constraint — the encode and the write into the buffer stay under it.

**The tail is closed. It was two defects in the DATA writer loop, not
queueing.** The old reading here was that 64 requests now reached the server
together and queued there. A stage trace showed something else. One response
was queued at 0.7 ms and taken at 210.8 ms, while the connection never paused
for longer than 2.3 ms. The writer was busy the whole time and kept choosing
other streams. Hermod#189 fixed two defects:

- **Starvation.** Never-served streams of one urgency tied, and the tie went to
  the stream manager's `Dictionary` order. A `Dictionary` refills freed slots
  first, so each new stream came ahead of the older ones. Never-served streams
  now go by stream ID, the order RFC 9218 §10 asks for.
- **A lost wakeup.** The loop took its wakeup after scanning the streams, so a
  stream that queued in between was missed. With nothing else on the
  connection, that response waited for the 120 s idle timeout.

Measured interleaved against the 2026-10-03 build, at 64 concurrent:

| | 2026-10-03 build | `531fda5b` |
|---|---|---|
| p99 | 17 – 97 ms | 6.1 – 6.4 ms |
| max | 587 – 1 427 ms | 6.9 – 10.6 ms |
| p50 | ~0.33 ms | ~4.6 ms |

The p50 rose, and that is correct. By Little's law, 64 requests in flight at
~14 k req/s take ~4.6 ms each on average. The old median was paid for by the
starved tail. See [`docs/BUILD_LOG.md`](docs/BUILD_LOG.md). At `cbdd1bb1` the
p50 halved, because throughput doubled, and the max rose; see above. At
`abe0384f` the p50 was 0.77 ms, because throughput nearly tripled again, and at
`1264be56`, measured the new way, 0.58 ms. At `b8d24be3` it is 0.41 ms, where
`1264be56` gave 0.54 ms in the same series.

All originally-planned roadmap tracks (A–E) plus every follow-up extension are
**done**, the client's cookie jar since 2026-12-31. One thing is genuinely open:
- what .NET 11 costs our code. Same IL, CPU per request +35 – 58 % and
  −12 % at 64 concurrent, where `HttpClient` → Kestrel loses 4 %. The extra CPU
  is the thread pool spinning, located on 2026-11-20 in .NET 11's new
  `SpuriousDispatchNoSpinThreshold` (at 0, below .NET 10's CPU); our own
  work costs the same, and `Monitor`-on-`Lock` contention is ruled out. Under
  Linux the threshold at 0 gives the demo back all of it at 64 streams. Under
  Windows 8 – 10 % remain at 64 concurrent. They are in .NET 11's own thread
  pool, since with the Windows pool on both runtimes the gap is gone. Not
  runtime async. What inside the pool is not known. The gap to Kestrel the `control` scenario first showed is closed,
  in four steps (Hermod#195, #197, #202, #217): on 2026-11-19 our client got as
  much out of our server as out of Kestrel, 1.00 per run (0.93 – 1.07), on
  .NET 10 and on .NET 11 alike.

### Optional — parked, not planned

Real candidates, deliberately not scheduled. Each is worth doing *if wanted*;
none is a gap, and nothing depends on any of them. Listed so the reasoning
survives and they stop being re-proposed as "what comes next":

| Item | Why it is parked |
|---|---|
| **Server-side shared cache** (RFC 9111 reverse-proxy mode) | Would reuse the direction-neutral `HTTPCache` and exercise what is dead today (`s-maxage`, `must-revalidate`, shared-vs-private storability, origin-side `Vary`). Its old architectural argument, a second consumer proving the cache logic direction- and version-neutral, is partly met since 2026-11-21: the HTTP/1.x client now uses the same logic from Hermod's `HTTP/`. A server-side consumer would still be the first in the other direction. |
| **RFC 9421** — HTTP Message Signatures over HTTP/2 | Since 2026-11-28 Hermod has RFC 9421 in its version-neutral `HTTP/MessageSignatures` (signature base, all six registered algorithms, the RFC's own test vectors), bound to HTTP/1.x only: it reads its components from the raw header lines. What is left here is an HTTP/2 binding, over the decoded field list and the pseudo-header fields. Ed25519 comes from BouncyCastle there, since the BCL has none, so whether an HTTP/2 binding may use it is a question for the no-NuGet rule. Composes with the RFC 9530 digests already in place — signatures cover `Content-Digest`, not the body. |
| **RFC 9298** — CONNECT-UDP | Mostly reuse (extended CONNECT + `IHTTP2Tunnel` exist; add `:protocol = connect-udp` and RFC 9297 capsules), but over HTTP/2 it is the *degraded* path. MASQUE's point is HTTP/3 datagrams, so the natural home is the sibling project, not here. |

**HTTP/3 is not on either list, and never was.** It is a different transport —
QUIC + QPACK + H3 framing — sharing only the version-independent HTTP semantics
with this stack, which is exactly why `Core` was cut the way it was. It is driven
from the sibling repository **`HTTP3ConformanceTests`** (same parent directory),
built the same way this one is: the stack itself lives in Hermod
(`Hermod/HTTP3` + `Hermod/QUIC`, alongside `Hermod/HTTP2`), and the sibling repo
adds the host, the harnesses, and the interop drivers. Not a future track here.
Anything that says otherwise is stale.

The full history — feature by feature, with the design rationale, the bugs
caught, and the exact verification for each — is in
[`docs/BUILD_LOG.md`](docs/BUILD_LOG.md).

## Conventions
- English for code, identifiers, comments, and commit messages.
- **No references to failed GitHub runs** (run IDs, links) in the docs:
  GitHub removes failed runs automatically, so such a reference dies within a
  day. Name the night and the commit instead, and keep what a finding rests on
  under `docs/evidence/<date>-<topic>/`. For the same reason, a count of nights
  read off GitHub's run list counts only the green ones.
- Style follows the surrounding Vanaheimr/Hermod code: aligned member
  declarations, region blocks per concern, RFC section references in comments.
- Keep it dependency-free (BCL only). No NuGet packages for the core stack.
- **Structure: shared library + server + client** (realized — `Core`/`Server`/
  `Client`/`Demo`, Track E). Direction-neutral protocol code (frame
  (de)serialization, HPACK, the stream layer, settings, WebSocket framing, RFC
  9110 semantics) lives in `Core` and must not take a dependency on
  role-specific types — the project references enforce this (Core references
  neither Server nor Client). The server (`HTTP2Connection`/`HTTP2Server`) and
  the client (`HTTP2ClientConnection`/`HTTP2Client`) are mirror roles in their
  own projects; keep new shared code in `Core`, not duplicated across the two.
- **Interop testing is part of "verified", not optional.** Every wire-visible
  feature is validated against a .NET counterpart on the *opposite* side of the
  wire, in addition to the hand-rolled raw-frame test clients that already
  exist:
    - the **server** against .NET's `HttpClient` (strict client) *and* against
      **curl** (`--http2`; use an nghttp2-backed build — the stock
      Windows/Schannel curl has no HTTP/2 and silently falls back to 1.1);
    - the **client** against a .NET HTTP/2 **server** (Kestrel) — the mirror of
      how the server is tested against `HttpClient` — *and*, since 2026-08-13,
      against eight foreign servers over the public internet
      (`tests/h2interop`). The second half was added because Kestrel alone is a
      weak witness for the client: it shares our BCL and our .NET lineage, so a
      wire-visible assumption we got wrong is one it might well share. See
      [`INTEROP.md`](INTEROP.md).
  These reference peers (`HttpClient`, Kestrel, curl) are **test-only** and do
  not count against the BCL-only rule for the core stack.

## References
- RFC 9113 — HTTP/2
- RFC 7541 — HPACK
- RFC 7301 — ALPN
- RFC 6455 — The WebSocket Protocol
- RFC 7692 — Compression Extensions for WebSocket (permessage-deflate)
- RFC 7616 — HTTP Digest Access Authentication
- RFC 10008 — The HTTP QUERY Method
- RFC 9530 — Digest Fields
- RFC 8470 — Using Early Data in HTTP
