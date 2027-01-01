# Tests

Interop and attack harnesses for the hand-rolled HTTP/2 stack. Every
wire-visible feature is checked against a .NET counterpart on the *opposite*
side of the wire (server ↔ `HttpClient`/Kestrel) *and* against hand-rolled
raw-frame clients that exercise the framing layer directly.

## Running everything

```bash
# from the repo root — Linux, macOS, WSL, and Windows under Git Bash:
tests/run-tests.sh
```

One runner, not two. There used to be a `run-tests.ps1` beside this, because
the PowerShell version could never work on Linux (it frees and polls the demo's
ports with `Get-NetTCPConnection`, which lives in the Windows-only `NetTCPIP`
module). Keeping both turned out to cost more than it bought: they drifted, the
PowerShell one silently ran every harness with no arguments for weeks, and
"Windows says 48/48" read as corroboration of the Linux number when it was a
different and mostly empty measurement. The bash runner works under the Git Bash
that ships with Git for Windows; the one genuinely platform-specific piece —
freeing a stale listener — lives in [`lib.sh`](lib.sh), which is also where
`h2spec.sh` and `autobahn.sh` get it. It stops only *our* leftovers (a
process whose command line names `HTTP2.Demo` or `autobahn-server`). Any other
listener on 8443/8080 — the HTTP/1.1 sibling's demo uses the same ports — is
named and left alone, and the runner then stops instead of starting beside it,
since its harnesses could not tell which server answered.

A failed run is printed with how long it took and with what the demo logged
meanwhile. Unless everything passed, the demo's whole log is kept as
`artifacts/run-tests-demo-<date>.log`, with a heading per harness run; CI
uploads it with the test results. `h2spec.sh` does the same, with a heading per
h2spec test, as `artifacts/h2spec-demo-<date>.log`.

A harness run passes when it exits 0, printed no `✗` and printed at least one
`✓`. The last clause is from the dead-target audit of 2026-10-29: before it, a
run that checked nothing at all, such as a misspelled mode, counted as a pass.

Either runner builds the solution, starts the Demo host on `:8443`, drives the
demo-dependent harnesses against it (one process per scenario), and prints a
pass/fail summary. Flags:

- `--no-build` — skip the build step (assumes a current build).
- `--filter <substr>` — only run harnesses whose label/project matches.

Current status: **55/55 harness runs pass on both platforms** (each self-reports
its own check count — e.g. h2semantics 66/66, plus the h2attack / h2connect /
h2priority raw-frame scenarios), and CI gates on both.

Three scenarios used to differ between Windows and Linux, and the way they were
settled is worth knowing before trusting any number here:

- `h2attack trailers no-endstream` was a **real server bug** — a rejected
  trailer block was not being HPACK-decoded, which desynced the connection's
  dynamic table and killed the *next* request.
- `h2priority urgency-header` and `priority-update` were **harness defects**:
  both tried to observe which stream the writer prefers without first
  establishing that both streams were sendable at all, so on a slower machine
  they reported a scheduling failure that had not occurred. They now park both
  streams window-blocked and release them with one SETTINGS frame.
- `run-tests.ps1` was **passing no arguments to any harness**, so every
  demo-driven scenario ran its default mode. That is why Windows had looked
  greener — it had not been running most of what its 48/48 named. It is also
  why there is only one runner now: the bash one, which passes its arguments
  positionally and never had the problem.

See *Harnesses that differed on Linux* in [`../CLAUDE.md`](../CLAUDE.md) for the
full account.

The in-process unit + integration tests — HPACK/Huffman, the stream manager,
1xx interim responses, content coding, the QUERY method, streaming bodies +
trailers, RFC 9111 caching, auth/mTLS, timeout hardening, backpressure, the
client pool/robustness, RFC 6455 WebSocket framing, client interop vs. .NET
Kestrel (TLS `h2` and cleartext `h2c`), and gRPC (all four call types, vs. the
real `Grpc.Net.Client`) — now live as NUnit fixtures in Hermod's
`HermodTests/HTTP2/` (212 tests), so they are no longer harnesses here. What
remains under `tests/` are the demo-driven raw-frame scenarios
(h2attack/h2connect/h2priority/h2semantics), the external-suite drivers (h2spec,
Autobahn), and the diagnostic tools (h2raw, h2test, autobahn-server).

## The harnesses

