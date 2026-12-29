"""
capium.browser -- launch Capium through a selected Playwright-compatible driver.

We use the selected driver's launch()/launch_persistent_context() with executable_path
pointed at the Capium binary or POSIX wrapper. Playwright is the default; an installed
Patchright driver is optional. Native policies and driver choice can change evaluation
worlds and detector observations. Neither selection guarantees a clean classification.

Public API (Part 1):
    launch(...)                     -> Browser
    launch_context(...)             -> (browser, context, page)
    launch_persistent_context(...)  -> BrowserContext           (cookies/state persist)
Proxy and humanize are layered in by later modules (see network/proxy.py / human/); geo
coherence is resolved inside the binary via the --geoip flag (no SDK-side probe).
"""
import atexit
from functools import wraps
import os
import sys
import tempfile

from ._driver import get_sync_playwright

from . import config
from .network import proxy as _proxy
from .licensing import client as _license
from .licensing import readiness as _readiness
from .errors import translate_launch_error, read_launch_status


def _resolve_binary(binary, license_key=None):
    """Find the capium wrapper; if absent OR stale, download the current build.

    A binary is only launched if its stamped build_id matches the current target for this host.
    Otherwise a stale binary left by an earlier install (older revision -> older device pool /
    pre-fix fingerprint) would be launched silently even after `pip install -U`, still tripping
    detection. Discovery preferring 'any binary present' over 'the correct one' is exactly that
    trap; here we verify the build and re-fetch on a mismatch."""
    from .licensing import download as _download
    # Explicit override (arg or CAPIUM_BINARY) wins with no version check -- the caller's choice.
    if binary or os.environ.get("CAPIUM_BINARY"):
        return config.find_binary(binary)
    want = _download.expected_build_id()
    try:
        found = config.find_binary()
        have = _download.installed_version(found)
        if want is None:
            return found  # can't determine the target (unsupported platform / manifest) -- trust it
        in_root = _download._in_root(found, _download._dest_root())
        if have == want and in_root:
            return found
        if have == want and not in_root:
            # right build, wrong place (a pre-1.1.3 site-packages install): migrate to ~/.capium
            sys.stderr.write(
                "capium: moving the browser out of %s into ~/.capium (the shared capium home). "
                "Set CAPIUM_BINARY to pin a location.\n" % os.path.dirname(found))
        else:
            sys.stderr.write(
                "capium: ignoring stale binary at %s (build %s; current target %s) and fetching the "
                "current build. Delete it or set CAPIUM_BINARY to silence this.\n" % (found, have, want))
    except FileNotFoundError:
        pass
    return _download.ensure_binary(license_key=license_key)


def _new_status_file(env):
    """Create a unique empty file and point the browser at it via CAPIUM_LICENSE_STATUS_FILE.
    On a license fail-closed the binary writes "<code>\\n<message>" here, so the SDK raises a
    precise error from the binary's OWN single verification -- no second server call. A unique
    file per launch keeps concurrent launches (a fleet) from clobbering each other; an old
    binary that doesn't write it just leaves it empty -> read_launch_status None -> stderr fallback."""
    fd, path = tempfile.mkstemp(prefix="capium-lic-", suffix=".err")
    os.close(fd)
    env["CAPIUM_LICENSE_STATUS_FILE"] = path
    return path


