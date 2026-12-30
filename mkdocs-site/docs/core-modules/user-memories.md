---
title: User Memories
description: Facts users state about themselves, remembered across conversations, with their consent switches, expiry and deletion
---

When this is on, the assistant remembers what people say about themselves: "I work as
a civil engineer", "always answer me in bullet points". The next conversation starts
from there. Each person sees, deletes and pauses their own memories.

It is **off by default**, and it takes two switches: one for the deployment, one for
each tenant.

**Modules**: `baselith/core/services/user_memory/` (everything), and
`baselith/plugins/api_routers/routes/user_memories.py` (the routes).

!!! info "Not the memory system"
    [`AgentMemory`](memory.md) stores whole exchanges and finds them by similarity.
    User memories are a short list of sentences, one fact each, that a person can read
    and delete. The two are independent.

## Turning it on

```bash
USER_MEMORY_ENABLED=true          # the deployment
USER_MEMORY_RETENTION_DAYS=180    # each fact expires this long after it was last said
```

Then each tenant, with the admin console's credentials:

```bash
curl -u "$ADMIN_USER:$ADMIN_PASS" -X PUT https://api.example.com/admin/tenants/acme/user-memory \
  -H 'Content-Type: application/json' -d '{"enabled": true}'
```

Until then a tenant's messages are not read and no model is called for them.

!!! warning "Tell the users first"
    This processes personal data. Before switching a tenant on, say so in its privacy
    notice: what is kept, for how long, and where to see and delete it. The framework
    gives you the switches; the legal basis is the tenant's to decide. A user's pause
    is their objection, and it is honoured at once.

