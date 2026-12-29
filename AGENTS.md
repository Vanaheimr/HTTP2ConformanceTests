# Working on HTTP2ConformanceTests

This repository tests an HTTP/2 stack written from scratch in C#, and holds a
demo server that runs it. The stack itself is not here. It is in the submodule
`libs/Hermod`. Use English for code, comments, documentation and commit
messages.

This file is the short version. [CLAUDE.md](CLAUDE.md) has the working notes
with their reasons, and every figure. Read the part about what you are changing.

## Find the right file

| Area | Where |
| --- | --- |
| The HTTP/2 stack | `libs/Hermod/Hermod/HTTP2/`: `Core`, `Server`, `Client` and `WebSocket`, described in its [README](libs/Hermod/Hermod/HTTP2/README.md) |
| What HTTP/2 shares with HTTP/1.x and HTTP/3 | `libs/Hermod/Hermod/HTTP/`: semantics, authentication, caching, digests |
| The stack's own tests | `libs/Hermod/HermodTests/HTTP2/` |
| The demo server and its routes | `Demo/Program.cs` |
| Tests that send raw frames to the demo | `tests/h2attack`, `h2connect`, `h2priority`, `h2semantics`; the list of runs is in `tests/run-tests.sh` |
| Drivers for h2spec and Autobahn | `tests/h2spec.sh`, `tests/autobahn.sh`, described in [tests/README.md](tests/README.md) |
| Our client against foreign servers, and theirs against ours | `tests/h2interop`, `tools/`, [INTEROP.md](INTEROP.md) |
| Benchmark | `tests/h2bench` |
| What was done when, and what was measured | [docs/BUILD_LOG.md](docs/BUILD_LOG.md), new entries before its *Roadmap* section |
| What a finding rests on | `docs/evidence/<date>-<topic>/` |

## Build and test

You need the .NET 11 SDK and bash. On Windows, Git Bash will do.

```sh
git submodule update --init --recursive
dotnet build HTTP2.slnx
dotnet test HTTP2.slnx --no-build --filter "FullyQualifiedName~Tests.HTTP2"
tests/run-tests.sh           # starts the demo, runs every harness
tests/h2spec.sh              # h2spec over TLS and h2c
tests/autobahn.sh            # WebSocket, needs Docker
```

- `tests/run-tests.sh --no-build --filter attack` runs the harnesses with
  `attack` in their name.
- The demo uses the ports 8443 and 8080, and so does the demo of
  HTTP1ConformanceTests. Run one at a time. If somebody else's server holds
  them, wait for it and do not stop it.
- h2spec is a separate binary. See
  [tests/TestingAgainst_h2spec.md](tests/TestingAgainst_h2spec.md).
- The curl that comes with Windows has no HTTP/2 and falls back to HTTP/1.1
  without a word. Use one built with nghttp2.
- CI runs the HTTP/2 tests and the harnesses on Windows and on Debian. h2spec,
  Autobahn, the foreign servers and a build against Hermod's `master` run in the
  nightly.

## Rules to keep

- **Fix the stack in Hermod, not here.** A defect found here becomes a branch
  and a pull request in [Vanaheimr/Hermod](https://github.com/Vanaheimr/Hermod),
  with a regression test beside the fix. After the merge, the submodule moves
  here. Do not work around a defect in the demo or in a harness.
- **The RFC decides**, not what the stack does today and not what another
  server does. Name the section in the check.
- **Know what would make a check red.** See it fail before you trust it, best
  against a server that has the defect. A check that did not run must not look
  like one that passed.
- **A GOAWAY alone proves nothing.** A harness that is judged by one first sends
  an ordinary request, which must get a 200.
- **Create the state you test, do not wait for it.** A fixed delay is not proof
  that two streams compete or that a handler has started.
- **A failure that comes and goes is a finding.** Find out whether the test or
  the stack is at fault before you repeat the run or raise a timeout.
- **A change on the wire is tested against a foreign peer**, not only against
  our own other half: the server against `HttpClient` and curl, the client
  against Kestrel and the servers in `tests/h2interop`.
- **Tests of single classes belong in Hermod.** This repository holds what needs
  the running demo or a foreign program.
- **Nothing in the stack may use** Kestrel, `HttpListener` or `System.Net.Http`,
  and it gets no new package. As peers in tests they are welcome.
- **`Core` knows neither `Server` nor `Client`**, and those two do not know each
  other. What both roles need goes into `Core`, once.
- **Runner scripts are bash**, one per suite, with LF line endings, and run on
  Windows and Linux. A new script needs its executable bit in the index:
  `git update-index --chmod=+x <file>`.
- **Do not commit a submodule by accident.** While it is on a branch of its own,
  `git add -A` records a commit nobody else has. Add files by name.
- **No links to failed GitHub runs** in the documentation, and no run numbers:
  failed runs are removed. Name the date and the commit, and keep the evidence
  under `docs/evidence/`.

## Style

Follow the code around you: framework type names (`String`, `Int32`, `Boolean`)
in Hermod, aligned columns, `#region` blocks, the RFC section in the comment,
and one public type per file, named after it. Keep each file's line endings and
byte order mark. Warnings are errors here.

## Prepare the change

- Run the HTTP/2 tests and `tests/run-tests.sh`. For a change in Hermod, run
  h2spec too, and the HTTP/2 tests several times: some defects show only in one
  run of many.
- After moving a submodule, build `HTTP2.slnx` in Debug and in Release first:
  Hermod's own tests do not notice when the demo no longer compiles.
- When the number of tests or harness runs changes, update it in README.md,
  CLAUDE.md, tests/README.md, `tests/run-tests.sh` and the workflows.
- Compare benchmark figures only within one series, on a machine that does
  nothing else.
- Add an entry to [docs/BUILD_LOG.md](docs/BUILD_LOG.md) with what was measured
  and what was not.
- State which checks you ran and which you left out.
