"""Card style (same look as the autopay bot): rows joined with a tree  ╭ ├ ╰ ."""


def tree(items) -> str:
    """tree(["🆔 Id: 1", "👤 Name: A"]) ->  ╭ 🆔 Id: 1  /  ╰ 👤 Name: A.
    An item may have several lines: the extra lines hang under it (│)."""
    items = [str(i) for i in items if i]
    out = []
    for n, item in enumerate(items):
        last = n == len(items) - 1
        head = "╭" if n == 0 and not last else "╰" if last else "├"
        first, *more = item.split("\n")
        out.append(f"{head} {first}")
        out += [f"{'  ' if last else '│'} {m}" for m in more]
    return "\n".join(out)
