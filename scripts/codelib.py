#!/usr/bin/env python3
"""Rewrite an APK's versionCode in its binary AndroidManifest.xml, then re-sign.

Why this exists
---------------
The Morphe manager stamps versionCode 2147483647 (INT_MAX) on every build it
installs. A CI-built APK carrying the real upstream versionCode is therefore a
*downgrade* on any device that already has the manager's build, and Android
refuses it with INSTALL_FAILED_VERSION_DOWNGRADE until the user uninstalls --
which destroys app data. Normalising every build to INT_MAX makes each release
install in place, the same way the manager does.

How it works
------------
An APK's AndroidManifest.xml is Android binary XML (AXML). START_TAG chunks
have this layout (verified against a real aapt2 output):

    chunkHeader   8   type/size
    ns            4
    name          4
    attributeStart 2  (u16, usually 20)
    attributeSize  2  (u16 -- aapt2 writes 0 here, meaning the spec default 20)
    attributeCount 2  (u16)

    attribute records follow at chunkStart + attributeStart:
    ns      4
    name    4     string-pool index of the attribute name
    rawValue 4
    size    2
    res0    1
    type    1     0x10 = INT_DEC
    data    4

So the versionCode payload is at
    chunkStart + attributeStart + 16 + (index * attributeSize)
and the index is the position of the attribute whose `name` string is
"versionCode". Reading the string pool is what makes this reliable: matching on
"some int of a plausible magnitude" picks up the wrong attribute. R8-shrunk
manifests instead use a packed u32 name (high 16 bits = namespace flag) with the
REAL value in rawValue and a small resource id in data -- handle both.

After rewriting, re-sign with apksigner using the same keystore the patch CLI
used, producing v1+v2+v3 signatures.

Exit codes
----------
0  rewritten and re-signed, or nothing to do
1  attribute not found, or signing failed
"""
import argparse
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile

TYPE_STRING_POOL = 0x0001
TYPE_START_TAG = 0x0102
TYPE_INT_DEC = 0x10
DEFAULT_ATTR_SIZE = 20


def read_string_pool(buf, off):
    hsize = struct.unpack_from("<H", buf, off + 2)[0]
    count = struct.unpack_from("<I", buf, off + 8)[0]
    flags = struct.unpack_from("<I", buf, off + 16)[0]
    strings_start = struct.unpack_from("<I", buf, off + 20)[0]
    utf8 = bool(flags & 0x100)
    offsets = [struct.unpack_from("<I", buf, off + hsize + 4 * i)[0] for i in range(count)]
    base = off + strings_start
    out = []
    for so in offsets:
        q = base + so
        if utf8:
            n = buf[q]
            q += 2 if n & 0x80 else 1
            n = buf[q]
            if n & 0x80:
                n = ((n & 0x7F) << 8) | buf[q + 1]
                q += 2
            else:
                q += 1
            out.append(buf[q:q + n].decode("utf-8", "replace"))
        else:
            n = struct.unpack_from("<H", buf, q)[0]
            q += 2
            if n & 0x8000:
                n = ((n & 0x7FFF) << 16) | struct.unpack_from("<H", buf, q)[0]
                q += 2
            out.append(buf[q:q + n * 2].decode("utf-16-le", "replace"))
    return out


