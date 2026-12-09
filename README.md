# Visual merge workbench

First try: a function gets renamed on one branch and its return value changes on the other. Show the edits together so the developer can keep both and see the result. Later moved blocks, multi-file changes, undo, tests and Git handoff.

fixtures/base.py, fixtures/left.py and fixtures/right.py hold the original function, its rename, and the independent rounding edit.

fixtures/receipt.py adds up three prices through `total`. Neither branch edits it, so a plain text merge would leave it importing a name that no longer exists; the workbench carries the rename into it. The receipt also has a local variable, an attribute and a keyword argument named `total`, which the rename must leave alone.

An occurrence of the old name is rewritten only when it can only be the renamed function. One that might be, such as a name that is also assigned or a lookup by string, is left as written and listed under the panes. Clicking an entry scrolls the merged result to that occurrence and highlights it. Rename rewrites that one occurrence to the new name; Keep as written leaves it alone. Either takes the entry off the list, and Accept merge stays disabled until the list is empty.

fixtures/conflict/ is a second set, which the workbench cannot merge on its own. The branches collide in two places.

The first is the rounding. The base keeps the sum in a local named `total`, the same name as the function, and already rounds with `quantize`. Left renames the function to `subtotal` and the local to `value`; right adds `rounding=ROUND_HALF_UP` to the return line. Both edits land on that line, so the three lines of the function are one conflict. The second is `label`, further down the file: left turns `f"{amount} USD"` into `f"{amount} US$"` and right into `f"USD {amount}"`.

Each conflict is listed under the panes as one decision: the left version, the right version and a merged candidate side by side, each under the pane it belongs to, with the words each branch changed tinted. The candidate is both edits combined word by word. It is offered, never taken for you. Where there is none, as for the label, whose two edits rewrite the same word, the column has no button and says why instead. Take one version and the merged pane shows the file with it. Until then the merged pane shows that conflict between markers.

A conflict takes up the room of its three versions only while it is undecided. Once a version is taken the conflict folds to one row, "Conflict 1 of 2, took merged candidate", and the room goes to the panes. The arrow on that row opens it again to all three versions, the taken one outlined, where another can be taken instead: the row and the merged pane follow, and the conflict stays open until its row is clicked again. Folding and opening change only what is on screen, never a decision or the count. An undecided conflict has no arrow and is always open.

The decisions are separate. Taking a version for one conflict leaves the other as it was, on its card and in the merged pane, and they can be made, and changed, in either order with the same result. The heading counts them, "1 of 2 decided", and Accept merge stays disabled until every conflict has a version taken and every flagged occurrence is cleared.

fixtures/conflict/receipt.py is that set's caller. It imports `total`, calls it once on its own two prices, adds them up in a local named `total` and reads `summary.total`. A rename is carried into callers as soon as the conflicts that could change the function's name are decided, and only if the choice kept it: take the candidate or left for the rounding and the receipt's import and call become `subtotal`, with the local and the attribute as written; take right and the receipt comes back byte for byte. The label has no say in it. Nothing in the receipt is flagged.

A function still counts as renamed when the branch renamed its own locals along with it, as left does here. Each renamed local has to be renamed everywhere in the function and be nothing but a local: not a parameter, a global, a name an inner function or a comprehension uses, or one read through `locals()`. Any other change to the function makes it a different function, and nothing is carried.

## Running

    python3 -m workbench

Opens the left branch, the right branch and the merged result side by side. Accept merge writes the merged files to build/accepted/ (`pricing.py` is the merged function, `receipt.py` its caller). `python3 -m workbench --help` lists the options for other inputs.

    python3 -m workbench --fixtures fixtures/conflict

Opens the conflict set. Alt+L, Alt+R and Alt+C take the left version, the right version and the candidate for the first conflict still undecided, so Alt+C, Alt+R decides both; Alt+A accepts. A conflict already decided is changed with its buttons. The accepted receipt prints 3.11 with the candidate for the rounding, 3.10 with left (it rounds half to even) and 3.11 with right, from a function still named `total`; `label(1)` gives `1 US$` with left and `USD 1` with right.

## Tests

    xvfb-run -a python3 -m unittest discover tests

Without a display the window tests are skipped and only the merge tests run.

The workbench itself needs git on PATH, for `git merge-file`. The tests do not: without git they merge text with the stand-in in tests/git_stub.py, and skip only the ones that need the real thing (the comparisons with git, and the cold starts that open the workbench in a process of its own). With git, every merge the suite makes is checked against the stand-in.
