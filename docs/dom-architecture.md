# Markdown DOM architecture and Hy integration

Ribosome represents Markdown documents as trees of Python dictionaries and
lists. Pandoc parses the Markdown, Python organizes the parsed blocks and builds
semantic artifacts, and Hy implements the two generic tree walkers. Hy is a
Lisp that runs on Python, so a Hy callback and a Python callback can work on the
same tree. [Build and walk a DOM in Hy](lisp-dom-tutorial.md)

```mermaid
flowchart TD
    accTitle: Ribosome Markdown DOM and Hy traversal
    accDescr: Markdown feeds two processing paths. Callers can traverse either tree through Python wrappers backed by Hy.

    markdown["Markdown source"]
    markdown -->|Pandoc| raw["Raw Pandoc AST"]
    raw -->|Python section reorganization| section["Section DOM"]
    markdown -->|Object extraction and Pandoc| object["Object DOM"]

    section -->|Textualize| text["Natural-text semantics"]
    object -->|Summarize bottom-up| semantics["Object semantics"]
    text -->|Natural-text embedding| vectors["Vectors for retrieval"]
    semantics -->|Object embedding| vectors

    section -.->|Decode JSON| api
    object -.-> api

    subgraph traversal["Generic tree traversal"]
        api["Python wrappers<br/>map_tree / map_tree_async"]
        macro["Hy macro<br/>define-tree-walker"]
        walkers["Hy walkers<br/>map-tree / map-tree-async"]
        callbacks["Python or Hy callbacks"]

        api -->|Calls| walkers
        macro -->|Generates| walkers
        walkers -->|Invokes| callbacks
    end
```

The dashed arrows show how callers can pass either DOM to the generic tree API.

## From source Markdown to a section tree

| Representation | What it contains | Entry point |
| --- | --- | --- |
| Source Markdown | The input text, also available as `DOMClass.raw_markdown` after setup | [`DOMClass.setup()`](../nbs/01.core.dom.model.ipynb) |
| Pandoc AST | JSON with `pandoc-api-version`, `meta`, and `blocks`. A typical node has a type `t` and content `c`. | [`DOMClass.raw_json` and `DOMClass.to_json()`](../nbs/01.core.dom.model.ipynb) |
| Section DOM | Parsed blocks grouped under Ribosome `Section` and `Content` nodes | [`DOMClass.ast_json`](../nbs/01.core.dom.model.ipynb), built by [`reorg_node()` or `reorg_slides()`](../nbs/01.core.dom.reorg.ipynb) |
| Semantics | The document tree with node summaries in `s` and a document-level `summary`. The object path also includes source records and descendant objects. | [`DOMClass.textualize()`](../nbs/01.core.dom.model.ipynb) or [`summarize_markdown_object_tree_async()`](../nbs/01.core.dom.summary.object.ipynb) |
| Embeddings | Vector representations for retrieval, computed from the semantic artifacts | [Natural-text embedding](../nbs/01.core.dom.embedding.natural_text.ipynb) and [object embedding](../nbs/01.core.dom.embedding.object.ipynb) |

Inside a `Section`, `c[0]` holds the Pandoc `Header` and `c[1]` holds a
`Content` node. Its `c` list holds body blocks such as paragraphs, tables, and
lists. `subnodes` holds subsections. A heading with a larger level number starts
a subsection. A heading at the same or a smaller level closes the current
section. Blocks before the first section can remain in the top-level `blocks`
list. [Section construction](../nbs/01.core.dom.reorg.ipynb)

`DOMClass.setup()` reads a Markdown file, parses it with Pandoc, and creates or
loads `<stem>_ast.json` alongside it. It also loads `<stem>_semantics.json` and
`<stem>_embed.json` when present. The `*_json` fields hold strings. Use
`json.loads(dom.ast_json)` before walking the section DOM. `textualize()`
reads the section DOM and publishes summaries in `semantics_json`.
[DOM model and artifact handling](../nbs/01.core.dom.model.ipynb)