def _clear_status_file(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _proxy_and_geo_args(spec, binpath, geoip_on, display):
    """Build [--proxy-server, --geoip] flags for geo coherence.

    The binary's CapiumGeoipResolver runs at PreBrowserStart ONLY when --geoip is present. A
    proxy on its own does NOT trigger it: the lookup is a synchronous, blocking round-trip that
    would otherwise add up to 2.5s to every proxied launch. When it does run it resolves the
    egress IP (proxy exit, else the host's real public IP) and pins WebRTC / timezone /
    geolocation / language -- so the SDK adds no probe of its own. geoip_on is tri-state:
      * None  -> default: ON whenever a proxy is set, OFF otherwise. An uncorrected host
                 timezone under a proxied identity (UTC on a server, or the operator's home
                 zone against a foreign exit) is a far stronger detection signal than the
                 one-off launch-latency cost of the lookup. Pass geoip=False to opt out.
      * True  -> ON with --geoip (resolves the egress -- proxy exit, or the host IP if proxyless).
      * False -> OFF with --geoip=false, which the binary honors FIRST (explicit opt-out).
    Returns (proxy_kwargs, [flags]).
    """
    proxy_kwargs, out = _proxy.resolve_proxy_config(spec)
    out = list(out)
    explicit_off = geoip_on is False
    if geoip_on is None:
        geoip_on = bool(spec)
    if geoip_on:
        out.append("--geoip")
    elif explicit_off:
        out.append("--geoip=false")
    return proxy_kwargs, out


def _has_screen_override(extra):
    """True if the caller's extra args already pin a screen/window size, so the headless
    default must not be added on top (last --window-size would otherwise be ambiguous)."""
    if not extra:
        return False
    keys = ("--window-size", "--fingerprint-screen-width", "--fingerprint-screen-height")
    return any(isinstance(a, str) and a.startswith(keys) for a in extra)


def _accept_language_chain(locale):
    """Return a coherent Accept-Language value for a persona locale.

    A real localized Chrome exposes the bare-language fallback after a region
    tag -- navigator.languages == ["de-DE", "de"] -- so a lone region tag is a
    fingerprint coherence tell. Expand a single "xx-YY" into "xx-YY,xx". A value
    that is already a list (contains a comma) is passed through unchanged.
    """
    if not locale or "," in locale:
        return locale
    tag = locale.strip()
    if "-" in tag:
        primary = tag.split("-", 1)[0]
        if primary and primary != tag:
            return "%s,%s" % (tag, primary)
    return tag


def _build_args(seed, platform, stealth_args, timezone, locale, extension_paths, extra,
                headless=False, mobile_device=None, browser_brand=None):
    # CAPIUM_EXTRA_ARGS goes in front of the caller's own args: both come after the SDK's
    # switches, and the caller's win where the two name the same switch.
    extra = config.env_extra_args() + list(extra or [])
    args = []
    if stealth_args:
        args += config.get_default_stealth_args(seed, platform, mobile_device=mobile_device, browser_brand=browser_brand)
        # Keep the engine's seeded screen. Use initial window bounds only when
        # the caller has not provided screen/window flags.
        if headless and platform not in ("android", "ios") and not _has_screen_override(extra):
            args += config.get_headless_default_args()
    # Pin NEW headless explicitly. Chromium removed legacy headless in M128, so
    # the 156 engine only ever runs new headless; spelling out --headless=new
    # keeps the launch self-documenting and robust to driver defaults. Skip when
    # the caller already chose a --headless mode in their own args.
    if headless and not any(str(a).startswith("--headless") for a in (extra or [])):
        args.append("--headless=new")
    if timezone:
        args.append("--timezone=%s" % timezone)          # capium in-binary tz spoof
    if locale:
        args.append("--lang=%s" % locale)
        _chain = _accept_language_chain(locale)
        args.append("--accept-lang=%s" % _chain)
        args.append("--fingerprint-accept-lang=%s" % _chain)
    if extension_paths:
        paths = extension_paths if isinstance(extension_paths, (list, tuple)) else [extension_paths]
        joined = ",".join(paths)
        args.append("--disable-extensions-except=%s" % joined)
        args.append("--load-extension=%s" % joined)
    if extra:
        args += list(extra)
    return args


def fit_window(browser, context, page):
    """Size a modest windowed browser that fits within the seed's spoofed screen.

    A real window is never larger than its display and is usually NOT maximized. Caps the
    window to <= the available screen with a slight offset. No-op on failure/headless.
    """
    try:
        scr = page.evaluate("()=>({w:screen.availWidth,h:screen.availHeight})")
        if not (scr and scr.get("w") and scr.get("h")):
            return
        aw, ah = int(scr["w"]), int(scr["h"])
        w = min(aw, 1440); h = min(ah, 900)
        left = max(0, (aw - w) // 5); top = max(0, (ah - h) // 6)
        pcdp = context.new_cdp_session(page)
        tid = pcdp.send("Target.getTargetInfo")["targetInfo"]["targetId"]
        bcdp = browser.new_browser_cdp_session()
        wid = bcdp.send("Browser.getWindowForTarget", {"targetId": tid})["windowId"]
        bcdp.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {
            "left": left, "top": top, "width": w, "height": h, "windowState": "normal"}})
    except Exception:
        pass


