// Unit tests for config.getDefaultStealthArgs -- the per-launch fingerprint flags. Guards the
// storage-quota formula, per-persona font-metrics gating, and screen coherence. Mirrors the
// Python SDK's tests/test_config_args.py so the two SDKs can't drift apart silently.
'use strict';

const assert = require('node:assert/strict');
const { test } = require('node:test');

const config = require('../lib/config');

const has = (args, prefix) =>
  args.some((a) => a === prefix || a.startsWith(prefix + '=') || a.startsWith(prefix));

test('seed and platform flags', () => {
  const args = config.getDefaultStealthArgs(12345, 'windows', null);
  assert.ok(args.includes('--fingerprint=12345'));
  assert.ok(args.includes('--fingerprint-platform=windows'));
});

test('storage quota formula', () => {
  // Flat 10 GB on every desktop persona (stock-Chrome-coherent; profiles on one disk
  // share a quota), regardless of seed.
  const a1 = config.getDefaultStealthArgs(12345, 'linux', null);
  assert.ok(a1.includes('--fingerprint-storage-quota=10'));
  const a2 = config.getDefaultStealthArgs(1000, 'linux', null);
  assert.ok(a2.includes('--fingerprint-storage-quota=10'));
});

test('windows gets font metrics, others do not', () => {
  const win = config.getDefaultStealthArgs(1, 'windows', null);
  assert.ok(win.includes('--fingerprint-windows-font-metrics'));
  for (const plat of ['macos', 'linux']) {
    const a = config.getDefaultStealthArgs(1, plat, null);
    assert.ok(!a.includes('--fingerprint-windows-font-metrics'), plat);
  }
});

test('per-profile render noise ON by default (engine default; not forced off)', () => {
  const args = config.getDefaultStealthArgs(1, 'linux', null);
  assert.ok(!args.includes('--fingerprint-noise=false'));
});

test('screen coherence flags', () => {
  const args = config.getDefaultStealthArgs(1, 'linux', [1440, 900]);
  assert.ok(args.includes('--window-size=1440,900'));
  assert.ok(args.includes('--fingerprint-screen-width=1440'));
  assert.ok(args.includes('--fingerprint-screen-height=900'));
});

test('default omits forced screen flags (uses per-seed device screen)', () => {
  const args = config.getDefaultStealthArgs(1, 'linux');
  assert.ok(!has(args, '--window-size'));
  assert.ok(!has(args, '--fingerprint-screen-width'));
  assert.ok(!has(args, '--fingerprint-screen-height'));
});

test('explicit screen forces that resolution + window', () => {
  const args = config.getDefaultStealthArgs(1, 'linux', [1920, 1080]);
  assert.ok(args.includes('--window-size=1920,1080'));
  assert.ok(args.includes('--fingerprint-screen-width=1920'));
  assert.ok(args.includes('--fingerprint-screen-height=1080'));
});

test('no seed omits identity flags', () => {
  const args = config.getDefaultStealthArgs(null, 'windows', null);
  assert.ok(!has(args, '--fingerprint='));
  assert.ok(!has(args, '--fingerprint-platform'));
  assert.ok(!has(args, '--fingerprint-storage-quota'));
  // non-identity defaults still present
  assert.ok(args.includes('--no-first-run'));
});

test('third-party cookies allowed', () => {
  const args = config.getDefaultStealthArgs(1, 'linux', null);
  assert.ok(args.includes('--fingerprint-allow-3p-cookies'));
});

test('headless startup bounds keep the seeded screen', () => {
  // Safe common fallback (not the 800x600 headless-default tell); does not pin the screen.
  const a = config.getHeadlessDefaultArgs();
  assert.ok(!has(a, '--fingerprint-screen-width'));
  assert.ok(!has(a, '--fingerprint-screen-height'));
  assert.ok(a.includes('--window-size=1280,720'));
  assert.ok(!a.includes('--window-size=800,600'));
});