The object path starts with `extract_markdown_object_tree(path)`. It wraps
figures, tables, and lists in Pandoc `Div` nodes. Each wrapper keeps the Pandoc
subtree in `c` and exposes a source record in `object` with the original markup
and line spans. For tables and lists, `subnodes` mirrors the row, row group, and
list item hierarchy in the source record. Extraction runs locally and returns a
dictionary. The summarizer adds summaries from descendants up to the document.
[Object extraction and summarization](../nbs/01.core.dom.summary.object.ipynb)

## What Hy implements

The checked-in Hy module defines `define-tree-walker`, a macro that generates
both functions from a shared traversal. The `:async` expansion produces an
async function, awaits callbacks and recursive calls, and adds the optional
`on-exit` callback. These are the two invocations in the source.
[Hy implementation](../ribosome/core/dom/_tree_walk.hy)

```hy
(define-tree-walker map-tree)
(define-tree-walker map-tree-async :async)
```

Run `uv run hy2py ribosome/core/dom/_tree_walk.hy` from the repository root to
inspect the generated Python functions.

The exported Python module `ribosome.core.dom.tree` imports `hy` first to
register the `.hy` import hook, then imports the generated functions from
`._tree_walk`. Call the public wrappers from either language. Hy spells the
function names `map-tree` and `map-tree-async`, and Python spells them
`map_tree` and `map_tree_async`. Section construction, summarization, and
embedding use their own Python logic. [Python wrappers](../nbs/01.core.dom.tree.ipynb)

| Walker behavior | What a callback sees |
| --- | --- |
| Entry | `transform` receives the root first. The walker descends into the value returned by the callback, so a replacement can change which children are visited. |
| Dictionaries | Dictionary-valued fields are visited. A list held directly by a dictionary, such as `blocks` or `subnodes`, supplies children to visit. The list itself gets no callback in that position. |
| Lists and leaves | A list supplied as the root or encountered as a list element gets a callback. Scalar children are carried through as-is. A scalar passed directly as the root gets a callback. |
| Result | Dictionary objects are updated in place and list containers are rebuilt. Keep the return value, especially when using a list root or replacing a node. Walk a deep copy if you need to preserve the input tree. |
| Async exit | `map_tree_async` awaits `transform` before visiting children and `on_exit`, if supplied, after visiting them. Siblings are visited sequentially. Use `on_exit` for side effects such as annotating the completed node. Its return value is ignored. |

The walkers visit structural containers as well as semantic nodes. For a
Pandoc-specific operation, check `isinstance(node, dict)` and the `t` field in
the callback. On the object DOM, filter on the branch or node type you need
because a wrapper can expose the same source content in `c`, `object`, and
`subnodes`. [Walker behavior tests](../tests/test_dom_tree.py),
[object representation tests](../tests/test_summary_object_tree.py)

## Assessment of Hy versus pure Python

The baseline is the Python implementation of `map_tree` and `map_tree_async`
in commit `dbb45d7`, immediately before the Hy migration in `409a4f1`.
Use `git show dbb45d7:nbs/01.core.dom.tree.ipynb` to inspect it. Both
implementations pass the same tests for callback order, node replacement, and
container identity. [Current wrapper source](../nbs/01.core.dom.tree.ipynb),
[walker behavior tests](../tests/test_dom_tree.py)

| Dimension | Hy-backed walkers | Previous pure-Python walkers |
| --- | --- | --- |
| Design | One macro defines the child-selection rules for both walkers. A change to which nodes are visited applies to both modes. | Separate synchronous and asynchronous functions express each control flow directly. Their shared rules must be kept in sync. A Python-only redesign could also extract shared child-selection helpers. |
| Implementation | Macro expansion emits two Python functions, with `await` and the exit callback in the async variant. The public wrappers delegate once per walk. Recursive calls stay inside the generated functions. | The public functions implement and perform the traversal directly. Branches and `await` calls are visible in the original Python source. |
| Maintenance | Contributors maintain one traversal body and can inspect the expansion with `hy2py`. They also need to understand Hy syntax and distinguish macro expansion from runtime behavior when debugging. | Contributors can read, debug, and analyze the traversal with their existing Python tools. Behavioral changes may require editing both functions and checking them against the same tests. |
| Build and deployment | The package declares Hy as a dependency, registers its import hook, and ships `_tree_walk.hy` with the generated module. Alternate export destinations must include the Hy source. | The generated Python module contains the implementation and can be imported without a Hy dependency or a Lisp source file. |
| Interoperability | Hy and Python callers use the same dictionaries, lists, and callbacks through the public API. The notebook's Hy kernel is optional for library use. | Hy callers can import ordinary Python functions too. The public data model and callback contract work with either implementation. |