def _window_bounds_for_seed(seed, aw, ah):
    """Deterministic per-seed window geometry inside the seed's available screen area.

    Every profile previously got the identical maximized-like window (exactly availWidth x
    availHeight at 0,0), so all profiles sharing a pool screen were geometry-identical -- a
    clusterable signature. Real users are a mix: most keep the browser maximized, a minority
    run a windowed browser at an arbitrary size/position. Mirror that mix deterministically
    per seed (the geometry is part of the profile's stable identity, like its screen)."""
    import hashlib
    d = hashlib.sha256(b"capium-window:%d" % int(seed)).digest()
    if d[0] % 10 < 6:  # most seeds: maximized-like (previous behavior)
        return 0, 0, aw, ah
    w = max(800, int(aw * (0.78 + (d[1] / 255.0) * 0.16)))   # 78-94% of avail width
    h = max(600, int(ah * (0.80 + (d[2] / 255.0) * 0.15)))   # 80-95% of avail height
    left = (aw - w) * d[3] // 255
    top = (ah - h) * d[4] // 255
    return int(left), int(top), int(w), int(h)


def _fit_window_to_screen(context):
    """Size the window to the seed's (coherent, per-seed) spoofed screen so viewport ~= screen.

    With screen=None (the default), each persona uses its device-pool screen/dpr. Here we size the
    window within that screen's available area -- maximized-like for most seeds, realistically
    windowed for the rest (see _window_bounds_for_seed) -- via the page's CDP session
    (works for persistent contexts, which have no browser() object). This keeps viewport<=screen
    coherent in headless/container (avoids the browserscan 'screen != viewport' VM tell) AND stays
    coherent in headed (Chrome clamps to the real display). Best-effort."""
    s = None
    try:
        page = context.pages[0] if context.pages else None
        if not page:
            return
        scr = page.evaluate("()=>({w:screen.availWidth,h:screen.availHeight})")
        if not (scr and scr.get("w") and scr.get("h")):
            return
        aw, ah = int(scr["w"]), int(scr["h"])
        left, top, w, h = _window_bounds_for_seed(
            getattr(context, "_capium_seed", 0) or 0, aw, ah)
        s = context.new_cdp_session(page)
        wid = s.send("Browser.getWindowForTarget")["windowId"]
        s.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {
            "left": left, "top": top, "width": w, "height": h, "windowState": "normal"}})
    except Exception:
        pass
    finally:
        if s is not None:
            try:
                s.detach()
            except Exception:
                pass


def _wrap_close(obj, pw):
    """Make .close() also stop the Playwright driver so callers don't leak the process."""
    orig = obj.close
    done = {"v": False}

    def close(*a, **k):
        if done["v"]:
            return
        done["v"] = True
        try:
            orig(*a, **k)
        finally:
            try:
                pw.stop()
            except Exception:
                pass

    obj.close = close
    atexit.register(close)
    return obj


