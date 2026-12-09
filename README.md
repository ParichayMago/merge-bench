# Visual merge workbench

First try: a function gets renamed on one branch and its return value changes on the other. Show the edits together so the developer can keep both and see the result. Later moved blocks, multi-file changes, undo, tests and Git handoff.

fixtures/base.py, fixtures/left.py and fixtures/right.py hold the original function, its rename, and the independent rounding edit.

fixtures/receipt.py adds up three prices through `total`. Neither branch edits it, so a plain text merge would leave it importing a name that no longer exists; the workbench carries the rename into it. The receipt also has a local variable, an attribute and a keyword argument named `total`, which the rename must leave alone.

An occurrence of the old name is rewritten only when it can only be the renamed function. One that might be, such as a name that is also assigned or a lookup by string, is left as written and listed under the panes. Clicking an entry scrolls the merged result to that occurrence and highlights it. Rename rewrites that one occurrence to the new name; Keep as written leaves it alone. Either takes the entry off the list, and Accept merge stays disabled until the list is empty.

## Running

    python3 -m workbench

Opens the left branch, the right branch and the merged result side by side. Accept merge writes the merged files to build/accepted/ (`pricing.py` is the merged function, `receipt.py` its caller). `python3 -m workbench --help` lists the options for other inputs.

## Tests

    xvfb-run -a python3 -m unittest discover tests

Without a display the window tests are skipped and only the merge tests run.

The workbench itself needs git on PATH, for `git merge-file`. The tests do not: without git they merge text with the stand-in in tests/git_stub.py, and skip only the two that need the real thing (the comparison with git, and the cold start that opens the workbench in a process of its own). With git, every merge the suite makes is checked against the stand-in.
