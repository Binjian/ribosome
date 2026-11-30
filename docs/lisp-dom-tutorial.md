# Build and use a Markdown DOM in Hy

Run these examples alongside their Python equivalents in the
[Jupyter notebook](lisp-dom-tutorial.ipynb).

In this tutorial you’ll build a small Pandoc-style node in Hy, parse a Markdown
file into Ribosome’s section DOM, and run an asynchronous traversal. The examples
use local data and make no model requests.
[DOM architecture and data formats](dom-architecture.md)

## Open the Jupyter notebook

Follow the setup cell to install the tutorial kernels. With the kernels
installed, start JupyterLab from the repository root.

```sh
uv run --no-sync jupyter lab --ServerApp.root_dir=. docs/lisp-dom-tutorial.ipynb
```

The setup installs `jupyterlab-sos` separately from the project lockfile.
`--no-sync` launches JupyterLab in the prepared virtual environment and skips
dependency syncing. Select **SoS** as the notebook kernel and run the cells
from top to bottom.

## Prepare the checkout

Run the commands from the repository root. Use Python 3.12 or newer, `uv`, and
an installed Pandoc executable. Pandoc is used in the Markdown example.
[Project requirements](../pyproject.toml),
[preparation profiles](preparation-profiles.md)

```sh
uv sync --locked
uv run ribosome-prepare --profile standalone
uv run hy --version
pandoc --version
demo_dir=$(mktemp -d)
```

Preparation exports the Python modules from the notebooks. The Hy interpreter
loads the checked-in walker when you import `ribosome.core.dom.tree`. Save the
scripts below in the temporary directory stored in `demo_dir` and keep running
the commands from the repository root.

## 1. Build and transform a node

Save this as `fragment.hy`. Curly braces create a dictionary, square brackets
create a list, and `(get node "c")` retrieves a node’s content. The callback
returns a replacement dictionary for each `Str` and returns the original value
for other nodes.

```hy
(import ribosome.core.dom.tree [map-tree])

(setv fragment {"t" "Para"
                 "c" [{"t" "Str" "c" "inspect"}
                      {"t" "Space"}
                      {"t" "Str" "c" "cable"}]})

(defn uppercase-text [node]
  (if (and (isinstance node dict) (= (.get node "t") "Str"))
    {"t" "Str" "c" (.upper (get node "c"))}
    node))

(setv edited (map-tree fragment uppercase-text))
(print (lfor inline (get edited "c") :if (= (get inline "t") "Str")
             (get inline "c")))
```

```sh
uv run hy "$demo_dir/fragment.hy"
```

The output is `['INSPECT', 'CABLE']`. The tree still contains the `Space` node.
The callback leaves it alone because only `Str` nodes carry the text you want
to transform.

## 2. Parse Markdown and walk its sections

Create a Markdown file with two heading levels and a list.

```sh
cat > "$demo_dir/workcell.md" <<'EOF'
# Workcell

Inspect the cable.

## Checks

- Check the label.
- Record the result.
EOF
```

Save this as `markdown_dom.hy`. `DOMClass.setup()` parses the file and prepares
its artifacts. The script reads the raw Pandoc AST through `to-json`, then uses
`map-tree` to collect section information and edit the parsed section DOM.
[Model API](../nbs/01.core.dom.model.ipynb)

```hy
(import json)
(import sys)
(import pathlib [Path])
(import chromadb [EphemeralClient])
(import chromadb.config [Settings])
(import ribosome.core.dom.model [DOMClass])
(import ribosome.core.dom.tree [map-tree])

(setv source (Path (get sys.argv 1))
      db (EphemeralClient :settings (Settings :anonymized-telemetry False))
      dom (DOMClass source :db-client db))
(.setup dom)

(setv raw (json.loads (.to-json dom))
      ast (json.loads dom.ast_json)
      sections [])
(print (lfor block (get raw "blocks") (get block "t")))

(defn collect-section [node]
  (when (and (isinstance node dict) (= (.get node "t") "Section"))
    (setv header (get node "c" 0 "c"))
    (.append sections #((get header 0) (get header 1 0))))
  node)

(map-tree ast collect-section)
(print sections)

(defn annotate-checks [node]
  (if (and (isinstance node dict) (= (.get node "t") "Str")
           (= (.get node "c") "Checks"))
    {"t" "Str" "c" "Checks (reviewed)"}
    node))

(setv edited (map-tree ast annotate-checks)
      subsection (get edited "blocks" 0 "subnodes" 0))
(print (get subsection "c" 0 "c" 2 0 "c"))
(print dom.ast_json_file.name)
```

The parse-only run uses an in-memory Chroma client. Set a placeholder
`DASHSCOPE_API_KEY` for this command because importing the DOM constructs an
OpenAI-compatible client. Parsing and walking make no requests with that key.

```sh
DASHSCOPE_API_KEY=local-demo uv run hy "$demo_dir/markdown_dom.hy" "$demo_dir/workcell.md"
```

After the setup messages, the script prints the raw Pandoc block types, then
each section’s level and heading identifier, the edited heading text, and the
generated AST filename.

```text
['Header', 'Para', 'Header', 'BulletList']
[(1, 'workcell'), (2, 'checks')]
Checks (reviewed)
workcell_ast.json
```

`workcell_ast.json` sits next to `workcell.md`. `edited` holds the in-memory
result of the traversal. To save a transformed tree, serialize `edited` with
`json.dumps` and write it to a file of your choice.

## 3. Run callbacks before and after children

Save this as `async_dom.hy`. The async walker accepts a second callback,
`on-exit`, for work that depends on descendants being visited first. In Hy you
declare a coroutine with `defn :async` and pass the callback as `:on-exit`.

```hy
(import asyncio)
(import ribosome.core.dom.tree [map-tree-async])

(setv ast {"blocks" [{"t" "Para" "c" [{"t" "Str" "c" "Inspect"}]}]}
      events [])

(defn :async enter [node]
  (when (and (isinstance node dict) (in "t" node))
    (.append events #("enter" (get node "t"))))
  node)

(defn :async leave [node]
  (when (and (isinstance node dict) (in "t" node))
    (.append events #("exit" (get node "t")))))

(asyncio.run (map-tree-async ast enter :on-exit leave))
(print events)
```

```sh
uv run hy "$demo_dir/async_dom.hy"
```

```text
[('enter', 'Para'), ('enter', 'Str'), ('exit', 'Str'), ('exit', 'Para')]
```

In a Python caller the same public functions are `map_tree` and
`map_tree_async`, with the `on_exit=` keyword for the async callback. You can
check the wrappers, traversal behavior, and notebook exports with the focused
project tests. [Walker tests](../tests/test_dom_tree.py),
[reorganization tests](../tests/test_reorg.py),
[preparation tests](../tests/test_prepare.py)

```sh
uv run pytest tests/test_dom_tree.py tests/test_reorg.py tests/test_prepare.py
```