Hy also adds the `funcparserlib` parser dependency. The dependency declaration
is project-wide, so installs using the smaller `llm-backend` export profile
still include Hy even though that profile excludes the walkers.
[Package configuration](../pyproject.toml), [lockfile](../uv.lock),
[export implementation](../ribosome/prepare.py)

### Performance

Both versions do work proportional to the number of dictionary entries and
list items inspected for a finite tree and constant-cost callbacks. Both
rebuild lists and use a call stack proportional to the nesting depth. The
async traversal awaits each child sequentially in both versions. Hy lowers the
macro into Python recursion and list comprehensions. The expansion of its
`cond` also generates temporary assignments, so the two versions can execute
different bytecode for the same traversal.
[Hy implementation](../ribosome/core/dom/_tree_walk.hy)

The measurements below compare the public Hy-backed wrappers with the exact
Python functions from `dbb45d7` on CPython 3.13.14 and Hy 1.3.1. The runs
used one CPU core on an AMD Ryzen 9 9950X.

| Workload | Pure Python | Hy-backed | Hy difference |
| --- | ---: | ---: | ---: |
| Synchronous walk, 35 callback visits | 5.070 µs | 5.205 µs | +2.7% |
| Asynchronous walk, 35 callback visits | 8.258 µs | 8.699 µs | +5.3% |
| Synchronous walk, 2,786 callback visits | 407.965 µs | 418.718 µs | +2.6% |
| Asynchronous walk, 2,786 callback visits | 660.183 µs | 695.886 µs | +5.4% |
| First import in a new process, no cached project bytecode | 145.1 ms | 195.7 ms | +50.6 ms |
| First import in a new process, project bytecode cached | 139.9 ms | 148.2 ms | +8.3 ms |

Each traversal figure is the median time per walk over 10 batches per
implementation after two warmup batches, with the implementation order
alternated. The synthetic trees contain sections, paragraphs, and bullet
lists. The small tree has one section with three paragraphs and was walked
2,500 times per batch. The larger tree has 32 sections with 12 paragraphs
each and was walked 100 times per batch. Both implementations used identity
transforms and, for async, a no-op exit callback. Tree copying and event loop
creation were outside the timed walks.
Each import figure is the median of 12 new processes per version importing
`ribosome.core.dom.tree` from a temporary package export. The first run
started with no project bytecode and disabled writing it. For the cached
run, a normal import primed each export's bytecode cache before timing the
new processes.

Pure Python took less time per walk on both fixtures. The cached import
medians were closer, with overlapping sample ranges. A long-running process
pays for the first import only once. The measurements cover traversal and
module startup. End-to-end document latency depends on parsing, summarization,
and embedding as well.

## Source and build boundaries

- Edit `_tree_walk.hy` to change the shared walker. The packaging configuration
  declares Hy as a dependency and ships the `.hy` source with the Python package.
  [Hy source](../ribosome/core/dom/_tree_walk.hy),
  [package configuration](../pyproject.toml)
- Edit the DOM notebooks to change the Python API, then rerun
  `ribosome-prepare --profile standalone` in the project environment. The
  standalone profile exports the Python wrappers and includes the Hy file
  beside `tree.py` when exporting to an alternate destination. The
  `llm-backend` profile selects a subset that excludes the DOM model and
  walkers. [Preparation profiles](preparation-profiles.md),
  [export implementation](../ribosome/prepare.py)
- The corpus object-summary application owns checkpoint reuse. Keep
  `RESUME=True` for compatible outputs when extending the object tree or adding
  summaries. It checks source and output signatures and model/settings
  compatibility, fills gaps in object descendants and their summaries, and
  preserves completed summaries. A successful upgrade atomically replaces the
  output. If an upgrade fails or is cancelled before publication, the previous
  output and completed checkpoint are available for retry.
  [Object-summary application](../nbs/05.application.summary.object.ipynb)
