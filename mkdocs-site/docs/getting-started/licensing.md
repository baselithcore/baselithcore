---
title: Licensing in Brief
description: What AGPL-3.0 and the BaselithCore plugin exception ask of a company — by scenario, with the questions a legal review raises
---

BaselithCore is licensed under **AGPL-3.0-only**, with two additions made under
section 7 of that licence:

- [`LICENSE.exception`](https://github.com/baselithcore/baselithcore/blob/main/LICENSE.exception)
  — an **additional permission**: a plugin may carry any licence, closed ones
  included.
- [`NOTICE`](https://github.com/baselithcore/baselithcore/blob/main/NOTICE) — an
  **attribution term**: keep the file, and credit the authors wherever your
  product shows legal notices.

Most agent frameworks are MIT or Apache-2.0, so this page answers the questions
that difference raises.

!!! warning "A summary, not the licence"
    The three files above are the authoritative text, and this page is not
    legal advice. Where this page and the files disagree, the files win. Bring
    them, not this page, to your counsel.

---

## The short version

| What you do | What you owe |
| --- | --- |
| Run BaselithCore **unmodified**, internally or behind a product | Nothing to publish. Leave `LICENSE`, `LICENSE.exception` and `NOTICE` in place, and credit the authors if your product shows legal notices (see [attribution](#what-does-the-attribution-term-require)). |
| Write **plugins** that use the framework through its published extension points | Nothing to publish. The plugin may carry any licence. It states that it is built for BaselithCore and where the framework source is (see [the conditions](#what-the-plugin-exception-asks-in-return)). |
| **Modify the framework** and let users reach it over a network | Offer those users the source of your modified framework (AGPL section 13). Your plugins stay out of it. |
| **Distribute** the framework — in an image, an appliance, an on-premises product | Ship it under AGPL-3.0-only with its source, your modifications included (AGPL sections 4–6). Plugins distributed alongside keep their own licence. |
| Call a running BaselithCore **from a separate service** over REST, MCP or A2A | Nothing follows from the call itself: a program that talks to the framework over a network protocol is generally a separate work, not a part of it. |

Commercial use, self-hosting and charging for a product built on BaselithCore
are all permitted, with no fee to anyone.

---

## What is copyleft here, and what is not

The licence text calls the copyleft part the **Framework**: principally the
`baselith/core/` directory, plus any other file the project's SPDX metadata
designates as AGPL-3.0-only, and any modified version of it.

A **Plugin**, in the exception's definition, is a separate work that

1. is loaded by the framework's plugin loader from a plugin directory, or is
   designed to be;
2. uses the framework as a library — importing `baselith` or `baselith.core.*`
   and implementing the interfaces published for that purpose; and
3. does not modify the framework's own source files.

Registering handlers, routers, middleware, services or configuration through
the published extension points is *use* of the framework. Changing, patching or
replacing a file under `baselith/core/` is *modification*, wherever the code
that does it lives — a monkey-patch shipped inside a plugin directory is still
a modified framework.

Outside both definitions, and not reached by the licence at all: your
configuration, your prompts, your data, the models you call and what the
agents produce.

---

## What the plugin exception asks in return

The permission holds while four conditions hold (`LICENSE.exception` section 3):

1. **The framework stays copyleft.** Any copy or modified version of it that you
   distribute or serve remains AGPL-3.0-only, with its source offered.
2. **A plugin is not a fork.** It does not modify, patch or replace framework
   source files.
3. **Notice.** Each plugin you convey says that it is built for BaselithCore,
   that BaselithCore is AGPL-3.0-only, and where the source of the framework
   version it needs can be obtained. A ready-to-paste wording is in
   [Packaging](../plugins/packaging.md).
4. **No extra restrictions on the framework.** You do not take away from anyone
   the rights the AGPL gives them in the framework itself.

Miss one and the plain AGPL governs the plugin again.

The exception is offered to everyone on the same terms. It is not a customer
benefit, and it cannot be withdrawn retroactively from a release that carried
it (`LICENSE.exception` section 5).

---

## Questions a legal review asks

### We run it as the backend of a SaaS. Do we have to publish our product?

No. If the framework is unmodified, section 13 — the network clause — does not
apply: it is triggered by running a *modified* version. If you did modify the
framework, the users who interact with it are owed the source of that modified
framework, not of your plugins and not of the rest of your product.

### Our policy forbids AGPL dependencies. Is there a way through?

Such policies usually exist because the AGPL's network clause could reach
proprietary code that links to an AGPL library. The plugin exception is written
to remove exactly that consequence, in the licence itself rather than in a
side letter. Whether that satisfies your policy is your counsel's call:
`LICENSE.exception` is short and is the document to review. If the answer
is still no, [write to us](#contact) before you build.

### Our code imports `baselith` but is not packaged as a plugin. Is it covered?

The exception is written for plugins as defined above. Code that uses the
framework as a library without being a plugin is outside that definition, so
assume the plain AGPL applies to the combination. The practical route is to put
that code in a plugin — `baselith plugin create` scaffolds one, and it is where
the architecture wants domain logic anyway (see
[First Plugin](first-plugin.md)) — or to keep it in a separate service that
talks to the framework over its API.

### We only use it internally. Does anything apply?

Using and modifying the software privately carries no obligation to publish.
If you run a *modified* framework that people interact with over a network, the
source offer is owed to those people — when they are your own staff, that is
who it goes to. Nothing requires releasing it to the world.

### We ship an on-premises product that contains BaselithCore. What changes?

That is distribution. The framework inside the product stays AGPL-3.0-only:
your customer receives the licence files and can obtain the framework's source,
including any change you made to it. Your plugins ship under your own licence,
each with the notice from condition 3.

### What does the attribution term require?

Two things (`NOTICE`, under AGPL section 7(b)):

- every copy you distribute or serve carries the `NOTICE` file unaltered — you
  may add your own notices to it;
- if your product displays legal notices — an "About", "Legal" or "Credits"
  page — they include *"Based on BaselithCore by The BaselithCore Authors,
  licensed under AGPL-3.0-only"* with the repository URL, or an equivalent.

It grants no right in the BaselithCore name or logo and implies no endorsement.
A plugin conveyed on its own owes the plugin notice, not this attribution.

### Does the licence touch our data, prompts or model outputs?

No. The licence covers the framework's code. What you feed it and what it
produces are yours.

### What does "only" mean in AGPL-3.0-only?

The grant is version 3.0 of the AGPL and not "version 3 or any later version".
A future AGPL cannot change the terms of a release you already have.

### How are contributions licensed?

Under the same licence as the project; there is no contributor licence
agreement to sign, and each contributor keeps the copyright in their
contribution. See
[CONTRIBUTING](https://github.com/baselithcore/baselithcore/blob/main/CONTRIBUTING.md#license)
and [GOVERNANCE](https://github.com/baselithcore/baselithcore/blob/main/GOVERNANCE.md).

### Can a fork drop the plugin exception?

Yes — AGPL section 7 lets anyone remove an additional permission from the copy
*they* convey, and their copy is then plain AGPL. It changes nothing for copies
obtained from this project, nor for a plugin already conveyed under the
exception (`LICENSE.exception` section 4).

---

## Why not MIT?

Two commitments, one per document. The copyleft keeps the runtime itself open:
whoever serves a modified BaselithCore shares the modification with the people
using it. The exception keeps what you build on top yours, on the same terms
for everyone. For plugin code the day-to-day result is the one a permissive
licence gives; the difference shows only when someone changes the framework and
offers the result as a service.

---

## Contact

Licensing questions and requests for a different arrangement:
[baselith.ai@gmail.com](mailto:baselith.ai@gmail.com). Usage questions belong in
[Discussions](https://github.com/baselithcore/baselithcore/discussions).