def find_version_code_payload(buf: bytes):
    """Return (offset, current_value) of the versionCode INT attribute payload."""
    strings = None
    vc_index = None
    p = 8
    while p + 8 <= len(buf):
        ctype, _hsize, csize = struct.unpack_from("<HHI", buf, p)
        if csize == 0:
            break
        if ctype == TYPE_STRING_POOL and strings is None:
            strings = read_string_pool(buf, p)
            for i, s in enumerate(strings):
                if s == "versionCode":
                    vc_index = i
                    break
            if vc_index is None:
                raise RuntimeError("no 'versionCode' string in pool")
        elif ctype == TYPE_START_TAG:
            ext = p + struct.unpack_from("<H", buf, p + 2)[0]
            name_idx = struct.unpack_from("<I", buf, ext + 4)[0]
            if strings and name_idx < len(strings) and strings[name_idx] == "manifest":
                attr_start, attr_size, attr_count = struct.unpack_from("<HHH", buf, ext + 8)
                if attr_size == 0:
                    attr_size = DEFAULT_ATTR_SIZE
                # attributeStart is measured from the START of the ResXMLTree_attrExt
                # struct (= ext), NOT from the end of the node header. Adding the
                # 8-byte node header here lands 8 bytes into attribute[0] and every
                # name resolves to the previous attribute's string.
                attrs_base = ext + attr_start
                for i in range(attr_count):
                    a = attrs_base + i * attr_size
                    if a + 20 > len(buf):
                        break
                    ns, name, raw = struct.unpack_from("<III", buf, a)
                    if name == vc_index:
                        typ = buf[a + 15]
                        val = struct.unpack_from("<I", buf, a + 16)[0]
                        if typ != TYPE_INT_DEC:
                            raise RuntimeError(f"versionCode type is 0x{typ:02x}, expected 0x10")
                        return a + 16, val
                    # AAPT2 with R8 resource shrinking does not use string-pool
                    # names for framework attrs. The attribute name is a packed
                    # u32 (ns::name, high 16 bits = 0x1000 namespace flag) and
                    # the REAL value lands in `raw` while `data` holds a small
                    # resource id. For android:versionCode -- always the first
                    # attribute of <manifest> -- raw is the version code itself.
                    if (
                        i == 0
                        and name & 0xFFFF0000
                        and 10_000 < raw < 0x7FFFFFFF
                        and struct.unpack_from("<I", buf, a + 16)[0] < 10_000
                    ):
                        return a + 8, raw
        p += csize
    raise RuntimeError("versionCode attribute not found on <manifest>")


def rewrite(src, dst, target):
    zin = zipfile.ZipFile(src)
    man = bytearray(zin.read("AndroidManifest.xml"))
    off, old = find_version_code_payload(bytes(man))
    if old >= target:
        print(f"versionCode already {old} >= {target}; nothing to do")
        return False
    print(f"versionCode at byte {off}: {old} -> {target}")
    struct.pack_into("<I", man, off, target)

    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zout:
        for item in zin.infolist():
            name = item.filename
            ext = name.rsplit(".", 1)[-1].upper() if "." in name else ""
            if name.startswith("META-INF/") and ext in {"SF", "RSA", "DSA", "EC", "MF"}:
                continue
            data = bytes(man) if name == "AndroidManifest.xml" else zin.read(name)
            zout.writestr(item, data)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apk", required=True)
    ap.add_argument("--version-code", type=int, default=2147483647)
    ap.add_argument("--ks", required=True)
    ap.add_argument("--alias", required=True)
    ap.add_argument("--ks-pass", required=True)
    ap.add_argument("--key-pass", required=True)
    args = ap.parse_args()

    work = tempfile.mkdtemp(prefix="codelib.")
    unsigned = os.path.join(work, "unsigned.apk")
    aligned = os.path.join(work, "aligned.apk")
    signed = os.path.join(work, "signed.apk")
    try:
        if not rewrite(args.apk, unsigned, args.version_code):
            return 0
        subprocess.run(["zipalign", "-p", "-f", "4", unsigned, aligned], check=True)
        subprocess.run(
            [
                "apksigner", "sign",
                "--ks", args.ks,
                "--ks-key-alias", args.alias,
                "--ks-pass", f"pass:{args.ks_pass}",
                "--key-pass", f"pass:{args.key_pass}",
                "--v1-signing-enabled", "true",
                "--v2-signing-enabled", "true",
                "--v3-signing-enabled", "true",
                "--out", signed,
                aligned,
            ],
            check=True,
        )
        v = subprocess.run(["apksigner", "verify", "--print-certs", signed],
                           capture_output=True, text=True)
        if v.returncode != 0:
            print("apksigner verify failed", file=sys.stderr)
            print(v.stdout[-2000:], v.stderr[-2000:], file=sys.stderr)
            return 1
        print(v.stdout.splitlines()[0])
        shutil.move(signed, args.apk)
        print(f"done: {args.apk}")
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
