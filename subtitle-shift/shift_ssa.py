'''Shift (delay or advance) every subtitle entry in an SSA file by a number of milliseconds.

A positive value delays the subtitles, a negative value advances them.

Usage:
    python shift_ssa.py input.ssa 500
    python shift_ssa.py input.ssa -1500 -o output.ssa
    python shift_ssa.py input.ssa 250 -i

Files are read as UTF-8 (with or without BOM), falling back to GB18030,
and are written back with the same encoding and line endings.
'''
import argparse
import re
import sys
from pathlib import Path

TIME_TOKEN = re.compile(r"(\d+):(\d{1,2}):(\d{1,2})([.,])(\d{1,3})")
EVENT_PREFIX = re.compile(r"^\s*(?:Dialogue|Comment)\s*:", re.IGNORECASE)


def shift_token(match, offset_ms):
    hours, minutes, seconds, sep, frac = match.groups()
    scale = 10 ** len(frac)
    total = (
        (int(hours) * 3600 + int(minutes) * 60 + int(seconds)) * 1000
        + int(frac) * 1000 // scale
        + offset_ms
    )
    clamped = total < 0
    if clamped:
        total = 0
    units = (total * scale + 500) // 1000
    whole, frac_units = divmod(units, scale)
    hh, rest = divmod(whole, 3600)
    mm, ss = divmod(rest, 60)
    text = f"{hh}:{mm:02d}:{ss:02d}{sep}{frac_units:0{len(frac)}d}"
    return text, clamped


def shift_line(line, offset_ms):
    state = {"count": 0, "clamped": 0}

    def replace(match):
        state["count"] += 1
        text, clamped = shift_token(match, offset_ms)
        if clamped:
            state["clamped"] += 1
        return text

    if not EVENT_PREFIX.match(line):
        return line, 0, 0
    return TIME_TOKEN.sub(replace, line, count=2), state["count"], state["clamped"]


def read_text(path):
    data = path.read_bytes()
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    raise SystemExit(f"{path}: cannot decode as utf-8 or gb18030")


def shift_file(path, offset_ms, output=None, in_place=False):
    text, encoding = read_text(path)
    lines = []
    entries = 0
    clamped = 0
    for line in text.splitlines(keepends=True):
        new_line, count, was_clamped = shift_line(line, offset_ms)
        lines.append(new_line)
        entries += 1 if count else 0
        clamped += was_clamped

    data = "".join(lines).encode(encoding)
    if in_place:
        path.with_suffix(path.suffix + ".bak").write_bytes(path.read_bytes())
        target = path
    else:
        target = output or path.with_name(f"{path.stem}.shifted{path.suffix}")
    target.write_bytes(data)

    print(f"{path} -> {target}: shifted {entries} entries by {offset_ms:+d} ms")
    if clamped:
        print(f"warning: {clamped} timestamp(s) clamped to 0:00:00", file=sys.stderr)
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Delay or advance all entries in an SSA subtitle file."
    )
    parser.add_argument("file", type=Path, help="SSA file to shift")
    parser.add_argument(
        "milliseconds",
        type=int,
        help="shift amount in milliseconds; positive delays, negative advances",
    )
    parser.add_argument("-o", "--output", type=Path, help="write result to this file")
    parser.add_argument(
        "-i",
        "--in-place",
        action="store_true",
        help="overwrite the input file, keeping a .bak backup",
    )
    args = parser.parse_args(argv)

    if args.in_place and args.output:
        parser.error("use either --in-place or --output, not both")
    if not args.file.is_file():
        parser.error(f"{args.file}: not a file")

    shift_file(args.file, args.milliseconds, args.output, args.in_place)


if __name__ == "__main__":
    main()
