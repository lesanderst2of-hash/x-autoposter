/* Build non-credential deployment settings from reviewed provisioning outputs. */
import { displayConfig } from "../trends-agent.mjs";
import { readFile, writeFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { resolve } from "node:path";

export async function deploymentConfig(env, settings) {
  const { hyperdrive_id: id, cache_disabled: disabled, team_domain: team, policy_aud: aud, console_origin: origin } = env;
  if (!/^[a-f0-9]{32}$/.test(id || "") || disabled !== "true"
      || !/^https:\/\/[a-z0-9-]+\.cloudflareaccess\.com$/.test(team || "")
      || !/^[A-Za-z0-9_-]{16,256}$/.test(aud || "")
      || !/^https:\/\/x-autoposter-console\.[a-z0-9-]+\.workers\.dev$/.test(origin || "")) {
    throw new Error("PROVISIONING_OUTPUT_INVALID");
  }
  const schedule = settings?.schedule;
  if (env.ANALYTICS_ACCOUNT_ID && !/^[1-9][0-9]{0,24}$/.test(env.ANALYTICS_ACCOUNT_ID)) {
    throw new Error('ANALYTICS_ACCOUNT_INVALID');
  }
  if (!schedule || schedule.timezone !== "Asia/Shanghai" || schedule.mode !== "random_daily"
      || schedule.daily_target !== 10 || schedule.minimum_gap_minutes !== 45
      || !/^[a-fA-F0-9]{32,128}$/.test(schedule.random_seed || "")) {
    throw new Error("PRODUCTION_SCHEDULE_INVALID");
  }
  return {
    name: "x-autoposter-console", account_id: "44ac2478ce27cab51a0ca088c4032d87",
    main: "console-worker.mjs", compatibility_date: "2026-10-12", compatibility_flags: ["nodejs_compat"],
    workers_dev: true, preview_urls: false,
    observability: { enabled: true, head_sampling_rate: 1 },
    assets: { directory: "./assets", binding: "ASSETS", run_worker_first: true },
    hyperdrive: [{ binding: "HYPERDRIVE", id }],
    vars: {
      ...(env.ANALYTICS_ACCOUNT_ID ? { ANALYTICS_ACCOUNT_ID: env.ANALYTICS_ACCOUNT_ID } : {}),
      OWNER_EMAIL: "you@example.com", TEAM_DOMAIN: team, POLICY_AUD: aud,
      CONSOLE_ORIGIN: origin, HYPERDRIVE_CACHE_DISABLED: "true",
      TRACKING_DISPLAY_JSON: JSON.stringify(displayConfig(JSON.parse(env.TRACKING_DISPLAY_JSON || "{}"))),
      SCHEDULE_JSON: JSON.stringify({ mode: schedule.mode, timezone: schedule.timezone,
        daily_target: schedule.daily_target, minimum_gap_minutes: schedule.minimum_gap_minutes,
        random_seed: schedule.random_seed }),
    },
  };
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    const settings = JSON.parse(await readFile(new URL("../../config/settings.json", import.meta.url), "utf8"));
    const config = await deploymentConfig(process.env, settings);
    await writeFile(new URL("../wrangler.jsonc", import.meta.url), JSON.stringify(config, null, 2) + "\n", { mode: 0o600, flag: "wx" });
    console.log("Deployment configuration prepared; no credentials written.");
  } catch {
    console.error("Deployment configuration refused invalid provisioning or production settings.");
    process.exitCode = 1;
  }
}
