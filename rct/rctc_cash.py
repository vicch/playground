#!/usr/bin/env python3
"""
RCT Classic (iOS) park cash patcher.

Edits the park cash inside RCT Classic save files (.sv6) exported from an iPad and
rebuilds the file so the game loads it. It also refreshes the derived company value and
RCT2's loan-settings hash, which the game checks to detect edited saves. Works for any
park and any scenario, and for folders containing several park saves at once.

Requires Python 3.8+, standard library only. The original files are NEVER modified.


TYPICAL WORKFLOW (one park or many - the steps are the same)
─────────────────────────────────────────────────────────────

1. EXPORT from the iPad

   The game's documents folder (visible via iTunes File Sharing / iMazing) contains
   every park's save as its own .sv6 file, plus companion/index files shared by all
   saves. Their names vary by game version; the tool copies whichever of these are
   present, unchanged:

       games.idx, game.cfg, rctcclouddata.bin,
       plugin.idx, records.idx, tracks.idx

   Export the .sv6 you want to edit together with the companions:

       iPad  ->  ./saves/2026-09-08/
                   Diamond Heights.sv6        <- one .sv6 per park/save
                   Forest Frontiers.sv6
                   games.idx                  <- shared by ALL parks (save history)
                   plugin.idx                 <- shared; newer builds use these
                   records.idx                <-   in place of game.cfg /
                   tracks.idx                 <-   rctcclouddata.bin

   Keep one folder per export session and never mix companion files from different
   sessions - they are a snapshot of the iPad's state at export time.

   You do NOT need to export the other parks' .sv6 files. Editing one park takes that
   park's .sv6 plus the shared companions. The other parks stay on the iPad untouched
   and play no role in the patch - do not copy them back (they are not part of the
   patch output and do not change).

2. PATCH on the PC (originals stay untouched)

       python rctc_cash.py saves/2026-09-08 --park forest --cash 1000000

   If the folder holds several .sv6 files, pick one with --park (any part of the save's
   file name; case-insensitive) or you will be asked interactively (when the script runs
   non-interactively, use --park). Output goes to a new folder named after the save:

       ./patched/Forest Frontiers/
           Forest Frontiers.sv6      <- the patched save (same filename as exported)
           <companions>              <- untouched copies of every companion that was
                                        present in the same export session (names vary:
                                        games.idx / game.cfg / rctcclouddata.bin or
                                        plugin.idx / records.idx / tracks.idx)

3. COPY BACK to the iPad

   Copy ALL files from the output folder into the game's documents folder, replacing
   the originals: the patched .sv6 plus its companion files. The park is identified
   by the data inside the save (the load list shows the name stored in the .sv6), so
   the filename stays as it was.

   Notes for multi-park users:
   - Only the park you patched is affected; other parks' .sv6 files are untouched.
   - The patched save reflects the park exactly as it was AT EXPORT TIME. Anything
     played on the iPad after exporting is not in it.
   - If you have saved games on the iPad since the export, copying back the older
     games.idx overwrites the newer one. Replacing the save plus all companions is
     the fully tested path; copying back ONLY the patched .sv6 (leaving the iPad's
     own companion files) also works in practice because games.idx is not
     content-verified - but if the park then fails to appear in the load list, fall
     back to the full set.
   - To revert a patch, copy the original .sv6 from your export folder back instead.


QUICK REFERENCE
───────────────
  python rctc_cash.py <folder>                     patch, $1,000,000 (picks/asks if several)
  python rctc_cash.py <folder> --park <name>       patch a specific park from a multi-save folder
  python rctc_cash.py <file.sv6>                   patch a single save file
  python rctc_cash.py <folder> --cash 5000         target $5,000 instead ($0-$214,748,364)
  python rctc_cash.py <file.sv6> --verify          inspect; checks cash copies + loan hash
  python rctc_cash.py <folder> --out DIR           write output into DIR (default ./patched)
  python rctc_cash.py patched/<name>/<file> --verify   re-check a patched result

The patch also refreshes gBankLoanHash, RCT2's anti-cheat signature over the loan
settings. Without it the game eventually turns cash negative (typically -initial_cash),
so purchases appear to subtract from a large negative balance.

Exit codes: 0 success / verified OK; 1 errors (bad arguments, broken file or checksum,
stale loan hash, mismatched cash copies, user abort).
Format details, field offsets and update-resilience notes: see README.md.
"""
import argparse
import shutil
import struct
import sys
from pathlib import Path

