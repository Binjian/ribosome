import asyncio

from ribosome.core.dom.tree import map_tree, map_tree_async


def test_map_tree_preserves_callback_order_and_container_identity():
    leaf = {"name": "leaf"}
    nested = [{"name": "nested"}]
    children = [leaf, nested, 7]
    branch = {"name": "branch"}
    root = {"name": "root", "children": children, "branch": branch}
    visits = []

    def transform(node):
        visits.append(node["name"] if isinstance(node, dict) else "list")
        if node is branch:
            return {"name": "replacement"}
        return node

    assert map_tree(root, transform) is root
    assert visits == ["root", "leaf", "list", "nested", "branch"]
    assert root["children"] == children
    assert root["children"] is not children
    assert root["children"][0] is leaf
    assert root["children"][1] is not nested
    assert root["branch"] == {"name": "replacement"}


def test_map_tree_async_awaits_callbacks_on_the_transformed_tree_in_order():
    original = {"name": "before"}
    root = [original, "skip"]
    replacement = {"name": "after", "children": [{"name": "child"}]}
    visits = []

    async def transform(node):
        await asyncio.sleep(0)
        visits.append(("enter", node["name"] if isinstance(node, dict) else "list"))
        return replacement if node is original else node

    async def on_exit(node):
        await asyncio.sleep(0)
        visits.append(("exit", node["name"] if isinstance(node, dict) else "list"))

    result = asyncio.run(map_tree_async(root, transform, on_exit=on_exit))

    assert result == [replacement, "skip"]
    assert result is not root
    assert root == [{"name": "before"}, "skip"]
    assert visits == [
        ("enter", "list"),
        ("enter", "before"),
        ("enter", "child"),
        ("exit", "child"),
        ("exit", "after"),
        ("exit", "list"),
    ]
