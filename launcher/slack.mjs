// The fake Slack: @emulators/slack's app and store, with what a seeded fake needs on top. Messages, threads,
// direct messages and ids are inserted straight into the store, so they read the same in every run;
// channels, direct messages and users are dated, and channels peopled, from the seed's messages
// (settle()); an update may edit or delete a held message and rename, archive or thin a held channel
// (changeChannel(), deleteMessage()); Slack methods answer GET; conversations.history takes oldest/latest/inclusive;
// search.messages and search.all read the live store; users.conversations is conversations.list
// narrowed to a user's memberships; a permalink names the workspace's own domain; a member has a
// direct message with themselves; a channel is served with the names it had before. See
// launcher.mjs for the interface this module exports.
import crypto from "node:crypto";
import { Hono, Store, WebhookDispatcher, authMiddleware, cors, createApiErrorHandler, createErrorHandler } from "@emulators/core";
import { getSlackStore, seedFromConfig, slackPlugin } from "@emulators/slack";

export const name = "slack";
export const hosts = new Set(["slack.com"]);
const REAL_URL = "https://slack.com";
// What an error answer points its reader at. Nothing a caller is sent names what is serving it.
const DOCS = "https://api.slack.com/methods";

// Slack's limits, per method and per workspace and app, as its documentation states them
// (docs.slack.dev/apis/web-api/rate-limits and each method's page, read 2026-10-29): Tier 1 "1+ per
// minute", Tier 2 "20+", Tier 3 "50+", Tier 4 "100+". A tier allows its number within any minute plus
// a burst, which Slack does not publish; BURST is the share added for it. The method pages state:
// conversations.history, conversations.replies, conversations.info, users.conversations and
// users.lookupByEmail Tier 3; conversations.list, users.list, search.messages and search.all Tier 2;
// users.info and conversations.members Tier 4; auth.test "special" ("hundreds of requests per
// minute"), held to Tier 4 here. Since 2025-05-29 conversations.history and conversations.replies are
// Tier 1 for a commercially distributed app outside the Slack Marketplace; an internal customer-built
// app keeps Tier 3, and a task's integration is one. Any other method is held to Tier 3.
const PER_MINUTE = { 1: 1, 2: 20, 3: 50, 4: 100 };
const BURST = 0.2;
const METHOD_TIERS = {
  "conversations.history": 3,
  "conversations.replies": 3,
  "conversations.list": 2,
  "conversations.info": 3,
  "conversations.members": 4,
  "users.list": 2,
  "users.info": 4,
  "users.lookupByEmail": 3,
  "users.conversations": 3,
  "search.messages": 2,
  "search.all": 2,
  "auth.test": 4,
};
const tier = (n) => ({ limit: PER_MINUTE[n] + Math.ceil(PER_MINUTE[n] * BURST), windowSeconds: 60, algorithm: "window" });
// A request's token, from the header or, as Slack also takes it, a query or form parameter.
async function tokenOf(req, url) {
  const header = (req.headers.get("authorization") ?? "").replace(/^Bearer\s+/i, "").trim();
  if (header) return header;
  if (url.searchParams.get("token")) return url.searchParams.get("token");
  if (req.method === "GET" || (req.headers.get("content-type") ?? "").includes("json")) return "";
  return new URLSearchParams(await req.clone().text()).get("token") ?? "";
}
// How Slack misbehaves (see faults.mjs): a rate limit refusal is a 429 with Retry-After; a transient
// failure is `internal_error`, which Slack answers with HTTP 200 like any other API error and
// documents as one to retry.
export const faults = {
  rateLimited: (req, url, retryAfterSeconds) => Response.json({ ok: false, error: "ratelimited" }, { status: 429, headers: { "Retry-After": String(retryAfterSeconds) } }),
  transientError: () => Response.json({ ok: false, error: "internal_error" }),
};

// See rate_limits.mjs for what a policy holds. One fake is one workspace, so a method's window is
// shared by every token the seed names. A request with no seeded token is refused by authentication,
// not counted.
export const limits = {
  buckets: { ...Object.fromEntries(Object.entries(METHOD_TIERS).map(([method, n]) => [method, tier(n)])), other: tier(3) },
  async bucketOf(req, url, service) {
    if (!url.pathname.startsWith("/api/") || !service.tokenUsers.has(await tokenOf(req, url))) return [];
    const method = url.pathname.slice(5);
    return [{ bucket: method in METHOD_TIERS ? method : "other", scope: method, cost: 1 }];
  },
  refuse: () => Response.json({ ok: false, error: "ratelimited" }, { status: 429 }),
};

const unknownMethod = (status) => Response.json({ ok: false, error: "unknown_method" }, { status });
// Stable ids: an id derived from the name survives a re-seed and reads the same in every run.
const slackId = (prefix, text) => prefix + crypto.createHash("sha1").update(text).digest("hex").slice(0, 10).toUpperCase();
// What Slack leaves in place of a deleted thread parent: its text, subtype and poster.
const TOMBSTONE = "tombstone";
const TOMBSTONE_TEXT = "This message was deleted.";
const SLACKBOT = "USLACKBOT";
const isPage = (res) => (res.headers.get("content-type") ?? "").includes("text/html");
async function answerOf(res) {
  try {
    return await res.clone().json();
  } catch {
    return null;
  }
}