test('buildArgs adds the headless default only in headless', () => {
  const { buildArgs } = require('../lib/launch-common');
  const headless = buildArgs({ seed: 1, platform: 'windows', stealthArgs: true, headless: true });
  assert.ok(headless.includes('--window-size=1280,720'));
  assert.ok(!has(headless, '--fingerprint-screen-width'));
  assert.ok(!has(headless, '--fingerprint-screen-height'));
  const headed = buildArgs({ seed: 1, platform: 'windows', stealthArgs: true, headless: false });
  assert.ok(!has(headed, '--window-size'));
});

test('buildArgs headless default yields to an explicit screen', () => {
  const { buildArgs } = require('../lib/launch-common');
  const a = buildArgs({ seed: 1, platform: 'windows', stealthArgs: true,
    extra: ['--window-size=2560,1440', '--fingerprint-screen-width=2560',
      '--fingerprint-screen-height=1440'], headless: true });
  assert.equal(a.filter(x => x === '--window-size=2560,1440').length, 1);
  assert.ok(!a.includes('--window-size=1280,720'));
  assert.ok(a.includes('--fingerprint-screen-width=2560'));
  assert.ok(a.includes('--fingerprint-screen-height=1440'));
});

test('newSeed is a positive 31-bit int', () => {
  for (let i = 0; i < 100; i++) {
    const s = config.newSeed();
    assert.ok(Number.isInteger(s) && s >= 1 && s < 2 ** 31, String(s));
  }
});

test('envExtraArgs parses CAPIUM_EXTRA_ARGS', () => {
  // whitespace-separated switches, quotes for a value with spaces, backslashes kept
  // (Windows paths), anything that is not a switch dropped
  const env = { CAPIUM_EXTRA_ARGS: '--fingerprint-noise=true  '
    + '--user-agent="Mozilla/5.0 (X11; Linux x86_64)" stray '
    + "--name='two words' --load-extension=C:\\ext\\a" };
  assert.deepEqual(config.envExtraArgs(env), [
    '--fingerprint-noise=true', '--user-agent=Mozilla/5.0 (X11; Linux x86_64)',
    '--name=two words', '--load-extension=C:\\ext\\a']);
  assert.deepEqual(config.envExtraArgs({}), []);
  assert.deepEqual(config.envExtraArgs({ CAPIUM_EXTRA_ARGS: '   ' }), []);
});

test('buildArgs reads CAPIUM_EXTRA_ARGS', () => {
  const { buildArgs } = require('../lib/launch-common');
  const saved = process.env.CAPIUM_EXTRA_ARGS;
  process.env.CAPIUM_EXTRA_ARGS = '--fingerprint-device-memory=8 --window-size=1600,900';
  try {
    const a = buildArgs({ seed: 1, platform: 'windows', stealthArgs: true, headless: true,
      extra: ['--fingerprint-device-memory=16'] });
    // after the SDK's own switches, before the caller's (the last one wins in the browser)
    assert.ok(a.indexOf('--fingerprint=1') < a.indexOf('--fingerprint-device-memory=8'));
    assert.ok(a.indexOf('--fingerprint-device-memory=8') < a.indexOf('--fingerprint-device-memory=16'));
    // a window size from the environment replaces the headless default like a caller's does
    assert.ok(a.includes('--window-size=1600,900') && !a.includes('--window-size=1280,720'));
    // and it applies with the default switches turned off too
    assert.ok(buildArgs({ seed: 1, platform: 'windows', stealthArgs: false })
      .includes('--fingerprint-device-memory=8'));
  } finally {
    if (saved === undefined) delete process.env.CAPIUM_EXTRA_ARGS;
    else process.env.CAPIUM_EXTRA_ARGS = saved;
  }
  assert.ok(!has(buildArgs({ seed: 1, platform: 'windows', stealthArgs: true }),
    '--fingerprint-device-memory'));
});
