/** Server-only Python-compatible daily planning. No I/O, credentials or seed output.
 * CPython reference: Modules/_randommodule.c and Lib/random.py, v3.12.12.
 * https://github.com/python/cpython/blob/v3.12.12/Modules/_randommodule.c
 * https://github.com/python/cpython/blob/v3.12.12/Lib/random.py
 *
 * MT19937 algorithm copyright (C) 1997 - 2002, Makoto Matsumoto and
 * Takuji Nishimura, All rights reserved.
 * Redistribution and use in source and binary forms, with or without
 * modification, are permitted provided that the following conditions are met:
 * 1. Redistributions of source code must retain the above copyright notice,
 *    this list of conditions and the following disclaimer.
 * 2. Redistributions in binary form must reproduce the above copyright notice,
 *    this list of conditions and the following disclaimer in the documentation
 *    and/or other materials provided with the distribution.
 * 3. The names of its contributors may not be used to endorse or promote
 *    products derived from this software without specific prior written permission.
 * THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
 * AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
 * IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
 * ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT OWNER OR CONTRIBUTORS BE
 * LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
 * DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
 * SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
 * CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
 * OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
 * OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
 */

const INVALID = 'Invalid schedule configuration';
const HEX_SEED = /^[0-9a-fA-F]{32,128}$/;
const TIME = /^(?:[01]\d|2[0-3]):[0-5]\d$/;
const DATE = /^\d{4}-\d{2}-\d{2}$/;
const QUIET_MINUTES = 5 * 60;
const ACTIVE_MINUTES = 1440 - QUIET_MINUTES;

function reject() { throw new Error(INVALID); }

function checkedDate(value) {
  if (typeof value !== 'string' || !DATE.test(value) || value.startsWith('0000-')) reject();
  const parsed = new Date(`${value}T00:00:00.000Z`);
  if (!Number.isFinite(parsed.getTime()) || parsed.toISOString().slice(0, 10) !== value) reject();
  return parsed;
}

function checkedSchedule(schedule) {
  if (!schedule || typeof schedule !== 'object' || Array.isArray(schedule)) reject();
  const mode = schedule.mode === undefined ? 'fixed' : schedule.mode;
  if (mode !== 'fixed' && mode !== 'random_daily') reject();
  if (mode === 'random_daily') {
    if (typeof schedule.random_seed !== 'string' || !HEX_SEED.test(schedule.random_seed)) reject();
    if (!Number.isInteger(schedule.daily_target) || schedule.daily_target < 1 || schedule.daily_target > 20) reject();
    if (!Number.isInteger(schedule.minimum_gap_minutes) || schedule.minimum_gap_minutes < 1 || schedule.minimum_gap_minutes > 1440) reject();
  } else {
    if (!Array.isArray(schedule.slots) || schedule.slots.length < 1 || schedule.slots.length > 1440
        || schedule.slots.some(slot => typeof slot !== 'string' || !TIME.test(slot))
        || new Set(schedule.slots).size !== schedule.slots.length) reject();
    if (schedule.daily_target !== undefined && (!Number.isInteger(schedule.daily_target)
        || schedule.daily_target < 1 || schedule.daily_target > 20)) reject();
    if (schedule.minimum_gap_minutes !== undefined && (!Number.isInteger(schedule.minimum_gap_minutes)
        || schedule.minimum_gap_minutes < 1 || schedule.minimum_gap_minutes > 1440)) reject();
  }
  const timezone = schedule.timezone === undefined ? 'Asia/Shanghai' : schedule.timezone;
  if (typeof timezone !== 'string' || timezone.length > 100 || !timezone.length || /^[+-]/.test(timezone)) reject();
  try { new Intl.DateTimeFormat('en-CA', { timeZone: timezone }).format(new Date(0)); }
  catch { reject(); }
  return { mode, timezone };
}

function candidates(schedule) {
  const count = schedule.daily_target;
  const gap = schedule.minimum_gap_minutes;
  // Math.floor also matches Python // when the intermediate value is negative.
  let jitter = Math.floor((Math.floor(ACTIVE_MINUTES / count) - gap) / 2);
  if (jitter < 1) reject();
  // Fifteen daily posts retain at most five slots in any rolling six hours.
  // Six centres span 380 minutes, so +/-10 keeps the first and sixth >=360 apart.
  if (count === 15) jitter = Math.min(jitter, 10);
  return Array.from({ length: count }, (_, index) => {
    const centre = Math.floor((index * ACTIVE_MINUTES + ACTIVE_MINUTES / 2) / count);
    const options = [];
    for (let minute = centre - jitter; minute <= centre + jitter; minute++) {
      if (minute >= 0 && minute < ACTIVE_MINUTES && minute % 60 !== 0) options.push(minute);
    }
    if (options.length < 2) reject();
    return options;
  });
}

