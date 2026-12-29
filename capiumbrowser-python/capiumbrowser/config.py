"""
capium.config -- default stealth arguments and binary discovery.

The capium binary is driven through its `capium` bash wrapper (executable_path), which
supports explicit backend selection and platform flags; geoip remains opt-in.
This module only builds the *fingerprint-level* Chrome flags and locates that wrapper.

The binary handles CDP isolation and console masking, plus the webdriver surface.
We launch with plain Playwright; detector outcomes still require native host tests.
"""
import glob
import os
import random
import re
import shutil

# Playwright/Puppeteer default args to SUPPRESS (ignore_default_args) -- these leak automation
# or force a software render.
#   --enable-automation         : exposes navigator.webdriver=true + an automation banner.
#   --enable-unsafe-swiftshader : permits a software fallback. Keep that choice
#                                 explicit instead of inheriting a driver's default.
#                                 The historical 153 package lacked its ICD manifest;
#                                 the 155 packager includes it. Validate drawing in
#                                 the deployed environment for either backend.
#                                 Chromium 159 dropped the AUTOMATIC SwiftShader
#                                 fallback (GPU-less host -> WebGL null). On Linux
#                                 the capium launcher permits it itself; the driver
#                                 filters this switch out of user args too, so it
#                                 cannot be passed through `args` while listed here.
#   --disable-popup-blocking / --disable-ipc-flooding-protection : Playwright/
#                                 Puppeteer inject these, but a normal user
#                                 session leaves popup blocking and IPC flood
#                                 protection ON. Bot detectors (rebrowser) probe
#                                 for both, so strip them and keep real defaults.
IGNORE_DEFAULT_ARGS = [
    "--enable-automation",
    "--enable-unsafe-swiftshader",
    "--disable-popup-blocking",
    "--disable-ipc-flooding-protection",
    # Playwright adds this in headless mode. Zero-width scrollbars are a headless
    # tell (FPJS s204 measures an overflow:scroll div); desktop users have them.
    "--hide-scrollbars",
]


# The 155 engine selects a seeded screen within these default bounds. The headless
# window is sized PER SEED after launch (browser._fit_window_to_screen -> the seed's
# screen.availWidth/Height), giving a coherent maximized viewport < screen for every
# profile. HEADLESS_VIEWPORT is only the brief STARTUP fallback before that fit runs
# (and the value raw launch() callers get if they build their own contexts); it must
# fit the smallest default seeded screen (win/linux min is 1280x720), so it is NOT the
# 800x600 headless-Chrome default tell. Explicit screen/window flags take precedence.
HEADLESS_SCREEN = (1920, 1080)
HEADLESS_VIEWPORT = (1280, 720)


_EXTRA_ARG = re.compile("(?:[^\\s\"']+|\"[^\"]*\"|'[^']*')+")
_EXTRA_ARG_QUOTED = re.compile("\"([^\"]*)\"|'([^']*)'")


def env_extra_args(environ=None):
    """Browser switches from the CAPIUM_EXTRA_ARGS environment variable.

    Lets a deployment add or change a switch without touching code:
        CAPIUM_EXTRA_ARGS="--fingerprint-noise=true --fingerprint-device-memory=8"
    The value is split on whitespace; quote a value that contains spaces
    (--user-agent="Mozilla/5.0 ..."). Only tokens that begin with "--" are kept, so a stray
    word cannot open as a page. They are placed after the SDK's own switches and before the
    launch call's `args`, so a switch written in code for one launch wins over the
    environment's. The documentation named this variable from 1.2.4 on; before 1.5.0 nothing
    read it.
    """
    raw = (os.environ if environ is None else environ).get("CAPIUM_EXTRA_ARGS") or ""
    out = []
    for token in _EXTRA_ARG.findall(raw):
        token = _EXTRA_ARG_QUOTED.sub(
            lambda m: m.group(1) if m.group(1) is not None else m.group(2), token)
        if token.startswith("--"):
            out.append(token)
    return out


def get_headless_default_args():
    """Startup window bounds (a safe, common fallback); the per-seed fit resizes to the
    seeded screen's available area after launch without replacing the engine's screen."""
    vw, vh = HEADLESS_VIEWPORT
    return [
        "--window-size=%d,%d" % (vw, vh),
    ]


# Chrome flags that make an automated launch look like a normal user session. These are
# fingerprint-level; the bash wrapper adds the platform/GL/geoip/font/bluetooth/storage flags.
def _machine_seed():
    """A stable, unique-per-machine fingerprint seed.

    Persisted as a random 32-bit value in CAPIUM_HOME/machine-seed on first use -- it is NOT
    derived from hardware (so it leaks nothing about the host) but is fixed thereafter, so a
    machine keeps one consistent identity across launches instead of every no-seed instance
    collapsing onto the engine's built-in default seed (identical renders). Used only when the
    caller passes no seed; callers that want a specific identity still pass seed=."""
    import random
    home = os.environ.get("CAPIUM_HOME") or os.path.join(os.path.expanduser("~"), ".capium")
    path = os.path.join(home, "machine-seed")
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        pass
    s = random.SystemRandom().randrange(1, 2**31)
    try:
        os.makedirs(home, exist_ok=True)
        with open(path, "w") as f:
            f.write(str(s))
    except OSError:
        pass
    return s