RUNCAP = 127          # sawyer RLE encoder limits, must match the game's writer
LITCAP = 126
MONEY_XOR = 0xF4EC9621
MONEY_ROT = 13
LOAN_HASH_SEED = 0x70093A
TRAILER = b"RC201100"

# Companion/index files copied unchanged into the output folder when present.
# Names differ between game versions; older exports have the first three, newer
# ones use plugin.idx / records.idx / tracks.idx.
COMPANIONS = ("games.idx", "game.cfg", "rctcclouddata.bin",
              "plugin.idx", "records.idx", "tracks.idx")

# Offsets inside the decoded 'rest' chunk, relative to gInitialCash (see README.md).
OFF_CURRENT_LOAN  = 0x0004
OFF_MAXIMUM_LOAN  = 0x0D14
OFF_PARK_VALUE    = 0x1160
OFF_COMPANY_VALUE = 0x1370
OFF_LOAN_HASH     = 0x13E8
OFF_CASH          = 0x141C

# ---------------------------------------------------------------- money32 helpers

def encrypt_money(v):
    return (ror32(v, MONEY_ROT) ^ MONEY_XOR) & 0xFFFFFFFF

def decrypt_money(v):
    return rol32((v ^ MONEY_XOR) & 0xFFFFFFFF, MONEY_ROT) & 0xFFFFFFFF

def ror32(x, n): return ((x >> n) | (x << (32 - n))) & 0xFFFFFFFF
def rol32(x, n): return ((x << n) | (x >> (32 - n))) & 0xFFFFFFFF
def ror8(x, n): return ((x >> n) | (x << (8 - n))) & 0xFF
def rol8(x, n): return ((x << n) | (x >> (8 - n))) & 0xFF

def compute_loan_hash(initial_cash, loan, max_loan):
    """RCT2's finance_update_loan_hash(): anti-cheat signature over the loan settings.

    Vanilla RCT2/RCT Classic verifies this and, when it does not match, eventually
    turns the park's cash negative (usually -initial_cash). Any edit to gInitialCash,
    gBankLoan or gMaxBankLoan must refresh it.
    """
    v = (LOAN_HASH_SEED - initial_cash) & 0xFFFFFFFF
    v = ror32(v, 5)
    v = (v - loan) & 0xFFFFFFFF
    v = ror32(v, 7)
    v = (v + max_loan) & 0xFFFFFFFF
    return ror32(v, 3)

# ---------------------------------------------------------------- sawyer chunk codec

def decode_rle(raw):
    out = bytearray()
    i, n = 0, len(raw)
    while i < n:
        c = raw[i]
        if c & 0x80:
            i += 1
            if i >= n:
                raise ValueError("truncated RLE run")
            out += bytes([raw[i]]) * (257 - c)
            i += 1
        else:
            ln = c + 1
            i += 1
            if i + ln > n:
                raise ValueError("truncated RLE literal")
            out += raw[i:i + ln]
            i += ln
    return bytes(out)

def encode_rle(src):
    """Byte-exact reimplementation of the game's encoder (run cap 127, literal cap 126)."""
    out = bytearray()
    n = len(src)
    i = norm = count = 0
    while i < n - 1:
        if (count and src[i] == src[i + 1]) or count > LITCAP:
            out.append(count - 1)
            out += src[norm:norm + count]
            norm += count
            count = 0
        if src[i] == src[i + 1]:
            run = 0
            while run < RUNCAP and i + run < n:
                if src[i] != src[i + run]:
                    break
                run += 1
            out.append(257 - run)
            out.append(src[i])
            i += run
            norm = i
            count = 0
        else:
            count += 1
            i += 1
    if i == n - 1:
        count += 1
    if count:
        out.append(count - 1)
        out += src[norm:norm + count]
    return bytes(out)

