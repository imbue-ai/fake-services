// Fake Slack, Linear and Google, each served on a loopback port of its own by one Node process, for
// testing a program that reads the real services: it makes its requests to the real URLs, and
// something in front of it (curl_shim.sh, or whatever the program lets its HTTP client be pointed
// with) sends them to these ports.
//
// A service is served when the seed directory holds its file (slack.json, linear.json, google.json).
// Each service is a module beside this file (slack.mjs, linear.mjs, google.mjs) that exports:
//   name              the service's name; its seed is <name>.json
//   hosts             the Set of API hosts the fake answers for: a request for any other host routed
//                     to the service is answered as not found
//   create(seed, clock) -> {
//     name, hosts     the module's own
//     store          the @emulators/core Store its records live in; an update is applied inside a
//                     snapshot of it, so one that fails leaves the store as it was
//     tokenUsers      Map of each token the seed names to the user it belongs to
//     add(records)    places a seed's or an update's records, throws on one it cannot place, dates
//                     every record from the seed's own dates (never this process's clock), and returns
//                     what it added
//     route(req, url) answers a request for one of its API hosts
//     notFound(url)   what a request for another host is answered with
//     counts()        the record counts for health
//     outcome(json)   what the access log says of an answer, given its JSON (null for one that is
//                     not JSON): {ok, error, result_count}
//     unsupportedKeys(url, json, req)
//                     what a request asked for that the real service has and the fake lacks
//   }
//   limits            the rate limits the real service enforces: its buckets, which of them a request
//                     draws on, and the service's own refusal and headers (see rate_limits.mjs)
// This file settles the one clock every service keeps, seeds and serves the services, rate-limits
// them (rate_limits.mjs), logs every request (access_log.mjs) and answers the control endpoints.
//
// What the fakes add to the @emulators packages:
//   - a seed's records carry absolute timestamps. With `"time_shift": "none"` (the default) they are
//     served as written; with `"time_shift": "to_trial_start"` every one is shifted by
//     (start - anchor) rounded down to whole days on load, so the data ends within the day before
//     the launcher's start whenever it runs, on the weekdays and at the times of day it was
//     written for
//   - an update may write an instant as a relative timestamp, `<step>+HH:MM:SS` with an optional
//     fraction of up to six digits: that long after the last request any fake served while that step
//     ran (the start, when none was). So what an update adds reads as activity between the earlier
//     step's last look and the later step's first, whatever the shift; a later update names an
//     earlier step to refer to a record the update after it added. An update whose newest instant is
//     still in the future is refused with how long to wait
//   - no record carries this process's clock: a date the seed does not state is derived from the seed's
//     own records (each module's settle step)
//   - only the seed's tokens authenticate, and the stores start empty: the emulators' own default
//     workspace is never loaded
//   - a phase mark may give services a fault schedule for that phase, and then each misbehaves on its
//     own as the real one does on a bad day: a rate limit episode with Retry-After, the service's own
//     transient error, an HTML error page (faults.mjs); a service without a schedule in the running
//     phase is not faulted, and a faulted request reaches no service and is marked `fault` in the
//     access log
//   - with `"rate_limits": "real"` (the default) each service refuses a caller who outruns the limits
//     the real service documents, as the real service refuses it, and adds the real service's rate
//     limit headers to its answers; with `"rate_limits": "none"` nothing is limited
//   - an access log (JSONL, one line per request that reaches a fake), which marks every call the
//     fake does not support, and control endpoints on a port of their own
//
// env: SEED_DIR=<directory of <service>.json> CONTROL_PORT=<port> SLACK_PORT=<port> LINEAR_PORT=<port>
//      GOOGLE_PORT=<port> (0 takes a free port) [ACCESS_LOG=<jsonl path>] [START_MS=<epoch ms; the
//      process's own clock when unset>] [RATE_LIMIT_WINDOW_SECONDS=<seconds every rate limit bucket's window lasts; each
//      bucket's own when unset; for a test that waits a window out>] [RATE_LIMIT_BUCKET_LIMITS=<JSON
//      {"<service>:<bucket>": limit} of served buckets, each holding that limit in place of its own; for a test
//      that fills one in a few requests>]
// stdout: one JSON line once every port listens, naming the ports and what was seeded.
// control (the control port only, never logged):
//   GET  /_control/health             {ok, shift_ms, start_at, last_request_at, step_ends, rate_limits,
//                                     faults, faulted, services, counts, unsupported_calls, rate_limited,
//                                     phase, phases};
//                                     step_ends holds {last_request_at, recorded_at} per finished step;
//                                     faults is the running phase's schedule by service, leaving out
//                                     a service that has none; counts.requests,
//                                     unsupported_calls, rate_limited and faulted are the totals,
//                                     rate_limited counting refused requests by "<service>:<bucket>" and
//                                     faulted the requests a fault answered by "<service>:<kind>";
//                                     phases[<phase>] holds {requests, unsupported_calls, rate_limited,
//                                     faulted} of the requests made in that phase alone
//   GET  /_control/state              the stores of the served services, tokens redacted, with the
//                                     health's timing, faults, counts, rate_limited, faulted and phases
//   GET  /_control/changes            what the running phase did to the stores, tokens redacted:
//                                     {phase, since, shift_ms, changes, calls, requests, keyed,
//                                     previous_phase}.
//                                     changes[<service>][<collection>] holds {added, changed, removed}
//                                     against the stores as the phase's mark found them (a changed
//                                     record as {before, after}; a collection nothing touched is left
//                                     out); calls counts the phase's requests other than GET by
//                                     "<METHOD> <host><path>"; requests counts every request of the
//                                     phase, reads, refused and faulted ones included, by service;
//                                     keyed[<service>][<collection>] lists the records a seed or an
//                                     update gave a key; previous_phase is {phase, since, calls,
//                                     requests} of the phase before, null in the first
//   POST /_control/phase              {"name": <phase>, "faults": {<service>: <schedule>}}: every
//                                     request from now on is logged and counted in that phase
//                                     ("agent" until one is marked), the changes are counted from
//                                     here, and each service named in faults (optional) is faulted on
//                                     its schedule counted from here, the others not at all; answers
//                                     {ok, phase, previous}
//   POST /_control/records/<service>?after=<step>
//                                     add an update to a served service (its seed's record collections,
//                                     same time shift) that follows the named step, whose end the
//                                     update's first file records; all of it lands or none does; 409
//                                     with retry_after_seconds while its newest instant is in the future.
//                                     One posted without ?after= follows no step and takes absolute
//                                     timestamps only
//   GET  /_control/log                the access log so far, as a JSON array
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { serve } from "@emulators/core";
import { createAccessLog } from "./access_log.mjs";
import * as google from "./google.mjs";
import * as linear from "./linear.mjs";
import { bucketName, createRateLimits } from "./rate_limits.mjs";
import { createFaults, validateFaults } from "./faults.mjs";
import * as slack from "./slack.mjs";

