/**
 * config -- default stealth arguments and binary discovery.
 *
 * The capium binary is driven through its `capium` bash wrapper (executablePath), which
 * supports explicit backend selection and platform flags; geoip remains opt-in.
 * This module only builds the *fingerprint-level* Chrome flags and locates that wrapper.
 *
 * The binary handles CDP isolation and console masking, plus the webdriver surface.
 * We launch with plain drivers; detector outcomes still require native host tests.
 */
'use strict';

const fs = require('fs');
const os = require('os');
const path = require('path');

// Playwright/Puppeteer default args to SUPPRESS (ignoreDefaultArgs): these leak automation
// or force a software render.
//   --enable-automation         : exposes navigator.webdriver=true + an automation banner.
//   --enable-unsafe-swiftshader : permits a software fallback. Keep that choice
//                                 explicit instead of inheriting a driver's default.
//                                 The historical 153 package lacked its ICD manifest;
//                                 the 155 packager includes it. Validate drawing in
//                                 the deployed environment for either backend.
//                                 Chromium 159 dropped the AUTOMATIC SwiftShader
//                                 fallback (GPU-less host -> WebGL null). On Linux
//                                 the capium launcher permits it itself; the driver
//                                 filters this switch out of user args too, so it
//                                 cannot be passed through `args` while listed here.
//   --disable-popup-blocking / --disable-ipc-flooding-protection : the drivers
//                                 inject these, but a normal user session leaves
//                                 popup blocking and IPC flood protection ON.
//                                 Bot detectors (rebrowser) probe for both, so
//                                 strip them and keep the browser's real defaults.
//   --hide-scrollbars           : added in headless mode. Zero-width scrollbars are a
//                                 headless tell (FPJS s204 measures an overflow:scroll
//                                 div); desktop users have them.
const IGNORE_DEFAULT_ARGS = [
  '--enable-automation',
  '--enable-unsafe-swiftshader',
  '--disable-popup-blocking',
  '--disable-ipc-flooding-protection',
  '--hide-scrollbars',
];

// The 155 engine selects a seeded screen within these default bounds. The headless
// window is sized PER SEED after launch (fitWindow -> the seed's screen.availWidth/Height),
// giving a coherent maximized viewport < screen for every profile. HEADLESS_VIEWPORT is only
// the brief STARTUP fallback before that fit runs; it must fit the smallest default seeded
// screen (win/linux min is 1280x720), so it is NOT the 800x600 headless-Chrome default tell.
// Explicit screen/window flags take precedence.
const HEADLESS_SCREEN = [1920, 1080];
const HEADLESS_VIEWPORT = [1280, 720];

function getHeadlessDefaultArgs() {
  const [vw, vh] = HEADLESS_VIEWPORT;
  return [
    `--window-size=${vw},${vh}`,
  ];
}

/**
 * Browser switches from the CAPIUM_EXTRA_ARGS environment variable.
 *
 * Lets a deployment add or change a switch without touching code:
 *     CAPIUM_EXTRA_ARGS="--fingerprint-noise=true --fingerprint-device-memory=8"
 * The value is split on whitespace; quote a value that contains spaces
 * (--user-agent="Mozilla/5.0 ..."). Only tokens that begin with "--" are kept, so a stray
 * word cannot open as a page. They are placed after the SDK's own switches and before the
 * launch call's `args`, so a switch written in code for one launch wins over the
 * environment's. The documentation named this variable from 1.2.4 on; before 1.5.0 nothing
 * read it.
 */
