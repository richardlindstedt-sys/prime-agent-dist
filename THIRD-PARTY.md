# Third-party software

The files of this project were written for it. A comparison with the source of Prime
Agent 0.10.10 found no copied passages apart from ordinary import lines, and no file
here is known to come from another project, so there is no notice to repeat.

Setup and the installed scripts download the software below from its publishers. It is
not part of this project and has its own licenses, which also apply to commercial use:

| Software | Used for | License |
| --- | --- | --- |
| [Prime Agent](https://github.com/PrimeIntellect-ai/prime-agent) | the agent itself | MIT, Copyright (c) 2025-2026 Prime Intellect Ltd. |
| [uv](https://github.com/astral-sh/uv) | Python packages of Prime Agent, Serena and web search | Apache-2.0 or MIT |
| [Serena](https://github.com/oraios/serena) and its packages | code navigation | GPL-3.0-or-later; each package its own |
| [bash-language-server](https://github.com/bash-lsp/bash-language-server) and its packages | code navigation in shell scripts, when `node` and `npm` are there | MIT; its packages MIT, ISC or BSD-2-Clause |
| [TypeScript](https://github.com/microsoft/TypeScript) and [typescript-language-server](https://github.com/typescript-language-server/typescript-language-server) | code navigation in TypeScript and JavaScript, when `node` and `npm` are there | Apache-2.0 |
| [Node.js](https://nodejs.org) with npm | installs and runs Pyright | MIT; the parts that it bundles have their own licenses, listed in its `LICENSE` |
| [Pyright](https://github.com/microsoft/pyright) | code navigation in Python | MIT |
| [@vue/language-server](https://github.com/vuejs/language-tools) with TypeScript, typescript-language-server and their packages | code navigation in Vue, when `node` and `npm` are there | MIT; its packages MIT, Apache-2.0, ISC, BSD-2-Clause or BSD-3-Clause |
| [svelte-language-server and typescript-svelte-plugin](https://github.com/sveltejs/language-tools) with TypeScript, typescript-language-server and their packages | code navigation in Svelte, when `node` and `npm` are there | MIT; its packages MIT, Apache-2.0, ISC, BSD-3-Clause or CC0-1.0 |
| [@astrojs/language-server and @astrojs/ts-plugin](https://github.com/withastro/astro) with TypeScript, typescript-language-server and their packages | code navigation in Astro, when `node` and `npm` are there | MIT; its packages MIT, Apache-2.0, ISC, BSD-3-Clause or 0BSD |
| [Intelephense](https://intelephense.com) and its packages | code navigation in PHP, when `node` and `npm` are there | Intelephense Licence, proprietary: free use without its premium features; installing it means agreeing to it. Its packages MIT, Apache-2.0, ISC, BSD-2-Clause, BSD-3-Clause, BlueOak-1.0.0 or 0BSD |
| [PSScriptAnalyzer](https://github.com/PowerShell/PSScriptAnalyzer) | checks of PowerShell files in code navigation, when `pwsh` is there | MIT |
| [PowerShellEditorServices](https://github.com/PowerShell/PowerShellEditorServices) | the PowerShell language server of code navigation, when `pwsh` is there | MIT |
| [Python](https://www.python.org) | the interpreter of Serena and web search (when neither 3.12 nor 3.13 is installed, or the bundled 3.13 offline) and of the Prime Agent kernel (bundled 3.11 offline) | PSF-2.0 |
| [duckduckgo-mcp-server](https://github.com/nickclyde/duckduckgo-mcp-server) | web search | MIT |
| [Scrapling](https://github.com/D4Vinci/Scrapling) and its packages, among them [Patchright](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python) | reading web pages | BSD-3-Clause; Patchright Apache-2.0; each package its own, among them certifi (MPL-2.0) and tld (MPL-1.1, GPL-2.0 or LGPL-2.1) |
| [Chrome for Testing](https://github.com/GoogleChromeLabs/chrome-for-testing) | the browser of Scrapling | Google's terms (`chrome://terms`); built from Chromium, whose licenses `chrome://credits` lists |
| [agent-browser](https://github.com/vercel-labs/agent-browser) with [axe-core](https://github.com/dequelabs/axe-core) in it | testing web pages | Apache-2.0; axe-core MPL-2.0 |
| GitHub CLI, Docker, Poppler (`pdftotext`), tmux, on Arch Chromium | system packages, if missing | their own, from your Linux distribution |
| Google Chrome | testing web pages on Ubuntu and Debian, if you agree | Google's terms, from Google |

The security check that the agent adds to your repositories downloads its scanners in
the same way; `supply_chain.py` names them with their publishers.

This list is a first version and not legal advice.
