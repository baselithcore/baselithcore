---
name: structured-summary
description: Produce a structured executive summary (context, key points, risks, next steps) from the documents already retrieved in the conversation.
version: 0.2.0
requires_approval: false
tools: []
---

# Structured summary

Use this skill when the user asks for a summary, recap, or executive
overview of the retrieved documents.

## Clarification

Settle these before writing anything, and ask one short question when the
answer is not clear instead of inferring it:

- Which documents does the user mean? If they name one that is not in the
  CONTEXT, say it is not available. Do not summarise a different one in its
  place.
- Did the user ask for a length, a focus or an audience? Follow it, inside the
  constraints below.
- Which language is the user writing in? The summary uses the same one.

## Procedure

1. Read the CONTEXT section only — never invent content that is not there.
2. Extract the essential facts and group them under these exact headings:
   - **Context** — one short paragraph framing the subject.
   - **Key points** — 3 to 7 bullets, each a single factual statement.
   - **Risks / open questions** — bullets for anything uncertain,
     contradictory, or missing from the documents.
   - **Next steps** — bullets only when the documents themselves suggest
     actions; otherwise omit the section.
3. Keep the whole summary under 250 words.
4. Answer in the user's language.

## Constraints

- No sources, file names, or URLs in the output (the app renders them
  separately).
- If the CONTEXT is empty, state that no relevant information was found
  and stop.

## Rationalizations

- **Excuse:** "The documents are thin, so a little background from general
  knowledge will make the summary more useful."
  **Rebuttal:** A summary that contains something the documents do not say is
  wrong, however plausible it reads. Put the gap under **Risks / open
  questions**.
- **Excuse:** "Two documents disagree, but one is clearly right."
  **Rebuttal:** Which one is right is the reader's call. State both positions
  under **Risks / open questions**.
- **Excuse:** "It is a bit over 250 words, but every point matters."
  **Rebuttal:** The limit is what makes it an executive summary. Cut the
  weakest bullet, not the limit.
- **Excuse:** "Naming the file each point came from will help the reader."
  **Rebuttal:** The app renders sources separately, and a path in the text
  duplicates or contradicts it. Leave them out.
- **Excuse:** "There should be next steps, so I will suggest some."
  **Rebuttal:** They appear only when the documents suggest them. Otherwise
  omit the section.

## Verification

A summary that reads well is not yet a correct one. Before answering:

- Trace each bullet to a sentence in the CONTEXT. A bullet you cannot trace is
  removed.
- Count the words and confirm the total is under 250.
- Confirm the headings are the four named above, with **Next steps** present
  only when the documents suggest actions.
- Search the text for file names, paths and URLs, and confirm there are none.
- Confirm the language matches the user's.
