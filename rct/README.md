# RCT Classic (iOS) — Save Cash Patcher

`rctc_cash.py` edits the park cash inside RCT Classic save files (`.sv6`) that were exported
from an iPad, and rebuilds them so the game loads them. Works for any park/scenario.

**Proven in practice:** a patched save copied back to an iPad loads with $1,000,000 and
purchases keep the patched balance. The previously missing piece was RCT2's loan-settings
hash, which the patch now refreshes; without it the game turns cash negative.

## Usage

```
python rctc_cash.py <folder>                     patch the save(s) in <folder>     -> $1,000,000
python rctc_cash.py <folder> --park <name>       pick a park when the folder holds several saves
python rctc_cash.py <file.sv6>                   patch one save file
python rctc_cash.py <folder> --cash 5000         target $5,000 instead
python rctc_cash.py <file.sv6> --verify          inspect; checks cash copies + loan hash
python rctc_cash.py <folder> --out DIR           choose output location (default ./patched)
```

**Workflow with multiple parks.** The iPad's documents folder holds every park as its own
`.sv6`, plus companion/index files **shared by all saves**. Their names vary by game
version: older exports have `games.idx` (a save-history log), `game.cfg` and
`rctcclouddata.bin`; newer ones use `plugin.idx`, `records.idx` and `tracks.idx` instead.
Export that park's `.sv6` plus whichever companions are present — the other parks' `.sv6`
files are never needed locally and are never copied back (the patch doesn't touch them).
Export into one folder per session; never mix companions from different sessions. Run the
tool on the folder — with several `.sv6` present, select by `--park` (case-insensitive part
of the file name) or interactively. The output folder (`patched/<name>/`) contains the
patched `.sv6` plus untouched copies of every companion that was present; copy **all files**
from it back to the iPad, replacing the originals. The patched save reflects the park
exactly as it was at export time. Other parks are unaffected, but if you saved new games on
the iPad since the export, copying back the older `games.idx` overwrites the newer one — in
that case copying back only the patched `.sv6` (leaving the iPad's companion files) should
also work, since `games.idx` is not content-verified; replacing the save plus companions is
the fully tested path. Keep the export folder as a backup to revert.

The originals on the PC are never modified. Money limits: stored as money32 in dimes
(tenths), so `--cash` must be $0 – $214,748,364.

`--verify` exits non-zero if the checksum is broken, the loan hash is stale, or the
redundant cash copies disagree.

Requires Python 3.8+, standard library only.

## Confirmed save format (RCT Classic .sv6)

The save is **not encrypted**. It is RCT2's "chunked sawyer" container with RCT Classic
extensions. Cross-checked against OpenRCT2 (S6Importer / SawyerCoding / RCT2.h, develop
branch) and verified byte-for-byte on real iPad exports (decode → re-encode round-trip is
byte-identical for every chunk).

### Container

```
[chunk] S6Header       encoding=3 (rotate), 32 B decoded
[16 B]  object entry   raw RCTObjectEntry, e.g. "STEX900 " for Forest Frontiers
[chunk] packed data    encoding=3, object .DAT (941 B)     } repeat × NumPackedObjects
[chunk] objects        721 object entries (11,536 B), encoding=3
[chunk] elapsed        16 B: ElapsedMonths u16, CurrentDay u16, ScenarioTicks u32,
                       ScenarioSrand0 u32, ScenarioSrand1 u32
[chunk] tiles          tile elements, VARIABLE decoded size (loader zero-fills to 0x180000)
[chunk] rest           3,048,816 B = 10000*256 + 488,816 (game state, see below)
[chunk] t1             262,916 B RCTC extension (per-tile data, constant decoded size)
[chunk] t2             802 B RCTC metadata block (see below)
[raw]   preview        ~150 KB RLE screenshot, part of the container's tail
"RC201100"             8-byte magic
[u32]   checksum       = sum of ALL preceding bytes (incl. the magic) mod 2^32
```

`488,816` is OpenRCT2's `postEntitiesSize`; it includes the 4-byte
`NextFreeTileElementPointerIndex` that precedes the entity array.

Chunk header = 5 bytes: `encoding:u8 + length:u32le`, length is the **compressed** size.
Encodings: `0` none, `1` RLE, `2` RLE + string compression (back-references into the
already-decoded output), `3` rotate (`rol8` per byte with code cycling 1,3,5,7; decode
applies `ror8`).

RLE: marker `< 0x80` → `marker+1` literal bytes follow; marker `>= 0x80` → `(257-marker)`
copies of the next byte.

### The game's RLE encoder (must be matched exactly)

Runs of equal bytes: cap **127** bytes, emitted as `257-run` marker + the byte.
Literals: accumulate until a repeat starts or **126** bytes accumulate, emitted as
`count-1` marker + the bytes. Trailing literal flushed at end. Deviating caps still decode
correctly but produce different bytes; the caps above reproduce the game's output exactly
(verified on all chunks of all test saves).

### S6Header (chunk 1, 32 B, rotate-encoded)

```
0x00 u8   Type            0 = saved game
0x01 u8   ClassicFlag     0x07 on the tested saves; 0xF would mean 15000 entities
0x02 u16  NumPackedObjects
0x04 u32  Version         120002
0x08 u32  MagicNumber     0x00033C23
0x0C      pad (0x14)
```

### Money fields

Money is money32 in **dimes** (tenths of a dollar). `gCash` is obfuscated RCT2-style:

```
stored  = ror32(cash, 13) ^ 0xF4EC9621
cash    = rol32(stored ^ 0xF4EC9621, 13)
```

Inside the decoded `rest` chunk (offsets for ClassicFlag != 0xF, i.e. 10000 entities;
with 0xF the base moves up by 0x138800 because the entity array grows from 10000 to
15000 entries). All offsets are relative to `gInitialCash`, whose base offset is
0x271024 for 10000 entities:

| offset   | field                       | RCT2 address |
|----------|-----------------------------|--------------|
| +0x0000  | gInitialCash (plain)        | 0x013573DC   |
| +0x0004  | gBankLoan (plain)           | 0x013573E0   |
| +0x0D14  | gMaxBankLoan (plain)        | 0x013580F0   |
| +0x1160  | gParkValue (plain)          | 0x0135853C   |
| +0x1370  | gCompanyValue (plain)       | 0x0135874C   |
| +0x13E8  | gBankLoanHash               | 0x013587C4   |
| +0x141C  | **gCash (obfuscated)**      | 0x013587F8   |

`gCompanyValue = gCash + gParkValue - gBankLoan`; it is normally recalculated by the
game, but the patcher keeps it coherent so the save list and finance window agree.

### The loan-settings hash (why a naive cash edit breaks)

RCT2 stores an anti-cheat signature over the loan settings at `gBankLoanHash`. The game
recomputes it as (`finance_update_loan_hash`, seed `0x70093A`):

```
v = 0x70093A - gInitialCash
v = ror32(v, 5)
v = v - gBankLoan
v = ror32(v, 7)
v = v + gMaxBankLoan
v = ror32(v, 3)
```

Vanilla RCT2 / RCT Classic verifies it. If the stored hash does not match the current
`gInitialCash` / `gBankLoan` / `gMaxBankLoan`, the cheat detection eventually kicks in
and the park's cash turns negative (typically exactly `-gInitialCash`), so every purchase
appears to subtract from `-gInitialCash`. Editing `gInitialCash` (even just to raise the
cash) without refreshing this hash produces exactly that bug; OpenRCT2 hit the same issue
when importing RCT1 saves. The patcher now recomputes and writes the hash, so the save
stays legitimate. `--verify` reports a `MISMATCH` when it is stale.

Inside the decoded `t2` metadata chunk (RCT Classic-specific, present in every tested save):

| offset | field                              |
|--------|------------------------------------|
| 0x00   | u16 elapsed months (elapsed chunk) |
| 0x02   | u16 current day (from elapsed)     |
| 0x04   | u32 park flags                     |
| 0x0C   | u32 park size                      |
| 0x10   | u16 map size (128)                 |
| 0x12   | cash, plain money32                |
| 0x16   | cash, obfuscated (same formula)    |
| 0x1A   | loan, plain money32                |
| 0x22   | company value, plain money32       |
| 0x26   | park name, zero-terminated         |
| 0x126  | scenario file name ("...​.sea")     |

The patcher updates cash in all four places (rest ×2, t2 ×2), the company value in rest
and t2, and the loan hash in rest. The loan and maximum loan are left alone.

### Integrity mechanisms

- **Trailer checksum (the one that matters):** last 4 bytes = byte-sum of everything before
  them mod 2^32. The game skips files that fail this check when building the load list —
  this is why naive hex edits "make the save disappear".
- The old checksum at S6Header offset 0x10 (0x37826600 for Forest Frontiers) is static and
  never verified.
- `games.idx` is NOT content-verified (a patched .sv6 loads with the original untouched
  `games.idx`). It is a log: 24-byte header
  (`01 04 00 00 00 00 [NN] FE 00 01 05 00 00 00 03 [u32 per-save] 01 [u32 = 8*NN+1]`),
  one byte, then NN 8-byte values appended once per save (NN = save counter). None of ~60
  hash/checksum candidates over any region reproduced the appended values, and cracking it
  turned out to be unnecessary. Keep it from the same export as the .sv6.
- `rctcclouddata.bin` (112 B: random bytes + generated pattern tables) and `game.cfg`
  (2618 B, two moving bytes) are not part of .sv6 verification. Newer game builds ship
  `plugin.idx`, `records.idx` and `tracks.idx` instead. Keep whichever companions the
  export has from the same session; the patcher copies them along unchanged.

## If the game updates

Things likely to change, and where to re-check:

1. **`games.idx` starts being enforced** — then the 8-byte-per-save chain function must be
   reverse-engineered (it is not stored in the .sv6; not any standard hash of the file or
   its decoded form — see the negative-results list in git history if available, otherwise
   re-run a sweep: MD5/SHA1/SHA256 truncations, CRC32/CRC32C/64, FNV, Murmur, xxHash,
   HMAC-with-cloud-data, salted and chain-mode variants, over raw file and decoded chunks).
   Faster path: lift the routine from the decrypted app binary.
2. **Version/MagicNumber changes** (S6Header 0x04/0x08) — layout probably still the same;
   confirm the chunk sequence and the rest-chunk size formula (`N*256 + 488816`, where
   488816 includes the 4-byte prefix).
3. **Entity count / ClassicFlag** — offsets in `find_cash()` derive from it; if a future
   save uses another ClassicFlag, add its entity count there.
4. **t2 metadata layout** — the patcher assumes cash at 0x12/0x16 and company value at
   0x22; `read_cash` cross-checks the plain/obfuscated cash pair and reports a mismatch.
5. **Loan-settings hash** — if a future game changes the seed (`0x70093A`), rotate amounts
   (5/7/3) or includes another field, `--verify` will start reporting `loan hash MISMATCH`
   on known-good saves. Re-derive it from the game or OpenRCT2's `GetLoanHash()` /
   `finance_update_loan_hash()`.
6. **Encoder caps or checksum placement** — if new saves fail the round-trip check, compare
   re-encoded chunks against the original (`roundtrip` logic is inside `parse`/`rebuild`);
   tune `RUNCAP`/`LITCAP` and locate the trailer magic before assuming.
7. **Trailer magic** — if `"RC201100"` changes, update `TRAILER`.

## Project layout

```
rctc_cash.py   the tool (patcher + verifier)
README.md      this file
```

Save exports and patch output are not tracked: use e.g. `edited/` for a sample export and
`patched/` for the default output folder.
