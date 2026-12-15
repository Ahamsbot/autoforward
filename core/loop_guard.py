"""core/loop_guard.py  -  CORE FILE (do not edit for feature work).

Prevents infinite forwarding loops:
  * self loops            A -> A
  * reverse loops         A -> B and B -> A
  * multi-hop cycles      A -> B -> C -> A
Graph = every (source -> destination) pair of every ACTIVE rule of one user.
"""
from collections import defaultdict, deque
from typing import Dict, Iterable, List, Optional, Set, Tuple


def build_graph(rules: Iterable[dict], extra_edges: Iterable[Tuple[int, int]] = ()) -> Dict[int, Set[int]]:
    g: Dict[int, Set[int]] = defaultdict(set)
    for r in rules:
        if not r.get("active", True):
            continue
        for s in r.get("sources", []):
            for d in r.get("destinations", []):
                g[s["id"]].add(d["id"])
    for a, b in extra_edges:
        g[a].add(b)
    return g


def find_path(g: Dict[int, Set[int]], start: int, goal: int) -> Optional[List[int]]:
    """BFS path start -> ... -> goal (inclusive) or None."""
    if start == goal:
        return [start]
    seen = {start}
    q = deque([[start]])
    while q:
        path = q.popleft()
        for nxt in g.get(path[-1], ()):
            if nxt == goal:
                return path + [nxt]
            if nxt not in seen:
                seen.add(nxt)
                q.append(path + [nxt])
    return None


def check_new_edges(rules: Iterable[dict], new_edges: Iterable[Tuple[int, int]]) -> Tuple[bool, str]:
    """Would adding these (src, dst) edges create a loop? -> (ok, reason)."""
    rules = list(rules)
    added: List[Tuple[int, int]] = []
    for a, b in new_edges:
        if a == b:
            return False, "Source and destination cannot be the same chat (self-loop)."
        g = build_graph(rules, added)
        path = find_path(g, b, a)
        if path:
            chain = " -> ".join(str(x) for x in [a] + path)
            return False, "This would create a forwarding loop: " + chain
        added.append((a, b))
    return True, ""


def find_cycle(rules: Iterable[dict]) -> Optional[List[int]]:
    """Return one cycle (list of chat ids, first == last) or None."""
    g = build_graph(rules)
    WHITE, GREY, BLACK = 0, 1, 2
    color: Dict[int, int] = defaultdict(int)
    stack: List[int] = []

    def dfs(n: int) -> Optional[List[int]]:
        color[n] = GREY
        stack.append(n)
        for m in g.get(n, ()):
            if color[m] == GREY:
                return stack[stack.index(m):] + [m]
            if color[m] == WHITE:
                c = dfs(m)
                if c:
                    return c
        stack.pop()
        color[n] = BLACK
        return None

    for node in list(g):
        if color[node] == WHITE:
            c = dfs(node)
            if c:
                return c
    return None
