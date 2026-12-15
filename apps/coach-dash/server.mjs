import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const INDEX_PATH = path.join(__dirname, 'public', 'index.html');

const HOST = process.env.HOST || '127.0.0.1';
const PORT = Number(process.env.PORT || 3001);
const UPSTREAM_URL = (process.env.COACH_UPSTREAM_URL || '').trim();
const DASH_TOKEN = (process.env.COACH_DASH_TOKEN || '').trim();
const CACHE_TTL_MS = Number(process.env.CACHE_TTL_MS || 60_000);
const UPSTREAM_TIMEOUT_MS = Number(process.env.UPSTREAM_TIMEOUT_MS || 10_000);

if (!UPSTREAM_URL) {
  console.error('FATAL: COACH_UPSTREAM_URL is not set.');
  process.exit(1);
}
if (!DASH_TOKEN) {
  console.error('FATAL: COACH_DASH_TOKEN is not set.');
  process.exit(1);
}

const INDEX_HTML = fs.readFileSync(INDEX_PATH, 'utf8');

const cache = new Map();    // key -> { data, fetchedAt }
const inflight = new Map(); // key -> Promise<object>

function stripBase(pathname) {
  if (pathname === '/coach' || pathname === '/coach/') return '/';
  if (pathname.startsWith('/coach/')) return pathname.slice('/coach'.length);
  return pathname;
}

function send(res, status, contentType, body, extraHeaders = {}, isHead = false) {
  res.writeHead(status, {
    'Content-Type': contentType,
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
    ...extraHeaders,
  });
  res.end(isHead ? undefined : body);
}

async function fetchUpstream(days, dateStr) {
  const target = new URL(UPSTREAM_URL);
  target.searchParams.set('days', String(days));
  if (dateStr) target.searchParams.set('date', dateStr);

  const resp = await fetch(target, {
    method: 'GET',
    headers: {
      Authorization: `Bearer ${DASH_TOKEN}`,
      Accept: 'application/json',
    },
    signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
  });

  const text = await resp.text();
  if (!resp.ok) {
    throw new Error(`Upstream HTTP ${resp.status}: ${text.slice(0, 180)}`);
  }
  return JSON.parse(text);
}

async function getSnapshot(days, dateStr, forceRefresh) {
  const key = `${days}:${dateStr || 'today'}`;
  const now = Date.now();
  const cached = cache.get(key);

  if (!forceRefresh && cached && now - cached.fetchedAt < CACHE_TTL_MS) {
    return {
      ...cached.data,
      _meta: {
        cached: true,
        stale: false,
        fetched_at: new Date(cached.fetchedAt).toISOString(),
        cache_age_sec: Math.round((now - cached.fetchedAt) / 1000),
      },
    };
  }

  let promise = inflight.get(key);
  if (!promise) {
    promise = fetchUpstream(days, dateStr).finally(() => inflight.delete(key));
    inflight.set(key, promise);
  }

  try {
    const data = await promise;
    const fetchedAt = Date.now();
    // Refresh LRU order before capping cache size
    cache.delete(key);
    cache.set(key, { data, fetchedAt });
    if (cache.size > 32) {
      const oldestKey = cache.keys().next().value;
      cache.delete(oldestKey);
    }
    return {
      ...data,
      _meta: {
        cached: false,
        stale: false,
        fetched_at: new Date(fetchedAt).toISOString(),
        cache_age_sec: 0,
      },
    };
  } catch (err) {
    if (cached) {
      return {
        ...cached.data,
        _meta: {
          cached: true,
          stale: true,
          fetched_at: new Date(cached.fetchedAt).toISOString(),
          cache_age_sec: Math.round((Date.now() - cached.fetchedAt) / 1000),
          upstream_error: err.message,
        },
      };
    }
    throw err;
  }
}

const server = http.createServer(async (req, res) => {
  if (req.method !== 'GET' && req.method !== 'HEAD') {
    return send(res, 405, 'application/json; charset=utf-8', JSON.stringify({ error: 'Method not allowed' }));
  }

  const isHead = req.method === 'HEAD';
  const url = new URL(req.url || '/', `http://${req.headers.host || 'localhost'}`);
  const route = stripBase(url.pathname);

  if (route === '/health') {
    return send(res, 200, 'text/plain; charset=utf-8', 'ok', { 'Cache-Control': 'no-store' }, isHead);
  }

  if (route === '/') {
    return send(res, 200, 'text/html; charset=utf-8', INDEX_HTML, { 'Cache-Control': 'no-cache' }, isHead);
  }

  if (route === '/api/snapshot') {
    const rawDays = Number(url.searchParams.get('days') || '30');
    const days = Number.isFinite(rawDays) ? Math.max(1, Math.min(Math.trunc(rawDays), 90)) : 30;
    const rawDate = (url.searchParams.get('date') || '').trim();
    const dateStr = /^\d{4}-\d{2}-\d{2}$/.test(rawDate) ? rawDate : '';
    const forceRefresh = url.searchParams.get('refresh') === '1';

    try {
      const payload = await getSnapshot(days, dateStr, forceRefresh);
      return send(
        res,
        200,
        'application/json; charset=utf-8',
        JSON.stringify(payload),
        { 'Cache-Control': 'no-store' },
        isHead
      );
    } catch (err) {
      console.error('[coach-dash] snapshot error:', err.message);
      return send(
        res,
        502,
        'application/json; charset=utf-8',
        JSON.stringify({ error: 'Failed to fetch snapshot from db-pi', detail: err.message }),
        { 'Cache-Control': 'no-store' },
        isHead
      );
    }
  }

  return send(res, 404, 'application/json; charset=utf-8', JSON.stringify({ error: 'Not found' }), {}, isHead);
});

server.listen(PORT, HOST, () => {
  const addr = server.address();
  const boundPort = typeof addr === 'object' && addr ? addr.port : PORT;
  console.log(`coach-dash listening on http://${HOST}:${boundPort} (upstream: ${UPSTREAM_URL})`);
});

for (const sig of ['SIGINT', 'SIGTERM']) {
  process.on(sig, () => server.close(() => process.exit(0)));
}
