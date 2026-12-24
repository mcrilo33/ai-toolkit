---
description: "Editing Markdown: keep the document's own style and wrapping, keep links and the table of contents working, the structure of a new document, and Mermaid diagrams"
paths:
  - '**/*.md'
---
# Markdown Style

- Edit a document in its own style, tone and heading hierarchy, and add no section that was neither asked for nor needed. Do not re-wrap or reformat lines you are not changing: it hides the real change in the diff. New prose follows the wrapping the file already uses.
- After an edit, update the table of contents if the document has one, and check that the links and anchors pointing at what you renamed or moved still resolve: no check in CI does it.
- In a new document: one H1 as the title, heading levels not skipped, a language on every fenced code block, relative links to other files of the repository, and link text that says where the link goes.
- A Mermaid diagram uses `flowchart` rather than the older `graph` keyword, stays under about 20 nodes (split a larger one), and never relies on color alone to tell elements apart.