class PythonRandom {
  constructor(positiveSeed) {
    const key = [];
    do {
      key.push(Number(positiveSeed & 0xffffffffn));
      positiveSeed >>= 32n;
    } while (positiveSeed);
    this.state = new Uint32Array(624);
    this.state[0] = 19650218;
    for (let i = 1; i < 624; i++) {
      const prior = this.state[i - 1];
      this.state[i] = (Math.imul(1812433253, prior ^ (prior >>> 30)) + i) >>> 0;
    }
    let i = 1, j = 0;
    for (let k = Math.max(624, key.length); k > 0; k--) {
      const prior = this.state[i - 1];
      this.state[i] = ((this.state[i] ^ Math.imul(prior ^ (prior >>> 30), 1664525)) + key[j] + j) >>> 0;
      i++; j++;
      if (i >= 624) { this.state[0] = this.state[623]; i = 1; }
      if (j >= key.length) j = 0;
    }
    for (let k = 623; k > 0; k--) {
      const prior = this.state[i - 1];
      this.state[i] = ((this.state[i] ^ Math.imul(prior ^ (prior >>> 30), 1566083941)) - i) >>> 0;
      i++;
      if (i >= 624) { this.state[0] = this.state[623]; i = 1; }
    }
    this.state[0] = 0x80000000;
    this.index = 624;
  }

  next32() {
    const mt = this.state;
    if (this.index >= 624) {
      const twist = (left, right) => {
        const joined = (left & 0x80000000) | (right & 0x7fffffff);
        return (joined >>> 1) ^ ((joined & 1) ? 0x9908b0df : 0);
      };
      let i = 0;
      for (; i < 227; i++) mt[i] = mt[i + 397] ^ twist(mt[i], mt[i + 1]);
      for (; i < 623; i++) mt[i] = mt[i - 227] ^ twist(mt[i], mt[i + 1]);
      mt[623] = mt[396] ^ twist(mt[623], mt[0]);
      this.index = 0;
    }
    let value = mt[this.index++];
    value ^= value >>> 11;
    value ^= (value << 7) & 0x9d2c5680;
    value ^= (value << 15) & 0xefc60000;
    value ^= value >>> 18;
    return value >>> 0;
  }

  randbelow(size) {
    // Candidate arrays have <=1440 entries, so Python's getrandbits fast path
    // consumes exactly one 32-bit MT word each try, keeping its HIGH k bits.
    const bits = 32 - Math.clz32(size);
    let value;
    do { value = this.next32() >>> (32 - bits); } while (value >= size);
    return value;
  }
}

function formatMinute(minute) {
  return `${String(Math.floor(minute / 60)).padStart(2, '0')}:${String(minute % 60).padStart(2, '0')}`;
}

async function dailyPlan(dateYYYYMMDD, schedule) {
  checkedDate(dateYYYYMMDD);
  const { mode } = checkedSchedule(schedule);
  if (mode === 'fixed') return { slots: [...schedule.slots].sort(), quiet_window: null };
  const options = candidates(schedule);
  const material = `random-daily-v2:${dateYYYYMMDD}:${schedule.random_seed.toLowerCase()}`;
  const bytes = new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(material)));
  const seed = bytes.reduce((value, byte) => (value << 8n) | BigInt(byte), 0n);
  const random = new PythonRandom(seed);
  // The first draw reserves one uninterrupted local-day window, including
  // 00:00–05:00 and 19:00–24:00. Expand the remaining 19 hours around it.
  const quietStart = random.randbelow(ACTIVE_MINUTES + 1);
  return {
    slots: options.map(window => {
      const minute = window[random.randbelow(window.length)];
      return formatMinute(minute >= quietStart ? minute + QUIET_MINUTES : minute);
    }),
    quiet_window: {
      start: formatMinute(quietStart),
      end: formatMinute(quietStart + QUIET_MINUTES),
      duration_minutes: QUIET_MINUTES,
    },
  };
}

/** Same HH:MM plan as xautoposter.scheduling.daily_slots for one local date. */
export async function dailySlots(dateYYYYMMDD, schedule) {
  return (await dailyPlan(dateYYYYMMDD, schedule)).slots;
}

/** Public, seed-free quiet window for one local date; fixed plans return null. */
export async function dailyQuietWindow(dateYYYYMMDD, schedule) {
  return (await dailyPlan(dateYYYYMMDD, schedule)).quiet_window;
}

/** Local calendar date is independent of the Worker/Node execution timezone. */
export function localDate(now = new Date(), timezone = 'Asia/Shanghai') {
  if (!(now instanceof Date) || !Number.isFinite(now.getTime())) reject();
  let parts;
  try {
    parts = new Intl.DateTimeFormat('en-CA', {
      timeZone: timezone, calendar: 'gregory', numberingSystem: 'latn',
      year: 'numeric', month: '2-digit', day: '2-digit',
    }).formatToParts(now);
  } catch { reject(); }
  const fields = Object.fromEntries(parts.map(part => [part.type, part.value]));
  const date = `${fields.year.padStart(4, '0')}-${fields.month}-${fields.day}`;
  checkedDate(date);
  return date;
}

/** Public overview contract. Never includes random_seed or RNG state. */
export async function dailySchedule(schedule, now = new Date()) {
  const { mode, timezone } = checkedSchedule(schedule);
  const today = localDate(now, timezone);
  const next = checkedDate(today);
  next.setUTCDate(next.getUTCDate() + 1);
  const tomorrow = next.toISOString().slice(0, 10);
  const dates = [today, tomorrow];
  const plans = await Promise.all(dates.map(date => dailyPlan(date, schedule)));
  return {
    days: dates.map((date, index) => ({ date, ...plans[index] })),
    mode,
    daily_target: schedule.daily_target ?? schedule.slots.length,
    minimum_gap_minutes: schedule.minimum_gap_minutes ?? null,
    timezone,
  };
}
