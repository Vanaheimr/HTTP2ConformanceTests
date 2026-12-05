# 2026-12-05: a client handshake found its Schannel credential disposed

`stack.txt` holds the one failure: `TimeoutHardeningTests.ServerStillHealthy_AfterAbuse`,
whose client handshake threw an `ObjectDisposedException` for
`SafeFreeCredential_SECURITY`. The stack runs through .NET 11's
`TlsSession.HandshakeStepForSslStream` into `InitializeSecurityContext`. No
frame of ours sits between the test's `AuthenticateAsClientAsync` and the
exception.

It happened once in the 241 TRX files of that day.

## Attempt to reproduce

`credrace-Program.cs.txt` and `credrace.csproj.txt` are the repro (rename
both to build it). It runs many concurrent client handshakes in one process
against a local `SslStream` server, on .NET 11.0.0 under Windows, and counts
`ObjectDisposedException`s. Usage: `credrace <seconds> <concurrency> <mode>`.

| mode | what varies | attempts (last run) | disposed |
|---|---|---|---|
| clean | nothing | 17 700 | 0 |
| abort | the server drops every third connection after the ClientHello | 16 824 | 0 |
| cancel | every third client handshake is cancelled after 1 ms | 14 516 | 0 |
| refuse | every third client refuses the server's certificate | 19 812 | 0 |
| onecert | mTLS, half the clients share one client certificate | 21 176 | 0 |
| certs | mTLS, half the clients cycle through 400 client certificates | 24 466 | 0 |
| fresh | mTLS, half the clients use a fresh certificate, disposed after | 8 021 | 0 |

In `onecert` and `certs`, many handshakes with a client certificate failed
with "the LSA is unreachable". In `certs`, the machine ran out of ephemeral
ports. Neither failure is the one we are after.

## What is suspected

The suspicion comes from reading the source, not from a reproduction. In the
source on source.dot.net, which is the `main` branch for .NET 12 and not
release/11.0, `SslStream.TlsSessionWedge.cs` may release a credential taken
from the process-wide `SslSessionsCache` twice on a cache hit: once through
`ReleaseCachedCredentials()` and once through `_credentialsHandle?.Dispose()`.

If the failure comes back, report it to dotnet/runtime with `stack.txt`.