def _apply_viewport_defaults(browser, asynchronous=False, mobile_seed=None, mobile_device=None, mobile_platform="android"):
    """Match the other launch APIs: use the window unless the caller chooses a viewport."""
    def decorate(original):
        def options(kwargs):
            if mobile_seed is not None:
                from .mobile import context_options
                return context_options(mobile_seed, kwargs, mobile_device, mobile_platform)
            if 'viewport' not in kwargs and 'no_viewport' not in kwargs:
                kwargs = dict(kwargs, no_viewport=True)
            return kwargs

        if asynchronous:
            @wraps(original)
            async def invoke(*args, **kwargs):
                return await original(*args, **options(kwargs))
        else:
            @wraps(original)
            def invoke(*args, **kwargs):
                return original(*args, **options(kwargs))
        return invoke

    for name in ('new_context', 'new_page'):
        original = getattr(browser, name, None)
        if callable(original):
            setattr(browser, name, decorate(original))
    return browser


def _require_mobile_engine(context, mobile_device=None, seed=0, platform="android"):
    """Refuse incompatible binaries before a mobile case can visit a site."""
    page = context.new_page()
    try:
        from .mobile import mobile_profile, engine_probe
        expected = mobile_profile(seed, mobile_device, platform)
        page.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html", body="<!doctype html>"))
        page.goto("https://capium-mobile-preview.invalid/", wait_until="domcontentloaded")
        supported = page.evaluate(engine_probe(platform), expected)
        if not supported:
            raise ValueError("This binary does not expose the requested mobile profile/device correctly (the iPhone/Android API-surface probe failed); update capiumbrowser so it downloads a current browser build")
    finally:
        page.close()


