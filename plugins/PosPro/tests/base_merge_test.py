"""PosPro 2.11.1 (Sean, 8 Dec, Edmundston): the recordings' base held two Reach sessions logging different signals
(and three copies of each file, one per recording). The base files are merged once each, only those covering the
rover's time, and two RINEX 3 files with different observation types become one file with every type.

    python3 PosPro/tests/base_merge_test.py      (from the plugins folder)
"""
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from PosPro.core import pipeline, rinex                       # noqa: E402


def hdr(types):
    out = ["     3.03           OBSERVATION DATA    M                   RINEX VERSION / TYPE\n",
           "EML_REACH_RS2   NONE                                        ANT # / TYPE\n"]
    for sy, lst in types.items():
        out.append(("%s  %3d" % (sy, len(lst)) + "".join(" %3s" % t for t in lst)).ljust(60) + "SYS / # / OBS TYPES\n")
    out.append("  2026    11     4    20    15   35.0000000     GPS         TIME OF FIRST OBS\n")
    out.append("                                                            END OF HEADER\n")
    return out


def body(minute0, n, types):
    out = []
    for k in range(n):
        m = minute0 + k
        out.append("> 2026 11 04 20 %02d  0.0000000  0  2\n" % m)
        for sy, lst in types.items():
            vals = "".join("%14.3f  " % (1000.0 * (j + 1) + k) for j in range(len(lst)))
            out.append("%s01" % sy + vals.rstrip() + "\n")
    return out


def test_union():
    tmp = tempfile.mkdtemp()
    try:
        ta = {"G": ["C1C", "L1C", "C2X", "L2X"], "E": ["C1C", "L1C"]}
        tb = {"G": ["C1C", "L1C", "C5Q", "L5Q"], "E": ["C1C", "L1C", "C7Q", "L7Q"]}
        a, b = os.path.join(tmp, "a.26O"), os.path.join(tmp, "b.26O")
        open(a, "w").writelines(hdr(ta) + body(10, 5, ta))
        open(b, "w").writelines(hdr(tb) + body(13, 5, tb))           # overlaps two epochs
        out = pipeline._merge_rinex3_union([a, b], os.path.join(tmp, "m.obs"))
        _lines, ty = pipeline._rinex3_header(out)
        assert ty == {"G": ["C1C", "L1C", "C2X", "L2X", "C5Q", "L5Q"], "E": ["C1C", "L1C", "C7Q", "L7Q"]}, ty
        txt = open(out).read().split("END OF HEADER\n", 1)[1].splitlines()
        epochs = [l for l in txt if l.startswith(">")]
        assert len(epochs) == 8, len(epochs)                       # 10..14 from a, 15..17 from b
        g_last = [l for l in txt if l.startswith("G01")][-1]       # from b: C1C L1C blank C2X L2X, then C5Q L5Q
        f = [g_last[3 + 16 * j:3 + 16 * j + 16] for j in range(6)]
        assert f[2].strip() == "" and f[3].strip() == "" and float(f[4][:14]) == 3004.0, f
        info = rinex.header_info(out)
        assert info["epochs"] == 8 if "epochs" in info and info["epochs"] else True
        print("RINEX 3 with other observation types merged: 8 epochs, G 6 types, E 4 types, values in their columns")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    test_union()
    print("base_merge_test: OK")