| Harness | Kind | Covers |
|---|---|---|
| `h2semantics`      | demo-driven    | RFC 9110 GET/HEAD/OPTIONS, conditional, Range (single + multi `multipart/byteranges`), negotiation (59 checks) |
| `h2attack`         | demo-driven    | flood / malformed / trailers / idle-stream / rapid-reset / MadeYouReset / exhaustion / header-limit |
| `h2connect`        | demo-driven    | plain + extended CONNECT, WebSocket framing, malformed CONNECT |
| `h2priority`       | demo-driven    | server-side RFC 9218 scheduling: urgency ordering, PRIORITY_UPDATE |
| `autobahn-server`  | server         | RFC 6455 WebSocket echo server (HTTP/1.1 Upgrade) for the Autobahn TestSuite — not a pass/fail harness, see below |
| `h2interop`        | outbound       | our **client** against eight foreign HTTP/2 servers, full certificate validation — the only harness here that points our own stack outwards; see [`../INTEROP.md`](../INTEROP.md) |
| `h2bench`          | benchmark      | throughput, latency distribution and allocation — not a pass/fail harness, see below |
| `h2raw`, `h2test`  | diagnostic     | raw frame loggers / ad-hoc request drivers (not in the pass/fail gate) |

"demo-driven" harnesses talk to the Demo host on `https://localhost:8443`
(started by the runner). The former "self-contained" harnesses — which spun up
their own server(s) on private ports — are now NUnit fixtures in Hermod's
`HermodTests/HTTP2/`.

## Benchmarks (h2bench)

Everything else in this repository has a number behind it — 166 unit tests, 48
harness runs, h2spec 146/146, Autobahn 481/517. Performance had none, which made
"readable rather than fast" an assumption rather than a finding. `h2bench` exists
to turn it into a finding, and to give any future optimisation a baseline to beat.

```bash
dotnet run -c Release --project tests/h2bench                 # everything
dotnet run -c Release --project tests/h2bench -- hpack        # one scenario
dotnet run -c Release --project tests/h2bench -- control      # vs. HttpClient and Kestrel
dotnet run -c Release --project tests/h2bench -- --mib 256    # bigger transfers
dotnet run -c Release --project tests/h2bench -- --cleartext  # h2c instead of TLS
dotnet run -c Release --project tests/h2bench -- --in-process # all scenarios in one process
dotnet run -c Release --project tests/h2bench -- --warmup 10 --seconds 3   # the defaults
```

**Each measurement warms up for 10 s, and measures for 3 s at least.** Until
2026-11-01 a warmup was 2 000 requests and a measurement 20 000, a fraction of
a second each. That was too short for the JIT, which recompiles a method
optimized, with dynamic PGO, in the background and seconds later. `control` run
alone measured `HttpClient` → our server at 25 – 28 k req/s, and at 53 – 57 k
after a warmup of 10 s; it is the slowest arm to warm up. The windows were too
short as well: after a warmup of 15 s, two runs still differed by 14 – 43 % per
arm. With windows of 3 s, three full runs spread by 4 – 14 % per request arm,
largest over smallest. Ten full runs the old way had spread by 43 – 47 % at 1,
8 and 64 concurrent. Three runs are fewer, and a range only grows with more.

**Each scenario runs in a process of its own**, one after the other. Sharing
one, a scenario was measured with the JIT work the scenarios before it had
done, and a scenario that got faster left the next one less. That is the likely
reason why the Kestrel control came out 8 % lower at `abe0384f` than at
`2776e3b6` in full runs, though it runs none of our code, and level when run
alone. Now a full run measures each scenario as running it alone does.
`--in-process` keeps the old way.

A full run takes about 3 minutes now (193 s), where it took well under one.
Figures from before 2026-11-01 were taken the old way, and are not comparable
with new ones. The old way measured code the JIT had not finished with:

| | old way: ten runs at `abe0384f`, median | new way: three runs at `86c7acd6` |
|---|---|---|
| requests/s, 1 concurrent | 6 288 | 7 598 – 8 437 |
| requests/s, 8 concurrent | 30 986 | 32 872 – 34 020 |
| requests/s, 64 concurrent | 72 398 | 65 252 – 74 268 |
| HPACK blocks/s | ~204 k | 294 k – 309 k |

`86c7acd6` changes nothing under `HTTP2/` against `abe0384f`, so the pin is not
the difference.


