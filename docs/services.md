# What each fake serves

For each service: the calls it answers, the search operators it reads, the rate limits it keeps, how
it fails on a fault schedule, and the calls it counts as unsupported. Each answers a call as the real
service answers it; the header of the service's module (`launcher/slack.mjs`, `launcher/linear.mjs`,
`launcher/google/gmail.mjs`, `launcher/google/calendar.mjs`) is the exact reference for every answer.

The settings named here (`rate_limits`, `time_shift`, a fault schedule) and the counts
(`unsupported_calls`, `rate_limited`, `faulted`) are described in the [README](../README.md).

## Slack

**Calls.** The `@emulators/slack` methods, on GET as well as POST, and `client.counts`, the
unpublished method the Slack client reads its sidebar from.

- A channel's members, public or private, are the users who posted in it and those its `members`
  names, and its creator is its first poster.
- Reading a public channel needs no membership, as with a Slack user token, so any seeded token reads
  every public channel.
- `conversations.history` takes `oldest`, `latest` and `inclusive`.
- `users.conversations` takes `types` (by default `public_channel`), `exclude_archived`, `user` (else
  the token's user), `limit` and `cursor`.
- `search.all` answers the same `messages` as `search.messages`, beside empty `files` and `posts`.

**Search.** `search.messages` reads the live store, so a message posted during the run is found as a
seeded one is. It takes:

- words and phrases, matched without regard to case, every one required;
- `in:#channel`, `in:<channel id>` and `in:@user` (the token user's im with them); several `in:`
  filters are alternatives, as Slack reads them;
- `from:user` or `from:<@id>`;
- `is:thread`;
- `after:`, `before:`, `on:` and `during:` over a day (`YYYY-MM-DD`, `today`, `yesterday`), a month
  (`YYYY-MM`) or a year, read in UTC; `after:` and `before:` exclude the day they name;
- `sort` (`score` or `timestamp`), `sort_dir`, `count` and `page`, which order and page the answer.

`today` is the launcher's own day. Under `"time_shift": "to_trial_start"` the shifted data ends the
day before it, so the day a caller believes it is names the right messages.

**Rate limits.** Each method is limited per workspace by its tier, over any 60 seconds, each with a
fifth more for the burst Slack tolerates and does not publish.

| tier | a minute | methods |
|---|---|---|
| 2 | 20 | `conversations.list`, `users.list`, `search.messages`, `search.all` |
| 3 | 50 | `conversations.history`, `conversations.replies`, `conversations.info`, `users.conversations`, `users.lookupByEmail`, and any method not named here |
| 4 | 100 | `conversations.members`, `users.info`, `auth.test` |

A refusal is an HTTP 429 with `Retry-After` and `{"ok": false, "error": "ratelimited"}`, counted
under `slack:<method>` (`slack:conversations.replies`).

**Transient error.** `internal_error`, with HTTP 200, as Slack sends every API error but a rate
limit.

**Counted as unsupported.**

- A method the fake lacks (`slack:files.info`).
- A search operator the fake does not read, which matches nothing: `to:`, `with:`, `has:`, any `is:`
  but `is:thread`, an excluded word (`-word`, `slack:search.messages:exclude`), a wildcard (`word*`,
  `slack:search.messages:wildcard`) and a date the fake cannot read (`during:march`). The key names
  the operator (`slack:search.messages:has`); `search.all` counts under its own name
  (`slack:search.all:has`).
- A request for another Slack host, such as a file download, which is answered as not found
  (`slack:host:files.slack.com`).

## Linear

**Calls.** Every request for `/graphql`, `POST` with the document in the body or `GET` with it in the
URL, goes through Linear's public schema (`linear_schema.graphql.gz`), so a query passes or fails as
it would against the real API and introspection shows Linear's own types.

- The resolvers serve what the fake holds: nested filters, date and number comparators (a date also
  as a duration from the launcher's present, such as `-P2W`), `orderBy`, estimate, parent and
  children, relations, `searchIssues`.
- A public field the fake does not hold is answered as null where the schema allows it and as its
  type's empty value (`""`, `0`, `false`, an empty list, an empty object) where it does not, so the
  query still gets everything the fake has.
- A public argument the field's resolver does not read is ignored, unless it holds the schema's own
  default.
- A filter key the resolvers do not evaluate is refused as Linear refuses an invalid filter, naming
  the filter's type.
- The fake holds no comment threads (a comment's `parentId` is null) and no delegates (an issue's
  `delegate` is null).
- A mutation or subscription is refused with a 403 shaped as Linear's `forbidden` error.

**Rate limits.** Each user has 2,500 requests and 3,000,000 complexity points an hour, each a bucket
that drains at its hourly rate. Complexity is scored as Linear charges it, which is not the rule its
documentation states; `launcher/linear.mjs` gives the measured rule.

- An hourly refusal is an HTTP 429 whose GraphQL error's `extensions.code` is `RATELIMITED`, with
  `Retry-After`, counted under `linear:requests` or `linear:complexity`.
- A single query above 10,000 points is refused outright: an HTTP 400 whose GraphQL error is `Query
  too complex` (`extensions.code` `INPUT_ERROR`, the score in `userPresentableMessage`), with no
  standing headers.
- Every answer to an authenticated `/graphql` request carries Linear's `X-Complexity` and
  `X-RateLimit-{Requests,Complexity}-{Limit,Remaining,Reset}` headers, the reset in UTC epoch
  milliseconds.

**Transient error.** An HTTP 500 whose GraphQL error's `extensions.type` is `internal error`, the
type Linear's SDK classifies an internal error by.

**Counted as unsupported.**

- A field, argument or filter key the fake answers empty, ignores or refuses
  (`linear:field:User.timezone`, `linear:argument:Query.issues.sort`,
  `linear:filter:IssueFilter.slaStatus`).
- A write (`linear:mutation:issueCreate`).
- A request for another Linear host, such as an upload, which is answered as not found.

A query the public schema refuses, for a field, argument or type Linear does not have, is the
caller's mistake, as it would be against Linear, and is not counted.

## Google

One fake serves every Google API. A request for a Google API it does not serve is answered with the
HTML 404 page Google answers a path no API method takes, and counted (`google:path:/drive/v3`), as is
a request for a Google host it does not serve (`google:host:people.googleapis.com`).

**Transient error**, for Gmail and Calendar alike: an HTTP 500 `backendError`.

### Gmail

**Calls.** Gmail v1, on `gmail.googleapis.com` and `www.googleapis.com`: the `@emulators/google`
routes plus `users.getProfile`. `format=raw` serves a message as MIME.

**Search.** `q` takes:

- words and phrases, and an operator's quoted value as a phrase (`subject:"March invoice"`);
- `from:`, `to:` (`me` included) and `subject:`;
- `label:`, `-label:`, `in:`, `is:` and `has:attachment`;
- `after:`, `before:`, `newer:` and `older:`, where a date is midnight Pacific time, as Gmail reads
  it, or epoch seconds;
- `newer_than:` and `older_than:` in days, from the launcher's present;
- `in:anywhere`, which searches SPAM and TRASH too, as `includeSpamTrash=true` does.

**Rate limits.** Each user has 6,000 quota units over any 60 seconds, each method costing what
Gmail's quota page states.

| method | units |
|---|---|
| `users.getProfile` | 1 |
| `messages.list` | 5 |
| `threads.list` | 10 |
| `messages.get` | 20, or 60 in format `full`, `raw` or `html` |
| `threads.get` | 40, or 120 in format `full` |

`full` is the default format. A refusal is an HTTP 403 whose error's reason is
`userRateLimitExceeded`, with `Retry-After`, counted under `google:gmail_per_user`. Answers carry no
rate limit headers, as Gmail documents none.

**Counted as unsupported.**

- A method the fake lacks (`google:gmail:GET users/{userId}/settings/vacation`).
- A search operator the underlying package answers wrongly with a 200, which is served as the package
  answers it and counted (`google:gmail:q:OR`): `OR`, `{}`, `AROUND`, `or` and `and` written in
  anything but capitals (words to Gmail; `google:gmail:q:or-word` and `google:gmail:q:and-word`), `-`
  but on `label:`, `+`, `cc:`, `bcc:`, `deliveredto:`, `list:`, `filename:`, `category:`, `size:`,
  `larger:`, `smaller:`, `header:`, `rfc822msgid:`, `has:` but `attachment`, `in:archive`, a
  parenthesised operand, and a date or period the fake cannot read.

### Calendar

**Calls.** Calendar v3, on `www.googleapis.com` alone, with a calendar named `primary` or by its
address:

- `calendarList.list` and `calendarList.get`, and `calendars.get`;
- `events.list`, `events.get`, `events.insert` and `events.delete`;
- `settings.list` and `settings.get`, for `timezone` (the primary calendar's zone) and, at Calendar's
  defaults for a new account, `format24HourTime`, `weekStart`, `dateFieldOrder`, `locale`,
  `hideWeekends` and `showDeclinedEvents`. Another setting is Calendar's 404.

`events.list` takes `timeMin` (exclusive, on an event's end), `timeMax` (exclusive, on its start),
`orderBy` `startTime` (which, as in Calendar, needs `singleEvents=true`; no seeded event recurs) or
`updated`, `maxResults`, `pageToken`, `showDeleted`, and `q`, which it answers approximately.

**Rate limits.** Each user has 600 requests over any 60 seconds, every method alike. A refusal is an
HTTP 403 in Calendar's own error shape whose reason is `userRateLimitExceeded`, with `Retry-After`,
counted under `google:calendar_per_user`. Answers carry no rate limit headers.

**Counted as unsupported.** A method, query parameter or inserted field the fake lacks
(`google:calendar:PATCH calendars/{calendarId}/events/{eventId}`, `google:calendar:POST freeBusy`,
`google:calendar:syncToken`, `google:calendar:fields`, `google:calendar:body:recurrence`,
`google:calendar:body:attendees.optional`).

### Userinfo

OpenID Connect's userinfo, `GET https://openidconnect.googleapis.com/v1/userinfo`, answers the
token's account: `sub`, `email`, `email_verified`, and its names when the seed gives one. Google's
other userinfo paths are not served.
