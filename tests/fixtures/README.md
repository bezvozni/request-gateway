# Synthetic response fixtures

All HTML here is original test material authored for this project and distributed under
its MIT license. These are minimal response shapes, not copies or representations of a
site's actual design, content, accounts or security scripts. Names identify the classifier
contract under test and do not imply affiliation or permission to access a site.

| File | Contract |
|---|---|
| `fiverr-category-synthetic.html` | Ordinary page with a JSON script ID; tests pad it above 2 MiB and add late challenge markers. |
| `upwork-blocked-synthetic.html` | A known hard-block title is a refusal, never a paid challenge. |
| `google-unusual-traffic-synthetic.html` | A title/help-link gate is a block only on the relevant error status. |

Do not add captured pages, profiles, inline third-party scripts, cookies, real identifiers
or compressed page dumps. Add a small original example for each required response shape.
The publication guard requires the synthetic marker, plain HTML and a maximum of 8 KiB.
This size limit concerns stored fixtures; tests may construct large bodies in memory.

Earlier captured pages were removed from the current tree. This change does not erase Git
history, establish rights to historical copies, or authorize rewriting published history.
