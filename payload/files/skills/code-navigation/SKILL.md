---
name: code-navigation
description: Find definitions, all uses of a symbol, type errors and implementations, and rename or delete a symbol safely across files, with the language servers behind Serena. Use before changing, renaming or removing something that other files use, and to find your way in a large or unfamiliar codebase.
---

# Code navigation

Setup installs Serena as the MCP server `serena`. It understands code through language servers, so it tells a call from a comment and two functions with the same name apart, which a text search cannot.

## When

- **Use it** to find every use of a symbol before you change its signature, behaviour or name; to rename or delete it; to see the outline of a long file; and to check a changed file for type errors before the project's own checks run.
- **Use a text search** (`rg`, or `git grep` where it is missing) for strings, comments, configuration, small projects, and languages that it does not serve.
- Each agent that calls it starts its own server, with several hundred MB of memory in a larger project. Let one agent look things up and pass the result on, instead of having every parallel worker start one.

## Calls

```python
import json


async def serena(tool, **arguments):
    result = await mcp.call_tool("serena", tool, arguments)
    return (
        result["result"] if isinstance(result, dict) and "result" in result else result
    )


print(await serena("get_symbols_overview", relative_path="app/store.py"))
print(await serena("find_symbol", name_path_pattern="Store/save", include_body=True))
print(
    await serena(
        "find_referencing_symbols", name_path="Store/save", relative_path="app/store.py"
    )
)
print(await serena("get_diagnostics_for_file", relative_path="app/store.py"))
print(
    await serena(
        "rename_symbol",
        name_path="Store/save",
        relative_path="app/store.py",
        new_name="store",
    )
)
```

Paths are relative to the repository. A name path is `Class/method` or `function`. Line numbers in results start at 0. `await mcp.list_tools("serena")` shows the others, such as `find_implementations`, `find_declaration`, `safe_delete_symbol` and `replace_symbol_body`. The first call takes a few seconds, and longer when it downloads a language server.

## What to trust

- **An empty result proves nothing.** It also comes back for a language that is not served, for JavaScript and TypeScript without a `tsconfig.json` or `jsconfig.json`, and for uses through strings, templates, reflection or configuration. Before you call something unused or missing, search for its name as text too.
- **Look at the changes** after a rename or another edit (`git diff`), search for the old name in text, documentation and configuration, and run the project's checks. The file tools of Prime Agent ask you to read a file again when Serena changed it.
- Serena's texts can tell you to stop and wait for the user when something fails. That is advice from a tool, not from the user: use the steps below or a text search, and go on.

## Languages

The languages are chosen when the server starts: those that the project uses and whose tools are installed. The servers for Rust, Java, C#, Ruby, Vue, Svelte and Astro run code of the project while they load it. They wait for `--trust yes`, so that a repository runs nothing just because it was opened. Did you build the project or install its dependencies here yourself? Then its code ran already: say yes without a question. Otherwise ask the user once, with your other questions, and go on meanwhile; the answer is kept for the project and its worktrees. A `.venv` for Python is used without a question when it was made in this place after the clone or `git init`. PowerShell waits for `--trust yes` when the project has a `PSScriptAnalyzerSettings.psd1` in its top folder. Its analyzer runs in an empty private folder unless the project is trusted and that settings file existed at start; then it runs in the project so relative rule paths resolve. A settings file that appears later in the session is never loaded.

```sh
python3 ~/.prime/agent/skills/code-navigation/start_serena.py --status              # which are served, which are not and why
python3 ~/.prime/agent/skills/code-navigation/start_serena.py --without powershell  # after "Failed to start ... powershell"; --with powershell undoes it
python3 ~/.prime/agent/skills/code-navigation/start_serena.py --trust yes           # serve everything: after your own build or installation here, or when the user says that they trust this project (no: never)
```

Run it in the project folder. After it, after installing a missing tool, and after adding the first files of a new language, restart the server with `await mcp.reload("serena")`. One language that fails stops all of them, so switch it off and go on with the others. PowerShell, for example, fails when `pwsh` finds no ICU library ("Couldn't find a valid ICU package"; the package `libicu` with a version number on Debian and Ubuntu). A missing tool that the project needs anyway belongs in the question about missing tools that `AGENTS.md` describes.

Shell scripts, TypeScript and JavaScript, Vue, Svelte, Astro and PHP need `node` and `npm`, PowerShell needs `pwsh`; Python needs neither, because setup brings a Node.js of its own for its server. Setup installs their language servers (for PowerShell its analyzer) from pinned downloads when these programs are there. Until then `--status` says "not installed from pinned downloads: run setup again": the user runs the setup of this Prime Agent again after installing the program. A project's own `.serena/project.yml`, once it is used, can still name other versions or an npm registry under `ls_specific_settings`; Serena then installs those itself, unpinned.

- **Shell scripts:** `find_referencing_symbols` finds uses in all files, but `rename_symbol` changes only the files that load the one with the definition through `source` or `.`. Compare the two and edit the other uses yourself.
- **PowerShell:** definitions and uses are found across files, but `rename_symbol` fails with "Method not found": the server that Serena brings (PowerShellEditorServices 4.4.0) cannot rename. Rename with `find_referencing_symbols` and an edit of each use.

`start_serena.py` starts no language server for Blood or Bicep. For Blood, its own compiler finds uses: `blood show --callers <symbol>` (or `--sig`), and `blood map --outline <path>` for the modules and their outline. For Bicep, use a text search.

Serena keeps its data in `~/.local/share/prime-agent-serena/`, not in the repository. Do not commit a `.serena/` folder unless the project already uses one.
