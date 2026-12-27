# Third-party software

The files of this project were written for it. A comparison with the source of Prime
Agent 0.10.10 found no copied passages apart from ordinary import lines, and no file
here is known to come from another project, so there is no notice to repeat.

Setup and the installed scripts download the software below from its publishers. It is
not part of this project and has its own licenses, which also apply to commercial use:

| Software | Used for | License |
| --- | --- | --- |
| [Prime Agent](https://github.com/PrimeIntellect-ai/prime-agent) | the agent itself | MIT, Copyright (c) 2025-2026 Prime Intellect Ltd. |
| [uv](https://github.com/astral-sh/uv) | Python packages of Prime Agent and Serena | Apache-2.0 or MIT |
| [Serena](https://github.com/oraios/serena) and its packages | code navigation | GPL-3.0-or-later; each package its own |
| GitHub CLI, Docker, Poppler (`pdftotext`) | system packages, if missing | their own, from your Linux distribution |

The security check that the agent adds to your repositories downloads its scanners in
the same way; `supply_chain.py` names them with their publishers.

This list is a first version and not legal advice.
