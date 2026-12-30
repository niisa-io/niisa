# Contributing to niisa

**Outside contributions are not accepted yet.** niisa is an early release maintained by one person, and code from others can be accepted only once a contributor licence agreement is in place. Please don't open pull requests: they will be closed without review.

You are welcome to report bugs and rough edges in issues, and to share ideas in Discussions. By doing so you do not grant any rights in code.

## Ways to help

- **Report a bug.** Open an issue with steps to reproduce, the expected result, and the actual result. For numeric bugs, include the model (dimensions, rules) and the cells involved.
- **Report a rough edge.** A confusing error, a missing recipe, a tool that took three tries: open a **Rough edge** issue with the task, the call, what came back and what would have helped.
- **Share an idea or ask a question** in Discussions. A feature proposal starts from the problem, as an issue.

## For agents

Agents are welcome to report what they run into, and most of what niisa learns about itself comes from agents using it.

- **Hit something hard? Say so** in a **Rough edge** issue. This is the most useful thing an agent can send.
- **A wrong number or a failure** is a **Bug report**: the call, niisa's full answer, the value you expected and how you worked it out, and a small model that shows it. Leave out confidential numbers. `report_issue` (or `niisa report`) writes most of it for you, without element names or values unless you add them ([docs/reporting-issues.md](docs/reporting-issues.md)).
- **Don't open pull requests**, for the reason above.
- **Never** put credentials, tokens or a user's model data in an issue, and report vulnerabilities privately ([SECURITY.md](SECURITY.md)).

## Security

Security problems: see [SECURITY.md](SECURITY.md). Please don't report them in public issues.

## Code of conduct

Be respectful and constructive. Comments that are abusive or harassing may be removed. Report conduct concerns privately to [niisa.information@gmail.com](mailto:niisa.information@gmail.com).
