"""GPU use per container.

Docker's own statistics leave the GPU out, so it is read from inside the container that has
one (no extra rights or settings for Stowaway itself):

  Intel, AMD   the kernel counts how long each program kept each part of the GPU busy, in
               /proc/<pid>/fdinfo/<fd> ("drm-engine-video: 123456 ns"). Two readings give a
               percentage, the same way CPU use is worked out. Needs Linux 5.19 or newer.
  NVIDIA       `nvidia-smi`, which the NVIDIA runtime puts in every container it serves. It
               reports the whole card, so with several containers on it the figure can be a
               shared one.

Which containers have a GPU follows from how they were created (types_of).
"""
import asyncio
import logging
import re
import time
from pathlib import Path
from xml.etree import ElementTree

log = logging.getLogger("stowaway")

LABELS = {"intel": "Intel", "nvidia": "NVIDIA", "amd": "AMD", "other": ""}
VENDORS = {"0x8086": "intel", "0x10de": "nvidia", "0x1002": "amd"}
DRIVERS = {"i915": "intel", "xe": "intel", "amdgpu": "amd", "radeon": "amd", "nouveau": "nvidia", "nvidia-drm": "nvidia"}
# What the parts of a GPU are called by the various drivers, in plain words.
ENGINES = {"render": "3D", "rcs": "3D", "gfx": "3D", "video": "video", "vcs": "video", "dec": "video", "enc": "video",
           "enc_1": "video", "jpeg": "video", "vpe": "video", "video-enhance": "video", "vecs": "video",
           "compute": "compute", "ccs": "compute", "copy": "copy", "bcs": "copy", "dma": "copy"}
SYS = Path("/sys")
RETRY = 600           # a container whose GPU use can't be read is asked again after this long

READ_DRM = "cat /proc/uptime; grep -Hs '^drm-' /proc/[0-9]*/fdinfo/*; exit 0"


# ---- which containers have one ----
def _node_type(dev: Path) -> str | None:
    """Maker of the GPU behind a /sys device directory."""
    try:
        driver = (dev / "driver").resolve().name
        if driver == "nvidia":
            return None                  # NVIDIA's own driver doesn't work through /dev/dri alone
        return VENDORS.get((dev / "vendor").read_text().strip(), "other")
    except OSError:
        return DRIVERS.get(driver, "other") if (dev / "driver").exists() else None


def _dri_types(path: str) -> set:
    """GPU makers reachable through /dev/dri, or one device in it."""
    name = path.rstrip("/").rsplit("/", 1)[-1]
    pci = re.search(r"pci-([0-9a-fA-F:.]+)-(?:render|card)", name)
    if pci:
        found = {_node_type(SYS / "bus/pci/devices" / pci.group(1))}
    elif re.fullmatch(r"(renderD|card)\d+", name):
        found = {_node_type(SYS / "class/drm" / name / "device")}
    else:
        found = {_node_type(p / "device") for p in (SYS / "class/drm").glob("renderD*")}
    return found - {None}


def types_of(attrs: dict) -> list[str]:
    """Makers of the GPUs a container was given, from its `docker inspect` output."""
    host = attrs.get("HostConfig") or {}
    found, dri = set(), False
    paths = [d.get("PathOnHost") or "" for d in host.get("Devices") or []]
    paths += [b.split(":")[0] for b in host.get("Binds") or []]
    paths += [m.get("Source") or "" for m in host.get("Mounts") or []]
    for p in paths:
        if p.startswith("/dev/dri"):
            dri = True
            found |= _dri_types(p)
        elif p.startswith("/dev/nvidia"):
            found.add("nvidia")
        elif p == "/dev/kfd":
            found.add("amd")
    for r in host.get("DeviceRequests") or []:
        ids = " ".join(r.get("DeviceIDs") or [])
        if r.get("Driver") == "cdi":
            found |= {t for t in ("nvidia", "intel", "amd") if f"{t}.com/" in ids}
        elif r.get("Driver") == "nvidia" or any("gpu" in (c or []) for c in r.get("Capabilities") or []):
            found.add("amd" if r.get("Driver") == "amd" else "nvidia")
    if host.get("Runtime") == "nvidia":
        env = dict(e.split("=", 1) for e in (attrs.get("Config") or {}).get("Env") or [] if "=" in e)
        if env.get("NVIDIA_VISIBLE_DEVICES", "") not in ("", "void", "none"):
            found.add("nvidia")
    if dri and not found:
        found.add("other")               # there's a GPU, but the system doesn't say whose
    return [t for t in LABELS if t in found]