function envExtraArgs(env = process.env) {
  const raw = (env && env.CAPIUM_EXTRA_ARGS) || '';
  const out = [];
  for (const match of raw.matchAll(/(?:[^\s"']+|"[^"]*"|'[^']*')+/g)) {
    const token = match[0].replace(/"([^"]*)"|'([^']*)'/g,
      (_all, double, single) => (double !== undefined ? double : single));
    if (token.startsWith('--')) out.push(token);
  }
  return out;
}

function hasScreenOverride(extra) {
  if (!Array.isArray(extra)) return false;
  const keys = ['--window-size', '--fingerprint-screen-width', '--fingerprint-screen-height'];
  return extra.some((a) => typeof a === 'string' && keys.some((k) => a.startsWith(k)));
}

/**
 * Return the default per-launch fingerprint flags.
 *
 * seed:     int identity seed (a stable, coherent device per seed). Random if null.
 * platform: "windows" | "macos" | "linux" | "android" | "ios" -- the OS persona.
 * mobileDevice: optional Android catalog ID; omitted keeps the seed modulo 5 mapping.
 * screen:   null uses the binary's seeded screen and DPR. Development 155 defaults
 *           vary within 1920x1080. Headless starts with an 800x600 window; its screen
 *           remains independent of the viewport. An explicit [w,h] overrides the screen
 *           and startup window, including sizes above the default cap.
 */
function getDefaultStealthArgs(seed = null, platform = 'windows', screen = null, mobileDevice = null, browserBrand = null) {
  const desktopArgs = require('./desktop').brandArgs(browserBrand, platform);
  if (mobileDevice !== null && mobileDevice !== undefined && !['android', 'ios'].includes(platform)) {
    throw new Error("mobileDevice requires platform: 'android' or 'ios'");
  }
  if (['android', 'ios'].includes(platform)) {
    const p = require('./mobile').mobileProfile(seed, mobileDevice, platform);
    const [sw, sh] = screen ? screen.map(v => Math.trunc(Number(v))) : [p.width, p.height];
    return [
      `--fingerprint=${seed}`, `--fingerprint-platform=${platform}`,
      ...(mobileDevice !== null && mobileDevice !== undefined ? [`--fingerprint-mobile-device=${mobileDevice}`] : []),
      '--fingerprint-allow-3p-cookies', '--disable-features=TrackingProtection3pcd',
      '--blink-settings=primaryHoverType=0,availableHoverTypes=0,' +
        'primaryPointerType=2,availablePointerTypes=2,maxTouchPoints=5,' +
        'viewportEnabled=true,viewportMetaEnabled=true,shrinksViewportContentToFit=true',
      '--touch-events=enabled', '--enable-viewport',
      // Per-profile render noise ON (engine default), same as desktop: mobile canvas/WebGL/audio
      // are unique + stable per seed instead of identical across profiles on one host.
      '--no-first-run', '--no-default-browser-check',
      `--window-size=${sw},${sh}`,
      ...(platform === 'ios' ? [`--user-agent=${p.user_agent}`, '--capium-preserve-user-agent'] : []),
      ...(screen ? [`--fingerprint-screen-width=${sw}`, `--fingerprint-screen-height=${sh}`] : []),
    ];
  }
  const args = [];
  if (seed !== null && seed !== undefined) {
    const s = Math.trunc(Number(seed));
    args.push(`--fingerprint=${s}`);
    if (platform) args.push(`--fingerprint-platform=${platform}`);
    // Storage quota: navigator.storage.estimate().quota otherwise reports the real
    // host disk, which leaks disk size and links every profile on one machine (same
    // disk -> same quota), and on Windows it is UNSPOOFED because no bash wrapper runs
    // there. Pin a flat 10 GB -- the value stock Chrome reports (verified on real
    // hardware), and a quota real profiles on a shared disk would agree on. On
    // Linux/macOS the wrapper sees this flag (HAVE_QUOTA=1) and defers to it.
    args.push('--fingerprint-storage-quota=10');
  }
  args.push(
    // Third-party cookies. Current binaries use Chrome's own default with no switch
    // (allowed in normal browsing), so --fingerprint-allow-3p-cookies changes nothing
    // there; it stays for binaries up to 1.4.4, which blocked them without it.
    // --disable-features=... has a second job: a later --disable-features replaces the
    // driver's own list, which would otherwise switch off Chrome defaults a site can
    // see (Playwright's list has ThirdPartyStoragePartitioning and HttpsUpgrades in
    // it). Do not remove it without replacing that effect.
    '--fingerprint-allow-3p-cookies',
    '--disable-features=TrackingProtection3pcd',
    // (The Protected Audience/FLEDGE + CpuPerformance navigator surface is trimmed to
    // match real Chrome in the BINARY -- runtime_features.cc, gated on --fingerprint --
    // not here, because Playwright manages --disable-blink-features and drops a
    // user-supplied one.)
    // present a desktop mouse (fine pointer + hover), not a touch device
    '--blink-settings=primaryHoverType=2,availableHoverTypes=2,' +
      'primaryPointerType=4,availablePointerTypes=4',
    '--no-first-run',
    '--no-default-browser-check',
    // Engine 155 honors the requested execution world by default. Its console
    // event policy is independent of page evaluation: since engine 159 the mask
    // is on in the engine with no switch here (a driven browser reads like Chrome
    // with nothing attached; --disable-console-mask shows the client and delivers
    // console events, for scripts that listen to the console). Engine 153 retains the
    // older default isolation behavior; --capium-isolate-cdp-eval explicitly
    // requests that legacy mode on 155. See docs/SDK-GPU-AUDIT.md for measured
    // page-global, object-handle and binding compatibility.
  );
  // Canvas/WebGL/audio: the engine keeps canvas and WebGL readbacks exact (the host's real
  // image) where the host can render the profile truthfully -- a Windows profile on Windows
  // or a macOS profile on macOS, under a GPU of the host's maker (on a Windows host a Windows
  // profile names a GPU of that maker) -- and varies them per seed elsewhere: a profile of
  // another OS, no hardware GPU, every Linux host, phone profiles. Audio is exact when the
  // profile's CPU family is the host's and varied per seed otherwise (a varied sum reads as
  // altered audio). args: ['--fingerprint-noise=audio'] varies audio for every profile;
  // '=true' varies pixels and audio on every host and keeps the seed's own GPU (the
  // 1.4.2-1.4.4 behaviour); '=false' never varies. CAPIUM_EXTRA_ARGS takes the same switch.
  // A desktop profile also answers for Widevine as Chrome does, with no Widevine library
  // ('--disable-spoofing=widevine': "not supported", as through 1.4.4).
  // A Windows persona's font metrics must match real Windows (needs Windows fonts
  // present on the host); harmless elsewhere, so gate it to the windows persona.
  if (platform === 'windows') args.push('--fingerprint-windows-font-metrics');
  // Screen/viewport coherence: in a headless container the persona's seed-derived
  // screen (e.g. 2560x1080) mismatches the actual small browser viewport (e.g.
  // 945x939) -- browserscan flags "screen dimensions don't match viewport" as a
  // virtual machine. Pin the spoofed screen to a window we also size, so
  // --window-size requests the outer window; the inner viewport excludes Chrome's
  // frame/UI and must be measured rather than assumed equal to screen dimensions.
  if (screen) {
    const sw = Math.trunc(Number(screen[0]));
    const sh = Math.trunc(Number(screen[1]));
    args.push(`--window-size=${sw},${sh}`);
    args.push(`--fingerprint-screen-width=${sw}`);
    args.push(`--fingerprint-screen-height=${sh}`);
  }
  return args.concat(desktopArgs);
}

/** A fresh random identity seed. */
function newSeed() {
  return 1 + Math.floor(Math.random() * (2 ** 31 - 2));
}

/** Stable, unique-per-machine seed, persisted in CAPIUM_HOME/machine-seed (random on first use,
 *  never derived from hardware so it leaks nothing). Keeps a machine's no-seed identity
 *  consistent across launches instead of colliding on the engine's built-in default. */
function machineSeed() {
  const os = require('os'), fs = require('fs'), path = require('path');
  const home = process.env.CAPIUM_HOME || path.join(os.homedir(), '.capium');
  const p = path.join(home, 'machine-seed');
  try { const v = parseInt(fs.readFileSync(p, 'utf8').trim(), 10); if (v > 0) return v; } catch (e) { /* first use */ }
  const s = 1 + Math.floor(Math.random() * (2 ** 31 - 2));
  try { fs.mkdirSync(home, { recursive: true }); fs.writeFileSync(p, String(s)); } catch (e) { /* ephemeral ok */ }
  return s;
}

/** Stable seed unique to this (machine, profile) pair -- a hash of the machine seed and the
 *  profile directory. Each persistent profile gets a distinct, consistent fingerprint so no two
 *  profiles collide (not the same path on different machines, nor different profiles on one host). */
function profileSeed(userDataDir) {
  const crypto = require('crypto'), path = require('path');
  const base = `${machineSeed()}:${path.resolve(userDataDir)}`;
  return (crypto.createHash('sha256').update(base).digest().readUInt32BE(0) % (2 ** 31 - 1)) + 1;
}

// ---- binary / wrapper discovery -------------------------------------------------------------
// The launch target (handed to the driver as executablePath) differs by OS:
//   * POSIX (Linux/macOS): the `capium` bash wrapper -- it adds the GL/geoip/font flags and
//     execs the real `chrome` engine beside it.
//   * Windows: no wrapper ships; `chrome.exe` is launched directly (the persona flags the SDK
//     passes are enough, and WebGL uses the host GPU).
// Distros extract as a `capium-<version>-<platform>/` directory (tar) or, on Windows, flat --
// the downloader normalizes both into a `capium-*` directory, and discovery GLOBS for those
// rather than pinning version numbers, so a new Chromium version needs no code change here.
//
// npm note: node_modules is volatile (a reinstall wipes it), so unlike the pip SDK the default
// install root is ~/.capium (CAPIUM_HOME overrides). The package dirs are still searched so a
// vendored distro next to the package keeps working.

// The engine binaries the wrapper spawns; they need +x alongside the wrapper itself.
const EXEC_SIBLINGS = ['chrome', 'chrome_crashpad_handler', 'chrome_sandbox', 'chrome-sandbox'];

function wrapperNames() {
  // Launch-target filenames to look for, in priority order, for this OS.
  if (process.platform === 'win32') return ['capium.exe', 'capium.bat', 'capium', 'chrome.exe'];
  return ['capium'];
}

/**
 * True if `d` holds a capium distro (marker files present), so a generic `chrome.exe`
 * found there is ours and not an unrelated system Chrome install.
 */
function isCapiumDir(d) {
  const isDir = (p) => { try { return fs.statSync(p).isDirectory(); } catch { return false; } };
  const isFile = (p) => { try { return fs.statSync(p).isFile(); } catch { return false; } };
  // .capium-build is the downloader's own version stamp: the Windows distro tar is FLAT
  // (chrome.exe at the root, no capium_fonts/BUILD_INFO inside), so the download layer marks
  // the directory it extracted and discovery trusts that mark.
  return isDir(path.join(d, 'capium_fonts')) || isFile(path.join(d, 'BUILD_INFO.txt')) ||
    isFile(path.join(d, '.capium-build'));
}

/**
 * Best-effort `chmod +x` on the wrapper and the engine binaries it spawns (POSIX only).
 *
 * Vendoring the distro through git-on-Windows, a .zip, an npm package, or a Docker COPY
 * routinely strips the Unix execute bit -- which makes the driver fail to launch with the
 * opaque `spawn <path> EACCES`. Self-heal it so a dropped permission bit isn't a hard stop.
 * Returns true if `binPath` is executable afterwards. No-op on Windows (no +x concept).
 */
function ensureExecutable(binPath) {
  if (process.platform === 'win32') return true;
  const d = path.dirname(binPath);
  for (const t of [binPath, ...EXEC_SIBLINGS.map((s) => path.join(d, s))]) {
    try {
      const st = fs.statSync(t);
      if (st.isFile()) fs.chmodSync(t, st.mode | 0o111); // +x for user/group/other
    } catch {}
  }
  try {
    fs.accessSync(binPath, fs.constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

function isExecutable(p) {
  if (process.platform === 'win32') return true;
  try {
    fs.accessSync(p, fs.constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

/** Directories under which distros are searched / installed (in priority order). */
function searchBases() {
  const bases = [];
  if (process.env.CAPIUM_HOME) bases.push(process.env.CAPIUM_HOME);
  bases.push(path.join(os.homedir(), '.capium')); // default install root (survives npm i)
  const here = __dirname; // <pkg>/lib
  bases.push(path.dirname(path.dirname(here))); // node_modules (package parent)
  bases.push(path.dirname(here)); // the package dir itself
  bases.push(process.cwd());
  return bases;
}

function capiumDirsUnder(base) {
  // Extracted distro dirs `capium-*/` under base, newest name first (mirrors the glob sort).
  try {
    return fs
      .readdirSync(base)
      .filter((n) => n.startsWith('capium-'))
      .sort()
      .reverse()
      .map((n) => path.join(base, n))
      .filter((d) => {
        try {
          return fs.statSync(d).isDirectory();
        } catch {
          return false;
        }
      });
  } catch {
    return [];
  }
}

function which(name) {
  const dirs = (process.env.PATH || '').split(path.delimiter).filter(Boolean);
  const exts = process.platform === 'win32'
    ? (process.env.PATHEXT || '.EXE;.BAT;.CMD').split(';').concat([''])
    : [''];
  for (const dir of dirs) {
    for (const ext of exts) {
      const p = path.join(dir, name + ext.toLowerCase());
      try {
        if (fs.statSync(p).isFile()) return p;
      } catch {}
      const p2 = path.join(dir, name);
      try {
        if (fs.statSync(p2).isFile()) return p2;
      } catch {}
    }
  }
  return null;
}

/**
 * Locate the capium launch target (handed to the driver as executablePath).
 *
 * Search order: the explicit `binary` arg, then `CAPIUM_BINARY`, then -- under `CAPIUM_HOME`,
 * `~/.capium`, the package's parent, the package dir, and the CWD -- a flat layout
 * (`<base>/<name>`) or any extracted `capium-*` distro directory (newest first), then PATH.
 * On Windows the target is `chrome.exe`, accepted only next to capium marker files so a
 * system Chrome isn't picked up.
 *
 * A candidate that exists but isn't executable is repaired in place (chmod +x) rather than
 * skipped -- a vendored distro losing its execute bit is a deployment slip, not a missing file.
 *
 * Throws (Error.code === 'ENOENT') when nothing is found -- the download layer catches that.
 */
function findBinary(binary = null) {
  const names = wrapperNames();
  // [candidatePath, containingDir] so a bare chrome.exe can be checked for capium markers.
  const cands = [];
  for (const explicit of [binary, process.env.CAPIUM_BINARY]) {
    if (explicit) cands.push([explicit, path.dirname(path.resolve(explicit))]);
  }
  for (const base of searchBases()) {
    for (const nm of names) cands.push([path.join(base, nm), base]); // flat: <base>/<name>
    for (const d of capiumDirsUnder(base)) {
      for (const nm of names) cands.push([path.join(d, nm), d]); // extracted distro dir
    }
  }
  for (const nm of names) {
    // PATH -- wrapper only, never a system chrome.exe
    if (nm.toLowerCase() === 'chrome.exe') continue;
    const onPath = which(nm);
    if (onPath) cands.push([onPath, path.dirname(onPath)]);
  }

  const foundButUnusable = [];
  const seen = new Set();
  for (const [p, baseDir] of cands) {
    if (!p) continue;
    const ap = path.resolve(p);
    if (seen.has(ap)) continue;
    seen.add(ap);
    try {
      if (!fs.statSync(ap).isFile()) continue;
    } catch {
      continue;
    }
    // Guard a bare chrome.exe: only ours if its dir carries capium markers.
    if (path.basename(ap).toLowerCase() === 'chrome.exe' && !isCapiumDir(baseDir)) continue;
    if (ensureExecutable(ap) || isExecutable(ap)) return ap;
    foundButUnusable.push(ap);
  }
  if (foundButUnusable.length) {
    const f = foundButUnusable[0];
    const err = new Error(
      `found the capium binary at ${f} but it is not executable and \`chmod +x\` did not ` +
        `stick. Run \`chmod +x ${f}\` (and the chrome/chrome_crashpad_handler beside it). If it ` +
        'sits on a noexec mount (common in containers), relocate it to an exec-enabled path.');
    err.code = 'EACCES';
    throw err;
  }
  const err = new Error(
    'capium binary not found. Set CAPIUM_BINARY=/path/to/<capium|chrome.exe>, put the distro ' +
      'under CAPIUM_HOME (default ~/.capium) or next to the package, or add it to PATH.');
  err.code = 'ENOENT';
  throw err;
}

module.exports = {
  getDefaultStealthArgs,
  IGNORE_DEFAULT_ARGS,
  HEADLESS_SCREEN,
  HEADLESS_VIEWPORT,
  getHeadlessDefaultArgs,
  hasScreenOverride,
  envExtraArgs,
  newSeed,
  machineSeed,
  profileSeed,
  findBinary,
  searchBases,
  _ensureExecutable: ensureExecutable,
  _isCapiumDir: isCapiumDir,
  _wrapperNames: wrapperNames,
};