const MODULES = [slack, linear, google];

const env = process.env;
function fail(message) {
  console.error(`external services launcher: ${message}`);
  process.exit(2);
}
for (const name of ["SEED_DIR", "CONTROL_PORT", ...MODULES.map((m) => `${m.name.toUpperCase()}_PORT`)]) if (!env[name]) fail(`${name} is not set`);
const seeds = {};
for (const { name } of MODULES) {
  const path = join(env.SEED_DIR, `${name}.json`);
  if (existsSync(path)) seeds[name] = JSON.parse(readFileSync(path, "utf-8"));
}
const served = Object.keys(seeds);
if (!served.length) fail(`${env.SEED_DIR} holds no service seed`);

// One clock for every service, since records of one refer to dates in another, and one rate limit
// setting, since a task is written for limits or for none.
const timeShift = (seed) => seed.time_shift ?? "none";
const rateLimitsOf = (seed) => seed.rate_limits ?? "real";
const first = seeds[served[0]];
for (const name of served)
  if (seeds[name].anchor !== first.anchor || timeShift(seeds[name]) !== timeShift(first) || rateLimitsOf(seeds[name]) !== rateLimitsOf(first))
    fail(`the ${name} seed's anchor, time_shift and rate_limits differ from the ${served[0]} seed's`);
