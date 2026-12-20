#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Merge local, trusted 4830 build outputs. Creates an UNSIGNED manifest.

The base supplies the branch, date, priority and all non-ER-X records.
Keep each input manifest beside its binaries. Requires fwtool and unsquashfs.
Input signatures are discarded, not verified. Sign the result separately.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess as sp
import tarfile
import tempfile
import zlib

OLD = {"ubiquiti-edgerouter-x": "ubnt-erx", "ubiquiti-edgerouter-x-sfp": "ubnt-erx-sfp"}
BRIDGE = set(OLD) | set(OLD.values())
TARGET = {name + "-ka" for name in OLD}
SLOT = 3 * 1024 * 1024


def require(value, message):
    if not value:
        raise ValueError(message)


def parse(path):
    body = path.read_text(encoding="utf-8").splitlines()
    if "---" in body:
        body = body[:body.index("---")]
    header, rest, rows = {}, [], {}
    for line in body:
        tokens = line.split()
        if not tokens:
            rest.append(line)
            continue
        model = tokens[0]
        if "=" in model:
            name, value = line.split("=", 1)
            require(name in ("BRANCH", "DATE", "PRIORITY") and name not in header and value,
                    f"{path}: invalid or repeated header {line}")
            header[name] = value
        elif model.startswith(("ubiquiti-edgerouter-x", "ubnt-erx")):
            require(model in BRIDGE | TARGET and model not in rows and len(tokens) == 5,
                    f"{path}: unexpected or repeated model {model}")
            rows[model] = tokens[1:]
            continue
        else:
            require(len(tokens) == 5, f"{path}: malformed model row {model}")
        rest.append(line)
    require(set(header) == {"BRANCH", "DATE", "PRIORITY"}
            and re.fullmatch(r"[a-zA-Z0-9_]+", header["BRANCH"])
            and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", header["PRIORITY"]),
            f"{path}: missing or invalid headers")
    return header["BRANCH"], rest, rows


def check_root(data, release, ka):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "root"
        root.write_bytes(data)
        version = sp.check_output(["unsquashfs", "-cat", root, "lib/gluon/release"])
        require(version.decode().strip() == release, f"{release}: wrong embedded release")
        paths = set(sp.check_output(["unsquashfs", "-no-progress", "-ls", root],
                                    text=True).splitlines())
    for name in ["lib/gluon/erx-upgrade", "lib/gluon/setup-mode/rc.d/S21erx-migration"]:
        require("squashfs-root/" + name not in paths, f"{release}: obsolete migration in rootfs")
    for name in ["usr/sbin/erx-migrate-run", "usr/lib/micron.d/erx-migrate",
                 "lib/gluon/erx-migrate/stage2.sh", "lib/gluon/erx-migrate/download.sh",
                 "lib/gluon/erx-migrate/config.sh", "lib/gluon/erx-migrate/layout.sh"]:
        require(("squashfs-root/" + name in paths) == (not ka),
                f"{release}: wrong package set ({name})")


def check_image(folder, model, fields, ka):
    release, digest, size, filename = fields
    series = r"2\.1\." if ka else r"1\.9\."
    require(re.fullmatch(series + r"[0-9][0-9A-Za-z.~_+-]*", release)
            and filename == f"gluon-4830-{release}-{model}-sysupgrade.bin",
            f"{model}: wrong release or filename")
    image = folder / filename
    length = image.stat().st_size
    require(str(length) == size and SLOT < length <= 16 * 1024 * 1024
            and hashlib.sha256(image.read_bytes()).hexdigest() == digest,
            f"{image}: wrong size or digest")
    profile = "ubnt_edgerouter-x" + ("-sfp" if "-sfp" in model else "")
    meta = json.loads(sp.check_output(["fwtool", "-q", "-i", "-", image]))
    devices = meta.get("new_supported_devices" if ka else "supported_devices", [])
    require(meta["version"]["board"] == profile and meta["version"]["target"] == "ramips/mt7621"
            and profile.replace("_", ",") in devices
            and meta["compat_version"] == ("2.0" if ka else "1.0")
            and (meta.get("gluon_erx_layout") == "4830-ka-v1" if ka else "gluon_erx_layout" not in meta),
            f"{image}: incompatible firmware metadata")
    with tarfile.open(image, "r:") as archive:
        def entry(name):
            found = [m for m in archive if m.name == f"sysupgrade-{profile}/{name}"]
            require(len(found) == 1 and found[0].isfile() and 0 < found[0].size <= length,
                    f"{image}: bad tar member {name}")
            return archive.extractfile(found[0]).read()
        require(entry("CONTROL").strip() == ("BOARD=" + profile).encode(), f"{image}: wrong CONTROL")
        kernel = entry("kernel")
        require((SLOT < len(kernel) <= 2 * SLOT if ka else 64 < len(kernel) <= SLOT)
                and kernel[:4] == bytes.fromhex("27051956")
                and int.from_bytes(kernel[12:16], "big") == len(kernel) - 64
                and zlib.crc32(kernel[64:]) == int.from_bytes(kernel[24:28], "big")
                and zlib.crc32(kernel[:4] + bytes(4) + kernel[8:64]) == int.from_bytes(kernel[4:8], "big"),
                f"{image}: invalid uImage size or CRC")
        check_root(entry("root"), release, ka)
    print("OK", image)


def merge(args):
    branch, lines, _ = parse(args.base)
    for path, ka in ((args.bridge, False), (args.ka, True)):
        other, _, rows = parse(path)
        require(branch == other, f"{path}: branch differs from {branch}")
        require(set(rows) == (TARGET if ka else BRIDGE), f"{path}: wrong set of ER-X models")
        require(len({fields[0] for fields in rows.values()}) == 1, f"{path}: different releases")
        for model, alias in OLD.items():
            if ka:
                model += "-ka"
            else:
                require(rows[model] == rows[alias], f"{path}: alias {alias} differs from {model}")
            check_image(path.parent, model, rows[model], ka)
        lines.extend(" ".join([m] + row) for m, row in sorted(rows.items()))
    data = ("\n".join(lines) + "\n").encode()
    require(len(data) + 4 + 32 * 129 <= 524288, "manifest would exceed bridge limit")
    with args.output.open("xb") as new:
        new.write(data)
    print(f"UNSIGNED {args.output} ({branch}). Review, then use contrib/sign.sh.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("base", "bridge", "ka", "output"):
        parser.add_argument("--" + option, type=Path, required=True)
    try:
        merge(parser.parse_args())
    except (ValueError, KeyError, TypeError, OSError, tarfile.TarError, sp.CalledProcessError) as exc:
        parser.error(str(exc))