def launch(seed=None, platform="windows", headless=False, proxy=None, geoip=None, args=None,
           stealth_args=True, timezone=None, locale=None, extension_paths=None, binary=None,
           license_key=None, license_server=None, license_through_proxy=False,
           license_preflight=True, driver=None, mobile_device=None, browser_brand=None, **kwargs):
    """Launch a Capium Browser (non-persistent; Playwright manages a temp profile).

    seed/platform : identity. stealth_args=False drops the default fingerprint flags.
    mobile_device : Android/iPhone catalog ID; requires the matching native release.
    proxy         : "dataimpulse" | "http://user:pass@host:port" | "socks5://host:port" | dict.
    geoip         : geo coherence, resolved inside the binary. None (default) = OFF: no lookup
                    runs, even with a proxy (a proxy alone no longer triggers it, so proxied
                    launches aren't slowed). True = ON: pins timezone/geo/WebRTC/language to the
                    egress (proxy exit, or the host IP if proxyless). False = explicit opt-out.
    timezone/locale: explicit override (IANA tz + BCP-47 locale; in-binary spoof).
    license_key/license_server: pass the license programmatically (else read from
                    CAPIUM_LICENSE_KEY / ~/.capium/license). The binary self-licenses;
                    the key is handed to it via the environment, never on argv.
    license_preflight: fail fast with a typed CapiumConfigError when no license key is set
                    (default True; instant + offline), instead of an opaque Playwright crash.
                    Set False for a dev build that runs without enforcement. Server-side
                    reasons (expired / seat / down) come back from the binary's own check via
                    its status file -- the SDK never re-verifies over the network.
    driver        : "playwright" (default) or "patchright". The installed Patchright
                    fork changes context acquisition and evaluation-world defaults.
                    Compatibility depends on its version; globals and handles may need
                    explicit main-context selection. CAPIUM_DRIVER=patchright also works;
                    requires `pip install patchright`. See capiumbrowser._driver.
    kwargs        : forwarded to Playwright's chromium.launch (e.g. slow_mo=...).
    Returns a Browser whose .close() also stops Playwright.
    """
    from .mobile import validate_launch
    from . import desktop
    desktop.validate_launch(browser_brand, platform, binary, args, stealth_args)
    validate_launch(platform, binary, args, stealth_args, mobile_device)
    if license_preflight:
        _license.preflight(license_key, license_server)
    key, _ = _license.effective(license_key, license_server)
    binpath = _resolve_binary(binary, key)
    if seed is None:
        seed = config.new_seed()
    display = os.environ.get("DISPLAY")
    proxy_kwargs, proxy_args = _proxy_and_geo_args(proxy, binpath, geoip, display)
    launch_args = proxy_args + _build_args(
        seed, platform, stealth_args, timezone, locale, extension_paths, args, headless, mobile_device, browser_brand)
    if license_through_proxy:
        launch_args.append("--license-through-proxy")
    env = _license.child_env(license_key, license_server)
    status_path = _new_status_file(env)
    # Strip Playwright's automation + forced-software-WebGL defaults;
    # the caller can override by passing ignore_default_args explicitly.
    kwargs.setdefault("ignore_default_args", list(config.IGNORE_DEFAULT_ARGS))
    pw = get_sync_playwright(driver)().start()
    browser = None
    try:
        browser = pw.chromium.launch(executable_path=binpath, headless=headless,
                                     args=launch_args, env=env, **proxy_kwargs, **kwargs)
        _readiness.wait(binpath, status_path, kwargs.get('timeout', 30000))
    except Exception as e:
        # Native refusal already terminates the browser; closing its dead CDP connection can hang.
        if not read_launch_status(status_path) and browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        try:
            pw.stop()
        except Exception:
            pass
        t = read_launch_status(status_path) or translate_launch_error(e)
        _clear_status_file(status_path)
        if t:
            raise t from e
        raise
    _clear_status_file(status_path)
    browser._capium_seed = seed
    browser._capium_mobile = platform in ("android", "ios") and stealth_args
    browser = _wrap_close(_apply_viewport_defaults(
        browser, mobile_seed=seed if browser._capium_mobile else None, mobile_device=mobile_device, mobile_platform=platform), pw)
    if browser._capium_mobile:
        try:
            context = browser.new_context()
            try:
                _require_mobile_engine(context, mobile_device, seed, platform)
            finally:
                context.close()
        except Exception:
            browser.close()
            raise
    if desktop.normalize_brand(browser_brand) != "chrome":
        try:
            context = browser.new_context()
            try:
                desktop.require_engine(context, browser_brand)
            finally:
                context.close()
        except Exception:
            browser.close()
            raise
    return browser


