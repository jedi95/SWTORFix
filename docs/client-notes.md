# Client notes: how these sites were found, and how to find them again

Background for [../AGENTS.md](../AGENTS.md). Public how-it-works is
[../HOW-IT-WORKS.md](../HOW-IT-WORKS.md); this file is the archaeology — what was measured,
what was ruled out, and what to do when a client patch moves something.

Nothing here is required to build the DLL. It is required when a gate fails and the RVAs
have to be re-derived rather than copied.

## The client

`swtor.exe` is HeroEngine + HeroScript2 (JIT'd scripting), Scaleform GFx, a D3D9 renderer
(`bwa`), and an `omega` networking stack. Stripped, no PDB, but RTTI and static strings
survive. PE32+ x86-64, ~30 MB, image base `0x140000000`, 9 sections, not packed.
`swtor_RC2.exe` is the DX12 renderer client — separately linked, so its RVAs differ.

Positions are stored at **one tenth** of the combat log's scale and with swapped axes:
`mem = world / 10`, `(x, z, y)`. One memory unit is 10 m. This is the single most common
source of nonsense when reading a probe log.

## Finding a function by hand

The two patch sites were originally located from the outside in:

1. **Combat log first.** The client's combat log is the client's own record of what it
   believes, so it can quantify the bug without any instrumentation — the method is in
   HOW-IT-WORKS.md and the measured result is the 46-vs-43 teleport table.
2. **Static profile / decompiler.** The motion integrator (`FUN_140604f20`) and the log
   flush loop were identified in Ghidra by following the code that reads the actor's
   velocity/budget fields and the code that resets the flush countdown. Ghidra's auto-names
   carry no meaning; string anchors, RTTI and struct-offset scans are the useful entries.
3. **Probe the live client.** Detours hooks that only log and count, run in a real session,
   then removed. `probe/` in the private research repo has the working set.

Practical rules that were learned the hard way:

- **Disassemble a few bytes before the address you think is the entry.** Entries are
  preceded by `0xCC` padding and start with `push rbx` / `push rbp`. `0x604F22` matched a
  plausible instruction sequence and the prologue guard even passed — but it is the second
  instruction, and hooking there skips `push rbx`, leaving `rsp` 8 bytes out of alignment.
  The first aligned SSE spill then faults. A fault on `movaps [rsp+…]` inside an injected
  DLL means misalignment, not a bad pointer.
- **Compute RVAs programmatically** (`rva = va - module_base`) and cross-check the bytes
  against the on-disk image at `imagebase + rva`. Hand-subtracted RVAs produced a guard that
  rejected a correct patch and loaded as a silent no-op.
- **Size expected-byte arrays from their initialiser.** A `unsigned char EXPECTED[15]`
  initialised with 14 bytes compares a 15th `0x00` against real code and fails on every
  correct client. `std::array` plus `.size()`, or let the initialiser set the length.
- **A refused install is a success.** Log the reason and stop. The guard is what turns a
  wrong address from a crash into a no-op.
- **Hook the writer, not the notify.** When hunting a value, hook the function that stores
  it and read the field back; that is how the difference between "stored wrong" and
  "changed downstream" gets separated.
- **`.pdata` can return a chunk boundary mid-instruction.** If a "function" starts on a
  `jne` and is suspiciously short, find the entry from the epilogue: match
  `add rsp,0x120; pop r13; pop rsi; pop rbp; ret` back to its prologue.
- **Indirect writes are invisible to offset scans.** If a setter takes a pointer and writes
  `[rdi]`, no `+offset` displacement exists. Absence of hits is not absence of a writer.

## The motion integrator (`TeleportSnap`)

Signature: `void FUN_140607fe0(actor, float dt)` in the 8.0 `swtor.exe` (older builds:
`FUN_140604f20`) — `rcx` is the actor, `xmm1` is the frame
delta. Body:

```
dt  = clamp(dt, 0, [actor+0x350])          remaining time budget, seconds
pos = base + dt * [actor+0x408..0x410]     velocity, memory units/s (x, z, y)
```

With `dt = budget` the original arithmetic evaluates `base + budget * velocity`, i.e. the
destination the client was already given. The hook changes nothing else: it sets one
argument on the stack for one call, then calls the original.

Field offsets the layout gate checks, and the instruction that must still be there:

| field | offset | instruction |
|---|---|---|
| time budget | `+0x350` | `movss xmm0,[rbx+0x350]` |
| velocity.x | `+0x408` | `mulss xmm1,[rbx+0x408]` |
| velocity.z | `+0x40C` | `mulss xmm2,[rbx+0x40C]` |
| velocity.y | `+0x410` | `mulss xmm3,[rbx+0x410]` |
| per-actor motion bits | `+0x420` | `mov eax,[rcx+0x420]` |
| motion flag gate | `+0x2F8` | in the prologue: `test dword [rcx+0x2F8],0x00010000` |

The prologue is 16 bytes:

```
40 53 48 83 ec 50 f7 81 f8 02 00 00 00 00 01 00
```

Register bytes in the layout patterns are masked (`0xF8` on the ModRM byte) so a different
register allocation does not fail the check. The displacement is not masked. If a future
build moves a field, the gate must fail — a hook reading a float from the old offset would
produce a *wrong* teleport instead of a missing one.

If you have to re-find the function: search the binary for that 16-byte prologue (it is
unique in `.text`), then confirm the five field instructions appear within `0x100` bytes of
the entry. `tools/find_sites.py` does exactly this and prints the RVA.

## The log flush loop (`LogFlush`)

The client flushes its combat log on a countdown held in a small global:

```
+0x00  FILE*  file
+0x08  byte   enabled flag for the second (10 s) timer       (8.0 layout)
+0x0C  float  flush_timer        seconds remaining           (was +0x08 before 8.0)
+0x10  float  second timer       seconds remaining           (untouched)
```

The main loop decrements it by the frame delta; on expiry it calls `fflush` and resets the
timer with a plain float immediate. In SWTOR 8.0 (`swtor.exe` RVA `0x532C8B`):

```
c7 43 0c 00 00 40 40     mov dword ptr [rbx+0xc], 3.0f
```

Before 8.0 the timer lived at `+0x08` and the instruction was `c7 43 08 00 00 40 40` at RVA
`0x530A52`. The immediate is the only thing patched — four bytes at instruction offset +3,
`00 00 80 3f` for 1.0 s. Instruction length and encoding are unchanged. Nothing is added,
removed or reordered, and the CRT still flushes on its own when its 4096-byte buffer fills;
this only cuts worst-case latency for a live parser from ~3 s to ~1 s.

To re-find it: search for the 7-byte instruction (or the `[rbx+0xc]` variant after a struct
layout change). It must be unique in `.text`; if a future build compiles the reset
differently, look for the surrounding shape (`subss` / `comiss` / `call [fflush]` / store of a
float constant) and confirm the immediate is read by the frame loop, not by an unrelated timer.

## Why the threshold is 10 units/s

| motion | velocity |
|---|---|
| walking | ~0.4 units/s (4 m/s) |
| Bestia's Force Charge | 1.5–5.8 units/s (14.8–57.9 m/s), 111 casts |
| **threshold** | **10 units/s (100 m/s)** |
| teleport | ~16.6 units/s (166 m/s) on an 8 m move |

Charge speed scales with distance, so the long charges — the ones that happen when the tank
kites — are the fast ones. At 5.0, 26 of 111 casts (23%) were caught and snapped mid-arc,
which is exactly the intermittent stutter players reported. 10 sits above every charge
observed and below every teleport, with roughly equal margin on both sides. The margin on
the teleport side is larger than 8 m suggests: the Council heptagon spans 19.5 m between
adjacent vertices, and those teleports are visually instant.

`[teleport] MinVelocity` exists so this can be corrected from one captured pull instead of a
rebuild. `[debug] LogFires=1` reports the actor pointer, both flag words, the velocity and
the budget for every decision.

## Crash triage

- The client installs a deliberate null-write stub as its CRT invalid-parameter handler
  (`swtor.exe+0x52FCA0`, `xor eax,eax; mov [rax],eax; ret`). A fault there is almost always
  a bad `Logf` format string, not a game bug. `printf` accepts the same string and prints
  it, so it tests clean in isolation.
- `0xC0000409` out of `LoadLibraryA` means a fail-fast inside `DllMain`.
- A fault inside the injected DLL's own prologue (`movaps [rsp+…]`) means stack
  misalignment — check the hook address first.
- Ship the `.pdb` with the DLL; a dump without it names `SWTORFix+0x…` and nothing else.

## What was tried and abandoned: PositionRate

Goal: make the local player's position reach the server fresher, because worst-case
staleness is `send interval × speed` (~0.85 m at 4 m/s on the stock cadence).

What the client does: the position send is a JIT'd script leaf called once per invocation,
and its caller decides once per frame with a single predicate (`call rax` → `test bl,1` →
`je` → `call r12`). The gate is at **caller's call site − 0x6A**, six bytes
`0F 84 A2 00 00 00`. Replacing the decision with a 0.1 s schedule raised the rate from
~4.7/s to ~10/s (the server tick), as intended.

Why it was abandoned: **adding sends loses motion.** Every send advances the client's
"already sent" snapshot inside the tail, so any message the server discards takes its delta
with it, permanently. Measured with the zero-offset observer test (two mounted players at
14 m/s):

| build | observer's error |
|---|---|
| stock | 3–4 m, steady |
| 100 ms schedule | grows to 11 m over time |

Steady error is a rate; growing error is lost data. The superset argument ("OR with the
predicate cannot lose anything") covers *which conditions open the gate*, not *what happens
to a message that does not land*. Two sends at nearly the same instant are not both consumed.

The only viable mechanism is to make the **script itself** send more often — patch the
predicate's stored interval constant — so every send is one the script generated. That was
never implemented. The abandoned implementation, including the `AllocNear` slot allocation,
the MASM stub and the TSC calibration, is preserved in the original author's clone as the
local tag `backup-positionrate-work`, which is on no remote; bundle it before handover. The
measurement record is in the private research repo (`docs/send-rate-experiment.md`,
`docs/fast-cadence-findings.md`).

Also falsified along the way, so nobody re-derives it:

- Press → first send is 3–12 ms from a standstill. The gate does not wait for an interval on
  a state change; there is no `elapsed AND dirty` form.
- Idle ~0.63/s is a heartbeat, not a stall. Airborne uses a shorter interval (~10/s) than
  running (~4.7/s).
- A resident hazard hit while the player is standing still is therefore not a cadence
  problem. Jumping out of a hazard works while running out does not; the difference is the
  airborne cadence, so the patch should have made a run behave like a jump. It did not,
  because it lost motion instead.

## Toolchain used for the analysis

- Ghidra 12.1.4 PUBLIC, JDK 21+ (25 was used), driven through REA (`rea mcp`) so the 30 MB
  PE is imported and analysed once per session. A new CLI query costs a full re-analysis
  (~6 minutes); use one MCP session for a chain of questions.
- `REA_GHIDRA_STARTUP_TIMEOUT_MS=1800000` — the 330 s default cannot finish this binary.
- Combat-log analysis is stdlib Python against the log files; no Ghidra needed. Bosses are
  identified by NPC GUID, not name (two different bosses can share a display name).
- The private research repo (`git.jedi95.com/jedi95/swtor-re`) has the REA snapshots, probe
  sources, and per-subsystem docs. Ask the original author for access before trying to
  rebuild that from scratch.
