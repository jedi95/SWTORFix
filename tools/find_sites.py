#!/usr/bin/env python3
"""Offline site finder for SWTORFix.

Answers one question without Windows, without the game, and without a debugger:
*does the current SWTOR client still contain the two patch sites this DLL
knows about, and where are they?*

It applies exactly the gates SWTORFix.dll applies at load time -- the known RVA,
the byte-exact prologue / instruction, a unique scan over the executable
section, and (for TeleportSnap) the field-layout check -- against a binary on
disk instead of a live process. So a PASS here means the DLL will install on
that client; a FAIL means it will refuse and leave the game unpatched.

    python tools/find_sites.py "C:\\...\\retailclient\\swtor.exe"
    python tools/find_sites.py swtor_RC2.exe --json

Exit code 0 when every job can install, 1 when any job would be refused.
Stdlib only: runs on any OS with Python 3.8+.
"""
import argparse
import json
import struct
import sys

# --- constants mirrored from SWTORFix/dllmain.cpp ---------------------------
# Keep these in sync with the DLL. They are duplicated deliberately: this tool
# has to be independent of the build, or it cannot audit it.

RVA_MOTION = 0x607FE0
MOTION_PROLOGUE = bytes([
    0x40, 0x53,                                   # push rbx
    0x48, 0x83, 0xEC, 0x50,                       # sub  rsp,0x50
    0xF7, 0x81, 0xF8, 0x02, 0x00, 0x00,           # test dword [rcx+0x2F8],
    0x00, 0x00, 0x01, 0x00,                       #   0x00010000
])

# (label, bytes, mask) -- mask 0x00 ignores a byte. The ModRM reg/rm bits are
# masked so a different register allocation does not fail the check; the
# displacement must still match.
MOTION_LAYOUT = [
    ("budget [actor+0x350]",
     bytes([0xF3, 0x0F, 0x10, 0x83, 0x50, 0x03, 0x00, 0x00]),
     bytes([0xFF, 0xFF, 0xFF, 0xF8, 0xFF, 0xFF, 0xFF, 0xFF])),
    ("velocity.x [actor+0x408]",
     bytes([0xF3, 0x0F, 0x59, 0x8B, 0x08, 0x04, 0x00, 0x00]),
     bytes([0xFF, 0xFF, 0xFF, 0xF8, 0xFF, 0xFF, 0xFF, 0xFF])),
    ("velocity.z [actor+0x40C]",
     bytes([0xF3, 0x0F, 0x59, 0x93, 0x0C, 0x04, 0x00, 0x00]),
     bytes([0xFF, 0xFF, 0xFF, 0xF8, 0xFF, 0xFF, 0xFF, 0xFF])),
    ("velocity.y [actor+0x410]",
     bytes([0xF3, 0x0F, 0x59, 0x9B, 0x10, 0x04, 0x00, 0x00]),
     bytes([0xFF, 0xFF, 0xFF, 0xF8, 0xFF, 0xFF, 0xFF, 0xFF])),
    ("motion bits [actor+0x420]",
     bytes([0x8B, 0x81, 0x20, 0x04, 0x00, 0x00]),
     bytes([0xFF, 0xF8, 0xFF, 0xFF, 0xFF, 0xFF])),
]
MOTION_LAYOUT_WINDOW = 0x100

RVA_LOG_FLUSH = 0x532C8B
LOG_FLUSH_INSN = bytes([0xC7, 0x43, 0x0C, 0x00, 0x00, 0x40, 0x40])  # mov dword [rbx+0xC], 3.0f (8.0 layout)
LOG_FLUSH_IMM = 3


class PE:
    def __init__(self, path):
        with open(path, "rb") as f:
            self.data = f.read()
        d = self.data
        if d[:2] != b"MZ":
            raise ValueError("not a PE file (no MZ header)")
        pe = struct.unpack_from("<I", d, 0x3C)[0]
        if d[pe:pe + 4] != b"PE\0\0":
            raise ValueError("not a PE file (no PE signature)")
        machine, nsec, stamp = struct.unpack_from("<HHI", d, pe + 4)
        opt_size = struct.unpack_from("<H", d, pe + 20)[0]
        opt = pe + 24
        magic = struct.unpack_from("<H", d, opt)[0]
        self.pe32plus = (magic == 0x20B)
        self.machine = machine
        self.timestamp = stamp
        self.size_of_image = struct.unpack_from("<I", d, opt + 56)[0]
        self.image_base = struct.unpack_from("<Q" if self.pe32plus else "<I", d, opt + 24)[0]

        self.sections = []
        sec = opt + opt_size
        for i in range(nsec):
            off = sec + i * 40
            name = d[off:off + 8].rstrip(b"\0").decode("ascii", "replace")
            vsize, vaddr, rawsize, rawptr = struct.unpack_from("<IIII", d, off + 8)
            chars = struct.unpack_from("<I", d, off + 36)[0]
            self.sections.append({
                "name": name, "vaddr": vaddr, "vsize": vsize,
                "rawptr": rawptr, "rawsize": rawsize, "chars": chars,
            })

        # Same rule as GetTextRange(): the first executable section.
        text = next((s for s in self.sections if s["chars"] & 0x20000000), None)
        if text is None:
            raise ValueError("no executable section")
        self.text = text

    def read_rva(self, rva, length):
        """Bytes at an RVA, from the section that contains it."""
        for s in self.sections:
            if s["vaddr"] <= rva < s["vaddr"] + max(s["vsize"], s["rawsize"]):
                delta = rva - s["vaddr"]
                if delta + length > s["rawsize"]:
                    raise ValueError(f"RVA 0x{rva:X} runs past the raw data of {s['name']}")
                start = s["rawptr"] + delta
                return self.data[start:start + length]
        raise ValueError(f"RVA 0x{rva:X} is not inside any section")

    def text_bytes(self):
        return self.data[self.text["rawptr"]:self.text["rawptr"] + self.text["rawsize"]]

    def offset_to_rva(self, i):
        return self.text["vaddr"] + i

    def find_unique(self, pattern):
        """Offset of the single match in the executable section, else None."""
        text = self.text_bytes()
        hits = []
        start = 0
        while True:
            i = text.find(pattern, start)
            if i < 0:
                break
            hits.append(i)
            if len(hits) > 1:
                return None
            start = i + 1
        return hits[0] if hits else None


