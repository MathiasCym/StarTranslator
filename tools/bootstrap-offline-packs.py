"""Prepare the two pinned bilingual assets for the portable installer."""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from backend.offline_packs import DEFAULTS, fetch, name, unpack

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--archives',type=Path,help='Use previously downloaded official archives from this directory')
args=parser.parse_args()
root=ROOT/'vendor/offline-translation'
for (src,dst),checksum in DEFAULTS.items():
    if args.archives:
        unpack(args.archives/(name(src,dst)+'.argosmodel'),root,src,dst,checksum)
    else:
        fetch(root,src,dst,checksum)
    print('Prepared default offline pack: '+name(src,dst))
