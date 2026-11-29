# SPDX-License-Identifier: LGPL-2.1-or-later
# SolidWorks Import for FreeCAD - https://github.com/djbarrow/freecad_solidworks_plugin
# Written by Denis Joseph Barrow <barrow_dj@yahoo.com> with the help of Claude Code.
# If you find this project useful, please support it with a 10 euro tip
# via PayPal to barrow_dj@yahoo.com.

"""Disk cache of converted parts, so a file is only rebuilt once.

Entries are keyed by the file's contents, the conversion options (including
the configuration) and a fingerprint of the converter's own source, so editing
a part or updating the plugin never returns stale shapes. Runs inside FreeCAD's Python.

The cache lives in FreeCAD's cache folder (on Windows under the temp folder,
which the system may clean), or in the folder named by the SW2FC_CACHE
environment variable or the CacheDir setting under
BaseApp/Preferences/Mod/SolidWorksImport. It is kept under CACHE_MB megabytes
(SW2FC_CACHE_MB, setting CacheMB), dropping the least recently used entries.
An entry missing any of its files (partly cleaned up) is removed and rebuilt.
"""

import glob
import hashlib
import json
import os
import shutil
import tempfile

import FreeCAD
import Part

from .paths import long_path

# Default size limit. One assembly of ~190 parts takes about 600 MB, so a count
# of entries is a poor limit: the cache is shared by every import.
CACHE_MB = 2048

_PARAMS = "User parameter:BaseApp/Preferences/Mod/SolidWorksImport"

_code_hash = None


def _code_fingerprint():
    global _code_hash
    if _code_hash is None:
        h = hashlib.sha1()
        here = os.path.dirname(os.path.abspath(__file__))
        for f in sorted(glob.glob(os.path.join(here, "*.py"))):
            with open(f, "rb") as fh:
                h.update(fh.read())
        _code_hash = h.hexdigest()[:16]
    return _code_hash


def _setting(env, name, default):
    """Environment variable `env`, else FreeCAD setting `name`, else `default`."""
    val = os.environ.get(env)
    if val:
        return val
    try:
        p = FreeCAD.ParamGet(_PARAMS)
        val = p.GetString(name, "") if isinstance(default, str) else p.GetInt(name, 0)
    except Exception:
        val = None
    return val or default


def cache_dir():
    chosen = _setting("SW2FC_CACHE", "CacheDir", "")
    if chosen:
        return os.path.expanduser(chosen)
    try:
        base = FreeCAD.getUserCachePath()
    except Exception:
        base = os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "sw2fc")


def max_bytes():
    try:
        mb = int(_setting("SW2FC_CACHE_MB", "CacheMB", CACHE_MB))
    except ValueError:
        mb = CACHE_MB
    return max(1, mb) * 1024 * 1024


def _complete(d):
    """True if entry folder `d` has its meta.json and every body file it lists."""
    try:
        with open(os.path.join(d, "meta.json")) as fh:
            n = len(json.load(fh)["bodies"])
    except Exception:
        return False
    return all(os.path.isfile(os.path.join(d, "body%d.brp" % i)) for i in range(n))


def _key(path, options):
    h = hashlib.sha1()
    with open(long_path(path), "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    h.update(_code_fingerprint().encode())
    h.update(json.dumps(options, sort_keys=True).encode())
    return h.hexdigest()


def _labels(path, n):
    base = os.path.splitext(os.path.basename(path))[0]
    return [base] if n == 1 else ["%s_Body%d" % (base, i + 1) for i in range(n)]


def load(path, options):
    """(bodies, warnings, stats) from the cache, or None.
    bodies is a list of (label, shape, kind, appearance)."""
    try:
        d = os.path.join(cache_dir(), _key(path, options))
    except Exception:
        return None
    if not os.path.isdir(d):
        return None
    try:
        with open(os.path.join(d, "meta.json")) as fh:
            meta = json.load(fh)
        shapes = []
        for i in range(len(meta["bodies"])):
            s = Part.Shape()
            s.importBrep(os.path.join(d, "body%d.brp" % i))
            shapes.append(s)
        os.utime(d)                       # keep recently used entries when pruning
    except Exception:
        # partly deleted (e.g. by a temp-folder clean-up) or unreadable: drop
        # it, so the conversion that follows can store a good one
        shutil.rmtree(d, ignore_errors=True)
        return None
    labels = _labels(path, len(shapes))
    bodies = [(lbl, s, b["kind"], b["appearance"])
              for lbl, s, b in zip(labels, shapes, meta["bodies"])]
    return bodies, meta.get("warnings", []), meta.get("stats", {})


def store(path, options, bodies, warnings, stats):
    """Save a conversion. Failures are ignored: the cache is only a speed-up."""
    try:
        root = cache_dir()
        os.makedirs(root, exist_ok=True)
        final = os.path.join(root, _key(path, options))
        tmp = tempfile.mkdtemp(dir=root, prefix=".tmp")
        for i, (_, shape, _, _) in enumerate(bodies):
            shape.exportBrep(os.path.join(tmp, "body%d.brp" % i))
        meta = {"bodies": [{"kind": k, "appearance": a} for _, _, k, a in bodies],
                "warnings": list(warnings), "stats": dict(stats or {})}
        with open(os.path.join(tmp, "meta.json"), "w") as fh:
            json.dump(meta, fh)
        if os.path.isdir(final) and not _complete(final):
            shutil.rmtree(final, ignore_errors=True)     # a hollow or partial entry
        if os.path.isdir(final):
            shutil.rmtree(tmp, ignore_errors=True)       # another process stored it
        else:
            try:
                os.replace(tmp, final)
            except OSError:
                shutil.rmtree(tmp, ignore_errors=True)   # lost a race to another store
        _prune(root)
    except Exception as exc:
        FreeCAD.Console.PrintWarning("sw2fc: could not write cache: %s\n" % exc)


def _prune(root):
    import time
    for n in os.listdir(root):            # leftovers of an interrupted store()
        p = os.path.join(root, n)
        if n.startswith(".tmp") and time.time() - os.path.getmtime(p) > 3600:
            shutil.rmtree(p, ignore_errors=True)
    entries = []
    for n in os.listdir(root):
        p = os.path.join(root, n)
        if n.startswith(".") or not os.path.isdir(p):
            continue
        try:
            with os.scandir(p) as it:
                size = sum(e.stat().st_size for e in it if e.is_file())
            entries.append((os.path.getmtime(p), size, p))
        except OSError:
            continue
    total, limit = sum(s for _, s, _ in entries), max_bytes()
    for _, size, p in sorted(entries):    # least recently used first
        if total <= limit:
            break
        shutil.rmtree(p, ignore_errors=True)
        total -= size


def clear():
    shutil.rmtree(cache_dir(), ignore_errors=True)
