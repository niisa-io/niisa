# Security

## Reporting a vulnerability

Please do not open a public issue. Email [niisa.information@gmail.com](mailto:niisa.information@gmail.com) with what you found, how to reproduce it, and the version (`niisa --version`), or, once the public repository is open, use GitHub's private vulnerability reporting there. We aim to answer within a week, and agree a date with you before anything is disclosed.

Niisa is a preview (0.1). Fixes go into the latest release only.

## The trust model

What protects your models, and what does not.

**Without an access store** (a models folder `niisa init` did not set up, or a single model): there is no login. Whoever starts `niisa serve` has every right over the models it serves, and so does every agent connected to it. The socket a shared server listens on (`--socket`) can be opened only by the user who started it (mode 0600). Niisa Explorer and Niisa Control listen on 127.0.0.1 only and need the token in their link. niisa says that access control is off to every agent that connects, in the Explorer and in Niisa Control; `niisa access on` (or Turn on in either page) adds a store with you as server admin.

**With an access store** ([who may do what](docs/access.md); `niisa init` makes one, with you as server admin):

- Each agent and person is a principal. Rights (none, read, write, admin) are given to roles at model and cube level; a token belongs to one principal and can be narrowed to some models and to reading or writing only. Tokens expire (90 days by default), are shown once and stored only as hashes.
- The server checks every call against the caller's rights, including each call in a batch and again at commit. A model or cube you may not read answers as one that does not exist. Nothing depends on what an agent was told in its prompt: an agent can be talked into anything by text it reads (prompt injection), so give each agent its own token, scoped to what it needs, and the engine refuses the rest.
- **Over HTTP** (`--http`; MCP at `/mcp` and the REST API at `/v1/`), every request needs a token; the session acts for the token's principal. The server listens only where told (127.0.0.1 suggested), refuses any other address without TLS, refuses web pages from origins it was not told to allow, and will not start without a server admin. On the open internet, put a reverse proxy in front.
- **On the local socket**, a session acts for the operating-system user, or for the principal `niisa connect --principal` names, or for its token (`--token-file`). The socket is open only to the server's own user, who can read the model files anyway, so principals there keep cooperating agents apart and record who did what; they do not stop a hostile process running as that user.
- Every commit records who made it, and every change to the access store is logged.

The review of the network path, threat by threat, with its tests and known limits: [docs/security-review-network.md](docs/security-review-network.md).

**What tokens and roles do not protect against.** Anyone who can read or write the models folder, or the server's process, bypasses every right: a person or agent with a shell on the machine (Claude Code, an agent with a terminal tool) can read the model files, the commit log, sandboxes' writes and loaded files directly, and change them. Give such an agent its own machine or container, holding only the models it may see. On a shared machine, the folder's file permissions are the boundary.

**What a readable cell reveals.** Rules and totals calculate over all data. A total you can read is the sum of inputs you may not be able to see, and a rule's result may depend on a cube you cannot read. `explain_cell` and `drill_through` leave out what you cannot read and say that they did.

**Text is data.** Cells, attributes, descriptions and loaded files hold text that other agents and people wrote. Niisa returns it as data fields, never as instructions; agents should treat it as untrusted input.

**Not protected:** the files on disk are not encrypted, and commits carry no tamper evidence.
