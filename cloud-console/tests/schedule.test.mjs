import assert from 'node:assert/strict';
import { createHash, webcrypto } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { dailySlots, dailyQuietWindow, dailySchedule, localDate } from '../schedule.mjs';

if (!globalThis.crypto) globalThis.crypto = webcrypto;
const fixture = JSON.parse(await readFile(new URL('./schedule.fixture.json', import.meta.url), 'utf8'));
const normal = fixture.cases.at(-1).schedule;
const minutes = slots => slots.map(slot => Number(slot.slice(0, 2)) * 60 + Number(slot.slice(3)));

for (const [index, expected] of fixture.cases.entries()) {
  test(`Python exact annual plan ${index + 1}: target ${expected.schedule.daily_target}, gap ${expected.schedule.minimum_gap_minutes}`, async () => {
    const digest = createHash('sha256');
    const quietDigest = createHash('sha256');
    const date = new Date(`${expected.start_date}T00:00:00Z`);
    let previous;
    for (let day = 0; day < expected.days; day++) {
      const key = date.toISOString().slice(0, 10);
      const [slots, quiet] = await Promise.all([
        dailySlots(key, expected.schedule), dailyQuietWindow(key, expected.schedule),
      ]);
      if (!day) {
        assert.deepEqual(slots, expected.first_slots);
        assert.deepEqual(quiet, expected.first_quiet_window);
      }
      if (day === expected.days - 1) {
        assert.deepEqual(slots, expected.last_slots);
        assert.deepEqual(quiet, expected.last_quiet_window);
      }
      digest.update(`${key}=${slots.join(',')}\n`, 'ascii');
      quietDigest.update(`${key}=${quiet.start}-${quiet.end}\n`, 'ascii');
      const values = minutes(slots);
      const [quietStart, quietEnd] = minutes([quiet.start, quiet.end]);
      assert.equal(quiet.duration_minutes, 300);
      assert.equal(quietEnd - quietStart, 300);
      assert.ok(quietStart >= 0 && quietEnd <= 1440);
      assert.ok(values.every(minute => minute < quietStart || minute >= quietEnd));
      assert.equal(values.length, expected.schedule.daily_target);
      assert.equal(new Set(values).size, values.length);
      assert.deepEqual(values, [...values].sort((a, b) => a - b));
      for (const minute of values) assert.notEqual(minute % 60, 0);
      for (let i = 1; i < values.length; i++) {
        assert.ok(values[i] - values[i - 1] >= expected.schedule.minimum_gap_minutes);
      }
      if (previous) assert.ok(values[0] + 1440 - previous.at(-1) >= expected.schedule.minimum_gap_minutes);
      previous = values;
      date.setUTCDate(date.getUTCDate() + 1);
    }
    // One compact Python digest commits to every date and every HH:MM slot;
    // no runtime Python dependency and no large plaintext year table needed.
    assert.equal(digest.digest('hex'), expected.plans_sha256);
    assert.equal(quietDigest.digest('hex'), expected.quiet_windows_sha256);
  });
}

test('same date and seed are stable; the date and seed change the normal 15-slot plan', async () => {
  const first = await dailySlots('2026-10-13', normal);
  assert.deepEqual(first, await dailySlots('2026-10-13', structuredClone(normal)));
  assert.deepEqual(first, await dailySlots('2026-10-13', { ...normal, random_seed: normal.random_seed.toUpperCase() }));
  assert.notDeepEqual(first, await dailySlots('2026-10-14', normal));
  assert.notDeepEqual(first, await dailySlots('2026-10-13', { ...normal, random_seed: 'f'.repeat(32) }));
});

test('quiet windows are stable within a local date and vary across dates and seeds', async () => {
  const quiet = await dailyQuietWindow('2026-10-13', normal);
  assert.deepEqual(quiet, await dailyQuietWindow('2026-10-13', structuredClone(normal)));
  assert.deepEqual(quiet, await dailyQuietWindow('2026-10-13', { ...normal, random_seed: normal.random_seed.toUpperCase() }));
  assert.notDeepEqual(quiet, await dailyQuietWindow('2026-10-14', normal));
  assert.notDeepEqual(quiet, await dailyQuietWindow('2026-10-13', { ...normal, random_seed: 'f'.repeat(32) }));
});

test('quiet windows support both ends of the day, including an exact 24:00 end', async () => {
  assert.deepEqual(fixture.boundary_cases.map(item => item.quiet_window.start).sort(), ['00:00', '19:00']);
  for (const expected of fixture.boundary_cases) {
    assert.deepEqual(await dailyQuietWindow(expected.date, expected.schedule), expected.quiet_window);
    assert.deepEqual(await dailySlots(expected.date, expected.schedule), expected.slots);
    const [start, end] = minutes([expected.quiet_window.start, expected.quiet_window.end]);
    assert.ok(minutes(expected.slots).every(minute => minute < start || minute >= end));
  }
});

test('15-post plans preserve at most five posts in any rolling six hours across midnight', async () => {
  const date = new Date('2028-01-01T00:00:00Z');
  const timeline = [];
  for (let day = 0; day < 367; day++) {
    const slots = await dailySlots(date.toISOString().slice(0, 10), normal);
    timeline.push(...minutes(slots).map(minute => day * 1440 + minute));
    date.setUTCDate(date.getUTCDate() + 1);
  }
  for (let i = 5; i < timeline.length; i++) assert.ok(timeline[i] - timeline[i - 5] >= 360);
});