def matches(at, pattern, mask=None):
    if len(at) < len(pattern):
        return False
    for i, p in enumerate(pattern):
        if mask is None:
            if at[i] != p:
                return False
        elif (at[i] & mask[i]) != (p & mask[i]):
            return False
    return True


def find_pattern_in(buf, pattern, mask, limit):
    """True if the masked pattern occurs in buf[:limit]."""
    for i in range(0, max(0, limit - len(pattern) + 1)):
        if matches(buf[i:i + len(pattern)], pattern, mask):
            return True
    return False


def check_site(pe, name, known_rva, pattern, layout=None, layout_window=0,
               second_insn_note=None):
    """Shared gate logic: known RVA -> unique scan -> optional layout check."""
    result = {"job": name, "known_rva": known_rva, "via": None,
              "rva": None, "ok": False, "detail": ""}

    at_known = None
    try:
        at_known = pe.read_rva(known_rva, len(pattern))
    except ValueError:
        at_known = None

    if at_known is not None and matches(at_known, pattern):
        target, result["via"] = known_rva, "known RVA"
    else:
        off = pe.find_unique(pattern)
        if off is None:
            result["detail"] = "pattern absent or ambiguous"
            return result
        target, result["via"] = pe.offset_to_rva(off), "scan"

    result["rva"] = target

    if layout:
        body = pe.read_rva(target, layout_window)
        for label, pat, mask in layout:
            if not find_pattern_in(body, pat, mask, layout_window):
                result["detail"] = f"layout check failed on {label}"
                return result

    # A valid match two bytes in is the 0x604F22 trap: the second instruction.
    if second_insn_note:
        shifted = pe.read_rva(target + 2, len(pattern))
        if matches(shifted, pattern):
            result["detail"] = "note: pattern also matches at +2 (do not hook there)"

    result["ok"] = True
    return result


def main():
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("exe", help="swtor.exe or swtor_RC2.exe")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args()

    try:
        pe = PE(args.exe)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    motion = check_site(pe, "TeleportSnap", RVA_MOTION, MOTION_PROLOGUE,
                        MOTION_LAYOUT, MOTION_LAYOUT_WINDOW,
                        second_insn_note=True)
    log = check_site(pe, "LogFlush", RVA_LOG_FLUSH, LOG_FLUSH_INSN)

    # Read the float the LogFlush site currently holds: 3.0f is stock, anything
    # else means the binary was already patched (or the site moved).
    flush_value = None
    if log["ok"]:
        try:
            flush_value = struct.unpack("<f", pe.read_rva(log["rva"] + LOG_FLUSH_IMM, 4))[0]
        except ValueError:
            pass

    if args.json:
        print(json.dumps({
            "exe": args.exe,
            "pe_timestamp": f"0x{pe.timestamp:08X}",
            "image_base": f"0x{pe.image_base:X}",
            "size_of_image": pe.size_of_image,
            "text": {"name": pe.text["name"], "rva": pe.text["vaddr"],
                     "size": pe.text["rawsize"]},
            "jobs": [motion, log],
            "log_flush_seconds": flush_value,
        }, indent=2))
        return 0 if (motion["ok"] and log["ok"]) else 1

    print(f"{args.exe}")
    print(f"  PE stamp 0x{pe.timestamp:08X}   image base 0x{pe.image_base:X}   "
          f"image 0x{pe.size_of_image:X} bytes")
    print(f"  {pe.text['name']} at RVA 0x{pe.text['vaddr']:X}, "
          f"{pe.text['rawsize']} bytes on disk")
    print()

    for r in (motion, log):
        if r["ok"]:
            print(f"  [PASS] {r['job']:<12} RVA 0x{r['rva']:X} ({r['via']})")
            if r["detail"]:
                print(f"         {r['detail']}")
        else:
            print(f"  [FAIL] {r['job']:<12} {r['detail']}")

    if log["ok"] and flush_value is not None:
        state = "stock" if abs(flush_value - 3.0) < 1e-6 else "already patched"
        print(f"         flush interval currently {flush_value:.3f} s ({state})")

    ok = motion["ok"] and log["ok"]
    print()
    if ok:
        print("RESULT: PASS - this DLL will install on this client.")
        print("  constants for SWTORFix/dllmain.cpp:")
        print(f"    RVA_MOTION    = 0x{motion['rva']:X}")
        print(f"    RVA_LOG_FLUSH = 0x{log['rva']:X}")
    else:
        print("RESULT: FAIL - the DLL would refuse at least one job and leave the")
        print("        client unpatched. Re-find the site (docs/client-notes.md),")
        print("        then update the RVAs/patterns in SWTORFix/dllmain.cpp.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