def _profile_seed(user_data_dir):
    """Stable seed unique to this (machine, profile) pair -- a hash of the per-machine seed and the
    profile directory. Each persistent profile (user_data_dir) on each machine gets a distinct,
    consistent fingerprint, so no two profiles collide (not the same path on different machines,
    nor different profiles on one host) and a profile keeps one identity across launches."""
    import hashlib
    base = "%d:%s" % (_machine_seed(), os.path.abspath(user_data_dir))
    return int.from_bytes(hashlib.sha256(base.encode()).digest()[:4], "big") % (2**31 - 1) + 1


def get_default_stealth_args(seed=None, platform="windows", screen=None, mobile_device=None, browser_brand=None):
    """Return the default per-launch fingerprint flags.

    seed:     int identity seed (a stable, coherent device per seed). Random if None.
    platform: "windows" | "macos" | "linux" | "android" | "ios" -- the OS persona.
    mobile_device: optional Android catalog ID; otherwise the original seed modulo 5 mapping.
    screen:   None uses the binary's seeded screen and DPR. Development 155 defaults
              vary within 1920x1080. Headless starts with an 800x600 window; its screen
              remains independent of the viewport. An explicit (width, height) overrides
              the screen and startup window, including sizes above the default cap.
    """
    from .desktop import brand_args
    desktop_args = brand_args(browser_brand, platform)
    if mobile_device is not None and platform not in ("android", "ios"):
        raise ValueError('mobile_device requires platform="android" or "ios"')
    if platform in ("android", "ios"):
        from .mobile import mobile_profile
        if seed is None:
            raise ValueError("Mobile profiles require a seed")
        profile = mobile_profile(seed, mobile_device, platform)
        sw, sh = (int(screen[0]), int(screen[1])) if screen else (profile["width"], profile["height"])
        return [
            "--fingerprint=%d" % seed, "--fingerprint-platform=" + platform,
            *(["--fingerprint-mobile-device=" + mobile_device] if mobile_device is not None else []),
            "--fingerprint-allow-3p-cookies", "--disable-features=TrackingProtection3pcd",
            "--blink-settings=primaryHoverType=0,availableHoverTypes=0,"
            "primaryPointerType=2,availablePointerTypes=2,maxTouchPoints=5,"
            "viewportEnabled=true,viewportMetaEnabled=true,shrinksViewportContentToFit=true",
            "--touch-events=enabled", "--enable-viewport",
            # Phone profiles on a desktop host always get per-seed canvas/WebGL/audio variation
            # (engine default): the host cannot render what a phone would.
            "--no-first-run", "--no-default-browser-check",
            "--window-size=%d,%d" % (sw, sh),
            *(["--user-agent=" + profile["user_agent"], "--capium-preserve-user-agent"] if platform == "ios" else []),
        ] + (["--fingerprint-screen-width=%d" % sw, "--fingerprint-screen-height=%d" % sh] if screen else [])
    args = []
    if seed is not None:
        args.append("--fingerprint=%d" % int(seed))
        if platform:
            args.append("--fingerprint-platform=%s" % platform)
        # Storage quota: navigator.storage.estimate().quota otherwise reports the real
        # host disk, which both leaks disk size and lets every profile on one machine be
        # linked (same disk -> same quota), and on Windows it is UNSPOOFED because no bash
        # wrapper runs there. Pin a flat 10 GB -- the value stock Chrome reports (verified
        # on real hardware), and a quota real profiles on a shared disk would agree on.
        # On Linux/macOS the wrapper sees this flag (HAVE_QUOTA=1) and defers to it.
        args.append("--fingerprint-storage-quota=10")
    args += [
        # Third-party cookies. Current binaries use Chrome's own default with no switch
        # (allowed in normal browsing), so --fingerprint-allow-3p-cookies changes nothing
        # there; it stays for binaries up to 1.4.4, which blocked them without it.
        # --disable-features=... has a second job: a later --disable-features replaces the
        # driver's own list, which would otherwise switch off Chrome defaults a site can
        # see (Playwright's list has ThirdPartyStoragePartitioning and HttpsUpgrades in
        # it). Do not remove it without replacing that effect.
        "--fingerprint-allow-3p-cookies",
        "--disable-features=TrackingProtection3pcd",
        # (The Protected Audience/FLEDGE + CpuPerformance navigator surface is
        # trimmed to match real Chrome in the BINARY -- runtime_features.cc, gated on
        # --fingerprint -- not here, because Playwright manages --disable-blink-features
        # and drops a user-supplied one.)
        # present a desktop mouse (fine pointer + hover), not a touch device
        "--blink-settings=primaryHoverType=2,availableHoverTypes=2,"
        "primaryPointerType=4,availablePointerTypes=4",
        "--no-first-run",
        "--no-default-browser-check",
        # CDP stealth defaults (engine 158): inspector-frame scrub ON (hides the
        # UtilityScript/eval source-URL leak from Error.stack -- Patchright-equivalent,
        # does not trip anti-detect ML); console mask ON in the engine, with no switch
        # here -- a driven browser reads exactly like real Chrome with nothing attached
        # (PerimeterX's console check reads it as a browser opened by hand; the driver
        # gets no console events). The 1.3.11..1.4.4 mask read 0 where real Chrome
        # reads 1 and failed Turnstile; this one builds the message text as upstream.
        # --disable-console-mask shows the client and delivers console events, for
        # scripts that listen to the console (no detector needs it: FingerprintJS
        # reads the default clean from 1.5.0); lazy error previews OFF -- opt in with
        # --capium-lazy-error-previews; main-world evaluate isolation OFF (ON breaks
        # page-global access for solvers) -- opt in with --capium-isolate-cdp-eval.
        # --capium-disable-cdp-stealth turns everything off. See docs/STEALTH-FLAGS.md.
    ]
    # Canvas/WebGL/audio: the engine keeps canvas and WebGL readbacks exact (the host's real
    # image) where the host can render the profile truthfully -- a Windows profile on Windows
    # or a macOS profile on macOS, under a GPU of the host's maker (on a Windows host a Windows
    # profile names a GPU of that maker) -- and varies them per seed elsewhere: a profile of
    # another OS, no hardware GPU, every Linux host, phone profiles. Audio is exact when the
    # profile's CPU family is the host's and varied per seed otherwise (a varied sum reads
    # as altered audio). CAPIUM_EXTRA_ARGS=--fingerprint-noise=audio varies audio for every
    # profile; =true varies pixels and audio on every host and keeps the seed's own GPU
    # (the 1.4.2-1.4.4 behaviour); =false never varies; --disable-spoofing=canvas keeps
    # pixels exact only. A desktop profile also answers for Widevine as Chrome does, with
    # no Widevine library (--disable-spoofing=widevine: "not supported", as through 1.4.4).
    # A Windows persona's font metrics must match real Windows (needs Windows fonts
    # present on the host); harmless elsewhere, so gate it to the windows persona.
    if platform == "windows":
        args.append("--fingerprint-windows-font-metrics")
    # Screen/viewport coherence: in a headless container the persona's seed-derived
    # screen (e.g. 2560x1080) mismatches the actual small browser viewport (e.g.
    # 945x939) -- browserscan flags "screen dimensions don't match viewport" as a
    # virtual machine. Pin the spoofed screen to a window we also size, so
    # --window-size requests the outer window; the inner viewport excludes Chrome's
    # frame/UI and must be measured rather than assumed equal to screen dimensions.
    if screen:
        sw, sh = int(screen[0]), int(screen[1])
        args.append("--window-size=%d,%d" % (sw, sh))
        args.append("--fingerprint-screen-width=%d" % sw)
        args.append("--fingerprint-screen-height=%d" % sh)
    return args + desktop_args