Scenarios: `frames` and `hpack` (pure in-memory, low noise), `requests` (small
GET at 1/8/64 concurrent, with latency percentiles), `probe` and `control` (the
diagnostic ones, below), `throughput` and `upload` (large body). Each reports
operations/s, bytes allocated per operation, and the GC collections provoked;
the request scenarios also report the process's CPU time per request, and how
many cores were busy while they ran.

**What these numbers are not.** Client and server run in the *same process* over
loopback, so every figure covers the whole round trip — both roles, TLS and the
loopback stack, sharing one machine. They track this stack against itself over
time; they are not a comparison with nginx, and quoting them as one is quoting
them wrong. Allocation is process-wide (`GC.GetTotalAllocatedBytes`), which is
the honest answer to "what does one request cost this stack" precisely because
it includes both roles.

Indicative figures from the first run (Windows 11, 16 cores, .NET 10, Release):

| | |
|---|---|
| small GET | ~1 000 req/s, p50 0.85 ms, ~9.1 KiB allocated per request |
| 64 MiB download / upload | ~180 / ~205 MiB/s, ~6.2× the payload allocated |
| HPACK encode+decode | ~145 k blocks/s, 2.2 KiB per block (270 B on the wire cold, 99 B warm) |
| frame serialize+parse | ~2 M frames/s, 1 104 B per 1 KiB frame |

The `probe` scenario is the diagnostic one: it splits each request at the moment
`StartRequestAsync` returns (our HEADERS on the wire), so our send path can be
told apart from server turnaround without instrumenting the library, and it runs
the same `HttpClient` against **Kestrel** as a control.

That control matters more than it sounds. It is what established that per-request
*latency* here is not anomalous at all — a loopback HTTP/2 round trip costs about
a millisecond in this environment, and our server is consistently faster at it
than Kestrel (0.73–1.14 ms vs 1.15–1.69 ms). An absolute number with nothing to
compare it against is how "slower than expected" gets mistaken for "slow".

What the split *did* find was real and ours: at 64 concurrent requests, "onto
the wire" went from 0.22 ms to 13.65 ms while "waiting for the response" stayed
at 0.35 ms, and one connection was capped at roughly 1 000 req/s. That ceiling is
gone since Hermod `38c7a2a7`. The cause was a slot wait inside
`requestStartLock`, not the lock itself; see the 2026-10-03 entry in
`docs/BUILD_LOG.md`.

The `control` scenario is the probe's control under load. One request at a time
says what a round trip costs; it says nothing about how many requests one
connection carries. So it drives 64 concurrent requests over one connection each,
as a 2 × 2 matrix: .NET's `HttpClient` against our server and against Kestrel,
and our client against Kestrel. `requests` already covers our client against our
server. With the client held fixed, a gap between the two servers is the
server's; with the server held fixed, a gap between the two clients is the
client's. Every response is checked for 200 over HTTP/2, so a control that fell
back to HTTP/1.1, or measured a 404, fails rather than reporting a number.
Kestrel listens on 127.0.0.1 only, as our server does, so both are reached over
the same loopback. With `--cleartext`, all four run over h2c.

Its first measurement, at pin `531fda5b`, 18 runs (median, range in brackets):

| 64 concurrent, one connection | requests/s | cores busy |
|---|---|---|
| our client → our server | 13 783 (12 072 – 18 474) | 3.6 |
| `HttpClient` → our server | 13 044 (5 579 – 14 260) | 6.0 |
| `HttpClient` → Kestrel | 49 441 (17 716 – 54 498) | 9.5 |
| our client → Kestrel | 24 223 (13 700 – 29 703) | 6.1 |

Kestrel carries about 3.8 times what our server does with the same client. Our
client reaches half of what `HttpClient` does against the same server. A single
run over h2c gave the same picture (10 858 / 48 146 / 22 596 req/s for the three
control arms), so TLS is not where the difference lies.

