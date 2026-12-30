// Sandbox entrypoint for predicted-perps-week-01 (Meridian Perps Momentum).
//
// Deterministic and offline: copies $MAKEFUN_BOT_DIR/PREDICTED.json (default
// /bot) to $MAKEFUN_OUTPUT_DIR/PREDICTED.json (default /output), creating the
// output directory when needed. No network, no randomness, no secrets.
// Exits 0 on success, 1 with a message on stderr when the copy fails.

import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

const PAYLOAD_NAME = 'PREDICTED.json';

function envPath(name: string, fallback: string): string {
  const raw = (process.env[name] ?? '').trim();
  return raw.length > 0 ? raw : fallback;
}

function main(): number {
  const botDir = envPath('MAKEFUN_BOT_DIR', '/bot');
  const outputDir = envPath('MAKEFUN_OUTPUT_DIR', '/output');
  const source = join(botDir, PAYLOAD_NAME);
  const destination = join(outputDir, PAYLOAD_NAME);

  try {
    const payload = readFileSync(source);
    mkdirSync(outputDir, { recursive: true });
    writeFileSync(destination, payload);
  } catch (error) {
    const reason = error instanceof Error ? error.message : String(error);
    console.error(`predicted-perps-week-01: could not copy ${source} to ${destination}: ${reason}`);
    return 1;
  }
  return 0;
}

process.exit(main());
