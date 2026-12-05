# 2026-12-05: a gRPC call saw `ResourceExhausted` when its preface came late

## The failure

`GrpcInteropTests.RealGrpc_UnknownMethod_Unimplemented` failed once, in a
run of the 855 HTTP/2 tests on a busy machine. The run was at pin
`1f4ca972`, with timing output added to `ClientTransportCloseTests`:

```
unknown method -> UNIMPLEMENTED
  Expected: Unimplemented
  But was:  ResourceExhausted
```

It took 17.9 s. The gRPC tests before it in that run each took 2.2 – 3.6 s,
and each opens a connection of its own.

## The probe

`probe.cs.txt` is a test that was put into `GrpcInteropTests` for the
measurement and taken out again. Its `Grpc.Net.Client` holds back the
client's preface for a fixed time after the TLS handshake, through
`SocketsHttpHandler.PlaintextStreamFilter`.

| server's preface timeout | preface held | method | result |
|---|---|---|---|
| 1 s | 2 s | `Nope` | `ResourceExhausted` after 4.7 s |
| 1 s | 2 s | `SayHello` | `ResourceExhausted` after 4.4 s |
| 10 s, the server's default | 12 s | `Nope` | `ResourceExhausted` after 15.1 s |
| 30 s, `TestH2Server`'s since Hermod#405 | 12 s | `Nope` | `Unimplemented` after 14.2 s, as the test expects |

Each `ResourceExhausted` came with this detail:

```
HttpProtocolException: The HTTP/2 server closed the connection.
HTTP/2 error code 'ENHANCE_YOUR_CALM' (0xb).
```

Our server answers a preface that has not come within `HTTP2Timeouts.Preface`
with `GOAWAY ENHANCE_YOUR_CALM`. `Grpc.Net.Client` maps that code to
`ResourceExhausted`.

## What this does and does not show

It shows a mechanism that gives exactly this status, and that the test
server's timeouts since Hermod#405 no longer allow it at 12 s. The timing
fits: a handshake of about 8 s, then the server's 10 s, is the 17.9 s seen.

It does not show that the client's preface was late in that run. Nothing
recorded the wire. Our server sends `ENHANCE_YOUR_CALM` on other paths too:

- a frame payload or a header block that takes too long;
- floods.

Neither is likely for one unary call on a fresh connection.

An earlier try cut the preface timeout to 1 ms with an unchanged client, and
the test passed. A client sends its preface with the end of its own
handshake, so the preface is usually there before the timer is set. Only a
client whose continuation after the handshake runs late leaves the server
waiting.