# ---- Intel and AMD ----
def parse_drm(text: str):
    """(uptime in seconds, {(gpu, client): {"type", "busy": {engine: ns}, "cycles": {engine: (used, total)},
    "capacity": {engine: n}}}) from READ_DRM's output."""
    files, up = {}, None
    for line in text.replace("\r", "").splitlines():
        if up is None:
            m = re.match(r"(\d+\.\d+) \d", line)
            up = float(m.group(1)) if m else None
            continue
        m = re.match(r"(/proc/\d+/fdinfo/\d+):(drm-[\w-]+):\s*(.*)", line)
        if m:
            files.setdefault(m.group(1), {})[m.group(2)] = m.group(3).strip()
    clients = {}
    for f in files.values():
        key = (f.get("drm-pdev", ""), f.get("drm-client-id"))
        if key[1] is None or key in clients:       # the same client can be open several times
            continue
        c = {"type": DRIVERS.get(f.get("drm-driver", ""), "other"), "busy": {}, "cycles": {}, "capacity": {}}
        for k, v in f.items():
            n = re.match(r"\d+", v)
            if not n:
                continue
            n = int(n.group())
            if k.startswith("drm-engine-capacity-"):
                c["capacity"][k[20:]] = n
            elif k.startswith("drm-engine-"):
                c["busy"][k[11:]] = n
            elif k.startswith("drm-cycles-"):
                total = re.match(r"\d+", f.get("drm-total-cycles-" + k[11:], ""))
                if total:
                    c["cycles"][k[11:]] = (n, int(total.group()))
        clients[key] = c
    return up, clients


def drm_use(prev, cur) -> dict:
    """{type: (percent, part)} between two parse_drm results. A GPU has several parts that
    work side by side (3D, video...), so its figure is that of the busiest one."""
    (t0, before), (t1, now) = prev, cur
    span = (t1 or 0) - (t0 or 0)
    if span <= 0:
        return {}
    load = {}                 # (type, gpu, engine) -> fraction busy
    for key, c in now.items():
        old = before.get(key) or {"busy": {}, "cycles": {}}
        for e, ns in c["busy"].items():
            used = max(0, ns - old["busy"].get(e, 0)) / 1e9 / span / max(1, c["capacity"].get(e, 1))
            load[c["type"], key[0], e] = load.get((c["type"], key[0], e), 0) + used
        for e, (used, total) in c["cycles"].items():
            u0, all0 = old["cycles"].get(e, (0, 0))
            if key in before and total > all0:
                f = max(0, used - u0) / (total - all0) / max(1, c["capacity"].get(e, 1))
                load[c["type"], key[0], e] = load.get((c["type"], key[0], e), 0) + f
    out = {}
    for (typ, _, engine), f in load.items():
        if typ not in out or f > out[typ][0]:
            out[typ] = (f, engine)
    return {t: (min(100.0, f * 100), ENGINES.get(e, e) if f > 0 else None) for t, (f, e) in out.items()}


# ---- NVIDIA ----
def parse_nvidia(text: str) -> list[dict]:
    """The cards in `nvidia-smi -q -x`: name, percent (busiest part), part, mem (MB), pids."""
    start, end = text.find("<nvidia_smi_log>"), text.rfind("</nvidia_smi_log>")
    if start < 0 or end < 0:
        return []

    def num(el, path):
        m = re.match(r"\d+", (el.findtext(path) or "").strip())
        return int(m.group()) if m else None
    cards = []
    for g in ElementTree.fromstring(text[start:end + 17]).findall("gpu"):
        parts = [(num(g, f"utilization/{k}_util"), label) for k, label in
                 (("gpu", "3D and compute"), ("encoder", "video"), ("decoder", "video"), ("jpeg", "video"))]
        parts = [p for p in parts if p[0] is not None]
        pct, part = max(parts, key=lambda p: p[0]) if parts else (None, None)
        cards.append({"name": (g.findtext("product_name") or "").strip(), "pct": pct, "part": part if pct else None,
                      "mem": num(g, "fb_memory_usage/used"),
                      "procs": {num(p, "pid"): num(p, "used_memory") for p in g.findall("processes/process_info")}})
    return cards


