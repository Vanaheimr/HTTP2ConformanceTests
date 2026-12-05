# 2026-12-05: the race-staging wait ended on a stale thread

`caught-trace.txt` is the failure message and the trace of the one failing run
caught with the old wait. The test was
`ServerUnreadWindowAfterResetTests.ChunkPastTheCheckWhenResetGivesBack_WindowGivenBackAtOnce`,
in round A-17 of three suite runs side by side, at Hermod `bf13b5ea`.

The trace points were local only and are in no commit:

- in `HTTP2Connection`: transport read returned, payload read returned, frame
  loop has the frame, DATA state check, `recvLock` taken;
- in `PipedH2ServerConnection`: test sends, server read called, server read
  completed, wait ended, reset made.

Times are in ms since the connection was set up. The decimal commas are the
test machine's locale. `T<n>` is the managed thread ID.

The lines that matter:

- `4,212 ms  T8  server read called`: the read loop asks for the next frame
  header. T8 then goes back to the pool.
- `77,653 ms  T42  test sends DATA 1`.
- `77,683 ms  wait ended STALE`: the old wait saw T8 in `WaitSleepJoin` and
  ended. The server had read 132 of 147 octets.
- `87,012 ms  T35  server read ...`: the frame's octets are read now, on
  another thread.
- `87,038 ms  DATA state check: Closed`: the reset was already there.

## Counts

| wait | waits traced | ended on a stale thread | failed |
|---|---|---|---|
| old (`bf13b5ea`), 3 × up to 60 runs, stopped at the catch | 408 | 3 | 1 |
| new (Hermod#390), 2 × 40 runs | 640 | none possible | 0 |

With the new wait, 560 of the 640 could be timed against the DATA state
check. All 560 ended after it, the closest 0.24 ms after. The other 80 are
`TrailersThatMeetTheReset_DecodedAndDiscarded`, which stages its reset on a
header block, where there was no trace point.