def decode_chunk(enc, raw):
    if enc == 0:
        return bytes(raw)
    if enc == 1:
        return decode_rle(raw)
    if enc == 3:  # rotate: decode applies ror8 with code cycling 1,3,5,7
        out = bytearray()
        code = 1
        for b in raw:
            out.append(ror8(b, code))
            code = (code + 2) % 8
        return bytes(out)
    raise ValueError(f"unsupported chunk encoding {enc}")

def encode_chunk(enc, dec):
    if enc == 0:
        raw = dec
    elif enc == 1:
        raw = encode_rle(dec)
    elif enc == 3:
        out = bytearray()
        code = 1
        for b in dec:
            out.append(rol8(b, code))
            code = (code + 2) % 8
        raw = bytes(out)
    else:
        raise ValueError(f"unsupported chunk encoding {enc}")
    return struct.pack("<BI", enc, len(raw)) + raw

# ---------------------------------------------------------------- sv6 structure

def parse_sv6(data):
    """Returns (chunks, preview) where chunks is [(name, enc, raw, decoded), ...]."""
    pos = 0

    def chunk():
        nonlocal pos
        if pos + 5 > len(data):
            raise ValueError("file ends inside a chunk header")
        enc = data[pos]
        clen = struct.unpack_from("<I", data, pos + 1)[0]
        raw = data[pos + 5:pos + 5 + clen]
        if len(raw) < clen:
            raise ValueError("file ends inside chunk data")
        pos += 5 + clen
        return enc, raw

    chunks = []
    enc, raw = chunk()
    hdr = decode_chunk(enc, raw)
    chunks.append(("header", enc, raw, hdr))
    npacked = struct.unpack_from("<H", hdr, 2)[0]
    for i in range(npacked):
        if pos + 16 > len(data):
            raise ValueError("truncated packed object entry")
        chunks.append((f"packedentry{i}", -1, data[pos:pos + 16], None))
        pos += 16
        enc, raw = chunk()
        chunks.append((f"packeddata{i}", enc, raw, decode_chunk(enc, raw)))
    for name in ("objects", "elapsed", "tiles", "rest", "t1", "t2"):
        enc, raw = chunk()
        chunks.append((name, enc, raw, decode_chunk(enc, raw)))

    end = len(data) - 12
    if data[end:end + 8] != TRAILER:
        raise ValueError('missing "RC201100" trailer — not an RCT Classic save?')
    preview = data[pos:end]
    return chunks, preview

def rebuild_sv6(chunks, preview):
    out = bytearray()
    for _name, enc, raw, dec in chunks:
        out += raw if enc == -1 else encode_chunk(enc, dec)
    out += preview + TRAILER
    return bytes(out) + struct.pack("<I", sum(out) & 0xFFFFFFFF)

def find_cash(chunks):
    """Return (gInitialCash, gBankLoan, gCash) offsets in the decoded 'rest' chunk."""
    d = dict((name, dec) for name, _e, _r, dec in chunks)
    classic = d["header"][1]
    n_entities = 15000 if classic == 0xF else 10000
    init_cash = 4 + n_entities * 256 + 12 + 12 + 2 + 2 + 4
    return init_cash, init_cash + OFF_CURRENT_LOAN, init_cash + OFF_CASH

def read_cash(chunks):
    """Decode the money fields and cross-check the redundant cash copies."""
    d = dict((name, dec) for name, _e, _r, dec in chunks)
    init_off, _loan_off, _gcash_off = find_cash(chunks)
    rest = d["rest"]
    t2 = d["t2"]
    name_end = t2.find(b"\x00", 0x26)
    initial_cash = struct.unpack_from("<i", rest, init_off)[0]
    loan = struct.unpack_from("<i", rest, init_off + OFF_CURRENT_LOAN)[0]
    max_loan = struct.unpack_from("<i", rest, init_off + OFF_MAXIMUM_LOAN)[0]
    cash = decrypt_money(struct.unpack_from("<I", rest, init_off + OFF_CASH)[0])
    meta_cash = struct.unpack_from("<i", t2, 0x12)[0]
    meta_enc = decrypt_money(struct.unpack_from("<I", t2, 0x16)[0])
    company_value = struct.unpack_from("<i", rest, init_off + OFF_COMPANY_VALUE)[0]
    loan_hash = struct.unpack_from("<I", rest, init_off + OFF_LOAN_HASH)[0]
    expected_loan_hash = compute_loan_hash(initial_cash, loan, max_loan)
    return {
        "park_name": t2[0x26:name_end].decode("ascii", "replace") if name_end > 0 else "?",
        "initial_cash": initial_cash,
        "loan": loan,
        "max_loan": max_loan,
        "cash": cash,
        "meta_cash": meta_cash,
        "company_value": company_value,
        "loan_hash": loan_hash,
        "expected_loan_hash": expected_loan_hash,
        "loan_hash_ok": loan_hash == expected_loan_hash,
        "cash_fields_agree": cash == meta_cash == meta_enc,
    }