export function create(seed, clock) {
  const app = new Hono();
  const store = new Store();
  app.onError(createApiErrorHandler(DOCS));
  app.use("*", cors());
  app.use("*", createErrorHandler(DOCS));
  // No fallback user: a token the seed does not name is anonymous.
  app.use("*", authMiddleware(new Map(), undefined, undefined));
  slackPlugin.register(app, store, new WebhookDispatcher(), REAL_URL, new Map());
  app.notFound((c) => c.json({ message: "Not Found", documentation_url: DOCS }, 404));
  const ss = getSlackStore(store);
  const domain = seed.team?.domain ?? "workspace";
  const tokenUsers = new Map((seed.tokens ?? []).map((entry) => [entry.token, entry.user]));

  const isoOfTs = (ts) => new Date(Number(ts) * 1000).toISOString();
  // A thread's latest_reply is its newest reply, whatever order its replies are placed or posted in.
  const newerTs = (held, ts) => (held && Number(held) > Number(ts) ? held : ts);
  const secondsOf = (iso) => Math.floor(Date.parse(iso) / 1000);
  const byTs = (a, b) => Number(a.ts) - Number(b.ts);

  // Dates the channels and users, and gives the channels their members, once a seed's or an
  // update's records are all in: the emulator stamps both with the wall clock and makes every user a
  // member of every channel.
  //   A channel's members are the users who posted in it plus those its `members` names, for a public
  //   channel as for a private one; its creator is its first poster (else the first user it names,
  //   else the first seeded user). A new channel or dm was created, and its topic and purpose set, at
  //   the date its file states, else at its first message, else at the earliest message the fake
  //   holds, else at the anchor.
  //   A new user was last updated at the date their file states as `created`, else at their first
  //   message, else at the earliest message; their last activity is their latest message.
  //   A channel or user that was there before keeps its dates. Reading a public channel needs no
  //   membership, as with a Slack user token, so membership changes what a channel lists, not who
  //   may read it. A member an update's `left` named stays out, whatever they posted before, until
  //   `members` names them again; a tombstone's USLACKBOT is nobody's member.
  function settle(newConversations, newUsers, statedMembers) {
    const messages = ss.messages.all().sort(byTs);
    const floor = messages[0] ? isoOfTs(messages[0].ts) : clock.anchor;
    for (const m of messages) m.created_at = m.updated_at = isoOfTs(m.ts);
    for (const ch of ss.channels.all()) {
      const posted = messages.filter((m) => m.channel_id === ch.channel_id);
      const named = statedMembers.get(ch.channel_id) ?? [];
      const left = new Set(ch.left ?? []);
      const posters = posted.filter((m) => m.subtype !== TOMBSTONE).map((m) => m.user);
      const members = [...new Set([...ch.members, ...named, ...posters])].filter((id) => !left.has(id));
      const stated = newConversations.get(ch.channel_id);
      const creator = stated ? posted[0]?.user ?? named[0] ?? ss.users.all()[0]?.user_id ?? null : ch.creator;
      const created = stated ? clock.iso(stated.created) ?? (posted[0] ? isoOfTs(posted[0].ts) : floor) : ch.created_at;
      Object.assign(ch, {
        members,
        num_members: members.length,
        creator,
        topic: stated ? { ...ch.topic, creator, last_set: secondsOf(created) } : ch.topic,
        purpose: stated ? { ...ch.purpose, creator, last_set: secondsOf(created) } : ch.purpose,
        created_at: created,
        updated_at: created,
      });
    }
    for (const u of ss.users.all()) {
      const own = messages.filter((m) => m.user === u.user_id);
      const fresh = newUsers.get(u.name);
      const updated = fresh ? clock.iso(fresh.created) ?? (own[0] ? isoOfTs(own[0].ts) : floor) : u.created_at;
      Object.assign(u, { created_at: updated, updated_at: updated, last_activity: own.length ? secondsOf(isoOfTs(own.at(-1).ts)) : secondsOf(updated) });
    }
  }

  const isDm = (ch) => Boolean(ch.is_im || ch.is_mpim);
  // A channel by its name: a direct message's name is no channel's, so it never answers to one.
  const namedChannel = (name) => ss.channels.all().find((ch) => !isDm(ch) && ch.name === name);
  const dmOfKey = (key) => ss.channels.all().find((ch) => isDm(ch) && ch.seed_key === key);
  const sameMembers = (a, b) => a.length === b.length && [...a].sort().join(",") === [...b].sort().join(",");

  const user = (ref) => (ss.users.all().find((x) => x.name === ref) ?? ss.users.findOneBy("user_id", ref))?.user_id;
  const memberIds = (what, refs) =>
    refs.map((ref) => {
      const id = user(ref);
      if (!id) throw new Error(`slack ${what} names an unknown member ${ref}`);
      return id;
    });

  // A direct message is Slack's im between two members or its mpim among three or more, read by its
  // members alone, and one at most for a set of members, as Slack keeps it. It is listed only to a
  // token's user, so one with no such member could never be read and is refused. One the trial
  // opened already (conversations.open) takes the dm's key and keeps its id.
  function placeDms(dms, newConversationsOut, statedMembersOut) {
    const tokenIds = [...tokenUsers.values()].map(user).filter(Boolean);
    const team = ss.teams.all()[0];
    for (const d of dms) {
      const what = `dm ${d.key}`;
      if (typeof d.key !== "string" || !d.key) throw new Error(`slack dm needs a key: ${JSON.stringify(d)}`);
      if (dmOfKey(d.key)) throw new Error(`slack ${what} is listed again`);
      if (!Array.isArray(d.members) || d.members.length < 2 || new Set(d.members).size !== d.members.length) throw new Error(`slack ${what} needs two or more distinct members`);
      const ids = memberIds(what, d.members);
      if (!ids.some((id) => tokenIds.includes(id))) throw new Error(`slack ${what} has no member a token belongs to, so nothing could read it`);
      const isMpim = ids.length > 2;
      const held = ss.channels.all().find((ch) => isDm(ch) && sameMembers(ch.members, ids));
      if (held?.seed_key) throw new Error(`slack ${what} has the members of dm ${held.seed_key}`);
      if (held) {
        ss.channels.update(held.id, { seed_key: d.key });
        continue;
      }
      // An im is served under its other party's id (the member no token belongs to, else the
      // second), as Slack names an im in a search match; an mpim under Slack's mpdm- name.
      const other = ids.find((id) => !tokenIds.includes(id)) ?? ids[1];
      const names = ids.map((id) => ss.users.findOneBy("user_id", id).name);
      const rec = ss.channels.insert({
        channel_id: slackId(isMpim ? "G" : "D", [...ids].sort().join("\n")),
        team_id: team.team_id,
        name: isMpim ? `mpdm-${names.join("--")}-1` : other,
        is_channel: false,
        is_private: true,
        is_im: !isMpim,
        is_mpim: isMpim,
        is_open_by_user: Object.fromEntries(ids.map((id) => [id, true])),
        user: isMpim ? undefined : other,
        is_archived: false,
        topic: { value: "", creator: "", last_set: 0 },
        purpose: { value: "", creator: "", last_set: 0 },
        members: ids,
        creator: ids[0],
        num_members: ids.length,
        last_read: {},
        seed_key: d.key,
      });
      newConversationsOut.set(rec.channel_id, d);
      statedMembersOut.set(rec.channel_id, ids);
    }
  }

  // A message Slack would post itself, from the channel's creator (the first seeded user when the
  // channel has none), at the instant the entry states, which no message of the channel may hold.
  function systemMessage(rec, what, key, stamp, fields) {
    const ts = clock.slackTs(stamp);
    if (ss.messages.all().some((m) => m.channel_id === rec.channel_id && m.ts === ts)) throw new Error(`slack ${what}.${key} ${stamp} is the ts of a message the channel holds`);
    const actor = rec.creator ?? ss.users.all()[0].user_id;
    ss.messages.insert({ ts, channel_id: rec.channel_id, user: actor, type: "message", reply_count: 0, reply_users: [], reactions: [], ...fields(actor) });
  }
  const CHANNEL_CHANGE_KEYS = ["left", "renamed_to", "renamed_ts", "archived_ts"];
  // A held channel listed again may change shape, as a held message may be edited: `left` names
  // members who left (and post in it no more until `members` names them again), `renamed_to` with
  // `renamed_ts` renames it and keeps its id, `archived_ts` archives it after its last message. Each
  // leaves what Slack leaves: a channel_name message for a rename and a channel_archive one for an
  // archive (group_name and group_archive in a private channel, as the package's own methods post
  // them), nothing for a leave, which Slack's sidebar counts leave out too. An archived channel
  // takes nothing more, and a rename or an archive is an update's alone.
  function changeChannel(c, rec, changes) {
    const what = `channel ${c.name}`;
    if (rec.is_archived && CHANNEL_CHANGE_KEYS.concat("members").some((key) => c[key] !== undefined)) throw new Error(`slack ${what} is archived and takes no change`);
    if (c.id != null && c.id !== rec.channel_id) throw new Error(`slack ${what} is held under id ${rec.channel_id}, which never changes, and states ${c.id}`);
    const joining = memberIds(what, c.members ?? []);
    if (c.left !== undefined) {
      if (!Array.isArray(c.left)) throw new Error(`slack ${what}.left must be an array of user names`);
      const leaving = memberIds(`${what}.left`, c.left);
      for (const [index, id] of leaving.entries()) {
        if (!rec.members.includes(id)) throw new Error(`slack ${what}.left names ${c.left[index]}, who is no member of it`);
        if (joining.includes(id)) throw new Error(`slack ${what} names ${c.left[index]} in both members and left`);
      }
      const members = rec.members.filter((id) => !leaving.includes(id));
      if (!members.length) throw new Error(`slack ${what}.left would leave it with no member`);
      rec = ss.channels.update(rec.id, { members, num_members: members.length, left: [...new Set([...(rec.left ?? []), ...leaving])] });
      changes.slack_departures += leaving.length;
    }
    if (joining.length && rec.left?.length) rec = ss.channels.update(rec.id, { left: rec.left.filter((id) => !joining.includes(id)) });
    if (c.renamed_to !== undefined || c.renamed_ts !== undefined) {
      if (typeof c.renamed_to !== "string" || !c.renamed_to || c.renamed_ts == null) throw new Error(`slack ${what} is renamed by renamed_to and renamed_ts together`);
      if (c.renamed_to === c.name) throw new Error(`slack ${what} is renamed to its own name`);
      if (namedChannel(c.renamed_to) || dmOfKey(c.renamed_to) || ss.channels.all().some((ch) => isDm(ch) && ch.name === c.renamed_to)) throw new Error(`slack ${what} is renamed to ${c.renamed_to}, which names a conversation the fake holds`);
      const subtype = rec.is_private ? "group_name" : "channel_name";
      systemMessage(rec, what, "renamed_ts", c.renamed_ts, (actor) => ({ subtype, text: `<@${actor}> has renamed the channel from "${c.name}" to "${c.renamed_to}"`, old_name: c.name, name: c.renamed_to }));
      rec = ss.channels.update(rec.id, { name: c.renamed_to, previous_names: [c.name, ...(rec.previous_names ?? [])] });
      changes.slack_renames++;
    }
    if (c.archived_ts != null) {
      const archivedTs = clock.slackTs(c.archived_ts);
      if (ss.messages.all().some((m) => m.channel_id === rec.channel_id && Number(m.ts) >= Number(archivedTs))) throw new Error(`slack ${what} is archived at ${c.archived_ts}, no later than its last message`);
      const subtype = rec.is_private ? "group_archive" : "channel_archive";
      systemMessage(rec, what, "archived_ts", c.archived_ts, (actor) => ({ subtype, text: `<@${actor}> has archived the channel` }));
      ss.channels.update(rec.id, { is_archived: true });
      changes.slack_archives++;
    }
  }
  // A deletion is `{channel, ts, deleted_ts}` and nothing of a message's own. A deleted reply leaves
  // its thread, whose parent's reply_count, reply_users and latest_reply follow (a parent with no
  // reply left heads no thread, and a tombstone with no reply left is gone); a deleted top-level
  // message with no replies is gone; one with replies is left as Slack leaves it, a tombstone from
  // USLACKBOT heading the thread it had. The channel's last change moves to deleted_ts, which
  // client.counts serves as `updated`.
  function deleteMessage(m, ch) {
    const what = `slack message ${m.channel}/${m.ts}`;
    for (const key of ["user", "text", "thread_ts", "edited_ts"]) if (m[key] !== undefined) throw new Error(`${what} states deleted_ts and ${key}; a deletion states channel, ts and deleted_ts alone`);
    const ts = clock.slackTs(m.ts);
    const held = ss.messages.all().find((x) => x.channel_id === ch.channel_id && x.ts === ts);
    if (!held) throw new Error(`${what} states deleted_ts, and the fake holds no such message to delete`);
    if (held.subtype === TOMBSTONE) throw new Error(`${what} was deleted already`);
    const deletedTs = clock.slackTs(m.deleted_ts);
    if (Number(deletedTs) <= Number(ts)) throw new Error(`${what} is deleted at ${m.deleted_ts}, no later than it was posted`);
    const repliesTo = (parentTs) => ss.messages.all().filter((x) => x.channel_id === ch.channel_id && x.thread_ts === parentTs && x.ts !== parentTs);
    if (held.thread_ts && held.thread_ts !== ts) {
      ss.messages.delete(held.id);
      const parent = ss.messages.all().find((x) => x.channel_id === ch.channel_id && x.ts === held.thread_ts);
      const rest = repliesTo(held.thread_ts);
      if (!rest.length && parent.subtype === TOMBSTONE) ss.messages.delete(parent.id);
      else
        ss.messages.update(
          parent.id,
          rest.length
            ? { reply_count: rest.length, reply_users: [...new Set(rest.map((r) => r.user))], latest_reply: rest.map((r) => r.ts).reduce(newerTs) }
            : { reply_count: 0, reply_users: [], latest_reply: undefined, thread_ts: undefined },
        );
    } else if (repliesTo(ts).length) ss.messages.update(held.id, { subtype: TOMBSTONE, text: TOMBSTONE_TEXT, user: SLACKBOT, edited: undefined });
    else ss.messages.delete(held.id);
    ss.channels.update(ch.id, { last_change_ts: newerTs(ch.last_change_ts, deletedTs) });
  }

  function add(cfg) {
    const dms = cfg.dms ?? [];
    const dmKeys = new Set(dms.map((d) => d.key));
    for (const c of cfg.channels ?? []) {
      if (dmKeys.has(c.name) || dmOfKey(c.name)) throw new Error(`slack channel ${c.name} takes the key of a dm`);
      // The package finds a channel to keep by name alone, a direct message's included.
      if (!namedChannel(c.name) && ss.channels.all().some((ch) => isDm(ch) && ch.name === c.name)) throw new Error(`slack channel ${c.name} takes the name a dm is served under`);
    }
    for (const d of dms) if ((cfg.channels ?? []).some((c) => c.name === d.key) || namedChannel(d.key)) throw new Error(`slack dm ${d.key} takes the name of a channel`);
    const newChannelNames = (cfg.channels ?? []).filter((c) => !namedChannel(c.name)).map((c) => c.name);
    const newUsers = new Map((cfg.users ?? []).filter((u) => !ss.users.all().some((x) => x.name === u.name)).map((u) => [u.name, u]));
    // The emulator only renames a team it already has, and answers for a missing one under its own name.
    if (!ss.teams.all()[0]) ss.teams.insert({ team_id: "T" + slackId("", domain), name: cfg.team?.name ?? domain, domain });
    seedFromConfig(store, REAL_URL, {
      team: cfg.team,
      users: (cfg.users ?? []).map((u) => ({ name: u.name, real_name: u.real_name, email: u.email ?? `${u.name}@${domain}.example`, profile: { title: u.title ?? "" } })),
      channels: (cfg.channels ?? []).map((c) => ({ name: c.name, topic: c.topic, is_private: c.is_private })),
      tokens: cfg.tokens,
    });
    for (const u of cfg.users ?? []) {
      const rec = ss.users.all().find((x) => x.name === u.name);
      const id = u.id ?? slackId("U", u.name);
      if (rec.user_id === id) continue;
      const old = rec.user_id;
      ss.users.update(rec.id, { user_id: id, is_bot: Boolean(u.is_bot) });
      for (const ch of ss.channels.all())
        if (ch.members.includes(old) || ch.creator === old)
          ss.channels.update(ch.id, { members: ch.members.map((m) => (m === old ? id : m)), creator: ch.creator === old ? id : ch.creator });
      for (const t of ss.tokens.all()) if (t.user_id === old) ss.tokens.update(t.id, { user_id: id });
    }
    // A channel's id is derived from its name when it is made, and is its own from then on: a held
    // channel keeps it through a rename, and an entry stating another is a mistake.
    const changes = { slack_deletions: 0, slack_renames: 0, slack_archives: 0, slack_departures: 0 };
    for (const c of cfg.channels ?? []) {
      const rec = namedChannel(c.name);
      if (!rec) throw new Error(`slack channel ${c.name} was renamed away by an earlier entry of this file`);
      if (newChannelNames.includes(c.name)) {
        const stated = CHANNEL_CHANGE_KEYS.find((key) => c[key] !== undefined);
        if (stated) throw new Error(`slack channel ${c.name} states ${stated}, and the fake holds no such channel to change`);
        const id = c.id ?? slackId("C", c.name);
        const holder = ss.channels.findOneBy("channel_id", id);
        if (holder && holder.id !== rec.id) throw new Error(`slack channel ${c.name} takes the id ${id} of channel ${holder.name}; a channel renamed away from this name kept it, so state another id`);
        if (rec.channel_id !== id) ss.channels.update(rec.id, { channel_id: id });
      } else changeChannel(c, rec, changes);
    }
    // What a message names its conversation by: a dm's key, a channel's name, or either's id.
    const conversation = (ref) => dmOfKey(ref) ?? namedChannel(ref) ?? ss.channels.findOneBy("channel_id", ref);
    // The records settle() dates afresh, and the members each states, by channel id. A new channel
    // starts with no members: settle() gives it its posters and the users it names.
    const newConversations = new Map();
    const statedMembers = new Map();
    for (const name of newChannelNames) {
      const rec = namedChannel(name);
      rec.members = [];
      newConversations.set(rec.channel_id, (cfg.channels ?? []).find((c) => c.name === name));
    }
    for (const c of cfg.channels ?? []) statedMembers.set(namedChannel(c.renamed_to ?? c.name).channel_id, memberIds(`channel ${c.name}`, c.members ?? []));
    placeDms(dms, newConversations, statedMembers);
    let n = 0;
    let edits = 0;
    for (const m of cfg.messages ?? []) {
      const ch = conversation(m.channel);
      if (!ch) throw new Error(`slack message refers to unknown channel: ${m.channel}`);
      if (ch.is_archived) throw new Error(`slack message ${m.channel}/${m.ts} is in an archived channel, which takes no message`);
      if (m.deleted_ts != null) {
        deleteMessage(m, ch);
        changes.slack_deletions++;
        continue;
      }
      const uid = user(m.user);
      if (!uid) throw new Error(`slack message refers to unknown user: ${m.channel}/${m.user}`);
      if (isDm(ch) && !ch.members.includes(uid)) throw new Error(`slack message ${m.channel}/${m.ts} is from ${m.user}, who is no member of that dm`);
      if ((ch.left ?? []).includes(uid)) throw new Error(`slack message ${m.channel}/${m.ts} is from ${m.user}, who left the channel`);
      const channel_id = ch.channel_id;
      const ts = clock.slackTs(m.ts);
      // A message the fake already holds is edited when the entry says when, and a repeat otherwise.
      const held = ss.messages.all().find((x) => x.channel_id === channel_id && x.ts === ts);
      if (held) {
        if (m.edited_ts == null) throw new Error(`slack message ${m.channel}/${m.ts} repeats a message the fake holds; an edit states edited_ts`);
        if (held.subtype === TOMBSTONE) throw new Error(`slack message ${m.channel}/${m.ts} was deleted, and a deleted message is not edited`);
        const editedTs = clock.slackTs(m.edited_ts);
        if (Number(editedTs) <= Number(ts)) throw new Error(`slack message ${m.channel}/${m.ts} is edited at ${m.edited_ts}, no later than it was posted`);
        ss.messages.update(held.id, { text: m.text, edited: { user: uid, ts: editedTs } });
        edits++;
        continue;
      }
      if (m.edited_ts != null) throw new Error(`slack message ${m.channel}/${m.ts} states edited_ts, and the fake holds no such message to edit`);
      const thread_ts = clock.slackTs(m.thread_ts) ?? undefined;
      const p = thread_ts && thread_ts !== ts ? ss.messages.all().find((x) => x.channel_id === channel_id && x.ts === thread_ts) ?? null : null;
      if (thread_ts && thread_ts !== ts) {
        if (!p) throw new Error(`thread parent missing for ${m.channel}/${m.ts}`);
        // conversations.replies serves a thread parent first, then its replies oldest first.
        if (Number(ts) <= Number(thread_ts)) throw new Error(`slack reply ${m.channel}/${m.ts} is no later than its parent ${m.thread_ts}`);
      }
      ss.messages.insert({ ts, channel_id, user: uid, text: m.text, type: "message", thread_ts, reply_count: 0, reply_users: [], reactions: [] });
      if (p) {
        ss.messages.update(p.id, {
          thread_ts: p.ts,
          reply_count: p.reply_count + 1,
          reply_users: p.reply_users.includes(uid) ? p.reply_users : [...p.reply_users, uid],
          latest_reply: newerTs(p.latest_reply, ts),
        });
      }
      n++;
    }
    settle(newConversations, newUsers, statedMembers);
    return { slack_messages: n, slack_edits: edits, ...changes };
  }

  async function params(req) {
    const url = new URL(req.url);
    const out = Object.fromEntries(url.searchParams);
    if (req.method !== "GET") {
      const text = await req.clone().text();
      if ((req.headers.get("content-type") ?? "").includes("json")) {
        try {
          Object.assign(out, JSON.parse(text));
        } catch {}
      } else Object.assign(out, Object.fromEntries(new URLSearchParams(text)));
    }
    return out;
  }
  const asPost = (req, method, body) =>
    app.fetch(
      new Request(new URL(`/api/${method}`, req.url), {
        method: "POST",
        headers: { authorization: req.headers.get("authorization") ?? "", "content-type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams(body).toString(),
      }),
    );
  async function history(req, p) {
    const all = [];
    let cursor = "";
    do {
      const page = await (await asPost(req, "conversations.history", { channel: p.channel, limit: "1000", cursor })).json();
      if (!page.ok) return Response.json(page);
      all.push(...page.messages);
      cursor = page.response_metadata?.next_cursor;
    } while (cursor);
    const incl = ["true", "1", true].includes(p.inclusive);
    const lo = p.oldest ? Number(p.oldest) : -Infinity;
    const hi = p.latest ? Number(p.latest) : Infinity;
    const kept = all.filter((m) => (incl ? Number(m.ts) >= lo && Number(m.ts) <= hi : Number(m.ts) > lo && Number(m.ts) < hi));
    const limit = Math.min(Number(p.limit) || 100, 1000);
    const start = p.cursor ? kept.findIndex((m) => m.ts === p.cursor) : 0;
    if (start < 0) return Response.json({ ok: false, error: "invalid_cursor" });
    const more = start + limit < kept.length;
    return Response.json({ ok: true, messages: withLatestReply(p.channel, kept.slice(start, start + limit)), has_more: more, pin_count: 0, response_metadata: { next_cursor: more ? kept[start + limit].ts : "" } });
  }
  // Slack serves a thread's parent with latest_reply, the ts of its newest reply, which is how a
  // downloader tells a thread it holds from one that grew; the package serves reply_count alone.
  function withLatestReply(channel_id, messages) {
    return messages.map((m) => {
      if (!(m.reply_count > 0)) return m;
      const held = ss.messages.all().find((x) => x.channel_id === channel_id && x.ts === m.ts);
      return held?.latest_reply ? { ...m, latest_reply: held.latest_reply } : m;
    });
  }
  async function withLatestReplies(res, channel_id) {
    const answer = await answerOf(res);
    if (!answer?.ok || !Array.isArray(answer.messages)) return res;
    answer.messages = withLatestReply(channel_id, answer.messages);
    return Response.json(answer, { status: res.status });
  }
  // A message's permalink as Slack serves it (measured 2026-10-31): on the workspace's own domain, and
  // for any message in a thread, its parent included, naming the thread by `thread_ts`; chat.getPermalink
  // adds the channel as `cid`, a search match does not.
  const permalinkOf = (channelId, m, withChannel) => {
    const link = `https://${domain}.slack.com/archives/${channelId}/p${m.ts.replace(".", "")}`;
    if (!m.thread_ts) return link;
    return `${link}?${new URLSearchParams(withChannel ? { thread_ts: m.thread_ts, cid: channelId } : { thread_ts: m.thread_ts })}`;
  };
  // A date of search's, as [start, end) in epoch seconds: a day (YYYY-MM-DD, today, yesterday), a
  // month (YYYY-MM) or a year (YYYY), read in UTC, which is the zone of every seeded user. today is
  // the trial's present: under a time shift the seed's data ends the day before it.
  function spanOf(value) {
    const DAY = 86400;
    const now = new Date(clock.now());
    const today = Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate()) / 1000;
    const lower = value.toLowerCase();
    if (lower === "today") return [today, today + DAY];
    if (lower === "yesterday") return [today - DAY, today];
    let m = value.match(/^(\d{4})-(\d{2})-(\d{2})$/);
    if (m) {
      const start = Date.UTC(+m[1], +m[2] - 1, +m[3]) / 1000;
      return [start, start + DAY];
    }
    m = value.match(/^(\d{4})-(\d{2})$/);
    if (m) return [Date.UTC(+m[1], +m[2] - 1, 1) / 1000, Date.UTC(+m[1], +m[2], 1) / 1000];
    m = value.match(/^(\d{4})$/);
    return m ? [Date.UTC(+m[1], 0, 1) / 1000, Date.UTC(+m[1] + 1, 0, 1) / 1000] : null;
  }
  // Slack's search operators the fake does not read (is:thread alone is read). A term naming one, an
  // excluded term (-word), a wildcard (word*) or a date the fake cannot read matches nothing and is
  // counted as a gap.
  const UNREAD_OPERATORS = new Set(["to", "with", "has", "is"]);
  const unreadShapeOf = (raw) => {
    if (raw.startsWith('"') || raw.length < 2) return null;
    if (raw.startsWith("-")) return "exclude";
    return raw.endsWith("*") ? "wildcard" : null;
  };
  const unsupportedOf = new WeakMap();
  // search.messages over the live store, so a message posted in the trial is found as a seeded one
  // is. in:@user is the token's user's im with that user; after: and before: exclude the day they name.
  // search.all answers the same messages beside its files and posts, of which the fake holds none.
  async function search(req, p, method) {
    const auth = await (await asPost(req, "auth.test", {})).json();
    if (!auth.ok) return Response.json(auth);
    const keys = [];
    unsupportedOf.set(req, keys);
    const preds = [];
    const words = [];
    // Several in: filters name alternatives, as Slack reads them: a message in any of the named
    // conversations passes. datalib's reply search names up to 20 channels in one query.
    const inChannels = new Set();
    let hasIn = false;
    const dated = (op, value, test) => {
      const span = spanOf(value);
      if (!span) keys.push(`slack:${method}:${op}`);
      preds.push((m) => span !== null && test(Number(m.ts), span));
    };
    for (const raw of String(p.query ?? "").match(/"[^"]+"|\S+/g) ?? []) {
      const term = raw.replace(/^"|"$/g, "");
      const lower = term.toLowerCase();
      const op = raw.startsWith('"') ? null : lower.match(/^([a-z]+):(.+)$/);
      const shape = unreadShapeOf(raw);
      if (shape) {
        keys.push(`slack:${method}:${shape}`);
        preds.push(() => false);
      } else if (op?.[1] === "in") {
        const target = term.slice(3);
        let ch;
        if (target.startsWith("@")) {
          const who = ss.users.all().find((x) => x.name === target.slice(1))?.user_id;
          // The token's own name reads their im with themselves, not every im they are in.
          const isImWithWho = (c) => (who === auth.user_id ? sameMembers(c.members, [who]) : c.members.includes(auth.user_id) && c.members.includes(who));
          ch = ss.channels.all().find((c) => c.is_im && isImWithWho(c));
        } else ch = namedChannel(target.replace(/^#/, "")) ?? ss.channels.findOneBy("channel_id", target.replace(/^<#|(\|[^>]*)?>$/g, ""));
        hasIn = true;
        if (ch) inChannels.add(ch.channel_id);
      } else if (op?.[1] === "from") {
        const who = term.slice(5).replace(/^[<@]+|>$/g, "");
        const u = ss.users.all().find((x) => x.name === who) ?? ss.users.findOneBy("user_id", who);
        preds.push((m) => m.user === u?.user_id);
      } else if (op?.[1] === "after") dated("after", term.slice(6), (ts, [, end]) => ts >= end);
      else if (op?.[1] === "before") dated("before", term.slice(7), (ts, [start]) => ts < start);
      else if (op?.[1] === "on" || op?.[1] === "during") dated(op[1], term.slice(op[1].length + 1), (ts, [start, end]) => ts >= start && ts < end);
      else if (op?.[1] === "is" && lower === "is:thread") {
        // A thread parent and its replies carry thread_ts; a message nobody replied to carries none.
        preds.push((m) => Boolean(m.thread_ts));
      } else if (op && UNREAD_OPERATORS.has(op[1])) {
        keys.push(`slack:${method}:${op[1]}`);
        preds.push(() => false);
      } else {
        words.push(lower);
        preds.push((m) => m.text.toLowerCase().includes(lower));
      }
    }
    if (hasIn) preds.push((m) => inChannels.has(m.channel_id));
    const visible = new Map(ss.channels.all().filter((c) => !c.is_private || c.members.includes(auth.user_id)).map((c) => [c.channel_id, c]));
    const scoreOf = (m) => words.reduce((sum, w) => sum + m.text.toLowerCase().split(w).length - 1, 0);
    const dir = p.sort_dir === "asc" ? 1 : -1;
    const byTime = (a, b) => dir * (Number(a.ts) - Number(b.ts));
    const order = p.sort === "timestamp" ? byTime : (a, b) => dir * (scoreOf(a) - scoreOf(b)) || -(Number(a.ts) - Number(b.ts));
    // A tombstone's text is Slack's placeholder, which search never matches.
    const hits = ss.messages.all().filter((m) => visible.has(m.channel_id) && m.subtype !== TOMBSTONE && preds.every((f) => f(m))).sort(order);
    const count = Math.min(Math.max(Number(p.count) || 20, 1), 100);
    const page = Math.min(Math.max(Number(p.page) || 1, 1), 100);
    const slice = hits.slice((page - 1) * count, page * count);
    const pages = Math.ceil(hits.length / count);
    const team = ss.teams.all()[0]?.team_id;
    const none = { total: 0, paging: { count, total: 0, page, pages: 0 }, pagination: { total_count: 0, page, per_page: count, page_count: 0, first: 0, last: 0 }, matches: [] };
    return Response.json({
      ok: true,
      query: p.query ?? "",
      ...(method === "search.all" ? { files: none, posts: { total: 0, matches: [] } } : {}),
      messages: {
        total: hits.length,
        paging: { count, total: hits.length, page, pages },
        pagination: { total_count: hits.length, page, per_page: count, page_count: pages, first: Math.min((page - 1) * count + 1, hits.length), last: Math.min(page * count, hits.length) },
        matches: slice.map((m) => {
          const ch = visible.get(m.channel_id);
          // An im is named by its other party, as the searching user sees it.
          const channel = { id: ch.channel_id, is_channel: Boolean(ch.is_channel), is_group: Boolean(ch.is_private && !isDm(ch)), is_im: Boolean(ch.is_im), is_mpim: Boolean(ch.is_mpim), is_private: Boolean(ch.is_private), is_shared: false, is_ext_shared: false, is_org_shared: false, is_pending_ext_shared: false, pending_shared: [], name: ch.is_im ? ch.members.find((id) => id !== auth.user_id) ?? ch.name : ch.name };
          return { type: "message", channel, user: m.user, username: ss.users.findOneBy("user_id", m.user)?.name ?? "", ts: m.ts, text: m.text, team, permalink: permalinkOf(ch.channel_id, m) };
        }),
      },
    });
  }
  // users.conversations: the conversations of conversations.list (its `types`, by default public
  // channels alone, and `exclude_archived`) that `user`, else the token's user, is a member of; a
  // conversation that is not public is listed only when the token's user is in it too, as
  // conversations.list lists it. Slack serves these without `is_member` and `num_members`.
  async function userConversations(req, p) {
    const auth = await (await asPost(req, "auth.test", {})).json();
    if (!auth.ok) return Response.json(auth);
    const member = p.user ?? auth.user_id;
    if (!ss.users.findOneBy("user_id", member)) return Response.json({ ok: false, error: "user_not_found" });
    const listed = [];
    let cursor = "";
    do {
      const page = await (await asPost(req, "conversations.list", { types: p.types ?? "public_channel", exclude_archived: p.exclude_archived ?? "false", limit: "1000", cursor })).json();
      if (!page.ok) return Response.json(page);
      listed.push(...page.channels);
      cursor = page.response_metadata?.next_cursor;
    } while (cursor);
    const held = listed.filter((ch) => ss.channels.findOneBy("channel_id", ch.id)?.members.includes(member)).map(({ is_member, num_members, ...ch }) => ch);
    const limit = Math.min(Math.max(Number(p.limit) || 100, 1), 999);
    const start = p.cursor ? held.findIndex((ch) => ch.id === p.cursor) : 0;
    if (start < 0) return Response.json({ ok: false, error: "invalid_cursor" });
    const next = start + limit < held.length ? held[start + limit].id : "";
    return Response.json({ ok: true, channels: held.slice(start, start + limit), response_metadata: { next_cursor: next } });
  }
  // The emulator's user objects lack Slack's `updated`, which the answers of these methods gain from
  // the store (the date settle() gave the user), under the key each answer holds its users in.
  const USER_ANSWERS = { "users.list": "members", "users.info": "user", "users.lookupByEmail": "user" };
  async function withUpdated(res, key) {
    const answer = await answerOf(res);
    if (!answer?.ok || !answer[key]) return res;
    const stamped = (u) => ({ ...u, updated: secondsOf(ss.users.findOneBy("user_id", u.id).updated_at) });
    answer[key] = Array.isArray(answer[key]) ? answer[key].map(stamped) : stamped(answer[key]);
    const headers = new Headers(res.headers);
    headers.delete("content-length");
    return new Response(JSON.stringify(answer), { status: res.status, headers });
  }
  // The package links a permalink to slack.com itself and names no thread for a parent.
  async function withPermalink(res, p) {
    const answer = await answerOf(res);
    if (!answer?.ok) return res;
    const m = ss.messages.all().find((x) => x.channel_id === answer.channel && x.ts === p.message_ts);
    answer.permalink = m ? permalinkOf(answer.channel, m, true) : answer.permalink.replace(/^https:\/\/[^/]+/, `https://${domain}.slack.com`);
    return Response.json(answer, { status: res.status });
  }
  // A reply posted in the trial makes its parent a thread's parent, which Slack serves with its own
  // ts as thread_ts; the package counts the reply alone. The store keeps its newest reply as
  // latest_reply, served by withLatestReply.
  async function markThreadParent(res) {
    const answer = await answerOf(res);
    const thread_ts = answer?.ok ? answer.message?.thread_ts : undefined;
    if (!thread_ts || thread_ts === answer.ts) return;
    const parent = ss.messages.all().find((m) => m.channel_id === answer.channel && m.ts === thread_ts);
    if (parent) ss.messages.update(parent.id, { thread_ts: parent.ts, latest_reply: newerTs(parent.latest_reply, answer.ts) });
  }
  // Slack serves a thread's parent first, then its replies oldest first. The package orders all of
  // them by ts, and a reply posted in a trial whose seed is shifted past the box's clock is stamped
  // before its parent.
  async function withParentFirst(res, channel_id, ts) {
    const answer = await answerOf(res);
    if (!answer?.ok) return res;
    const ordered = [...answer.messages.filter((m) => m.ts === ts), ...answer.messages.filter((m) => m.ts !== ts)];
    answer.messages = withLatestReply(channel_id, ordered);
    return Response.json(answer, { status: res.status });
  }
  // Slack keeps every member an im with themselves, where a message can be tried out of anyone's
  // sight: a message posted to the member's own id lands in it, and conversations.open with that id
  // alone answers it. The package opens an im only with somebody else and refuses both. The im is
  // made when first asked for, under an id derived from the member's, and served under the
  // member's id as an im is under its other party's.
  function ownIm(uid) {
    const held = ss.channels.all().find((ch) => ch.is_im && sameMembers(ch.members, [uid]));
    if (held) return held;
    return ss.channels.insert({
      channel_id: slackId("D", uid),
      team_id: ss.teams.all()[0].team_id,
      name: uid,
      is_channel: false,
      is_private: true,
      is_im: true,
      is_mpim: false,
      is_open_by_user: { [uid]: true },
      user: uid,
      is_archived: false,
      topic: { value: "", creator: "", last_set: 0 },
      purpose: { value: "", creator: "", last_set: 0 },
      members: [uid],
      creator: uid,
      num_members: 1,
      last_read: {},
    });
  }
  // The parameters that name the caller's own im, replaced by its id; null for any other request.
  async function ownImParams(req, url, method, p) {
    const uid = user(tokenUsers.get(await tokenOf(req, url)));
    if (!uid) return null;
    if (method === "chat.postMessage" && p.channel === uid) return { ...p, channel: ownIm(uid).channel_id };
    const users = String(p.users ?? "").split(",").map((id) => id.trim()).filter(Boolean);
    if (method === "conversations.open" && !p.channel && users.length && users.every((id) => id === uid)) {
      const { users: _, ...rest } = p;
      return { ...rest, channel: ownIm(uid).channel_id };
    }
    return null;
  }
  // The package names an im's user as its member other than the caller, so it names none for the
  // caller's own im, where Slack names the caller.
  async function withImUser(res) {
    const answer = await answerOf(res);
    const nameless = [answer?.channel, ...(answer?.channels ?? [])].filter((ch) => ch?.is_im && !ch.user);
    if (!nameless.length) return res;
    for (const ch of nameless) ch.user = ss.channels.findOneBy("channel_id", ch.id)?.user;
    return Response.json(answer, { status: res.status });
  }
  // Slack serves a channel with `previous_names`, the names it had before, empty for one never
  // renamed and absent from an im or mpim; the package serves none. Newest first: Slack's
  // documentation does not state the order.
  async function withPreviousNames(res) {
    const answer = await answerOf(res);
    const held = (ch) => ss.channels.findOneBy("channel_id", ch?.id);
    const channels = [answer?.channel, ...(answer?.channels ?? [])].filter((ch) => held(ch) && !isDm(held(ch)));
    if (!channels.length) return res;
    for (const ch of channels) ch.previous_names = held(ch).previous_names ?? [];
    return Response.json(answer, { status: res.status });
  }
  // The package's conversations.rename keeps no earlier names, so the name a channel had before an
  // ok rename is recorded here as an update's rename records it.
  async function recordRename(res, held) {
    const answer = await answerOf(res);
    if (answer?.ok && held && answer.channel?.name !== held.name)
      ss.channels.update(held.id, { previous_names: [held.name, ...(held.previous_names ?? [])] });
    return res;
  }
  // A request sent on with other parameters, in the encoding it came in: a JSON body's blocks and
  // attachments are lists, which a form carries as text.
  const withParams = (req, method, body) =>
    req.method !== "GET" && (req.headers.get("content-type") ?? "").includes("json")
      ? app.fetch(
          new Request(new URL(`/api/${method}`, req.url), {
            method: "POST",
            headers: { authorization: req.headers.get("authorization") ?? "", "content-type": "application/json" },
            body: JSON.stringify(body),
          }),
        )
      : asPost(req, method, body);
  // client.counts, the unpublished method the Slack client reads its sidebar from: one entry per
  // conversation the token's user is in, with the newest top-level message (latest), the moment the
  // conversation last changed in any way (updated: a message, a reply, an edit or a deletion), and the read mark,
  // which here is the newest message since the fake's users read everything. A downloader that reads
  // it skips the conversations with nothing new instead of asking each one.
  async function clientCounts(req) {
    const auth = await (await asPost(req, "auth.test", {})).json();
    if (!auth.ok) return Response.json(auth);
    const byChannel = new Map();
    for (const m of ss.messages.all()) {
      const entry = byChannel.get(m.channel_id) ?? { latest: null, updated: null };
      if (!m.thread_ts || m.thread_ts === m.ts) entry.latest = newerTs(entry.latest, m.ts);
      entry.updated = newerTs(entry.updated, m.ts);
      if (m.edited?.ts) entry.updated = newerTs(entry.updated, m.edited.ts);
      byChannel.set(m.channel_id, entry);
    }
    const row = (ch) => {
      const entry = byChannel.get(ch.channel_id) ?? { latest: null, updated: null };
      const latest = entry.latest ?? "0.000000";
      const changed = entry.updated ?? latest;
      return { id: ch.channel_id, last_read: latest, latest, updated: ch.last_change_ts ? newerTs(ch.last_change_ts, changed) : changed, history_invalid: "0.000000", mention_count: 0, has_unreads: false };
    };
    const mine = ss.channels.all().filter((ch) => ch.members.includes(auth.user_id) && !ch.is_archived);
    return Response.json({
      ok: true,
      threads: { has_unreads: false, mention_count: 0 },
      channels: mine.filter((ch) => !isDm(ch)).map(row),
      mpims: mine.filter((ch) => ch.is_mpim).map(row),
      ims: mine.filter((ch) => ch.is_im).map(row),
      channel_badges: { channels: 0, dms: 0, app_dms: 0, thread_mentions: 0, thread_unreads: 0 },
      alerts: [],
      saved: { uncompleted_count: 0, uncompleted_overdue_count: 0 },
    });
  }
  async function apiRoute(req, url) {
    const method = url.pathname.slice(5);
    const p = await params(req);
    if (method === "client.counts") return clientCounts(req);
    if (method === "search.messages" || method === "search.all") return search(req, p, method);
    if (method === "users.conversations") return withPreviousNames(await withImUser(await userConversations(req, p)));
    if (method === "conversations.history" && (p.oldest || p.latest)) return history(req, p);
    const own = await ownImParams(req, url, method, p);
    const renaming = method === "conversations.rename" ? ss.channels.findOneBy("channel_id", p.channel) : null;
    const held = renaming && { id: renaming.id, name: renaming.name, previous_names: renaming.previous_names };
    const res = await (own ? withParams(req, method, own) : req.method === "GET" ? asPost(req, method, Object.fromEntries(url.searchParams)) : app.fetch(req));
    if (method in USER_ANSWERS) return withUpdated(res, USER_ANSWERS[method]);
    if (method === "chat.getPermalink") return withPermalink(res, p);
    if (method === "conversations.history") return withLatestReplies(res, p.channel);
    if (method === "conversations.replies") return withParentFirst(res, p.channel, p.ts);
    if (method === "chat.postMessage") await markThreadParent(res);
    if (method === "conversations.info" || method === "conversations.list") return withPreviousNames(await withImUser(res));
    if (method === "conversations.rename") return withPreviousNames(await recordRename(res, held));
    if (method === "conversations.open") return withImUser(res);
    return res;
  }
  async function route(req, url) {
    const isMethod = url.pathname.startsWith("/api/");
    const res = await (isMethod ? apiRoute(req, url) : app.fetch(req));
    // The package underneath serves pages of its own (an inspector, sign-in screens) that say what
    // they are. Real Slack serves no page at an API path, so a page becomes a 404.
    if (isPage(res)) return unknownMethod(404);
    // Slack answers a method it does not have with a 200 that says so, where the package underneath
    // answers a path it does not route with a 404 of its own.
    if (isMethod && res.status === 404 && (await answerOf(res))?.ok === undefined) return unknownMethod(200);
    return res;
  }

  return {
    name,
    hosts,
    store,
    tokenUsers,
    add,
    route,
    notFound: () => unknownMethod(404),
    counts: () => ({ users: ss.users.all().length, channels: ss.channels.all().filter((ch) => !isDm(ch)).length, dms: ss.channels.all().filter(isDm).length, messages: ss.messages.all().length }),
    outcome: (json) => ({ ok: json?.ok ?? null, error: json?.error ?? null, result_count: resultCount(json) }),
    unsupportedKeys: (url, json, req) => (json?.error === "unknown_method" ? [`slack:${url.pathname.replace(/^\/api\//, "")}`] : [...new Set(unsupportedOf.get(req) ?? [])]),
  };
}

function resultCount(json) {
  if (json == null || typeof json !== "object") return null;
  for (const k of ["messages", "channels", "members", "files", "items"]) {
    if (Array.isArray(json[k])) return json[k].length;
    if (Array.isArray(json[k]?.matches)) return json[k].matches.length;
  }
  return null;
}