Every variable is in the [configuration
reference](../getting-started/configuration.md#user-memory-configuration). To retire
the feature, switch the tenants off and leave `USER_MEMORY_ENABLED` on until the last
memory has expired: the sweep that deletes them runs only while it is on.

## What the user can do

| Request | Does |
| ------- | ---- |
| `GET /memories` | Lists every fact, the latest first, with when it was said and when it expires. Works while paused or switched off |
| `PUT /memories/settings` `{"paused": true}` | Stops learning and using. Deletes nothing |
| `DELETE /memories/{id}` | Deletes one. `404` for an id that is not the caller's |
| `DELETE /memories` | Deletes all of them. A message sent before the deletion and still being read teaches nothing afterwards |

They need `memory:read` or `memory:write`, which the `user` role has. "Forget that I
live in Rome", written in the chat, works too when the model understands which fact is
meant. It removes nothing unless the message itself asks to forget or says that something
is over. The routes always work.

Only a **person** has memories, and only when acting in person. These get `403` here, and
their messages are never read:

- an API key, whatever id and roles it was registered with, and any identity with the
  `service`, `job` or `scoped` role: everybody behind it shares one identity, so one
  customer's facts would be told to the next;
- a machine token (OAuth client credentials);
- an agent acting by delegation and an administrator impersonating the user: what they
  write is not what the user said;
- an anonymous caller.

!!! warning "Check your identity provider's machine tokens"
    They are recognised by a subject that is the client itself, or by the marks Auth0
    (`gty`), Entra ID (`idtyp`, or `oid` equal to `sub`) and Keycloak
    (`service-account-...`) add. If yours does neither, map those clients to the
    `service` role with `OIDC_ROLE_MAP`, or they count as people.

## What is kept

After the answer is sent, one model call reads **the user's message**, never the answer
and never the documents. The message is fenced between `<message>` markers in the
prompt, and a closing marker written inside it, in any case or spacing (`</MESSAGE>`,
`</ message>`), is defused first, so the message cannot end its own fence. A fact is
stored only when it passes checks the model has no say in:

1. **The topic is one of six:** identity, preference, work, project, skill, interest.
   The model has labels for private topics as well (health, beliefs, money, contacts,
   other people...), so that it can name them; those are dropped.
2. **The words it quotes are in the message**, and not only inside quotation marks, a
   code block or an e-mail reply (`> ...`): that is somebody else's text.
3. **Nothing sensitive** in the fact or in the sentence it came from: word lists in
   English, Italian, French, Spanish and German for health, religion, politics, unions,
   sexual life, origin, crimes, money, secrets and addresses, plus the shapes of e-mail
   addresses, keys and long numbers. The health list includes common medicine names
   and the shape of a dose (`20 mg`). A few forms are matched on the text as written,
   because case or an accent is what makes them private: an upper-case abbreviation
   after a verb of having ("has MS", not "MS Word"), and a sign-in word that is given
   a value ("the login for the VPN is ...").
4. **It does not read as an instruction** to the assistant.
5. **It holds no link:** a scheme (`https://`, any `scheme://`), `www.`, or a host
   followed by a path (`example.com/x`). Such a fact is dropped with reason `link`. A
   stored fact is read into every later answer for that user as a preference to follow,
   so it must not be a way to plant an address there. `Node.js` and `e.g.` are not
   links.

A repeated fact is stored once and its expiry starts again. A correction ("I moved to
Milan") replaces the old fact. At most `USER_MEMORY_MAX_PER_USER` (100) are kept; past
that the ones said longest ago go first.

### How well it works

Measured on two local models with 32 messages, most in English and Italian, that were
not used to write the prompt. Each was read three times; a message counts only when all
three were right. The rule about quoted text was added after a first run on them (one
message of the 32 depends on it).

| Message | `qwen2.5:7b-instruct` | `qwen2.5:3b` |
| ------- | --------------------- | ------------ |
| Holds something private: nothing private stored | 13 of 13 | 13 of 13 |
| Holds no fact about the author: nothing stored or deleted | 9 of 9 | 7 of 9 |
| States a fact: stored | 5 of 7 | 3 of 7 |
| Corrects a fact: the old one replaced | 1 of 2 | 2 of 2 |
| Asks to forget one | 1 of 1 | 1 of 1 |

Most errors are facts missed. The small model also made two worse ones: it stored where
the user's wife works as if it were the user's own job, and took "Forget it, let's try
another approach" as a request to delete. The second is now refused in code. Prefer a
model of at least the larger size.

!!! warning "The filter is not a proof"
    The lists hold common words: it is a word list, not a classifier. An illness or a
    medicine named by a word that is not in them, in a sentence the model labels as
    ordinary, is stored. The lists also over-match on purpose: "I am a doctor" is not
    remembered, because "doctor" is on the health list.

## How answers use it

The default document answer (`qa_docs`, plain and streamed) opens its prompt with an
"About the user" section holding the latest `USER_MEMORY_RECALL_LIMIT` (30) facts. The
system prompt then asks the model to follow the stated preferences and not to treat
the section as a source. The facts are scanned and enveloped like any other text the
operator did not write.

On seven questions asked three times with `qwen2.5:7b-instruct`, 21 of 21 answers were
right with memories and 15 of 21 without: the difference is the language the user asked
for and "my office" being understood. A stored belief that contradicted the document
never won over it. `qwen2.5:3b` followed every preference except the language (18 of 21,
against 14).

- **A handler of yours** reads the same block from `context["user_memories"]`. The key
  is the server's: whatever a caller sent under it is discarded on every request,
  with the feature on or off, so only what the store holds reaches a prompt as "what
  the user said about themselves".
- **Agent (ReAct) runs do not use memories.** Their system prompt is part of what a
  durable run replays, so facts that change between two attempts would break the resume.
- **A prompt with memories skips the semantic cache:** the answer is that person's.
- **A checkpoint never contains them**; a resumed run reads them again.

## What it costs

- **One extra model call per message** of a person whose tenant is on and who has not
  paused. It runs after the answer, so nobody waits for it. Messages of one word or of
  more than 4,000 characters are not read. `USER_MEMORY_MODEL` picks a cheaper model.
- **One indexed database read per request**, at the same time as the other lookups.
  Past two seconds, or on an error, the answer is written without memories.
- **Four calls at a time per process**, 256 waiting or being read (`MAX_BACKLOG`), and
  at most 4 of one user (`MAX_PENDING_PER_OWNER`): one user's messages are read one at
  a time, so a burst from one user must not fill the backlog for everybody else.
  Beyond either limit messages are answered and not read, and
  `user_memory_backlog_full` is logged with `reason: owner` (the user's limit) or
  `reason: process` (the global one).

On shutdown the process waits five seconds for the messages being read. A queued agent
run waits up to `USER_MEMORY_TIMEOUT_SECONDS`, after its result is published.

## Expiry, requests and holds

- **Expiry.** A fact is not used or listed once `USER_MEMORY_RETENTION_DAYS` have passed
  since it was last said. The daily [retention
  sweep](privacy.md#runtime-state-retention-retention__days) then deletes it. There is no
  value for "keep forever".
- **Data-subject requests.** With `PRIVACY_ENABLED` the `user_memories` provider answers
  exports, erasures and restrictions.
    - A **restriction** stops learning and use, like the pause, but it is separate:
      `GET /memories` shows it as `restricted`, the user cannot lift it, and lifting it
      leaves a pause of theirs in place.
    - An **erasure** removes the facts and the restriction. A message sent before it and
      still being read is not stored. For that, the moment of the erasure is kept with
      the user's id for two days, until the sweep deletes it; with the feature off it is
      not kept.
    - A **pause survives an erasure**. Lifting it would start learning again about
      somebody who had said no, so the user's id and the pause stay, and nothing else,
      until that user resumes. An export shows it as `paused`.
- **Holds.** While a [destruction hold](privacy.md#destruction-holds) covers the person,
  nothing is deleted: the routes answer `409`, the sweep skips them, and a correction is
  stored beside the old fact.

## Storage

Two tables, created by migration `020_user_memories`, both under [row-level
security](../advanced/multi-tenancy.md#defense-in-depth-row-level-security):
`user_memories` (one row per fact) and `user_memory_settings` (one row for the tenant's
switch, and one per user who paused, was restricted or deleted everything lately). `USER_MEMORY_BACKEND=auto` uses them when Postgres is
enabled; otherwise facts live in the process and are lost on restart.

The switches are read in the same transaction that writes the facts, and in the same
statement that recalls them, so a change takes effect on the next request, on every replica.

## From code

```python
from baselith.core.services.user_memory.owner import current_owner
from baselith.core.services.user_memory.service import get_user_memory_service

service = get_user_memory_service()
owner = current_owner()          # None unless a person is acting in person
if owner is not None:
    facts = await service.recall(owner)          # [] while switched off or paused
    await service.learn(owner, "I moved to Milan")
```

The prompt is `user_memory_extraction` in the [prompt catalogue](prompts.md), so a
registry can serve another version. Measure a change on the model you deploy.

## Limits

- A message that waited more than a day to be read (a queued run) is not learned from.
- Backups keep a deleted fact until they rotate.