def new_seed():
    """A fresh random identity seed."""
    return random.randint(1, 2**31 - 1)


# ---- binary / wrapper discovery -------------------------------------------------------------
# The launch target (handed to Playwright as executable_path) differs by OS:
#   * POSIX (Linux/macOS): the `capium` bash wrapper -- it adds the GL/geoip/font flags and
#     execs the real `chrome` engine beside it.
#   * Windows: no wrapper ships; `chrome.exe` is launched directly (the persona flags the SDK
#     passes are enough, and WebGL uses the host GPU).
# Distros extract as a `capium-<version>-<platform>/` directory (tar) or, on Windows, flat --
# the downloader normalizes both into a `capium-*` directory, and discovery GLOBS for those
# rather than pinning version numbers, so a new Chromium version needs no code change here.

# The engine binaries the wrapper spawns; they need +x alongside the wrapper itself.
_EXEC_SIBLINGS = ("chrome", "chrome_crashpad_handler", "chrome_sandbox", "chrome-sandbox")


def _wrapper_names():
    """Launch-target filenames to look for, in priority order, for this OS."""
    if os.name == "nt":
        return ("capium.exe", "capium.bat", "capium", "chrome.exe")
    return ("capium",)


def _is_capium_dir(d):
    """True if `d` holds a capium distro (marker files present), so a generic `chrome.exe`
    found there is ours and not an unrelated system Chrome install.

    `.capium-build` is the downloader's own version stamp: the Windows distro tar is FLAT
    (chrome.exe at the root, no capium_fonts/BUILD_INFO inside), so the download layer writes
    that marker into the directory it extracted and discovery trusts it."""
    return (os.path.isdir(os.path.join(d, "capium_fonts"))
            or os.path.isfile(os.path.join(d, "BUILD_INFO.txt"))
            or os.path.isfile(os.path.join(d, ".capium-build")))


