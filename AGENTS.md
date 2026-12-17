# AGENTS.md — SWTORFix

Instructions for anyone (human or agent) maintaining this repo. Read this before changing
`SWTORFix/dllmain.cpp`. The user-facing docs are [README.md](README.md) and
[HOW-IT-WORKS.md](HOW-IT-WORKS.md); the reverse-engineering background behind every offset
and constant is in [docs/client-notes.md](docs/client-notes.md).

## What this is

`SWTORFix.dll` is an x64 DLL injected into the SWTOR client (`swtor.exe` DX9 or
`swtor_RC2.exe` DX12) by
[SWTORWrapper](https://git.jedi95.com/jedi95/SWTORWrapper). It is not an overlay, not a
launcher and not a memory editor. It installs three fixes, each called a **job**, and does
nothing else:

| job | what it changes |
|---|---|
| `TeleportSnap` | One argument (`dt`) on the stack, for one call, when a motion is teleport-sized |
| `LogFlush` | One float immediate (the combat log's flush interval) in `.text` |
| `BlockDisplayChanges` | A Detours hook on `ChangeDisplaySettingsEx` that returns success |

There is no network code, no file I/O in the shipped build, no game-state writes, and no
anti-cheat interaction. Keep it that way — see [Invariants](#invariants).

## Invariants

These are load-bearing. A change that violates one is a regression even if the game runs.

1. **Fail closed.** Every job verifies its site (known RVA → byte match → unique scan →
   layout check) and refuses to install if anything disagrees. A refused install is a
   success. Never fall back to an unverified write, and never "fix" a failing gate by
   loosening it without re-deriving the evidence.
2. **Never write bytes you have not read back.** `LogFlush` re-reads the float after
   `VirtualProtect`; keep that.
3. **The shipped DLL writes nothing to disk.** Diagnostics go through
   `OutputDebugStringA` only. No log files, no temp files, no mode files.
4. **A missing `SWTORFix.ini`, section or key leaves the job enabled.** The DLL must work
   with no configuration at all.
5. **One DLL, one injection path.** New fixes are jobs inside this DLL, gated by their own
   INI switch. Do not ship per-fix DLLs or rename the file.
6. **The fix never changes what the server believes.** Client-side integration and log
   flushing only. If a proposed job would alter, delay or add network traffic, or affect
   range checks / ability legality, it is out of scope — that line is what makes the
   project defensible to the game's developers, and HOW-IT-WORKS.md promises it.
7. **Hook at the real entry.** The entry starts `push rbx; sub rsp,0x50` (`0x607FE0` in
   the 8.0 `swtor.exe`). Hooking from the second instruction leaves `rsp` 8 bytes out of
   alignment and faults on the first aligned SSE spill. Function entries are preceded by
   `0xCC` padding — check backwards before trusting an address.
8. **Anything that reads game memory is inside `__try/__except`.** A malformed object must
   never take the client down; fall through and call the original.
9. **Format strings are code.** The client installs a null-write stub as its CRT
   invalid-parameter handler (`swtor.exe+0x52FCA0`), so a bad `Logf` conversion is a fatal
   access violation, not a warning. It never reproduces with `printf`. Count the
   specifiers against the arguments before every build.

## Repo map

```
SWTORFix/dllmain.cpp          the entire DLL: config, gates, three jobs
SWTORFix/SWTORFix.vcxproj     VS project, v145, detours linked from SWTORFix/lib
SWTORFix/lib/{x64,x86}/       vendored Detours (MIT) — prebuilt .lib, include/ has headers
SWTORFix.ini.example          every supported key, with the reasoning in comments
tools/find_sites.py           offline gate check against a binary on disk (no Windows needed)
tools/verify_install.py       live install check: launches a client, injects, reads bytes back
HOW-IT-WORKS.md               the public technical explainer (written for the vendor's engineers)
docs/client-notes.md          how each site was found, and how to re-find it after a patch
```

Commit history is the changelog. Tags map to **client versions** (see [Releasing](#releasing)).

## Build

Windows only. Visual Studio 2026 with the **Desktop development with C++** workload, which
provides platform toolset **v145** (MSVC 14.50+, MSBuild 18). There is no CI and no
cross-compile path; the build was originally produced on a spare Windows box and the DLL
copied out.

```
msbuild SWTORFix.sln /p:Configuration=Release /p:Platform=x64 /m /v:m
```

Output: `SWTORFix/x64/Release/SWTORFix.dll` (plus a `.pdb` worth shipping — it makes crash
dumps readable).

If the machine only has an older toolset, the build fails with `MSB8020`. Build with
`/p:PlatformToolset=v143` rather than editing the project: v143 is source-compatible here
and the DLL is injected, not redistributed with a fixed runtime. Do not commit that change.

Debug and Win32 configurations exist in the project but are not maintained. The product is
Release|x64.

## Test

Three levels, cheapest first. Do not skip level 1.

**1. Offline site check — any OS, seconds.**

```
python tools/find_sites.py "C:\Games\Star Wars - The Old Republic\swtor\retailclient\swtor.exe"
python tools/find_sites.py "...\swtor_RC2.exe" --json
```

It applies the DLL's own gates to the file: known RVA, byte-exact pattern, unique scan over
the executable section, and the field-layout check. PASS means the DLL will install on that
binary and prints the RVAs to use; FAIL names the gate that failed. Run this on every new
client patch before touching anything.

**2. Live install check — Windows, ~2 seconds of process lifetime, no login.**

```
python tools/verify_install.py --exe "...\retailclient\swtor.exe" --dll "x64\Release\SWTORFix.dll"
python tools/verify_install.py --exe "...\retailclient\swtor_RC2.exe" --dll ... --motion-rva 0x60EB60 --log-rva 0x53A3F9
```

It launches the client suspended, injects it exactly the way the wrapper does, reads the
patched bytes back out of the live process, and kills it. `--expect-none` inverts the checks
for a binary the DLL is supposed to refuse.

**3. In game, via DebugView.** The install log is the acceptance signal:

```
[SWTORFix] client build stamp 6B1B5A10, image 0x21DD000 bytes
[SWTORFix] BlockDisplayChanges installed
[SWTORFix] LogFlush set to 1.000 s at RVA 0x532C8B (known RVA)
[SWTORFix] TeleportSnap installed at RVA 0x607FE0 (known RVA), threshold 10 units/s
```

Note the **stamp first** — it identifies the binary the DLL landed in. A line that says
`prologue absent or ambiguous`, `layout check failed on …` or `pattern absent or ambiguous`
means that job refused and the client is running unpatched for it.

Behavioural checks:

- Teleport desync: a teleport-only boss (solo Dread Master Tyrans) should land on lattice
  points, and its combat-log coordinates should be exact integers. Before/after numbers are
  in HOW-IT-WORKS.md.
- LogFlush: watch the combat log's `LastWriteTime` during play; it should move about once a
  second, not every three.
- `[debug] LogFires=1` prints every snap decision with the actor pointer, both flag words,
  velocity and budget. Use it whenever a threshold question comes up.

## Responding to a game patch

This is the job. Budget an hour; most patches need none of it.

1. **Get the new binary.** `retailclient\swtor.exe` and, if present, `swtor_RC2.exe`.
   Compare the PE `TimeDateStamp` (the DLL prints it) with the last verified one.
2. **Run `tools/find_sites.py`.** Two PASS lines mean the gates carry the DLL onto this
   client and there is nothing to do but re-verify and re-tag. This is the common case: the
   2026-10-07 → 2026-11-12 patch was a data-only relink, and the 2026-11-18 build still has
   both sites byte-identical.
3. **If a job fails,** read which gate failed:
   - *pattern absent or ambiguous* — the function moved and its prologue changed. Re-find it
     (docs/client-notes.md) and update `RVA_MOTION` / `MOTION_PROLOGUE` or
     `RVA_LOG_FLUSH` / `LOG_FLUSH_INSN`.
   - *layout check failed on …* — the function is there but a field moved. Re-derive the
     offset before changing anything; snapping on a stale offset is worse than not snapping.
   - *ambiguous* (more than one match) — do not pick one. Narrow the pattern with bytes that
     are unique to the function.
4. **Never delete the scan fallback or the layout check** to make a patch "work". They are
   what let the DLL survive most client updates unanswered.
5. Rebuild, run level 1 and level 2, then tag and release (below).

The DX12 client (`swtor_RC2.exe`) is re-linked separately and its sites are *not* at the
same RVAs. The scan finds them; that is why the scan exists. Do not hardcode its RVAs as a
second known-RVA path unless you also keep them current.

## Releasing

**Version = the SWTOR client version the release was verified against** (`1.0`, `1.1`, then
`7.9.1c`). Not semver. The release body says what changed and names the verified PE stamp(s).

```
git tag -a 7.9.1c -m "..."
git push origin master --tags
```

Then, on Gitea (`git.jedi95.com/jedi95/SWTORFix`), attach `SWTORFix.zip` containing:

```
SWTORFix.dll      Release|x64 output
SWTORFix.pdb      so a crash dump can be read
SWTORFix.ini      a copy of SWTORFix.ini.example
```

**Never attach the binaries to a GitHub release.** Doing that once got the account
suspended: the scanner reads DLL injection plus Detours as malware. GitHub gets source
only, and the release body links to the Gitea asset and says why. This is not a preference;
it is the constraint the project is published under.

Users install by dropping `SWTORFix.dll` beside `SWTORWrapper.exe`; the wrapper loads it by
name from its own directory. `SWTORFix.ini` is optional and lives beside the DLL.

## Verified clients

Measured with `tools/find_sites.py` on the files as shipped; `swtor.exe` stamps are the PE
`TimeDateStamp`.

| binary | stamp | date | `TeleportSnap` | `LogFlush` | found via |
|---|---|---|---|---|---|
| `swtor.exe` | `0x6AC6A73E` | 2026-10-07 | `0x604F20` | `0x530A52` | known RVA |
| `swtor.exe` | `0x6AF60939` | 2026-11-12 | `0x604F20` | `0x530A52` | known RVA (byte-identical) |
| `swtor_RC2.exe` | — | 2026-11-12 | `0x60B9C0` | `0x5380B0` | scan |
| `swtor.exe` | `0x6AFCF055` | 2026-11-18 | `0x604F20` | `0x530A52` | known RVA (byte-identical) |
| `swtor_RC2.exe` | `0x6AFD0B74` | 2026-11-18 | `0x60BAE0` | `0x5381D0` | scan |
| `swtor.exe` | `0x6B1B5A10` | 2026-12-11 | `0x607FE0` | `0x532C8B` | known RVA (8.0; LogFlush timer moved to `+0xC`) |
| `swtor_RC2.exe` | `0x6B1B5E06` | 2026-12-11 | `0x60EB60` | `0x53A3F9` | scan (8.0) |

Add a row whenever a build is verified. A "scan" row records the location on that build, not
a constant to paste into the source.

## Design notes worth not re-litigating

- **Teleport threshold is 10 units/s** (1 unit = 10 m, so 100 m/s). Teleports measure
  ~16.6 units/s. The fastest non-teleport motion measured — Bestia's Force Charge — reaches
  5.8 units/s across 111 casts, and its speed scales with distance. At the original 5.0, 23%
  of charges were caught mid-arc. The threshold is tunable via `[teleport] MinVelocity`
  (clamped 1–50) precisely so this never needs a rebuild to re-tune.
- **`LogFlush` patches the reset immediate, not the timer.** The client flushes on a
  countdown whose reset constant *is* the interval (`mov dword [rbx+0xC], 3.0f` in 8.0; it
  was `[rbx+8]` before 8.0). Nothing is
  added, removed or reordered; the CRT's own 4096-byte flush is untouched. `3000` restores
  stock behaviour without disabling the job.
- **The layout check matters more than the prologue.** A build that moves the budget or
  velocity but keeps the prologue would pass the byte gate and then snap on a float read
  from the wrong offset — a wrong teleport instead of a missing one. Register bytes in the
  patterns are masked so a different register allocation does not fail the check; the
  displacement must match.
- **`BlockDisplayChanges` is a no-op unless the client asks to change the mode.** It exists
  because the probe path was slow and historically crashed on some drivers. It changes no
  display state.

## Open and abandoned work

- **`PositionRate` (abandoned, do not resurrect as-is).** A job that patched the JIT'd
  script's per-frame send predicate to force a 10 Hz position-send cadence. Implemented,
  tested, and reverted: a timer that *adds* sends loses motion, because every send advances
  the client's "already sent" snapshot and any message the server discards takes its delta
  with it. Measured on a zero-offset observer test: stock error 3–4 m steady, patched error
  growing to 11 m. The full implementation survives in the original author's clone as the
  local tag `backup-positionrate-work` (**not pushed to any remote**). Preserve it before the
  handover — `git bundle create positionrate.bundle backup-positionrate-work master` — or push
  it to the private research repo, not to this public one. If anyone tries again, the only
  viable mechanism is raising the rate **at the script** — patch the stored interval
  constant — never by opening the gate on a timer. Details: docs/client-notes.md.
- **The hazard complaint that motivated `PositionRate` is not a cadence defect at rest.**
  Press → first send is 3–12 ms; start/stop are events and bypass the interval. Cadence only
  affects worst-case staleness *while still moving* (~0.85 m at 4 m/s on stock intervals).
  Do not promise a fix for "I was standing still and got hit" — that is server snapshot
  timing, not this.
- **No other jobs are pending.** If a new client bug looks fixable client-side, follow the
  pattern: prove the mechanism with a probe that logs and counts first, keep the candidate
  patch inside the probe, and only promote it to an INI-gated job once the observable moves.

## Handoff

Everything needed to keep this alive after the original author stops playing:

- **Source**: `git.jedi95.com/jedi95/SWTORFix` (Gitea, public) and
  `github.com/jedi95/SWTORFix` (mirror, public). Binaries: Gitea release assets only.
- **Companion repo**: `SWTORWrapper` — the injector. It is the only supported way the DLL
  gets loaded, and it is where process-name changes are handled without a rebuild.
- **Research repo**: `git.jedi95.com/jedi95/swtor-re` (**private**) holds the evidence base —
  Ghidra/REA method, the desync analysis, probe sources and logs, and the full `PositionRate`
  history. It is not required to build or ship this DLL, but it is what a future maintainer
  needs to re-derive an offset instead of guessing. **Whoever takes over must be given this
  repo** (or a bundle of it) before the original author disappears; it is the one piece of
  the project that cannot be reconstructed from public sources.
- **Continuity risk**: binaries live only on one self-hosted Gitea instance. If that host
  goes away, releases vanish even though the source survives on GitHub. A successor should
  either take over the host or re-publish the release zips somewhere they control.
- **What must be transferred**: Gitea owner access (or the instance), GitHub repo ownership,
  the private `swtor-re` repo, and the release zips. Nothing else is secret — there are no
  keys, tokens or credentials in this project.
- **Legal posture**: MIT for the code. The fix is published with HOW-IT-WORKS.md written so
  the game's own engineers can verify every claim against their binary. Keep that document
  accurate when behaviour changes; it is the project's defence, not marketing.
