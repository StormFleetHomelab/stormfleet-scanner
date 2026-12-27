#!/usr/bin/env python3
"""Additions-only merge for DSDPlus.groups against a RadioReference CSV.

Reads the master .groups file and rr_talkgroups.csv (columns: dec,mode,alpha,
description). Every existing master line is preserved byte-for-byte. For each
RadioReference talkgroup whose DEC id is not already present among the
master's P25 lines for your system, one line is appended (ascending id order):

    P25, <SYS_ID>, <id>, 50, Normal, 0, 0000/00/00 0:00, "<alias>"

Set SYS_ID below to your system's WACN.SysID exactly as it appears in your
DSDPlus.groups (for example BEE00.29A), or pass --sys-id.

Alias = Description, falling back to Alpha Tag. If the RR mode marks the
group encrypted (E or TE) and the alias lacks it, " (Encrypted)" is appended.

Prints "ADDED <n>" followed by one "<id>\t<alias>" line per addition.
Writes the merged file to --out. Never renames or deletes anything.
"""
import argparse, csv, sys

SYS_ID = 'BEE00.0000'  # your P25 WACN.SysID; override with --sys-id

def parse_groups_ids(path):
    ids = set()
    with open(path, 'rb') as f:
        for raw in f:
            line = raw.decode('utf-8', 'replace').strip()
            if not line or line.startswith(';'):
                continue
            parts = [p.strip() for p in line.split(',')]
            if len(parts) >= 3 and parts[0] == 'P25' and parts[1] == SYS_ID:
                try:
                    ids.add(int(parts[2]))
                except ValueError:
                    pass
    return ids

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--master', required=True)
    ap.add_argument('--rr', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--sys-id', default=None,
                    help='P25 WACN.SysID (default: SYS_ID constant)')
    args = ap.parse_args()
    global SYS_ID
    if args.sys_id:
        SYS_ID = args.sys_id

    have = parse_groups_ids(args.master)
    new = []
    seen = set()
    with open(args.rr, newline='', encoding='utf-8') as f:
        for row in csv.DictReader(f):
            try:
                dec = int(row['dec'])
            except (TypeError, ValueError):
                continue
            if dec in have or dec in seen:
                continue
            seen.add(dec)
            alias = (row.get('description') or '').strip() or (row.get('alpha') or '').strip()
            if not alias:
                continue
            mode = (row.get('mode') or '').strip().upper()
            if 'E' in mode and '(Encrypted)' not in alias:
                alias += ' (Encrypted)'
            alias = alias.replace('"', "'")
            new.append((dec, alias))
    new.sort()

    with open(args.master, 'rb') as f:
        data = f.read()
    if new:
        if not data.endswith(b'\n'):
            data += b'\r\n'
        lines = ''.join(
            'P25, %s, %d, 50, Normal, 0, 0000/00/00 0:00, "%s"\r\n' % (SYS_ID, d, a)
            for d, a in new)
        data += lines.encode('utf-8')
    with open(args.out, 'wb') as f:
        f.write(data)

    print('ADDED %d' % len(new))
    for d, a in new:
        print('%d\t%s' % (d, a))

if __name__ == '__main__':
    sys.exit(main())