def _ensure_executable(path):
    """Best-effort `chmod +x` on the wrapper and the engine binaries it spawns (POSIX only).

    Vendoring the distro through git-on-Windows, a .zip, an npm package, or a Docker COPY
    routinely strips the Unix execute bit -- which makes Playwright fail to launch with the
    opaque `spawn <path> EACCES`. Self-heal it so a dropped permission bit isn't a hard stop.
    Returns True if `path` is executable afterwards. No-op on Windows (no +x concept)."""
    if os.name != "posix":
        return True
    d = os.path.dirname(path)
    for t in [path] + [os.path.join(d, s) for s in _EXEC_SIBLINGS]:
        try:
            if os.path.isfile(t):
                os.chmod(t, os.stat(t).st_mode | 0o111)  # +x for user/group/other
        except OSError:
            pass
    return os.access(path, os.X_OK)


def find_binary(binary=None):
    """Locate the capium launch target (handed to Playwright as executable_path).

    Search order: the explicit `binary` arg, then `CAPIUM_BINARY`, then -- under `CAPIUM_HOME`,
    the package's parent, the package dir, and the CWD -- a flat layout (`<base>/<name>`) or any
    extracted `capium-*/` distro directory (newest first), then PATH. On Windows the target is
    `chrome.exe`, accepted only next to capium marker files so a system Chrome isn't picked up.

    A candidate that exists but isn't executable is repaired in place (chmod +x) rather than
    skipped -- a vendored distro losing its execute bit is a deployment slip, not a missing file.
    """
    names = _wrapper_names()
    here = os.path.dirname(os.path.abspath(__file__))
    bases = []
    if os.environ.get("CAPIUM_HOME"):
        bases.append(os.environ["CAPIUM_HOME"])
    # The canonical install root: ~/.capium (next to the license). Searched BEFORE the package
    # dirs so a `pip install -U` -- which replaces site-packages but leaves ~/.capium intact --
    # finds the shared, stable install rather than an orphaned copy in an old site-packages. The
    # package dirs + CWD stay in the list for back-compat with older layouts / vendored distros.
    bases.append(os.path.join(os.path.expanduser("~"), ".capium"))
    bases += [os.path.dirname(here), here, os.getcwd()]

    # (path, containing_dir) so a bare chrome.exe can be checked for capium markers.
    cands = []
    for explicit in (binary, os.environ.get("CAPIUM_BINARY")):
        if explicit:
            cands.append((explicit, os.path.dirname(os.path.abspath(explicit))))
    for base in bases:
        for nm in names:
            cands.append((os.path.join(base, nm), base))          # flat: <base>/<name>
        for d in sorted(glob.glob(os.path.join(base, "capium-*")), reverse=True):
            if os.path.isdir(d):                                   # extracted distro dir
                for nm in names:
                    cands.append((os.path.join(d, nm), d))
    for nm in names:                                              # PATH -- wrapper only,
        if nm.lower() == "chrome.exe":                           # never a system chrome.exe
            continue
        onpath = shutil.which(nm)
        if onpath:
            cands.append((onpath, os.path.dirname(onpath)))

    found_but_unusable = []
    seen = set()
    for path, base_dir in cands:
        if not path:
            continue
        ap = os.path.abspath(path)
        if ap in seen or not os.path.isfile(ap):
            continue
        seen.add(ap)
        # Guard a bare chrome.exe: only ours if its dir carries capium markers.
        if os.path.basename(ap).lower() == "chrome.exe" and not _is_capium_dir(base_dir):
            continue
        if _ensure_executable(ap) or os.access(ap, os.X_OK):
            return ap
        found_but_unusable.append(ap)
    if found_but_unusable:
        f = found_but_unusable[0]
        raise PermissionError(
            "found the capium binary at %s but it is not executable and `chmod +x` did not "
            "stick. Run `chmod +x %s` (and the chrome/chrome_crashpad_handler beside it). If it "
            "sits on a noexec mount (common in containers), relocate it to an exec-enabled path."
            % (f, f))
    raise FileNotFoundError(
        "capium binary not found. Set CAPIUM_BINARY=/path/to/<capium|chrome.exe>, put the distro "
        "next to the package or under CAPIUM_HOME, or add it to PATH.")
