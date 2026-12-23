#!/bin/bash
# Prepares the run's working directory. Runs only with --scaffold.
# Builds the repository the prompt describes, so the handoff can name real files.
set -e
mkdir -p src/ratelimit src/routes config docs/specs
echo '# login service' > README.md
cat > package.json <<'JSON'
{
  "name": "login-service",
  "private": true,
  "scripts": { "test": "vitest run" },
  "devDependencies": { "typescript": "^5.6.0", "vitest": "^2.1.0" }
}
JSON
cat > config/ratelimit.json <<'JSON'
{ "login": { "capacity": 5, "refillPerSecond": 0.1 } }
JSON
cat > src/ratelimit/bucket.ts <<'TS'
export interface BucketConfig { capacity: number; refillPerSecond: number }

export class TokenBucket {
  private tokens: number
  private last: number

  constructor(private cfg: BucketConfig, private now: () => number = Date.now) {
    this.tokens = cfg.capacity
    this.last = now()
  }

  take(): boolean {
    this.refill()
    if (this.tokens < 1) return false
    this.tokens -= 1
    return true
  }

  private refill(): void {
    const t = this.now()
    const gained = ((t - this.last) / 1000) * this.cfg.refillPerSecond
    this.tokens = Math.min(this.cfg.capacity, this.tokens + gained)
    this.last = t
  }
}
TS
cat > src/routes/login.ts <<'TS'
import limits from '../../config/ratelimit.json'
import { TokenBucket } from '../ratelimit/bucket'

const buckets = new Map<string, TokenBucket>()

export function login(req: { ip: string }, res: { status(code: number): { end(): void } }) {
  let bucket = buckets.get(req.ip)
  if (!bucket) buckets.set(req.ip, (bucket = new TokenBucket(limits.login)))
  if (!bucket.take()) return res.status(429).end()
  return res.status(200).end()
}
TS
cat > docs/specs/rate-limit.md <<'MD'
# Rate limiting for /login

Token bucket per client IP. Limits come from `config/ratelimit.json`.
Bucket state moves to Redis so every pod sees the same counts.
A limited request gets a 429 with a JSON body (shape to be decided).
MD
git init -q .
git add -A
git -c user.name=eval -c user.email=eval@example.invalid commit -qm 'feat: token bucket for the login route'