test('today and tomorrow use Shanghai calendar dates even when UTC date differs', async () => {
  const now = new Date('2026-10-12T16:01:00Z');
  assert.equal(localDate(now), '2026-10-13');
  assert.equal(localDate(now, 'UTC'), '2026-10-12');
  const plan = await dailySchedule(normal, now);
  assert.deepEqual(plan.days.map(day => day.date), ['2026-10-13', '2026-10-14']);
  assert.deepEqual(plan.days[0].slots, await dailySlots('2026-10-13', normal));
  assert.deepEqual(plan.days[1].slots, await dailySlots('2026-10-14', normal));
  assert.deepEqual(plan.days[0].quiet_window, await dailyQuietWindow('2026-10-13', normal));
  assert.deepEqual(plan.days[1].quiet_window, await dailyQuietWindow('2026-10-14', normal));
  for (const day of plan.days) {
    assert.deepEqual(Object.keys(day).sort(), ['date', 'quiet_window', 'slots']);
    assert.deepEqual(Object.keys(day.quiet_window).sort(), ['duration_minutes', 'end', 'start']);
  }
  assert.equal(plan.timezone, 'Asia/Shanghai');
  assert.equal(plan.mode, 'random_daily');
  assert.equal(plan.daily_target, 15);
  assert.equal(plan.minimum_gap_minutes, 45);
  assert.deepEqual(Object.keys(plan).sort(), ['daily_target', 'days', 'minimum_gap_minutes', 'mode', 'timezone']);
  assert.ok(!JSON.stringify(plan).includes(normal.random_seed));
});

test('calendar rollover includes leap day and year changes', async () => {
  for (const [instant, dates] of [
    ['2028-02-28T16:01:00Z', ['2028-02-29', '2028-03-01']],
    ['2028-12-30T16:01:00Z', ['2028-12-31', '2029-01-01']],
  ]) assert.deepEqual((await dailySchedule(normal, new Date(instant))).days.map(day => day.date), dates);
});

test('fixed schedules sort existing slots and retain their true fixed label', async () => {
  const fixed = { mode: 'fixed', slots: ['22:00', '08:17', '01:00'], timezone: 'UTC', daily_target: 3, minimum_gap_minutes: 45 };
  assert.deepEqual(await dailySlots('2026-10-13', fixed), ['01:00', '08:17', '22:00']);
  const shown = await dailySchedule(fixed, new Date('2026-10-13T00:01:00Z'));
  assert.equal(shown.mode, 'fixed');
  assert.deepEqual(shown.days[0].slots, ['01:00', '08:17', '22:00']);
  assert.deepEqual(shown.days[0].slots, shown.days[1].slots);
  assert.equal(await dailyQuietWindow('2026-10-13', fixed), null);
  assert.ok(shown.days.every(day => day.quiet_window === null));
  assert.deepEqual(await dailySlots('2026-10-13', { slots: ['23:00', '08:00'] }), ['08:00', '23:00']);
});

test('rejects invalid schedules and impossible spacing without fallback or seed disclosure', async () => {
  const invalid = [
    null, [], {}, { ...normal, mode: 'random' }, { ...normal, mode: null },
    { ...normal, daily_target: true }, { ...normal, daily_target: 0 },
    { ...normal, daily_target: 21 }, { ...normal, daily_target: 1.5 },
    { ...normal, minimum_gap_minutes: true }, { ...normal, minimum_gap_minutes: 0 },
    { ...normal, minimum_gap_minutes: 1441 }, { ...normal, minimum_gap_minutes: 96 },
    { ...normal, minimum_gap_minutes: 75 },
    { ...normal, daily_target: 1, minimum_gap_minutes: 1436 },
    { ...normal, daily_target: 12, minimum_gap_minutes: 118 },
    { ...normal, daily_target: 20, minimum_gap_minutes: 70 },
    { ...normal, random_seed: undefined }, { ...normal, random_seed: 'a'.repeat(31) },
    { ...normal, random_seed: 'a'.repeat(129) }, { ...normal, random_seed: 'x'.repeat(32) },
    { ...normal, timezone: 'invalid/timezone' }, { ...normal, timezone: '' },
    { ...normal, timezone: '+08:00' },
    { mode: 'fixed', slots: [] }, { mode: 'fixed', slots: ['08:00', '08:00'] },
    { mode: 'fixed', slots: ['8:00'] }, { mode: 'fixed', slots: ['24:00'] },
    { mode: 'fixed', slots: ['08:60'] }, { mode: 'fixed', slots: '08:00' },
    { mode: 'fixed', slots: ['08:00'], daily_target: true },
  ];
  for (const schedule of invalid) {
    await assert.rejects(dailySlots('2026-10-13', schedule), error => {
      assert.equal(error.message, 'Invalid schedule configuration');
      assert.ok(!error.message.includes(normal.random_seed));
      return true;
    });
    await assert.rejects(dailyQuietWindow('2026-10-13', schedule), { message: 'Invalid schedule configuration' });
  }
});

test('rejects invalid calendar dates rather than JavaScript-normalizing them', async () => {
  for (const date of ['2026-02-29', '2028-02-30', '2026-13-01', '2026-10-00', '0000-01-01', '2026-1-1', '2026-10-13T00:00:00Z', null]) {
    await assert.rejects(dailySlots(date, normal), { message: 'Invalid schedule configuration' });
  }
  assert.throws(() => localDate(new Date('invalid')), { message: 'Invalid schedule configuration' });
});

test('planning does not call network or replace deterministic selection with Math.random', async () => {
  const fetch = globalThis.fetch, random = Math.random;
  globalThis.fetch = () => { throw new Error('unexpected network'); };
  Math.random = () => { throw new Error('unexpected random fallback'); };
  try {
    const plan = await dailySchedule(normal, new Date('2026-10-13T00:00:00Z'));
    assert.equal(plan.days[0].slots.length, 15);
  } finally {
    globalThis.fetch = fetch;
    Math.random = random;
  }
});