# ---------------------------------------------------------------- main operations

def locate_sv6(target, park=None):
    """Resolve the target to exactly one .sv6 file, returning (file, companion_dir)."""
    target = target.resolve()
    if target.is_file():
        if target.suffix.lower() != ".sv6":
            raise SystemExit(f"ERROR: {target.name} is not a .sv6 file")
        return target, target.parent
    if not target.is_dir():
        raise SystemExit(f"ERROR: {target} does not exist")
    cands = sorted(target.glob("*.sv6"))
    if not cands:
        raise SystemExit(f"ERROR: no .sv6 files in {target}")
    if park:
        matches = [c for c in cands if park.lower() in c.stem.lower()]
        if not matches:
            names = ", ".join(c.stem for c in cands)
            raise SystemExit(f"ERROR: no save matches '{park}'. Found: {names}")
        if len(matches) > 1:
            names = ", ".join(c.stem for c in matches)
            raise SystemExit(f"ERROR: '{park}' matches several saves: {names}")
        return matches[0], target
    if len(cands) == 1:
        return cands[0], target
    # several saves, no --park: pick interactively
    print(f"Multiple saves in {target}:")
    for i, c in enumerate(cands, 1):
        print(f"  {i}. {c.stem}")
    while True:
        try:
            raw = input("Save to patch (number, or q to quit): ").strip().lower()
        except EOFError:
            raise SystemExit("ERROR: no interactive input available - use --park <name>")
        if raw == "q":
            raise SystemExit("Aborted.")
        if raw.isdigit() and 1 <= int(raw) <= len(cands):
            return cands[int(raw) - 1], target
        by_name = [c for c in cands if c.stem.lower() == raw]
        if by_name:
            return by_name[0], target
        print("  invalid choice, try again")

MONEY_FIELDS = ("initial_cash", "loan", "max_loan", "cash", "meta_cash", "company_value")

def print_info(info, prefix=""):
    for k in MONEY_FIELDS:
        print(f"{prefix}  {k:<13} ${info[k] / 10:,.2f}")

def verify(data):
    stored = struct.unpack_from("<I", data, len(data) - 4)[0]
    ok = (sum(data[:-4]) & 0xFFFFFFFF) == stored
    chunks, _preview = parse_sv6(data)
    info = read_cash(chunks)
    print(f"park: {info['park_name']}")
    print_info(info)
    if info["loan_hash_ok"]:
        print(f"  loan hash     0x{info['loan_hash']:08X} OK")
    else:
        print(f"  loan hash     0x{info['loan_hash']:08X} MISMATCH "
              f"(expected 0x{info['expected_loan_hash']:08X})")
        print("                the game will eventually turn cash negative - re-patch this save")
    if not info["cash_fields_agree"]:
        print("  WARNING: cash copies disagree (rest vs t2) - the file was edited inconsistently")
    print(f"  {'checksum OK' if ok else 'CHECKSUM BROKEN (game will not load this file)'}")
    return ok and info["loan_hash_ok"] and info["cash_fields_agree"]