At pin `cbdd1bb1` (Hermod#195) the server buffers its frames, and the last
writer waiting flushes them. Ten runs, each paired with a run of `531fda5b`, the
order alternating:

| 64 concurrent, one connection | `531fda5b` | `cbdd1bb1` | cores busy at `cbdd1bb1` |
|---|---|---|---|
| our client → our server | 13 700 | 26 510 (24 924 – 27 333) | 5.0 |
| `HttpClient` → our server | 13 306 | 53 916 (48 379 – 57 551) | 9.1 |
| `HttpClient` → Kestrel | 56 013 | 54 800 (47 934 – 61 062) | 10.6 |
| our client → Kestrel | 25 151 | 25 152 (24 590 – 27 042) | 5.1 |

With `HttpClient` as the client, our server is now level with Kestrel. Our
client has not moved, and it is now the limit of our own pair. Three pairs over
h2c gave the same picture: 14.5 – 15.0 k → 44.1 – 46.1 k req/s for `HttpClient`
against our server, with Kestrel at 51.5 – 58.5 k.

At pin `abe0384f` (Hermod#197) the client writes through the same frame writer,
and the request starts waiting in line share one flush. Ten runs, each paired
with a run of `2776e3b6`, whose `HTTP2/` is that of `cbdd1bb1`, the order
alternating:

| 64 concurrent, one connection | `2776e3b6` | `abe0384f` | cores busy at `abe0384f` |
|---|---|---|---|
| our client → our server | 25 933 | 72 398 (54 316 – 77 648) | 4.1 |
| `HttpClient` → our server | 49 203 | 47 660 (36 780 – 51 533) | 8.2 |
| `HttpClient` → Kestrel | 54 379 | 48 821 (41 384 – 52 737) | 8.5 |
| our client → Kestrel | 25 461 | 113 764 (91 635 – 127 978) | 5.8 |

Our client now sends more than twice what `HttpClient` does against Kestrel,
and our server is the limit of our own pair. Five pairs over h2c gave the
same: 29.4 k → 84.2 k req/s for our pair and 26.1 k → 114.7 k for our client
against Kestrel (medians), with the `HttpClient` arms unchanged.

**The arms were not independent of each other.** The Kestrel arm runs none of
our code, and it still came out 8 % lower, in nine of ten pairs. Ten pairs of
`control` run on its own put it level (+0.7 %). Sharing one process, each
scenario was measured with the JIT work the ones before it had done. That is
why each scenario now runs in a process of its own, after a warmup of 10 s (see
above).

At pin `1264be56` (Hermod#202) the server sends a small response's body with
its HEADERS, in one hold of the write lock. These figures were taken the new
way, so both columns compare with each other, not with the tables above. Ten
runs, each paired
with a run of `86c7acd6`, whose `HTTP2/` is that of `abe0384f`, the order
alternating:

| 64 concurrent, one connection | `86c7acd6` | `1264be56` | cores busy at `1264be56` |
|---|---|---|---|
| our client → our server | 69 774 | 94 217 (72 108 – 101 288) | 5.0 |
| `HttpClient` → our server | 48 382 | 53 604 (40 372 – 57 862) | 8.4 |
| `HttpClient` → Kestrel | 55 067 | 55 682 (24 561 – 58 402) | 9.3 |
| our client → Kestrel | 119 903 | 119 567 (62 808 – 127 917) | 6.1 |

Our server now carries four fifths of what Kestrel does for our client: 0.82 as
the median of the per-run ratios, up from 0.58.

At pin `b8d24be3` (Hermod#217, #222) the server sends outside its write lock.
Ten runs, each paired with a run of `1264be56`, the order alternating. They
ran as `db0ab809`, the branch of #222, whose `HTTP2/` is that of `b8d24be3`.
The machine was quieter than for the table above (other processes at 2.8 –
3.1 cores on average per run, against 3.9 – 7.5), so `1264be56` was measured
again, and its column here compares with this one only:

| 64 concurrent, one connection | `1264be56` | `b8d24be3` | cores busy at `b8d24be3` |
|---|---|---|---|
| our client → our server | 105 867 | 127 401 (123 302 – 132 419) | 6.4 |
| `HttpClient` → our server | 62 377 | 63 116 (62 395 – 64 282) | 9.6 |
| `HttpClient` → Kestrel | 62 511 | 62 211 (60 710 – 63 610) | 10.1 |
| our client → Kestrel | 133 559 | 132 451 (124 343 – 133 900) | 6.4 |

Our server now gives our client nearly what Kestrel does: 0.965 as the median
of the per-run ratios (0.943 – 0.998), up from 0.80 in the same series.

On 2026-11-19 the stack moved to .NET 11 with pin `4b8be28a`. Ten rounds of
`requests` and `control`, three builds in rotating order: `244cbfeb` on .NET
10.0.15, the same pin built for `net11.0` on 11.0.0, and `4b8be28a` on 11.0.0.
The machine was in use at 6.8 – 9.2 cores on average per run, h2bench
included:

| 64 concurrent, one connection | `244cbfeb`, .NET 10 | `244cbfeb`, .NET 11 | `4b8be28a`, .NET 11 |
|---|---|---|---|
| our client → our server | 133 706 | 116 690 | 116 715 (108 550 – 119 640) |
| `HttpClient` → our server | 62 304 | 57 861 | 58 598 (52 356 – 59 995) |
| `HttpClient` → Kestrel | 63 273 | 60 999 | 60 806 (50 828 – 61 555) |
| our client → Kestrel | 133 219 | 116 126 | 116 549 (112 085 – 118 086) |

Our server gives our client what Kestrel does, 1.00 as the median of the
per-run ratios in all three columns. .NET 11 costs both of our roles about
12 % here, the pin nothing; see the Performance section of
[`CLAUDE.md`](../CLAUDE.md).

## h2spec conformance

[h2spec](https://github.com/summerwind/h2spec) is the canonical HTTP/2
conformance suite (RFC 9113 + RFC 7541). This stack passes **146 / 146** over
*both* the TLS (`h2`, :8443) and cleartext (`h2c`, :8080) listeners, on Windows
*and* Linux (WSL/Debian). The easiest way to reproduce it — a wrapper that
builds, starts the demo, runs h2spec on both transports, and stops the demo
again:

```bash
tests/h2spec.sh
```

For the full walkthrough — installing h2spec, running individual sections,
interpreting output, and the two gotchas (`127.0.0.1` not `localhost`; drain the
demo's console output) — see **[TestingAgainst_h2spec.md](TestingAgainst_h2spec.md)**.
The conformance history (the initial 136/146 and the six categories that closed
the 10 failures) is in [`../CLAUDE.md`](../CLAUDE.md) under the h2spec entry.

## Autobahn WebSocket conformance

[Autobahn|TestSuite](https://github.com/crossbario/autobahn-testsuite) is the
canonical RFC 6455 WebSocket conformance suite. This stack passes **481 / 517**
cases and **declines** the other 36 — sections 13.3 and 13.5, 18 cases each,
where the client offers `server_max_window_bits=9`. `DeflateStream` exposes no
control over the window size, so this server cannot compress with a 9-bit window,
and RFC 7692 §7.1.2.1 requires it to refuse such an offer rather than accept it
and do something else. `UNIMPLEMENTED` is Autobahn's word for that refusal, and
it is not a failure: the run has **zero** FAILED / WRONG CODE / UNCLEAN.

It read 517/517 until 2026-09-23, and that number was bought rather than earned.
`WebSocketDeflate.ShouldAccept` accepted any offer whose text merely contained
"permessage-deflate", parameters unread, and then compressed with 15 bits anyway
— which a peer that had sized its inflate window to 9 could not have decoded.
Python's zlib inflates with a large window regardless, so Autobahn never noticed.
The HTTP/1.1 sibling, written independently, reports the same 481 with an
identical breakdown: 476 OK, 3 INFORMATIONAL, 2 NON-STRICT, 36 UNIMPLEMENTED.

Sections 12 and 13 are otherwise fully exercised (`permessage-deflate`, RFC 7692,
negotiated in no-context-takeover mode). The run drives the
`autobahn-server` echo host, which runs the same `WebSocketConnection` framing
used in production over a plain-TCP tunnel behind an HTTP/1.1 Upgrade handshake
(Autobahn speaks WebSocket over HTTP/1.1, not RFC 8441 over HTTP/2 — but the
framing under test is transport-agnostic). Run from the official Docker image:

```bash
tests/autobahn.sh
```

On Windows this needs Docker Desktop. `--network host` is a Linux-namespace
feature, so the script switches to the default bridge and `host.docker.internal`
there, the way the PowerShell runner it replaced did. The nightly runs Autobahn
only on `ubuntu-latest`. On 2026-10-29 the Windows branch was driven under Git
Bash with a stand-in for `docker`, and everything up to the container held.
That run found one defect: `python3` was the Store stub, so the run ended
without a verdict (fixed). Docker Desktop itself is still unverified. It also
needs a Python 3.6+ that actually runs; the script finds one before the run.

The critical cases (framing, fragmentation, UTF-8 §8.1, close §7.4) are also in
the committed `h2wsconformance` harness, which runs in the gate above with no
Docker needed. For the walkthrough (installing Docker, reading the report, the
HTTP/1.1-handshake rationale, and the UTF-8/close conformance history) see
**[TestingAgainst_Autobahn.md](TestingAgainst_Autobahn.md)**.