def launch_persistent_context(user_data_dir, seed=None, platform="windows", headless=False,
                              proxy=None, geoip=None, args=None, stealth_args=True,
                              timezone=None, locale=None, extension_paths=None, binary=None,
                              license_key=None, license_server=None,
                              license_through_proxy=False,
                              license_preflight=True, driver=None, mobile_device=None, browser_brand=None, **kwargs):
    """Launch a persistent context (cookies/localStorage/state persist in user_data_dir).

    Same options as launch(); returns a BrowserContext whose .close() also stops Playwright.
    """
    from .mobile import context_options, validate_launch
    from . import desktop
    desktop.validate_launch(browser_brand, platform, binary, args, stealth_args)
    validate_launch(platform, binary, args, stealth_args, mobile_device)
    if license_preflight:
        _license.preflight(license_key, license_server)
    key, _ = _license.effective(license_key, license_server)
    binpath = _resolve_binary(binary, key)
    if seed is None:
        # No explicit identity: derive a STABLE per-profile seed from this persistent profile
        # dir so each profile gets a distinct, consistent fingerprint (no two profiles collide,
        # and a profile keeps its identity across launches) -- see config._profile_seed.
        seed = config._profile_seed(user_data_dir)
    display = os.environ.get("DISPLAY")
    proxy_kwargs, proxy_args = _proxy_and_geo_args(proxy, binpath, geoip, display)
    launch_args = proxy_args + _build_args(
        seed, platform, stealth_args, timezone, locale, extension_paths, args, headless, mobile_device, browser_brand)
    if license_through_proxy:
        launch_args.append("--license-through-proxy")
    env = _license.child_env(license_key, license_server)
    status_path = _new_status_file(env)
    # Default to the page filling the window (see launch_context) unless the caller
    # pinned a viewport themselves.
    if platform in ("android", "ios") and stealth_args:
        kwargs = context_options(seed, kwargs, mobile_device, platform)
    elif "viewport" not in kwargs and "no_viewport" not in kwargs:
        kwargs["no_viewport"] = True
    # Strip Playwright's automation + forced-software-WebGL defaults;
    # the caller can override by passing ignore_default_args explicitly.
    kwargs.setdefault("ignore_default_args", list(config.IGNORE_DEFAULT_ARGS))
    pw = get_sync_playwright(driver)().start()
    ctx = None
    try:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir, executable_path=binpath, headless=headless,
            args=launch_args, env=env, **proxy_kwargs, **kwargs)
        _readiness.wait(binpath, status_path, kwargs.get('timeout', 30000))
    except Exception as e:
        # Native refusal already terminates the browser; closing its dead CDP connection can hang.
        if not read_launch_status(status_path) and ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        try:
            pw.stop()
        except Exception:
            pass
        t = read_launch_status(status_path) or translate_launch_error(e)
        _clear_status_file(status_path)
        if t:
            raise t from e
        raise
    _clear_status_file(status_path)
    ctx._capium_seed = seed
    # Fit every headed desktop brand before its engine check returns the context.
    # Mobile profiles retain their catalog viewport and startup bounds.
    # Size the window to the seed's screen for desktop personas -- in HEADLESS too, so the
    # viewport is a coherent per-seed maximized size (e.g. 1920x1080 screen -> ~1904x911)
    # instead of the tiny startup window. Mobile keeps its device viewport.
    if not (platform in ("android", "ios") and stealth_args):
        _fit_window_to_screen(ctx)
    if desktop.normalize_brand(browser_brand) != "chrome":
        ctx = _wrap_close(ctx, pw)
        try:
            desktop.require_engine(ctx, browser_brand)
        except Exception:
            ctx.close()
            raise
        return ctx
    if platform in ("android", "ios") and stealth_args:
        ctx = _wrap_close(ctx, pw)
        try:
            _require_mobile_engine(ctx, mobile_device, seed, platform)
        except Exception:
            ctx.close()
            raise
        return ctx
    return _wrap_close(ctx, pw)


def launch_context(seed=None, platform="windows", headless=False, url=None,
                   humanize=False, human_preset="default", **kwargs):
    """Convenience: launch() + first context + a page (optionally navigated to `url`).

    humanize=True attaches page.human_move/human_click/human_type/human_scroll (see capium.human).
    Returns (browser, context, page). An optional URL is navigated after the context and
    page are created. Detector outcomes depend on the browser and launch configuration.
    """
    browser = launch(seed=seed, platform=platform, headless=headless, **kwargs)
    # no_viewport: let the page fill the real window (fit_window sizes the window to
    # the persona's screen). A fixed 1280x720 emulated viewport would leave the page
    # smaller than the window AND mismatch window.screen — an incoherent fingerprint.
    context = browser.contexts[0] if browser.contexts else browser.new_context(
        **({} if getattr(browser, "_capium_mobile", False) else {"no_viewport": True}))
    if humanize:
        from . import human as _human
        _human.humanize(context, preset=human_preset)
    page = context.pages[0] if context.pages else context.new_page()
    if not getattr(browser, "_capium_mobile", False):
        context._capium_seed = getattr(browser, "_capium_seed", 0)
        if headless:
            _fit_window_to_screen(context)   # per-seed screen fit (coherent viewport, not the tiny startup window)
        else:
            fit_window(browser, context, page)   # modest window <= spoofed screen
    if url:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
    return browser, context, page
