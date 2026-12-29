"""Unit tests for capiumbrowser.config.get_default_stealth_args -- the per-launch fingerprint
flags. Guards the storage-quota formula, per-persona font-metrics gating, and screen coherence.
"""
from capiumbrowser import config


def _has(args, prefix):
    return any(a == prefix or a.startswith(prefix + "=") or a.startswith(prefix) for a in args)


def test_seed_and_platform_flags():
    args = config.get_default_stealth_args(seed=12345, platform="windows", screen=None)
    assert "--fingerprint=12345" in args
    assert "--fingerprint-platform=windows" in args


def test_storage_quota_formula():
    # Flat 10 GB on every desktop persona (stock-Chrome-coherent; profiles on one disk
    # share a quota), regardless of seed.
    a1 = config.get_default_stealth_args(seed=12345, platform="linux", screen=None)
    assert "--fingerprint-storage-quota=10" in a1
    a2 = config.get_default_stealth_args(seed=1000, platform="linux", screen=None)
    assert "--fingerprint-storage-quota=10" in a2


def test_windows_gets_font_metrics_others_do_not():
    win = config.get_default_stealth_args(seed=1, platform="windows", screen=None)
    assert "--fingerprint-windows-font-metrics" in win
    for plat in ("macos", "linux"):
        a = config.get_default_stealth_args(seed=1, platform=plat, screen=None)
        assert "--fingerprint-windows-font-metrics" not in a


def test_noise_on_by_default():
    # Per-profile render farbling is the engine default now; the SDK no longer forces it off,
    # so canvas/WebGL/audio are unique + stable per seed instead of identical across profiles.
    args = config.get_default_stealth_args(seed=1, platform="linux", screen=None)
    assert "--fingerprint-noise=false" not in args


def test_screen_coherence_flags():
    args = config.get_default_stealth_args(seed=1, platform="linux", screen=(1440, 900))
    assert "--window-size=1440,900" in args
    assert "--fingerprint-screen-width=1440" in args
    assert "--fingerprint-screen-height=900" in args


def test_no_seed_omits_identity_flags():
    args = config.get_default_stealth_args(seed=None, platform="windows", screen=None)
    assert not _has(args, "--fingerprint=")
    assert not _has(args, "--fingerprint-platform")
    assert not _has(args, "--fingerprint-storage-quota")
    # non-identity defaults still present
    assert "--no-first-run" in args


def test_third_party_cookies_allowed():
    args = config.get_default_stealth_args(seed=1, platform="linux", screen=None)
    assert "--fingerprint-allow-3p-cookies" in args


def test_headless_default_keeps_seeded_screen():
    # Startup fallback is a safe common size (not the 800x600 headless-default tell) and
    # does NOT pin the screen -- the per-seed window fit resizes to the seeded screen.
    a = config.get_headless_default_args()
    assert not _has(a, "--fingerprint-screen-width")
    assert not _has(a, "--fingerprint-screen-height")
    assert "--window-size=1280,720" in a
    assert "--window-size=800,600" not in a


def test_build_args_adds_headless_default_only_headless():
    from capiumbrowser import browser
    headless = browser._build_args(1, "windows", True, None, None, None, None, headless=True)
    assert "--window-size=1280,720" in headless
    assert not _has(headless, "--fingerprint-screen-width")
    assert not _has(headless, "--fingerprint-screen-height")
    headed = browser._build_args(1, "windows", True, None, None, None, None, headless=False)
    assert not _has(headed, "--window-size")


def test_build_args_headless_default_yields_to_explicit_screen():
    from capiumbrowser import browser
    a = browser._build_args(1, "windows", True, None, None, None,
                            ["--window-size=2560,1440", "--fingerprint-screen-width=2560",
                             "--fingerprint-screen-height=1440"], headless=True)
    assert a.count("--window-size=2560,1440") == 1
    assert "--window-size=800,600" not in a
    assert "--fingerprint-screen-width=2560" in a
    assert "--fingerprint-screen-height=1440" in a


def test_env_extra_args_parsing():
    # CAPIUM_EXTRA_ARGS: whitespace-separated switches, quotes for a value with spaces,
    # backslashes kept (Windows paths), anything that is not a switch dropped.
    env = {"CAPIUM_EXTRA_ARGS": "--fingerprint-noise=true  "
                                "--user-agent=\"Mozilla/5.0 (X11; Linux x86_64)\" stray "
                                "--name='two words' --load-extension=C:\\ext\\a"}
    assert config.env_extra_args(env) == [
        "--fingerprint-noise=true", "--user-agent=Mozilla/5.0 (X11; Linux x86_64)",
        "--name=two words", "--load-extension=C:\\ext\\a"]
    assert config.env_extra_args({}) == []
    assert config.env_extra_args({"CAPIUM_EXTRA_ARGS": "   "}) == []


def test_build_args_reads_env_extra_args(monkeypatch):
    from capiumbrowser import browser
    monkeypatch.setenv("CAPIUM_EXTRA_ARGS", "--fingerprint-device-memory=8 --window-size=1600,900")
    a = browser._build_args(1, "windows", True, None, None, None,
                            ["--fingerprint-device-memory=16"], headless=True)
    # after the SDK's own switches, before the caller's (the last one wins in the browser)
    assert a.index("--fingerprint=1") < a.index("--fingerprint-device-memory=8")
    assert a.index("--fingerprint-device-memory=8") < a.index("--fingerprint-device-memory=16")
    # a window size from the environment replaces the headless default like a caller's does
    assert "--window-size=1600,900" in a and "--window-size=1280,720" not in a
    # and it applies with the default switches turned off too
    assert "--fingerprint-device-memory=8" in browser._build_args(1, "windows", False, None, None, None, None)
    monkeypatch.delenv("CAPIUM_EXTRA_ARGS")
    assert not _has(browser._build_args(1, "windows", True, None, None, None, None),
                    "--fingerprint-device-memory")
