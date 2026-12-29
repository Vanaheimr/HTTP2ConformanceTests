# 2026-12-06: a server timer ended the whole process

The push gate of commit `776c980`, at pin `f0525884`, failed on its Debian 13
leg on 2026-12-06. The test host crashed after 706 tests had passed. The
Windows leg was green. `stack.txt` is the end of that leg's test log.

## What happened

`HTTP2Connection.ReadExactAsync` bounds each read with a timer whose callback
cancels a `CancellationTokenSource`. Both are disposed as the read returns.
Disposing a timer does not wait for a callback that is already on its way, so
one that fired as the read completed called `Cancel()` on a disposed source.
The `ObjectDisposedException` was thrown on a thread-pool thread, where
nothing catches it, and .NET ends the process.

In the test, `HeldTimeouts` fires timers by hand, which makes the race likely.
The callback is the server's own, though. With the system's timers the same
window is open, only much smaller. The TLS handshake's timer in `HTTP2Server`
had the same callback.

## The fix

Hermod `f3d14f6f`, 2026-12-22: both go through `HTTP2Timeouts.CancelAfter`,
whose callback takes a disposed source for what it is, a timeout that came as
its operation ended.