if (!["to_trial_start", "none"].includes(timeShift(first))) fail(`time_shift ${JSON.stringify(first.time_shift)} is neither "to_trial_start" nor "none"`);
if (!["real", "none"].includes(rateLimitsOf(first))) fail(`rate_limits ${JSON.stringify(first.rate_limits)} is neither "real" nor "none"`);
// A fault schedule belongs to a phase, set by its mark, so a seed states none.
for (const name of served) if (seeds[name].faults !== undefined) fail(`the ${name} seed states faults, and a schedule is given by the phase mark of each step`);
const rateLimitWindowSeconds = env.RATE_LIMIT_WINDOW_SECONDS ? Number(env.RATE_LIMIT_WINDOW_SECONDS) : undefined;
if (Number.isNaN(rateLimitWindowSeconds) || rateLimitWindowSeconds <= 0) fail(`RATE_LIMIT_WINDOW_SECONDS ${JSON.stringify(env.RATE_LIMIT_WINDOW_SECONDS)} is not a positive number`);
let bucketLimits;
try {
  bucketLimits = JSON.parse(env.RATE_LIMIT_BUCKET_LIMITS || "{}");
} catch {
  fail(`RATE_LIMIT_BUCKET_LIMITS ${JSON.stringify(env.RATE_LIMIT_BUCKET_LIMITS)} is not JSON`);
}
if (bucketLimits === null || typeof bucketLimits !== "object" || Array.isArray(bucketLimits)) fail(`RATE_LIMIT_BUCKET_LIMITS ${JSON.stringify(env.RATE_LIMIT_BUCKET_LIMITS)} is not an object`);
const servedBucketNames = new Set(MODULES.filter((m) => seeds[m.name]).flatMap((m) => Object.keys(m.limits.buckets).map((bucket) => bucketName(m.name, bucket))));
for (const [name, limit] of Object.entries(bucketLimits)) {
  if (!servedBucketNames.has(name)) fail(`RATE_LIMIT_BUCKET_LIMITS names ${JSON.stringify(name)}, which is no bucket of a served service`);
  if (typeof limit !== "number" || limit <= 0) fail(`RATE_LIMIT_BUCKET_LIMITS gives ${name} the limit ${JSON.stringify(limit)}, which is not a positive number`);
}
const anchorMs = Date.parse(first.anchor);
if (Number.isNaN(anchorMs)) fail(`the seed's anchor ${JSON.stringify(first.anchor)} is not a timestamp`);
const launchedAtMs = Date.now();
const startMs = Number(env.START_MS ?? launchedAtMs);
const DAY_MS = 24 * 60 * 60 * 1000;
const shiftMs = timeShift(first) === "none" ? 0 : Math.floor((startMs - anchorMs) / DAY_MS) * DAY_MS;
// The process's clock as the present: the start, advanced by the wall clock since.
const toPresent = (processMs) => startMs + (processMs - launchedAtMs);
// A relative timestamp: `<step>+HH:MM:SS`, with an optional fraction of up to six digits, counted
// from the last request any fake served while that step ran. Null for anything else, an absolute
// timestamp included.
const RELATIVE_RE = /^([a-z0-9][a-z0-9-]*)\+(\d{1,3}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?$/;
function parseRelative(value) {
  const m = typeof value === "string" ? value.match(RELATIVE_RE) : null;
  if (!m) return null;
  const [, step, h, min, s, frac = ""] = m;
  return { step, seconds: (Number(h) * 60 + Number(min)) * 60 + Number(s), fraction: frac.padEnd(6, "0"), text: value };
}
// When each finished step's last request was served (on the present), recorded as the next
// step's update arrives naming it, with when it was recorded; and the step an update under way follows,
// whose last request is known before its entry is made.
const stepEnds = {};
let currentAfter = null;
let currentEndMs = null;
function stepEndMsOf(rel) {
  if (rel.step === currentAfter && currentEndMs !== null) return currentEndMs;
  if (currentAfter === null) throw new Error(`${rel.text} is a relative timestamp, which counts from the end of the step an update follows; this update follows none (POST ...?after=<step>)`);
  if (!stepEnds[rel.step]) throw new Error(`${rel.text} counts from the end of step ${rel.step}, which no update has followed`);
  return stepEnds[rel.step].endMs;
}
const relativeMs = (rel) => stepEndMsOf(rel) + rel.seconds * 1000 + Math.floor(Number(rel.fraction) / 1000);
const clock = {
  shiftMs,
  // The seed's anchor, shifted: the date of last resort for a record nothing else in a seed dates.
  anchor: new Date(anchorMs + shiftMs).toISOString(),
  now: () => toPresent(Date.now()),
  // Whether a value is written as a relative timestamp, which is what marks a Linear issue entry
  // naming a held identifier as an edit rather than a repeat.
  isRelative: (v) => parseRelative(v) !== null,
  iso: (v) => {
    if (!v) return v ?? null;
    const rel = parseRelative(v);
    return new Date(rel ? relativeMs(rel) : Date.parse(v) + shiftMs).toISOString();
  },
  date: (v) => {
    if (!v) return v ?? null;
    const rel = parseRelative(v);
    return new Date(rel ? relativeMs(rel) : Date.parse(`${v}T00:00:00Z`) + shiftMs).toISOString().slice(0, 10);
  },
  slackTs: (ts) => {
    if (!ts) return ts;
    const rel = parseRelative(ts);
    // The fraction of a relative ts is kept as written: it is the per-channel sequence counter the
    // seed's own timestamps use, not a time.
    if (rel) return `${Math.floor(stepEndMsOf(rel) / 1000) + rel.seconds}.${rel.fraction}`;
    const [sec, frac = "000000"] = String(ts).split(".");
    return `${Number(sec) + Math.round(shiftMs / 1000)}.${frac}`;
  },
};
// Every relative timestamp in a document, wherever it sits.
function relativeStampsIn(value, out = []) {
  if (typeof value === "string") {
    const rel = parseRelative(value);
    if (rel) out.push(rel);
  } else if (Array.isArray(value)) for (const v of value) relativeStampsIn(v, out);
  else if (value && typeof value === "object") for (const v of Object.values(value)) relativeStampsIn(v, out);
  return out;
}

const t0 = performance.now();
const services = {};
const seeded = {};
for (const module of MODULES) {
  if (!seeds[module.name]) continue;
  const service = module.create(seeds[module.name], clock);
  services[module.name] = service;
  Object.assign(seeded, service.add(seeds[module.name]));
}
const log = createAccessLog(env.ACCESS_LOG, Object.values(services));
const limiter = createRateLimits({ enabled: rateLimitsOf(first) === "real", now: clock.now, windowSeconds: rateLimitWindowSeconds, bucketLimits });
const faulter = createFaults({ now: clock.now });
// A faulted request is answered before the limiter sees it, as the real service's edge answers before
// its API does, so it draws on no bucket.
const limitedServices = Object.fromEntries(MODULES.filter((m) => services[m.name]).map((m) => [m.name, faulter.guard(limiter.guard(services[m.name], m.limits), m.faults)]));

const redacted = (snapshot) => JSON.parse(JSON.stringify(snapshot, (k, v) => (k === "token" || k === "client_secret" || k === "refresh_token" ? "[redacted]" : v)));
const collectionsOf = (name) => Object.entries(redacted(services[name].store.snapshot()).collections).map(([collection, { items }]) => [collection, items]);
const textById = (items) => new Map(items.map((item) => [item.id, JSON.stringify(item)]));
// The phase the launcher is in and the one before it: when each was marked, how long the access log was
// then, and for the running one every record by id as its JSON text, which is what a record is
// compared by.
const spans = [];
function beginSpan(phase) {
  if (spans.length) delete spans.at(-1).records;
  const records = Object.fromEntries(served.map((name) => [name, Object.fromEntries(collectionsOf(name).map(([collection, items]) => [collection, textById(items)]))]));
  spans.push({ phase, since: new Date().toISOString(), firstLine: log.lines.length, records });
  if (spans.length > 2) spans.shift();
}
beginSpan(log.phase());
function callsIn(span, next) {
  const calls = {};
  for (const line of log.lines.slice(span.firstLine, next?.firstLine)) {
    if (line.method === "GET") continue;
    const key = `${line.method} ${line.url.replace(/^https:\/\//, "").split("?")[0]}`;
    calls[key] = (calls[key] ?? 0) + 1;
  }
  return calls;
}
// Every request of a span by service, reads and refused or faulted ones included, with a served
// service the span did not reach at 0.
function requestsIn(span, next) {
  const requests = Object.fromEntries(served.map((name) => [name, 0]));
  for (const line of log.lines.slice(span.firstLine, next?.firstLine)) requests[line.service] = (requests[line.service] ?? 0) + 1;
  return requests;
}
function changesAnswer() {
  const running = spans.at(-1);
  const previous = spans.length > 1 ? spans[0] : null;
  const changes = {};
  const keyed = {};
  for (const name of served)
    for (const [collection, items] of collectionsOf(name)) {
      const before = running.records[name][collection] ?? new Map();
      const now = textById(items);
      const added = items.filter((item) => !before.has(item.id));
      const changed = items.filter((item) => before.has(item.id) && before.get(item.id) !== now.get(item.id)).map((item) => ({ before: JSON.parse(before.get(item.id)), after: item }));
      const removed = [...before].filter(([id]) => !now.has(id)).map(([, text]) => JSON.parse(text));
      if (added.length || changed.length || removed.length) (changes[name] ??= {})[collection] = { added, changed, removed };
      const withKeys = items.filter((item) => item.seed_key);
      if (withKeys.length) (keyed[name] ??= {})[collection] = withKeys;
    }
  return {
    phase: running.phase,
    since: running.since,
    shift_ms: shiftMs,
    changes,
    calls: callsIn(running),
    requests: requestsIn(running),
    keyed,
    previous_phase: previous ? { phase: previous.phase, since: previous.since, calls: callsIn(previous, running), requests: requestsIn(previous, running) } : null,
  };
}

const counts = () => ({
  ...Object.fromEntries(served.map((name) => [name, services[name].counts()])),
  requests: Object.fromEntries(served.map((name) => [name, log.requestCount(name)])),
});
const iso = (ms) => new Date(ms).toISOString();
const lastRequestMs = () => (log.lastBeganMs() === null ? null : toPresent(log.lastBeganMs()));
const timing = () => ({
  start_at: iso(startMs),
  last_request_at: lastRequestMs() === null ? null : iso(lastRequestMs()),
  step_ends: Object.fromEntries(Object.entries(stepEnds).map(([step, e]) => [step, { last_request_at: iso(e.endMs), recorded_at: iso(e.recordedAtMs) }])),
});
async function control(req) {
  const url = new URL(req.url);
  if (url.pathname === "/_control/health")
    return Response.json({ ok: true, shift_ms: shiftMs, ...timing(), rate_limits: rateLimitsOf(first), faults: faulter.schedules(), faulted: faulter.faults, services: served, counts: counts(), unsupported_calls: log.unsupportedCalls, rate_limited: limiter.rateLimited, phase: log.phase(), phases: log.phases });
  if (url.pathname === "/_control/log") return Response.json(log.lines);
  if (url.pathname === "/_control/changes") return Response.json(changesAnswer());
  if (url.pathname === "/_control/state") {
    return Response.json({
      dumped_at: new Date().toISOString(),
      shift_ms: shiftMs,
      ...timing(),
      rate_limits: rateLimitsOf(first),
      faults: faulter.schedules(),
      faulted: faulter.faults,
      counts: counts(),
      unsupported_calls: log.unsupportedCalls,
      rate_limited: limiter.rateLimited,
      phase: log.phase(),
      phases: log.phases,
      ...Object.fromEntries(served.map((name) => [name, redacted(services[name].store.snapshot())])),
    });
  }
  if (url.pathname === "/_control/phase" && req.method === "POST") {
    let name;
    let faults;
    try {
      ({ name, faults = {} } = await req.json());
    } catch {
      return Response.json({ ok: false, error: "the phase mark is not JSON" }, { status: 400 });
    }
    // A phase names a key of the health's phases, so it is kept to a plain identifier.
    if (typeof name !== "string" || !/^[a-z][a-z0-9_]*$/.test(name)) return Response.json({ ok: false, error: `the phase name ${JSON.stringify(name)} is not a lowercase identifier` }, { status: 400 });
    if (typeof faults !== "object" || faults === null || Array.isArray(faults)) return Response.json({ ok: false, error: "the phase mark's faults is not an object of schedules by service" }, { status: 400 });
    for (const [service, schedule] of Object.entries(faults)) {
      if (!served.includes(service)) return Response.json({ ok: false, error: `the phase mark gives faults for ${JSON.stringify(service)}, which is not served` }, { status: 400 });
      const problem = validateFaults(schedule);
      if (problem) return Response.json({ ok: false, error: `the phase mark's ${service} ${problem}` }, { status: 400 });
    }
    const previous = log.setPhase(name);
    beginSpan(name);
    faulter.setSchedules(faults);
    return Response.json({ ok: true, phase: name, previous });
  }
  const records = url.pathname.match(/^\/_control\/records\/([a-z]+)$/);
  if (records && req.method === "POST") {
    const name = records[1];
    if (!served.includes(name)) return Response.json({ ok: false, error: `the ${name} service was not seeded, so it takes no update` }, { status: 400 });
    let update;
    try {
      update = await req.json();
    } catch {
      return Response.json({ ok: false, error: "the update is not JSON" }, { status: 400 });
    }
    const after = url.searchParams.get("after");
    if (after !== null && !/^[a-z0-9][a-z0-9-]*$/.test(after)) return Response.json({ ok: false, error: `the step name ${JSON.stringify(after)} is not a lowercase identifier` }, { status: 400 });
    // The step this update follows ended with the latest request any fake has served, else at the
    // start; the first file of an update records it, and every later file of the same update reads
    // it back, so a step's services agree on when its activity happened.
    const endMs = after === null ? null : stepEnds[after]?.endMs ?? lastRequestMs() ?? startMs;
    const nowMs = clock.now();
    currentAfter = after;
    currentEndMs = endMs;
    let newestMs;
    try {
      newestMs = Math.max(...relativeStampsIn(update).map(relativeMs));
    } catch (e) {
      currentAfter = currentEndMs = null;
      return Response.json({ ok: false, error: e.message, counts: counts() }, { status: 400 });
    }
    if (newestMs > nowMs) {
      currentAfter = currentEndMs = null;
      const wait = Math.ceil((newestMs - nowMs) / 1000);
      return Response.json({ ok: false, error: `the update's newest instant is ${wait} s in the future; apply it once the step's wait has passed`, retry_after_seconds: wait, after_last_request_at: iso(endMs), now: iso(nowMs), newest: iso(newestMs), counts: counts() }, { status: 409 });
    }
    // An update lands whole or not at all: a half-applied one would leave the fake on data nobody
    // authored. The snapshot holds the live records, which an update may write to in place, so it is
    // kept as text.
    const before = JSON.stringify(services[name].store.snapshot());
    try {
      const added = services[name].add(update);
      if (after !== null) stepEnds[after] ??= { endMs, recordedAtMs: nowMs };
      return Response.json({ ok: true, after, after_last_request_at: endMs === null ? null : iso(endMs), added, counts: counts() });
    } catch (e) {
      services[name].store.restore(JSON.parse(before));
      return Response.json({ ok: false, error: e.message, counts: counts() }, { status: 400 });
    } finally {
      currentAfter = currentEndMs = null;
    }
  }
  return Response.json({ error: "unknown control route" }, { status: 404 });
}

function listen(fetch, port) {
  const server = serve({ fetch, port: Number(port), hostname: "127.0.0.1" });
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    if (server.listening) resolve(server.address().port);
    else server.once("listening", () => resolve(server.address().port));
  });
}
const ports = { control: await listen(control, env.CONTROL_PORT) };
for (const name of served) ports[name] = await listen(log.logged(limitedServices[name]), env[`${name.toUpperCase()}_PORT`]);
console.log(JSON.stringify({ ready: true, ports, shift_ms: shiftMs, seed_ms: Math.round(performance.now() - t0), seeded, counts: counts() }));
