# 2026-12-06: h2spec's 2 s timeout covers the TLS dial

## The failure

On 2026-12-05, while the pin `f0525884` was verified, one run of
`tests/h2spec.sh` in four lost its whole TLS leg at the first test:

```
  1. Starting HTTP/2
      1: Sends a client connection preface    × 1: Sends a client connection preface

Error: tls: DialWithDialer timed out
```

The cleartext leg of the same run, and the three runs after it at 93 % CPU
load, were 146/146 over both transports.

## The probe

`slowproxy.py.txt` is a TCP proxy from :9443 to the demo's :8443. It holds
the first connection back for a fixed time before it forwards anything, as a
slow first TLS handshake would. Later connections pass straight through.
It ran against the demo host, started as `tests/h2spec.sh` starts it, with
`h2spec -t -k -h 127.0.0.1 -p 9443 -P /echo -o <sec> http2/3.5`:

| first connection held | `-o` | result |
|---|---|---|
| 4 s | 2 | exit 1, "Error: tls: DialWithDialer timed out" |
| 4 s | 10 | exit 0, 2 tests, 2 passed |

## No test waits the timeout out

Full runs of `tests/h2spec.sh`, alternating:

| `--timeout` | TLS leg | cleartext leg |
|---|---|---|
| 2 | 2.06 s | 0.37 s |
| 10 | 2.33 s | 0.41 s |
| 2 | 2.84 s | 0.47 s |
| 10 | 2.54 s | 0.51 s |

All four runs were 146/146 on both legs. A test that passed by waiting the
timeout out would add the difference, 8 s, at least once per leg.