def main():
    ap = argparse.ArgumentParser(
        description="RCT Classic park cash patcher (see the file header for the full workflow)")
    ap.add_argument("target", help="export folder (may contain several .sv6) or a single .sv6 file")
    ap.add_argument("--park", help="which park to patch when the folder holds several saves "
                                   "(case-insensitive part of the save name)")
    ap.add_argument("--cash", type=int, default=1_000_000, help="target cash in dollars (default 1000000)")
    ap.add_argument("--out", type=Path, default=Path("patched"), help="output folder (default ./patched)")
    ap.add_argument("--verify", action="store_true", help="inspect only, change nothing")
    args = ap.parse_args()

    sv6, src_dir = locate_sv6(Path(args.target), args.park)
    data = sv6.read_bytes()

    if args.verify:
        try:
            ok = verify(data)
        except ValueError as e:
            print(f"ERROR: {e}")
            sys.exit(1)
        sys.exit(0 if ok else 1)

    if args.cash < 0:
        raise SystemExit("ERROR: cash cannot be negative")
    if args.cash * 10 > 0x7FFFFFFF:
        raise SystemExit("ERROR: cash exceeds money32 limit ($214,748,364)")
    new_cash = args.cash * 10
    new_enc = encrypt_money(new_cash)

    try:
        chunks, preview = parse_sv6(data)
    except ValueError as e:
        raise SystemExit(f"ERROR: {sv6.name}: {e}")

    stored = struct.unpack_from("<I", data, len(data) - 4)[0]
    if (sum(data[:-4]) & 0xFFFFFFFF) != stored:
        print("WARNING: file checksum is already broken (edited before?) — patching anyway")
    if rebuild_sv6(chunks, preview) != data:
        print("WARNING: clean round-trip failed — continuing, but this file is unusual")
    info = read_cash(chunks)
    if not info["loan_hash_ok"]:
        print("NOTE: loan hash is stale; the patch will refresh it (this is the anti-cheat "
              "signature that otherwise turns cash negative)")
    print(f"patching {sv6.name}: park '{info['park_name']}'")
    print_info(info, prefix="  before:")

    init_off, _loan_off, gcash_off = find_cash(chunks)
    rest = dict((name, dec) for name, _e, _r, dec in chunks)["rest"]
    park_value = struct.unpack_from("<i", rest, init_off + OFF_PARK_VALUE)[0]
    new_company = (new_cash + park_value - info["loan"]) & 0xFFFFFFFF
    new_loan_hash = compute_loan_hash(new_cash, info["loan"], info["max_loan"])

    new_chunks = []
    for name, enc, raw, dec in chunks:
        if name == "rest":
            dec = bytearray(dec)
            struct.pack_into("<I", dec, init_off, new_cash)
            struct.pack_into("<I", dec, gcash_off, new_enc)
            struct.pack_into("<I", dec, init_off + OFF_COMPANY_VALUE, new_company)
            struct.pack_into("<I", dec, init_off + OFF_LOAN_HASH, new_loan_hash)
            dec = bytes(dec)
        elif name == "t2":
            dec = bytearray(dec)
            struct.pack_into("<I", dec, 0x12, new_cash)
            struct.pack_into("<I", dec, 0x16, new_enc)
            struct.pack_into("<I", dec, 0x22, new_company)
            dec = bytes(dec)
        new_chunks.append((name, enc, raw, dec))

    patched = rebuild_sv6(new_chunks, preview)
    check, _ = parse_sv6(patched)
    check_info = read_cash(check)
    assert check_info["cash"] == new_cash == check_info["meta_cash"]
    assert check_info["loan_hash_ok"], "loan hash was not refreshed"
    assert check_info["cash_fields_agree"], "cash copies disagree after patch"
    assert (check_info["company_value"] & 0xFFFFFFFF) == new_company
    assert (sum(patched[:-4]) & 0xFFFFFFFF) == struct.unpack_from("<I", patched, len(patched) - 4)[0]

    outdir = args.out.resolve() / sv6.stem
    n = 2
    while outdir.exists():
        outdir = args.out.resolve() / f"{sv6.stem}_{n}"
        n += 1
    outdir.mkdir(parents=True)
    (outdir / sv6.name).write_bytes(patched)
    for f in COMPANIONS:
        if (src_dir / f).exists():
            shutil.copy2(src_dir / f, outdir / f)

    print(f"  after:  cash=${new_cash / 10:,.2f}  company value=${check_info['company_value'] / 10:,.2f}")
    print(f"          loan ${info['loan'] / 10:,.2f} (unchanged), loan hash refreshed to 0x{new_loan_hash:08X}")
    print(f"\nWrote {outdir} - copy ALL files in it to the iPad (replace originals), then load the park.")

if __name__ == "__main__":
    main()