def nvidia_share(cards: list[dict], mine: set, others: set | None) -> dict:
    """What one container uses of its cards. nvidia-smi gives a percentage per card, not per
    program. mine/others: process numbers of this container and of the other running ones with
    an NVIDIA GPU (others=None: there are none, so it's all this one's)."""
    out = {"pct": None, "part": None, "mem": None, "shared": False, "name": ", ".join(
        dict.fromkeys(c["name"] for c in cards if c["name"]))}
    for c in cards:
        pids = {p for p in c["procs"] if p}
        shared = False
        if others is None:
            pct, mem = c["pct"], c["mem"]
        elif pids & mine:
            pct, shared = c["pct"], bool(pids - mine)
            mem = sum(c["procs"][p] or 0 for p in pids & mine) or None
        elif pids & others:
            pct, mem = 0, None                        # the list can be trusted, and it isn't on it
        else:
            pct, mem, shared = c["pct"], None, bool(c["pct"])     # can't tell whose it is
        if pct is not None and (out["pct"] is None or pct > out["pct"]):
            out.update(pct=pct, part=c["part"] if pct else None, shared=shared)
        if mem:
            out["mem"] = (out["mem"] or 0) + mem
    return out


# ---- reading it ----
class Reader:
    def __init__(self, dk):
        self.dk = dk
        self.prev: dict[str, tuple] = {}        # container -> last parse_drm result
        self.unreadable: dict[tuple, tuple] = {}    # (container, how) -> (try again at, why)

    def forget(self, name: str):
        """The container stopped: its counters start again from zero next time."""
        self.prev.pop(name, None)
        for k in [k for k in self.unreadable if k[0] == name]:
            del self.unreadable[k]

    async def _run(self, name, how, cmd, privileged=False):
        """Output of a command in the container, or None (with the reason remembered)."""
        if self.unreadable.get((name, how), (0,))[0] > time.time():
            return None
        try:
            code, out = await self.dk.exec_run(name, cmd, user="0", timeout=15, privileged=privileged)
            if code == 0:
                self.unreadable.pop((name, how), None)
                return out
            why = "the container doesn't include the tools to read it" if code in (126, 127) \
                else (out.strip().splitlines() or [f"exit code {code}"])[-1][:120]
        except asyncio.CancelledError:
            raise
        except Exception as e:
            why = str(e)[:120] or type(e).__name__
        self.unreadable[name, how] = (time.time() + RETRY, why)
        log.debug("GPU use of %s can't be read (%s): %s", name, how, why)
        return None

    async def _pids(self, name) -> set:
        try:
            t = await self.dk.top(name)
            col = t["Titles"].index("PID")
            return {int(p[col]) for p in t["Processes"]}
        except Exception:
            return set()

    async def use(self, name: str, types: list[str], nvidia_peers: list[str]) -> list[dict]:
        """One entry per GPU maker: type, label, pct (None: not known yet), part, mem, shared,
        name and note (why it can't be read)."""
        got = {}
        drm = [t for t in types if t != "nvidia"]
        if drm:
            # Privileged because the programs run as another user; it only reads /proc.
            out = await self._run(name, "drm", ["sh", "-c", READ_DRM], privileged=True)
            if out is not None:
                cur = parse_drm(out)
                prev, self.prev[name] = self.prev.get(name), cur
                if prev:
                    use = drm_use(prev, cur)
                    seen = {c["type"] for c in cur[1].values()}
                    if drm == ["other"] and len(seen) == 1:
                        types = [next(iter(seen)) if t == "other" else t for t in types]
                    for t in types:
                        if t != "nvidia":
                            pct, part = use.get(t, (0.0, None))
                            got[t] = {"pct": round(pct, 1), "part": part}
        if "nvidia" in types:
            out = await self._run(name, "nvidia", ["nvidia-smi", "-q", "-x"])
            if out is not None:
                try:
                    cards = parse_nvidia(out)
                except ElementTree.ParseError:
                    cards = []
                if cards:
                    mine, others = set(), None
                    if nvidia_peers:
                        mine, *rest = await asyncio.gather(*(self._pids(n) for n in [name, *nvidia_peers]))
                        others = set().union(*rest)
                    got["nvidia"] = nvidia_share(cards, mine, others)
        res = []
        for t in types:
            e = {"type": t, "label": LABELS[t], "pct": None, "part": None, "mem": None, "shared": False,
                 "name": "", "note": None, **got.get(t, {})}
            if t not in got:
                e["note"] = self.unreadable.get((name, "nvidia" if t == "nvidia" else "drm"), (0, None))[1]
            res.append(e)
        return res
